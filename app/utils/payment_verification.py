from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import requests
from flask import current_app
from sqlalchemy import func, or_

from ..models import Discount, Order, PaymentMethod, Setting
from .order_states import LIVE_PAYMENT_STATUSES


AUTO_VERIFY_SETTING_KEY = 'auto_verify_payments'
PABILO_API_KEY_SETTING_KEY = 'pabilo_api_key'
PABILO_DEFAULT_MOVEMENT_TYPE = 'GENERIC'
PABILO_MIN_ACCEPTANCE_RATIO = Decimal('0.99')
AUTO_DISCOUNT_CODE = '3SRECARGAS'
AUTO_DISCOUNT_NOTE_MARKER = '[Cupón automático]'


def get_setting_value(key, default=''):
    setting = Setting.query.filter_by(key=key).first()
    if not setting:
        return default
    return setting.value or default


def is_auto_verify_enabled():
    return get_setting_value(AUTO_VERIFY_SETTING_KEY, 'false').strip().lower() == 'true'


def get_pabilo_api_key():
    return get_setting_value(PABILO_API_KEY_SETTING_KEY, '').strip()


def payment_method_uses_payer_identity_verification(payment_method):
    return bool(payment_method and getattr(payment_method, 'pabilo_requires_phone_dni', False))


def normalize_reference_last5(reference):
    raw = ''.join(ch for ch in str(reference or '') if ch.isdigit())
    if not raw:
        raw = str(reference or '').strip()
    return raw[-6:] if raw else ''


# Pabilo busca el pago por el FINAL de la referencia. Algunos bancos entregan
# referencias de 5 dígitos, así que se aceptan desde 5; no se prueban
# terminaciones más cortas que eso. Una referencia de 4 o menos no se consulta
# sola: queda para revisión manual.
MIN_REFERENCE_LENGTH = 5
# Para una referencia larga se sigue probando también su final de 6 dígitos,
# como antes. Para una de 5 se prueba la referencia completa.
REFERENCE_TAIL_LENGTH = 6


def reference_is_long_enough(reference):
    # Cuentan TODOS los caracteres, también los ceros del principio (000936 son 6): los bancos rellenan con ceros y de la referencia
    # se toman los últimos 6 dígitos tal cual. Lo único que no vale es una referencia que sea solo ceros.
    cleaned = ''.join(ch for ch in str(reference or '') if ch.isalnum())
    return len(cleaned) >= MIN_REFERENCE_LENGTH and cleaned.strip('0') != ''


def _generate_reference_variants(reference):
    """Genera variantes de la referencia para probar contra Pabilo:
    la referencia completa y, si es más larga, sus últimos 6 dígitos.
    Elimina duplicados."""
    ref = str(reference or '').strip()
    if not ref or not reference_is_long_enough(ref):
        return []

    digits = ''.join(ch for ch in ref if ch.isdigit())
    variants = []

    # Siempre incluir la referencia original completa
    if ref not in variants:
        variants.append(ref)

    # Si es más larga que el final que se prueba, agregar esos últimos 6.
    if digits and len(digits) >= REFERENCE_TAIL_LENGTH:
        truncated = digits[-REFERENCE_TAIL_LENGTH:]
        if truncated not in variants:
            variants.append(truncated)

    return variants


def normalize_reference_key(reference):
    raw = str(reference or '').strip()
    if not raw:
        return ''

    digits_only = ''.join(ch for ch in raw if ch.isdigit())
    if digits_only:
        return digits_only

    return ''.join(raw.upper().split())


def get_order_reference_candidates(order):
    candidates = []
    seen = set()

    for source, reference in (
        ('manual', getattr(order, 'payment_reference', None)),
        ('ai', getattr(order, 'ai_extracted_reference', None)),
    ):
        raw_reference = str(reference or '').strip()
        if not raw_reference:
            continue

        normalized_key = normalize_reference_key(raw_reference)
        if not normalized_key or normalized_key in seen:
            continue

        seen.add(normalized_key)
        candidates.append({
            'reference': raw_reference,
            'source': source,
        })

    return candidates


def find_reference_conflict(reference, payment_method_code, exclude_order_id=None, statuses=None):
    reference_key = normalize_reference_key(reference)
    reference_last5 = normalize_reference_last5(reference)
    if not reference_key and not reference_last5:
        return None

    # 'refunded' (devuelta) también cuenta: el pago de una orden devuelta queda quemado y no se puede usar en otra.
    statuses = statuses or list(LIVE_PAYMENT_STATUSES)
    query = Order.query.filter(
        Order.payment_method == payment_method_code,
        Order.status.in_(statuses),
    )

    filters = []
    raw_reference = str(reference or '').strip()
    if raw_reference:
        filters.append(Order.payment_reference == raw_reference)
        # También hay que buscarla como referencia del PAGO RESTANTE: un
        # pago que Pabilo confirmó pero no alcanzó a cubrir una orden queda
        # "reservado" igual, para que nadie lo reuse en una orden distinta
        # mientras la primera sigue esperando el resto. `remainder_reference`
        # solo guarda el último; la lista completa está en
        # `remainder_references` (un cliente puede pagar en 3 o más partes).
        filters.append(Order.remainder_reference == raw_reference)
        filters.append(Order.remainder_references.contains(raw_reference))
    if reference_last5:
        filters.append(Order.payment_reference_last5 == reference_last5)
    if filters:
        query = query.filter(or_(*filters))

    if exclude_order_id:
        query = query.filter(Order.id != exclude_order_id)

    candidates = query.order_by(Order.id.desc()).all()
    for candidate in candidates:
        candidate_key = normalize_reference_key(candidate.payment_reference)
        if reference_key and candidate_key and candidate_key == reference_key:
            return candidate
        candidate_remainder_keys = {
            normalize_reference_key(ref)
            for ref in [candidate.remainder_reference] + counted_remainder_references(candidate)
        }
        if reference_key and reference_key in candidate_remainder_keys:
            return candidate
        if not reference_key and reference_last5 and candidate.payment_reference_last5 == reference_last5:
            return candidate

    return None


def _get_bs_amount(order):
    """Devuelve el monto en Bs para enviar a Pabilo.

    Prioridad:
    1. Si la orden guardó el monto directamente en Bs (payment_currency == 'bs'
       y payment_amount > 0), se usa ese valor.
    2. Caso contrario se calcula: amount_usd × tasa_usd_bs actual.
    """
    if (order.payment_currency or '').lower() == 'bs':
        amt = float(order.payment_amount or 0)
        if amt > 0:
            return amt

    package = getattr(order, 'package', None)
    bs_fixed_price = getattr(package, 'bs_price', None) if package is not None else None
    if bs_fixed_price is not None:
        try:
            bs_fixed_price = float(bs_fixed_price)
        except (TypeError, ValueError):
            bs_fixed_price = None
        if bs_fixed_price is not None and bs_fixed_price > 0:
            return bs_fixed_price

    method_code = (getattr(order, 'payment_method', '') or '').strip().lower()
    method = PaymentMethod.query.filter_by(code=method_code).first() if method_code else None
    if method and not bool(method.uses_rate) and order.amount is not None:
        return round(float(order.amount), 2)

    # Calcular desde el precio base en USD usando la tasa del paquete o la global
    try:
        rate_setting = Setting.query.filter_by(key='usd_rate_bs').first()
        usd_rate = float(rate_setting.value) if rate_setting and rate_setting.value else 0.0
    except Exception:
        usd_rate = 0.0

    game = getattr(order, 'game', None)
    if game is not None:
        usd_rate = game.get_bs_rate(usd_rate)

    if usd_rate > 0 and order.amount:
        return round(float(order.amount) * usd_rate, 2)

    return None


def recompute_order_payment_amount(order):
    """Recalcula order.payment_amount para que quede en línea con
    order.amount (p.ej. justo después de que el admin corrige el paquete
    de una orden pendiente).

    order.payment_amount se calcula UNA vez en el checkout (ver
    routes/checkout.py) y de ahí en adelante _get_bs_amount lo usa como
    fuente de verdad con prioridad sobre order.amount — así el monto
    esperado no se mueve si la tasa global cambia después. El problema es
    que si el paquete de la orden se corrige más tarde, ese monto queda
    calculado para el paquete viejo y la verificación de Pabilo sigue
    comparando contra un monto que ya no corresponde. Esta función repite
    el mismo cálculo del checkout con el monto ya actualizado."""
    currency = (order.payment_currency or '').lower()
    if not currency or order.amount is None:
        return

    # El monto que paga el cliente es el precio del paquete MENOS el descuento.
    # Antes se recalculaba sobre order.amount (precio lleno) y al cambiar el
    # paquete se perdía el cupón: el cliente pagaba de más o la verificación
    # comparaba contra un monto que no era el cobrado.
    amount = float(order.amount or 0)
    discount = float(order.discount_amount or 0)
    net_amount = max(amount - discount, 0.0)

    if currency == 'usd':
        order.payment_amount = round(net_amount, 2)
        return

    if currency != 'bs':
        return

    package = getattr(order, 'package', None)
    bs_fixed_price = getattr(package, 'bs_price', None) if package is not None else None
    if bs_fixed_price is not None:
        try:
            bs_fixed_price = float(bs_fixed_price)
        except (TypeError, ValueError):
            bs_fixed_price = None
        if bs_fixed_price is not None and bs_fixed_price <= 0:
            bs_fixed_price = None
    if bs_fixed_price is not None:
        if amount > 0:
            bs_fixed_price = bs_fixed_price * (net_amount / amount)
        order.payment_amount = normalize_bs_integer_amount(bs_fixed_price)
        return

    method_code = (getattr(order, 'payment_method', '') or '').strip().lower()
    method = PaymentMethod.query.filter_by(code=method_code).first() if method_code else None

    if method and not bool(method.uses_rate):
        order.payment_amount = normalize_bs_integer_amount(net_amount)
        return

    try:
        rate_setting = Setting.query.filter_by(key='usd_rate_bs').first()
        usd_rate = float(rate_setting.value) if rate_setting and rate_setting.value else 0.0
    except Exception:
        usd_rate = 0.0

    game = getattr(order, 'game', None)
    if game is not None:
        usd_rate = game.get_bs_rate(usd_rate)

    if usd_rate > 0:
        order.payment_amount = normalize_bs_integer_amount(net_amount * usd_rate)


def _coerce_decimal_amount(value):
    if value is None:
        return None

    if isinstance(value, Decimal):
        return value

    if isinstance(value, int):
        return Decimal(value)

    if isinstance(value, float):
        return Decimal(str(value))

    raw = str(value or '').strip()
    if not raw:
        return None

    cleaned = raw.upper()
    for token in ('BSD', 'BS.D', 'BS', '$'):
        cleaned = cleaned.replace(token, '')
    cleaned = cleaned.replace(' ', '')

    filtered = ''.join(ch for ch in cleaned if ch.isdigit() or ch in ',.-')
    if not filtered:
        return None

    if ',' in filtered and '.' in filtered:
        filtered = filtered.replace(',', '')
    elif ',' in filtered:
        filtered = filtered.replace(',', '.')

    try:
        return Decimal(filtered)
    except (InvalidOperation, ValueError):
        return None


def normalize_bs_integer_amount(value):
    amount = _coerce_decimal_amount(value)
    if amount is None:
        return None

    normalized = amount.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    return int(normalized)


def _get_expected_order_amount(order):
    amount = _coerce_decimal_amount(_get_bs_amount(order))
    if amount is None:
        return None, 'La orden no tiene un monto exacto válido para validar en Pabilo.'

    if amount <= 0:
        return None, 'La orden no tiene un monto válido mayor a cero para validar en Pabilo.'

    return amount, None


def _normalize_pabilo_amount(order):
    amount, amount_error = _get_expected_order_amount(order)
    if amount_error:
        return None, amount_error

    normalized_amount = normalize_bs_integer_amount(amount)
    if normalized_amount is None or normalized_amount <= 0:
        return None, 'El monto de la orden no puede normalizarse correctamente para Pabilo.'

    return normalized_amount, None


def build_pabilo_reference_payload(reference):
    reference = str(reference or '').strip()
    if not reference:
        return None, 'La orden no tiene una referencia bancaria válida para consultar en Pabilo.'

    payload = {
        'bank_reference': reference,
    }

    return payload, None


def build_pabilo_phone_dni_payload(order):
    payer_phone = ''.join(ch for ch in str(order.payer_phone or '') if ch.isdigit())[:20]
    if len(payer_phone) < 10:
        return None, 'La orden no tiene un telefono del pagador valido para consultar en Pabilo.'

    payer_dni_number = ''.join(ch for ch in str(order.payer_dni_number or '') if ch.isdigit())[:20]
    if not payer_dni_number:
        return None, 'La orden no tiene una cedula del pagador valida para consultar en Pabilo.'

    payer_dni_type = (str(order.payer_dni_type or 'V').strip().upper() or 'V')[:2]
    if payer_dni_type not in {'V', 'E', 'J', 'G', 'P'}:
        payer_dni_type = 'V'

    normalized_amount, amount_error = _normalize_pabilo_amount(order)
    if amount_error:
        return None, amount_error

    payload = {
        'phone': payer_phone,
        'dni': f'{payer_dni_type}{payer_dni_number}',
        'amount': normalized_amount,
    }

    return payload, None


def _iter_amount_candidates(payload):
    if isinstance(payload, dict):
        for key in (
            'amount', 'monto', 'payment_amount', 'paid_amount', 'amount_paid',
            'bank_amount', 'credited_amount', 'transfer_amount', 'amount_bs',
            'bs_amount', 'montobs', 'monto_bs',
        ):
            if key in payload:
                yield payload.get(key)

        for value in payload.values():
            if isinstance(value, dict):
                yield from _iter_amount_candidates(value)
            elif isinstance(value, list):
                for item in value:
                    yield from _iter_amount_candidates(item)
    elif isinstance(payload, list):
        for item in payload:
            yield from _iter_amount_candidates(item)


def _extract_pabilo_reported_amount(payload_data, full_data):
    # `user_bank_payment` es el mismo objeto del que ya sacamos el `id` y el
    # `status` del pago en verify_order_payment — es el registro autoritativo
    # de ESTE movimiento específico. Se revisa PRIMERO a propósito: antes se
    # buscaba en todo `payload_data` de forma amplia (cualquier campo con
    # nombre de "monto" en cualquier nivel) y esa búsqueda genérica podía
    # toparse con un campo de otro lugar de la respuesta antes de llegar al
    # monto real — se vio en producción con una "verificación repetida" de
    # Pabilo (el mismo pago consultado dos veces) donde así se leyó un
    # número equivocado en vez de los Bs reales del pago.
    payment_data = payload_data.get('user_bank_payment') if isinstance(payload_data, dict) else None
    if payment_data:
        for candidate in _iter_amount_candidates(payment_data):
            amount = _coerce_decimal_amount(candidate)
            if amount is not None and amount > 0:
                return amount

    for candidate in _iter_amount_candidates(payload_data):
        amount = _coerce_decimal_amount(candidate)
        if amount is not None and amount > 0:
            return amount

    for candidate in _iter_amount_candidates(full_data):
        amount = _coerce_decimal_amount(candidate)
        if amount is not None and amount > 0:
            return amount

    return None


def _validate_verified_payment_amount(order, payload_data, full_data):
    expected_amount, amount_error = _get_expected_order_amount(order)
    if amount_error:
        return {
            'ok': False,
            'verified': False,
            'message': amount_error,
        }

    reported_amount = _extract_pabilo_reported_amount(payload_data, full_data)
    if reported_amount is None:
        return {
            'ok': False,
            'verified': False,
            'message': 'Pabilo confirmó la referencia, pero no devolvió un monto válido para compararlo con la orden.',
        }

    minimum_amount = (expected_amount * PABILO_MIN_ACCEPTANCE_RATIO).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if reported_amount < minimum_amount:
        missing_amount = (expected_amount - reported_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return {
            'ok': False,
            'verified': False,
            # El pago SÍ se encontró en Pabilo (no es "aún no aparece"), solo
            # que el monto no alcanza: es un caso distinto de "no encontrado"
            # que dispara el flujo de "completar el pago restante".
            'underpaid': True,
            'expected_amount': str(expected_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
            'reported_amount': str(reported_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
            'missing_amount': str(missing_amount),
            'message': (
                f'Pabilo devolvió un monto menor al permitido para la orden. '
                f'Esperado: Bs {expected_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)}. '
                f'Mínimo aceptado: Bs {minimum_amount}. '
                f'Reportado: Bs {reported_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)}.'
            ),
        }

    return {
        'ok': True,
        'verified': True,
        'expected_amount': str(expected_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
        'minimum_amount': str(minimum_amount),
        'reported_amount': str(reported_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
    }


def _request_pabilo_verify(url, api_key, payload, timeout):
    try:
        response = requests.post(
            url,
            json=payload,
            headers={
                'Content-Type': 'application/json',
                'appKey': api_key,
            },
            timeout=timeout,
        )
    except requests.exceptions.Timeout:
        return None, {'ok': False, 'verified': False, 'message': 'Pabilo no respondió a tiempo.'}
    except requests.exceptions.ConnectionError:
        return None, {'ok': False, 'verified': False, 'message': 'No se pudo conectar con Pabilo.'}
    except Exception as exc:
        return None, {'ok': False, 'verified': False, 'message': f'Error consultando Pabilo: {exc}'}

    try:
        data = response.json()
    except Exception:
        data = {}
    return response, data


def _is_rate_limited_response(status_code, data):
    if status_code == 429:
        return True

    msg = f"{data.get('message') or ''} {data.get('error') or ''}".strip().lower()
    if not msg:
        return False

    if 'too many requests' in msg:
        return True
    if '[429]' in msg:
        return True
    if 'servicio no disponible' in msg and 'intente más tarde' in msg:
        return True
    if 'cannot unmarshal object into go value of type mooc.accountmovements' in msg:
        return True
    return False


def _is_not_found_response(status_code, data):
    if status_code == 404:
        return True

    msg = f"{data.get('message') or ''} {data.get('error') or ''}".strip().lower()
    if not msg:
        return False

    not_found_markers = (
        'payment not found',
        'movement not found',
        'movimiento no encontrado',
        'referencia no encontrada',
        'not found with bank reference',
    )
    return any(marker in msg for marker in not_found_markers)


def _extract_pabilo_payload(data):
    if not isinstance(data, dict):
        return {}, {}

    inner = data.get('data')
    if isinstance(inner, dict):
        return inner, data

    return data, data


def verify_order_payment(order, force_reference=False):
    if not order:
        return {'ok': False, 'verified': False, 'message': 'Orden inválida.'}

    payment_method = PaymentMethod.query.filter_by(code=(order.payment_method or '').strip().lower()).first()
    if not payment_method:
        return {'ok': False, 'verified': False, 'message': 'Método de pago no encontrado.'}

    # Binance Pay: el pago se busca por su referencia en el historial de la cuenta de Binance (API), no en Pabilo.
    from .binance_reference import is_binance_reference_method, verify_order_by_reference
    if is_binance_reference_method(payment_method):
        return verify_order_by_reference(order)

    # Bancamiga: se verifica contra Referencias (3S Revendedores), no contra Pabilo.
    from .referencias_pagos import is_referencias_method, verify_order_by_referencias
    if is_referencias_method(payment_method):
        return verify_order_by_referencias(order)

    uses_payer_identity = payment_method_uses_payer_identity_verification(payment_method) and not force_reference

    reference_candidates = []
    identity_payload = None
    if uses_payer_identity:
        identity_payload, payload_error = build_pabilo_phone_dni_payload(order)
        if payload_error:
            return {
                'ok': False,
                'verified': False,
                'requestable': False,
                'message': payload_error,
            }
    else:
        all_candidates = get_order_reference_candidates(order)
        reference_candidates = [c for c in all_candidates if reference_is_long_enough(c['reference'])]
        if all_candidates and not reference_candidates:
            return {
                'ok': False,
                'verified': False,
                'requestable': False,
                'message': (
                    f'La referencia tiene menos de {MIN_REFERENCE_LENGTH} caracteres: no se consulta sola en Pabilo '
                    '(podría coincidir con el pago de otra persona). Un operador la revisa a mano.'
                ),
            }
        if not reference_candidates:
            return {
                'ok': False,
                'verified': False,
                'requestable': False,
                'message': 'La orden no tiene una referencia bancaria válida para consultar en Pabilo.',
            }

    api_key = get_pabilo_api_key()
    if not api_key:
        return {'ok': False, 'verified': False, 'message': 'Falta configurar la API key de Pabilo.'}

    user_bank_id = (payment_method.pabilo_user_bank_id or '').strip()
    if not user_bank_id:
        return {'ok': False, 'verified': False, 'message': 'Este método de pago no tiene userBankId de Pabilo.'}

    url = f"{current_app.config.get('PABILO_BASE_URL', 'https://api.pabilo.app').rstrip('/')}/userbankpayment/{user_bank_id}/betaserio"
    timeout = current_app.config.get('PABILO_TIMEOUT', 30)

    accepted_statuses = {
        'verified', 'approve', 'approved', 'aprobado',
        'success', 'successful', 'completed', 'completada',
        'paid', 'pagado',
    }
    last_soft_result = None
    duplicate_hit = None

    verification_candidates = []
    if uses_payer_identity:
        verification_candidates.append({
            'payload': identity_payload,
            'reference': str(order.payment_reference or '').strip(),
            'source': 'payer_identity',
        })
    else:
        for candidate in reference_candidates:
            reference = candidate['reference']
            payload, payload_error = build_pabilo_reference_payload(reference)
            if payload_error:
                continue
            verification_candidates.append({
                'payload': payload,
                'reference': reference,
                'source': candidate['source'],
            })

    for candidate in verification_candidates:
        original_reference = candidate['reference']
        source = candidate['source']

        # El chequeo de duplicados SIEMPRE se hace con la referencia completa
        # (nunca con una variante truncada): dos referencias que solo
        # coinciden en sus últimos 4-5 dígitos no son la misma referencia,
        # y bloquear por eso genera falsos "duplicado" entre órdenes
        # legítimas que nada tienen que ver entre sí.
        if not uses_payer_identity:
            duplicate = find_reference_conflict(
                reference=original_reference,
                payment_method_code=order.payment_method,
                exclude_order_id=order.id,
            )
            if duplicate:
                duplicate_hit = duplicate
                last_soft_result = {
                    'ok': False,
                    'verified': False,
                    'message': (
                        'Se detectó otra orden con la misma referencia bancaria. '
                        'La aprobación automática fue bloqueada.'
                    ),
                    'duplicate_order_id': duplicate.id,
                }
                continue

        # Generar variantes: referencia completa y, si es más larga, sus
        # últimos 6 dígitos. Estas variantes son solo para intentar encontrar
        # el pago en Pabilo (algunos bancos devuelven la referencia truncada),
        # NUNCA se usan para decidir si la orden es un duplicado.
        reference_variants = _generate_reference_variants(original_reference)

        for variant_ref in reference_variants:
            # Construir payload para esta variante
            if uses_payer_identity:
                variant_payload = candidate['payload']
            else:
                variant_payload, payload_error = build_pabilo_reference_payload(variant_ref)
                if payload_error:
                    continue

            response, data = _request_pabilo_verify(url, api_key, variant_payload, timeout)
            if response is None:
                return data

            payload_data, full_data = _extract_pabilo_payload(data)

            if _is_not_found_response(response.status_code, data):
                last_soft_result = {
                    'ok': True,
                    'verified': False,
                    'message': 'El pago todavía no aparece verificado en Pabilo.',
                    'response': full_data,
                }
                continue  # probar siguiente variante
            if response.status_code == 401:
                return {'ok': False, 'verified': False, 'message': 'La API key de Pabilo es inválida o está inactiva.', 'response': full_data}
            if response.status_code == 402:
                return {'ok': False, 'verified': False, 'message': 'La cuenta de Pabilo no tiene créditos suficientes.', 'response': full_data}
            if _is_rate_limited_response(response.status_code, data):
                return {
                    'ok': True,
                    'verified': False,
                    'message': 'Pabilo está recibiendo demasiadas solicitudes (429). Reintentaremos en unos segundos.',
                    'rate_limited': True,
                    'response': full_data,
                }
            if response.status_code >= 400:
                message = full_data.get('message') or full_data.get('error') or f'Pabilo devolvió HTTP {response.status_code}.'
                return {'ok': False, 'verified': False, 'message': message, 'response': full_data}

            payment_data = payload_data.get('user_bank_payment') or {}
            verification_id = str(payment_data.get('id') or '').strip()
            payment_status = str(payment_data.get('status') or '').strip().lower()
            is_new = bool(payload_data.get('is_new'))

            # Mismo pago del banco = mismo id de Pabilo, aunque la referencia
            # se escriba distinta: no puede contar en dos órdenes (tampoco si
            # la otra sigue pendiente, ni si allá fue el "pago restante").
            if verification_id and find_order_using_payment_id(verification_id, order.id):
                return {
                    'ok': False,
                    'verified': False,
                    'message': 'Ese pago ya fue usado en otra orden.',
                    'response': full_data,
                }

            root_status = str(data.get('status') or '').strip().lower()
            is_verified_flag = bool(payload_data.get('verified') or full_data.get('verified'))
            status_is_verified = payment_status in accepted_statuses or root_status in accepted_statuses or is_verified_flag

            if not status_is_verified:
                last_soft_result = {
                    'ok': True,
                    'verified': False,
                    'message': 'La transacción aún no está marcada como verificada en Pabilo.',
                    'response': full_data,
                }
                continue  # probar siguiente variante

            # La fecha se revisa ANTES que el monto: antes un pago viejo que
            # no alcanzaba salía por la rama de "pago incompleto" sin pasar
            # por este piso, y con eso se podía reusar un pago antiguo como
            # primer pago y completar solo la diferencia.
            date_verdict = _check_payment_min_date(payment_data, is_new)
            if date_verdict == 'old':
                return {
                    'ok': False,
                    'verified': False,
                    'message': 'Ese pago es anterior a la fecha mínima aceptada por la tienda.',
                    'response': full_data,
                }
            if date_verdict == 'unknown':
                # Sin fecha no se puede descartar que sea un pago viejo: queda para revisión manual.
                return {
                    'ok': True,
                    'verified': False,
                    'message': 'Pabilo no informó la fecha del pago; queda para revisión manual.',
                    'response': full_data,
                }

            amount_validation = _validate_verified_payment_amount(order, payload_data, full_data)
            if not amount_validation.get('verified'):
                amount_validation['response'] = full_data
                if amount_validation.get('underpaid'):
                    # Pabilo SÍ encontró y confirmó esta referencia (solo que el
                    # monto no alcanza): se informa cuál fue para que el caller
                    # la "reserve" en la orden y nadie pueda reusar ese mismo
                    # pago real en una orden distinta mientras se completa.
                    amount_validation['resolved_reference'] = variant_ref
                    amount_validation['resolved_reference_source'] = source
                    amount_validation['verification_id'] = verification_id or f"fallback:{payment_method.id}:{variant_ref or source}"
                return amount_validation

            if not verification_id:
                verification_id = f"fallback:{payment_method.id}:{variant_ref or source}"

            source_message = ''
            if source == 'ai':
                source_message = ' Se usó la referencia extraída del comprobante.'
            elif source == 'payer_identity':
                source_message = ' Se validó con el telefono y la cedula del pagador.'

            # Indicar si se usó una variante truncada
            variant_message = ''
            if variant_ref != original_reference:
                variant_message = f' (verificada con últimos {len(variant_ref)} dígitos)'

            return {
                'ok': True,
                'verified': True,
                'message': (
                    'Pago verificado correctamente en Pabilo. '
                    f"Monto reportado: Bs {amount_validation['reported_amount']}.{source_message}{variant_message}"
                ).strip(),
                'verification_id': verification_id,
                'is_new': is_new,
                'expected_amount': amount_validation.get('expected_amount'),
                'minimum_amount': amount_validation.get('minimum_amount'),
                'reported_amount': amount_validation.get('reported_amount'),
                'resolved_reference': variant_ref,
                'resolved_reference_source': source,
                'response': full_data,
            }

    if duplicate_hit and last_soft_result:
        return last_soft_result

    if last_soft_result:
        return last_soft_result

    return {
        'ok': False,
        'verified': False,
        'message': 'No se pudo consultar una referencia bancaria válida para esta orden.',
    }


def verify_remainder_reference(order, reference):
    """Verifica un pago RESTANTE (el cliente completó lo que le faltaba con
    un segundo pago/referencia distinta) en Pabilo o en Referencias
    (Bancamiga).

    A diferencia de verify_order_payment, no compara el monto contra el
    total de la orden: solo confirma que el pago existe, que no es un
    duplicado de otra orden, y devuelve cuánto reportó para ÉL. El caller
    (complete-payment) es quien suma esto a lo ya confirmado antes y decide
    si con eso ya se cubre la orden.
    """
    reference = str(reference or '').strip()
    if not order or not reference:
        return {'ok': False, 'verified': False, 'message': 'Falta la referencia del pago restante.'}
    if not reference_is_long_enough(reference):
        return {
            'ok': False,
            'verified': False,
            'message': f'La referencia del pago restante debe tener al menos {MIN_REFERENCE_LENGTH} dígitos. Escríbela completa o sube el comprobante.',
        }

    payment_method = PaymentMethod.query.filter_by(code=(order.payment_method or '').strip().lower()).first()
    if not payment_method:
        return {'ok': False, 'verified': False, 'message': 'Método de pago no encontrado.'}

    # Bancamiga completa el pago restante por Referencias; Pabilo usa su API.
    from .referencias_pagos import is_referencias_method, verify_remainder_by_referencias
    if is_referencias_method(payment_method):
        return verify_remainder_by_referencias(order, reference)

    api_key = get_pabilo_api_key()
    if not api_key:
        return {'ok': False, 'verified': False, 'message': 'Falta configurar la API key de Pabilo.'}

    user_bank_id = (payment_method.pabilo_user_bank_id or '').strip()
    if not user_bank_id:
        return {'ok': False, 'verified': False, 'message': 'Este método de pago no tiene userBankId de Pabilo.'}

    duplicate = find_reference_conflict(
        reference=reference,
        payment_method_code=order.payment_method,
        exclude_order_id=order.id,
    )
    if duplicate:
        return {
            'ok': False,
            'verified': False,
            'message': 'Se detectó otra orden con la misma referencia bancaria. La verificación fue bloqueada.',
            'duplicate_order_id': duplicate.id,
        }

    url = f"{current_app.config.get('PABILO_BASE_URL', 'https://api.pabilo.app').rstrip('/')}/userbankpayment/{user_bank_id}/betaserio"
    timeout = current_app.config.get('PABILO_TIMEOUT', 30)

    accepted_statuses = {
        'verified', 'approve', 'approved', 'aprobado',
        'success', 'successful', 'completed', 'completada',
        'paid', 'pagado',
    }

    last_soft_result = {
        'ok': True,
        'verified': False,
        'message': 'El pago restante todavía no aparece verificado en Pabilo.',
    }

    for variant_ref in _generate_reference_variants(reference):
        payload, payload_error = build_pabilo_reference_payload(variant_ref)
        if payload_error:
            continue

        response, data = _request_pabilo_verify(url, api_key, payload, timeout)
        if response is None:
            return data

        payload_data, full_data = _extract_pabilo_payload(data)

        if _is_not_found_response(response.status_code, data):
            continue
        if response.status_code == 401:
            return {'ok': False, 'verified': False, 'message': 'La API key de Pabilo es inválida o está inactiva.', 'response': full_data}
        if response.status_code == 402:
            return {'ok': False, 'verified': False, 'message': 'La cuenta de Pabilo no tiene créditos suficientes.', 'response': full_data}
        if _is_rate_limited_response(response.status_code, data):
            return {
                'ok': True,
                'verified': False,
                'message': 'Pabilo está recibiendo demasiadas solicitudes (429). Intenta de nuevo en unos segundos.',
                'rate_limited': True,
                'response': full_data,
            }
        if response.status_code >= 400:
            message = full_data.get('message') or full_data.get('error') or f'Pabilo devolvió HTTP {response.status_code}.'
            return {'ok': False, 'verified': False, 'message': message, 'response': full_data}

        payment_data = payload_data.get('user_bank_payment') or {}
        verification_id = str(payment_data.get('id') or '').strip()
        payment_status = str(payment_data.get('status') or '').strip().lower()
        is_new = bool(payload_data.get('is_new'))

        same_payment = _remainder_payment_id_problem(order, verification_id, full_data)
        if same_payment:
            return same_payment

        root_status = str(data.get('status') or '').strip().lower()
        is_verified_flag = bool(payload_data.get('verified') or full_data.get('verified'))
        status_is_verified = payment_status in accepted_statuses or root_status in accepted_statuses or is_verified_flag

        if not status_is_verified:
            last_soft_result = {
                'ok': True,
                'verified': False,
                'message': 'El pago restante todavía no está marcado como verificado en Pabilo.',
                'response': full_data,
            }
            continue

        reported_amount = _extract_pabilo_reported_amount(payload_data, full_data)
        if reported_amount is None or reported_amount <= 0:
            last_soft_result = {
                'ok': False,
                'verified': False,
                'message': 'Pabilo confirmó el pago restante, pero no devolvió un monto válido.',
                'response': full_data,
            }
            continue

        date_verdict = _check_payment_min_date(payment_data, is_new)
        if date_verdict == 'old':
            return {
                'ok': False,
                'verified': False,
                'message': 'Ese pago es anterior a la fecha mínima aceptada por la tienda.',
                'response': full_data,
            }
        if date_verdict == 'unknown':
            return {
                'ok': True,
                'verified': False,
                'message': 'Pabilo no informó la fecha del pago restante; queda para revisión manual.',
                'response': full_data,
            }

        if not verification_id:
            verification_id = f"fallback:{payment_method.id}:{variant_ref}"
            same_payment = _remainder_payment_id_problem(order, verification_id, full_data)
            if same_payment:
                return same_payment

        quantized_amount = reported_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return {
            'ok': True,
            'verified': True,
            'verification_id': verification_id,
            'reported_amount': str(quantized_amount),
            'resolved_reference': variant_ref,
            'message': f'Pago restante verificado. Monto reportado: Bs {quantized_amount}.',
            'response': full_data,
        }

    return last_soft_result


def _parse_pabilo_date(value):
    """Pabilo manda '0001-01-01T00:00:00Z' cuando no conoce una fecha."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed.year < 2000:
        return None
    return parsed


def _check_payment_min_date(payment_data, is_new):
    """Piso de fecha (PAYMENT_MIN_DATE, día de Venezuela) para los pagos de Pabilo.

    La tienda reabrió con la base vacía y se perdió el registro de referencias ya usadas:
    sin este piso un cliente podría reclamar otra vez un pago móvil viejo. Pabilo informa
    `movement_date` (día del movimiento en el banco) y `created_at` (cuándo registró el pago).
    Devuelve 'ok', 'old' o 'unknown'.
    """
    day = (current_app.config.get('PAYMENT_MIN_DATE') or '').strip()
    if not day:
        return 'ok'
    try:
        # Medianoche de Venezuela (UTC-4) del día configurado.
        floor = datetime.fromisoformat(f'{day}T04:00:00+00:00')
    except ValueError:
        return 'ok'

    movement = _parse_pabilo_date((payment_data or {}).get('movement_date'))
    created = _parse_pabilo_date((payment_data or {}).get('created_at'))

    if movement is not None and movement < floor:
        return 'old'
    # Ya estaba registrado en Pabilo antes del piso: lo cobró la tienda anterior.
    if not is_new and created is not None and created < floor:
        return 'old'
    if movement is None and created is None:
        return 'unknown'
    return 'ok'


# ─── Pago incompleto / pago restante ────────────────────────────────────────

# Pabilo encuentra un pago aunque solo le pasen sus últimos 4 dígitos, así
# que si una referencia es el final de la otra pueden ser el MISMO pago del
# banco (ej. 979477 y 180181979477).
SAME_PAYMENT_MIN_DIGITS = 4


def same_bank_reference(a, b):
    """True si a y b pueden ser la misma operación del banco escrita de dos
    formas: iguales, o una es el final de la otra."""
    key_a, key_b = normalize_reference_key(a), normalize_reference_key(b)
    if not key_a or not key_b:
        return False
    if key_a == key_b:
        return True
    if not (key_a.isdigit() and key_b.isdigit()):
        return False
    if min(len(key_a), len(key_b)) < SAME_PAYMENT_MIN_DIGITS:
        return False
    return key_a.endswith(key_b) or key_b.endswith(key_a)


def _split_list(value):
    return [v.strip() for v in (value or '').split(',') if v.strip()]


def counted_remainder_references(order):
    """Referencias de pagos restantes que YA se sumaron a esta orden."""
    return _split_list(order.remainder_references)


def first_payment_references(order):
    """Referencias con las que se identificó el PRIMER pago de la orden: la
    que escribió el cliente y la que se leyó de su comprobante."""
    return [r for r in (order.payment_reference, order.ai_extracted_reference) if str(r or '').strip()]


def remainder_reference_problem(order, reference):
    """Motivo por el que esta referencia NO puede contarse como pago
    restante de la orden, o None si se puede. Evita que el mismo pago se
    sume dos veces, o que el cliente mande el primer pago como si fuera el
    restante, también escrito distinto (por ejemplo solo sus últimos dígitos)."""
    if not normalize_reference_key(reference):
        return None
    if any(same_bank_reference(reference, ref) for ref in first_payment_references(order)):
        return 'Esa es la referencia del primer pago. Envía la referencia del pago restante (el nuevo pago que hiciste).'
    if any(same_bank_reference(reference, ref) for ref in counted_remainder_references(order)):
        return 'Ese pago restante ya fue sumado a la orden.'
    return None


def remainders_matching_first_payment(order, remainder_refs):
    """Pagos restantes ya sumados que en realidad son el mismo primer pago
    (se colaron antes de existir este chequeo): para avisar en el admin."""
    firsts = first_payment_references(order)
    return [ref for ref in remainder_refs if any(same_bank_reference(ref, first) for first in firsts)]


def order_payment_ids(order):
    """Ids de Pabilo de los pagos que ya cuentan en esta orden (el primero y
    los restantes). Un mismo pago del banco trae siempre el mismo id, sin
    importar cómo se escriba su referencia."""
    ids = set(_split_list(order.remainder_verification_ids))
    if order.payment_verification_id:
        ids.add(order.payment_verification_id.strip())
    return ids


def find_order_using_payment_id(verification_id, exclude_order_id):
    """Otra orden viva que ya tenga contado este pago de Pabilo, como primer
    pago o como pago restante."""
    if not verification_id:
        return None
    candidates = Order.query.filter(
        Order.id != exclude_order_id,
        Order.status.in_(list(LIVE_PAYMENT_STATUSES)),
        or_(
            Order.payment_verification_id == verification_id,
            Order.remainder_verification_ids.contains(verification_id),
        ),
    ).all()
    for candidate in candidates:
        if verification_id in order_payment_ids(candidate):
            return candidate
    return None


def _remainder_payment_id_problem(order, verification_id, full_data=None):
    """Rechazo si el pago que Pabilo encontró para el "pago restante" ya
    cuenta en esta orden (es el mismo primer pago) o en otra orden."""
    if not verification_id:
        return None
    if verification_id in order_payment_ids(order):
        return {
            'ok': False,
            'verified': False,
            'same_payment': True,
            'message': (
                'Ese es el mismo pago que ya se contó en esta orden. '
                'Envía la referencia del NUEVO pago con el que completaste lo que faltaba.'
            ),
            'response': full_data,
        }
    if find_order_using_payment_id(verification_id, order.id):
        return {
            'ok': False,
            'verified': False,
            'message': 'Ese pago ya fue usado en otra orden.',
            'response': full_data,
        }
    return None


def record_remainder_reference(order, reference, verification_id=None):
    refs = counted_remainder_references(order)
    refs.append(str(reference).strip())
    order.remainder_references = ','.join(refs)[-2000:]
    if verification_id:
        ids = _split_list(order.remainder_verification_ids)
        ids.append(str(verification_id).strip())
        order.remainder_verification_ids = ','.join(ids)[-2000:]


def _covers_order(order, paid):
    expected, error = _get_expected_order_amount(order)
    if error or expected is None:
        return False, None
    minimum = (expected * PABILO_MIN_ACCEPTANCE_RATIO).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    missing = (expected - paid).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return paid >= minimum, missing


def _auto_discount_expected_amounts(order, discount):
    """Monto en Bs que quedaría con el cupón automático, usando el monto esperado actual de la orden."""
    full_expected, error = _get_expected_order_amount(order)
    if error or full_expected is None:
        return None
    original = Decimal(str(order.original_amount if order.original_amount is not None else (order.amount or 0)))
    if original <= 0:
        return None
    discount_usd = Decimal(str(discount.calculate_discount(float(original))))
    if discount_usd <= 0:
        return None
    if discount_usd > original:
        discount_usd = original
    ratio = discount_usd / original
    discounted = (full_expected * (Decimal('1') - ratio)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    normalized = normalize_bs_integer_amount(discounted)
    if normalized is not None:
        discounted = Decimal(str(normalized))
    if discounted <= 0:
        return None
    return {
        'original': original,
        'discount_usd': discount_usd,
        'discount_amount': round(float(discount_usd), 2),
        'full_expected': full_expected,
        'discounted_expected': discounted,
    }


def apply_auto_discount_to_underpaid_order(order, paid_amount):
    """Si la orden iba a quedar en pago incompleto pero el pago cubre el precio con el cupón
    3SRECARGAS, aplica ese cupón automáticamente a la orden. Devuelve los datos aplicados o None.

    Solo se llama cuando el pago NO cubre el precio normal de la orden. No toca órdenes que ya
    tienen otro descuento, afiliado, moneda distinta a Bs ni el cupón inactivo."""
    if order is None or order.status != 'pending':
        return None
    if (order.payment_currency or '').lower() != 'bs':
        return None
    if order.discount_id or order.affiliate_id or float(order.discount_amount or 0) > 0:
        return None
    try:
        paid = Decimal(str(paid_amount))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if paid <= 0:
        return None
    full_covered, _missing = _covers_order(order, paid)
    if full_covered:
        return None

    discount = Discount.query.filter(func.upper(Discount.code) == AUTO_DISCOUNT_CODE).first()
    if discount is None or not discount.is_active or discount.one_per_player:
        return None
    if discount.expires_at and discount.expires_at < datetime.utcnow():
        return None
    if discount.usage_limit and int(discount.used_count or 0) >= int(discount.usage_limit):
        return None

    info = _auto_discount_expected_amounts(order, discount)
    if not info:
        return None
    discounted = info['discounted_expected']
    minimum_discounted = (discounted * PABILO_MIN_ACCEPTANCE_RATIO).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if paid < minimum_discounted:
        return None

    discount_amount = info['discount_amount']
    original = info['original']
    order.discount = discount
    order.discount_id = discount.id
    order.discount_amount = discount_amount
    order.amount = round(max(float(original) - discount_amount, 0.0), 2)
    order.payment_amount = float(discounted)
    order.paid_amount_bs = paid
    order.awaiting_payment_completion = False
    order.updated_at = datetime.utcnow()
    discount.used_count = int(discount.used_count or 0) + 1

    paid_label = paid.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    full_label = info['full_expected'].quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    discount_bs = max(info['full_expected'] - discounted, Decimal('0')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    note = (
        f'{AUTO_DISCOUNT_NOTE_MARKER} Pago incompleto por Bs {paid_label} (la orden pedía Bs {full_label}), '
        f'pero cubre el precio con el código {discount.code}: se aplicó automáticamente el descuento de '
        f'${discount_amount:.2f} (Bs {discount_bs}). Total con descuento: Bs {discounted.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)}.'
    )
    existing = (order.notes or '').strip()
    if note not in existing:
        order.notes = (existing + '\n' + note).strip() if existing else note
    return {
        'discount_code': discount.code,
        'discount_amount': discount_amount,
        'full_expected_bs': float(info['full_expected']),
        'discounted_expected_bs': float(discounted),
        'paid_bs': float(paid),
    }


def _store_resolved_reference(order, resolved_reference):
    """Guarda en la orden la referencia con la que Pabilo encontró el pago.

    Pabilo a veces lo encuentra solo con los últimos 4-6 dígitos. Antes esa
    versión corta reemplazaba a la completa que escribió el cliente (o que
    se leyó del comprobante), y con eso una orden NUEVA con la referencia
    completa ya no chocaba contra esta en el chequeo de repetidas. Si la
    corta es el final de una completa que ya conoce la orden, se guarda la
    completa."""
    resolved = str(resolved_reference or '').strip()
    if not resolved:
        return
    full_versions = [
        ref for ref in first_payment_references(order)
        if same_bank_reference(ref, resolved)
        and len(normalize_reference_key(ref)) >= len(normalize_reference_key(resolved))
    ]
    chosen = max(full_versions, key=lambda ref: len(normalize_reference_key(ref))) if full_versions else resolved
    order.payment_reference = str(chosen).strip()[:255]
    order.payment_reference_last5 = normalize_reference_last5(order.payment_reference)


def apply_underpaid_verification(order, verification):
    """Pabilo confirmó el primer pago, pero no alcanza. Deja la orden
    esperando el pago restante SIN borrar lo que ya se había sumado de
    pagos restantes (antes, al volver a verificar el primer pago, el total
    volvía al monto inicial y se le pedía al cliente pagar otra vez).

    Devuelve (cubierta, faltante): si con lo ya sumado la orden está
    cubierta, la marca como pago verificado."""
    reported = Decimal(str(verification.get('reported_amount') or '0'))
    current = Decimal(str(order.paid_amount_bs or 0))
    # Si ya hubo pagos restantes (también los de antes de existir la lista
    # remainder_references), lo pagado nunca baja al monto del primer pago.
    had_remainder = bool(order.remainder_references or order.remainder_reference)
    paid = max(current, reported) if had_remainder else reported
    order.paid_amount_bs = paid

    _store_resolved_reference(order, verification.get('resolved_reference'))
    # Id de Pabilo del primer pago: con él se reconoce ese mismo pago si
    # luego lo mandan como "pago restante" escrito de otra forma.
    order.payment_verification_id = verification.get('verification_id') or order.payment_verification_id

    covered, missing = _covers_order(order, paid)
    if covered:
        order.awaiting_payment_completion = False
        order.payment_verified_at = order.payment_verified_at or datetime.utcnow()
        order.payment_verification_id = verification.get('verification_id') or order.payment_verification_id
        return True, Decimal('0')
    order.awaiting_payment_completion = True
    return False, missing


def underpaid_payment_note(order, verification, missing=None):
    """Nota de la orden cuando el proveedor confirma el pago pero no alcanza.
    Deja escrito qué referencia quedó reservada: mientras la orden espera el
    resto, ese pago no se puede usar en ninguna otra orden."""
    reference = str(order.payment_reference or verification.get('resolved_reference') or '').strip() or 'sin referencia'
    if missing is None:
        missing = verification.get('missing_amount')
    if isinstance(missing, Decimal):
        missing = missing.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    provider = verification.get('provider') or 'Pabilo'
    return (
        f"[{provider}] Pago ref {reference} verificado correctamente, pero está INCOMPLETO: "
        f"llegó Bs {verification.get('reported_amount')} de Bs {verification.get('expected_amount')}. "
        f"Falta Bs {missing}. Esa referencia queda reservada para esta orden (no se puede usar en otra) "
        "mientras se espera el pago restante."
    )


def clear_pabilo_verification_state(order):
    order.payment_verified_at = None
    order.payment_verification_id = None
    order.payment_verification_attempts = 0
    order.payment_last_verification_at = None


def stamp_verified_payment(order, verification_result):
    _store_resolved_reference(order, verification_result.get('resolved_reference'))
    order.payment_verified_at = datetime.utcnow()
    order.payment_verification_id = verification_result.get('verification_id') or order.payment_verification_id
    if verification_result.get('binance_tx_id'):
        # ID del pago de Binance (índice único en la base): un mismo pago jamás salda dos órdenes.
        order.binance_tx_id = str(verification_result['binance_tx_id'])[:120]