"""Verificación de pagos de Bancamiga con la API de Referencias de 3S Revendedores.

Los movimientos de la cuenta de Bancamiga llegan a Referencias (3srevendedores.uk) con el bot del banco. Aquí se le pregunta
si la referencia que escribió el cliente (o la que se leyó del comprobante) es un pago real por el monto de la orden (POST
/api/verificar-pago). Si es válido, Referencias lo marca como USADO por esta orden (orden_id = número de orden): un mismo pago
nunca sirve para dos órdenes, ni aquí ni en ningún otro sistema conectado a esa cuenta.

La clave de API de Referencias necesita los permisos «Verificar pagos», «Ver pagos» y «Gestionar pagos». Se puede guardar en
Admin → Configuración → Verificación de Pagos (o en REFERENCIAS_API_KEY del .env del servidor). El método de pago se marca en
Admin → Métodos de pago con «Verificar con Referencias (Bancamiga)».

Varios sistemas pueden compartir la misma cuenta del banco (esta web, 3sticket, GamerFlash...). Si el cliente manda un pago que
ya usó otro, Referencias responde "usado" y la nota de la orden dice QUIÉN lo usó (el nombre de la plataforma/clave de API, por
ejemplo "3sticket") y en qué orden. Ese dato también se muestra en el detalle de la orden.

No se le pide la fecha al cliente: para las referencias de 5 dígitos se prueba sola con el día de la orden y el día anterior,
que es lo que exige Referencias para esas referencias cortas.

El resultado tiene la misma forma que el de Pabilo (`verify_order_payment`), así que aprobar, notas, reintentos, puntos y recarga
funcionan exactamente igual que con cualquier otro pago verificado.
"""
import json
import os
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import requests
from flask import current_app

VERIFY_PATH = '/api/verificar-pago'
SUMMARY_PATH = '/api/v1/referencias/resumen'
ACCOUNTS_PATH = '/api/v1/referencias/cuentas'
LIST_PATH = '/api/v1/referencias/pagos'
ASSIGN_PATH = '/api/v1/referencias/asignar'
TIMEOUT = (5, 25)
# Un pago restante se asigna en Referencias como "<número de orden>-R1", "-R2"...: Referencias no deja que una orden
# consuma dos pagos, y así cada parte queda registrada y se reconoce de qué orden de la tienda es.
REMAINDER_SUFFIX_RE = re.compile(r'-R\d+$')
# Mínimo de caracteres de la referencia: los ceros de la izquierda CUENTAN.
# Nunca se acepta una referencia totalmente en ceros. Si tiene menos de 5
# cifras útiles, /verificar-pago la rechaza por corta, pero la lista del banco
# sí la encuentra por el final de 6 (ver verify_order_by_referencias).
REFERENCE_MIN_DIGITS = 5

# Este proyecto usa Referencias para Bancamiga. El formulario de métodos de pago solo
# muestra la casilla de Bancamiga; no hay que elegir banco.
BANKS = {
    'bancamiga': {'label': 'Bancamiga', 'de': 'de Bancamiga', 'config_key': 'REFERENCIAS_API_KEY',
                  'command': 'Admin → Configuración → Verificación de Pagos', 'claves': 'Referencias → Claves'},
}
DEFAULT_BANK = 'bancamiga'

# Respuestas de /api/verificar-pago que NO aprueban (documentación de Referencias). "no_encontrado" se reintenta solo (el banco
# todavía no mandó ese movimiento); "usado" se explica con quién lo usó; las demás quedan para que un operador las revise a mano.
RETRY_CODES = {'no_encontrado'}
MANUAL_MESSAGES = {
    'monto_no_coincide': 'La referencia existe {de} pero con otro monto. No se aprueba sola: un operador la revisa a mano.',
    'revision': ('Hay más de un pago {de} con ese monto y ese final de referencia. Quedó en revisión manual en Referencias: '
                 'resuélvelo allá o aprueba la orden a mano.'),
    'falta_fecha': 'La referencia {de} es corta y Referencias pide la fecha del pago. Un operador la revisa a mano.',
    'ref_corta': 'La referencia {de} es muy corta o tiene letras. Un operador la revisa a mano.',
    'anterior_al_corte': ('Ese pago {de} es anterior a la fecha de corte de la cuenta (se da por usado antes de conectar el '
                          'banco). Si de verdad no se usó, desbloquéalo en Referencias y vuelve a verificar.'),
    'pago_antiguo': ('Ese pago {de} es más viejo que la antigüedad máxima de la cuenta en Referencias. '
                     'Un operador lo revisa a mano.'),
    'eliminado': 'Esa referencia fue eliminada de tus pagos {de} en Referencias. No se aprueba.',
}


def normalize_bank(bank):
    bank = str(bank or '').strip().lower()
    return bank if bank in BANKS else DEFAULT_BANK


def bank_label(bank):
    return BANKS[normalize_bank(bank)]['label']


def method_bank(payment_method):
    """'bancamiga' si el método usa Referencias, o None."""
    if payment_method is None or not getattr(payment_method, 'bancamiga_verify', False):
        return None
    return DEFAULT_BANK


def is_referencias_method(payment_method):
    """¿Este método de pago se verifica con Referencias? (Admin → Métodos de pago → «Verificar con Referencias»)."""
    return method_bank(payment_method) is not None


def order_bank(order):
    """'bancamiga' si el método de pago de la orden usa Referencias, o None."""
    from ..models import PaymentMethod
    code = (getattr(order, 'payment_method', '') or '').strip().lower()
    return method_bank(PaymentMethod.query.filter_by(code=code).first()) if code else None


def get_referencias_env(bank=DEFAULT_BANK):
    from ..models import Setting
    base_url = (current_app.config.get('REFERENCIAS_BASE_URL') or 'https://3srevendedores.uk').strip().rstrip('/')
    row = Setting.query.filter_by(key='referencias_api_key').first()
    api_key = ((row.value if row else '') or current_app.config.get('REFERENCIAS_API_KEY') or '').strip()
    return base_url, api_key


def _http_message(status, bank):
    info = BANKS[normalize_bank(bank)]
    if status == 401:
        return (f'La clave de Referencias {info["de"]} no es válida o está desactivada. Crea una nueva en {info["claves"]} '
                f'y guárdala en {info["command"]}.')
    return (f'La clave de Referencias {info["de"]} no tiene el permiso «Verificar pagos» (o es de otro banco, o es la clave de '
            f'Recargas, que aquí no sirve). Crea una clave de API de Referencias {info["de"]} con «Verificar pagos», «Ver pagos» '
            f'y «Gestionar pagos», y guárdala en {info["command"]}.')


def expected_bs(order):
    """El monto exacto en Bs que debía pagar el cliente (el mismo que se le mostró al comprar)."""
    from .payment_verification import _get_bs_amount
    try:
        value = Decimal(str(_get_bs_amount(order)))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if value > 0 else None


def _digits(value):
    return ''.join(ch for ch in str(value or '') if ch.isdigit())


def _reference_query_keys(digits):
    """Finales de referencia para buscar en la lista del banco.

    El banco puede guardar la referencia con o sin ceros a la izquierda
    (53504 vs 000000053504). Se prueban los últimos 6, los últimos 5 y la
    versión sin ceros, sin repetir.
    """
    clean = str(digits or '').strip()
    stripped = clean.lstrip('0')
    keys = []
    for key in (clean[-6:], clean[-5:], stripped[-6:], stripped[-5:]):
        key = str(key or '').strip()
        if key and key not in keys:
            keys.append(key)
    return keys


def _same_amount(value, amount):
    try:
        return Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) == amount
    except (InvalidOperation, TypeError, ValueError):
        return False


def _result(message, bank, verified=False, ok=True, **extra):
    data = {'ok': ok, 'verified': verified, 'provider': bank_label(bank), 'message': message}
    data.update(extra)
    return data


# ─── Quién usó un pago ───────────────────────────────────────────────────────

def _local_order(orden_id):
    """La orden de esta tienda a la que corresponde un `orden_id` de Referencias (el de un pago restante sin su "-R2")."""
    from ..models import Order
    base = REMAINDER_SUFFIX_RE.sub('', str(orden_id or '').strip())
    return Order.query.filter_by(order_number=base).first() if base.isdigit() else None


def api_name(hecho_por):
    """Nombre de la clave de API que usó el pago: "api:3sticket (#3)" → "3sticket". '' si no lo usó una clave de API."""
    match = re.match(r'^\s*api\s*:\s*(.+?)\s*(?:\(#\d+\))?\s*$', str(hecho_por or ''), re.I)
    return match.group(1).strip() if match else ''


def describe_use(uso):
    """Dónde se usó un pago, en palabras para las notas: "esta web (orden #123456789012)" o "3sticket (orden ORD-1001), el
    2026-11-02 10:15". '' si no se sabe."""
    if not isinstance(uso, dict):
        return ''
    orden_id = str(uso.get('orden_id') or '').strip()
    local = _local_order(orden_id) if orden_id else None
    if local is not None:
        restante = ', como pago restante' if REMAINDER_SUFFIX_RE.search(orden_id) else ''
        where = f'esta web (orden #{local.order_number}{restante})'
    else:
        hecho = str(uso.get('hecho_por') or '').strip()
        # `plataforma` es el nombre de la clave de API que usó el pago (ej. "3sticket").
        # `misma_plataforma` solo dice si fue la misma clave que pregunta, no el nombre.
        name = str(uso.get('plataforma') or uso.get('api_nombre') or uso.get('api') or uso.get('usado_por') or '').strip()
        name = name or api_name(hecho)
        if not name and hecho:
            name = f'Referencias, a mano ({hecho})'
        if not name and not orden_id:
            return ''
        where = (name or 'otro sistema') + (f' (orden {orden_id})' if orden_id else '')
    when = str(uso.get('usado_en') or '').strip()
    return where + (f', el {when}' if when else '')


def _use_from_response(data, pago):
    """El "uso" del pago (quién y en qué orden) si la respuesta de verificar-pago lo trae."""
    for source in (pago.get('uso'), data.get('uso')):
        if isinstance(source, dict) and any(
            source.get(k) for k in ('orden_id', 'plataforma', 'hecho_por', 'api', 'api_nombre', 'usado_por')
        ):
            return source
    # La respuesta de /api/verificar-pago trae `plataforma` y `orden_id` en el nivel de arriba.
    keys = ('orden_id', 'plataforma', 'misma_plataforma', 'hecho_por', 'api', 'api_nombre', 'usado_por', 'usado_en', 'origen')
    if any(data.get(k) for k in keys):
        return {k: data.get(k) for k in keys if data.get(k) is not None and data.get(k) != ''}
    return None


def _lookup_use(digits, amount, bank):
    """Si la respuesta no dice quién usó el pago, se busca en la lista de pagos usados (permiso «Ver pagos»)."""
    key = digits[-6:]
    pagos, error = list_payments(q=key, estado='usado', por_pagina=20, bank=bank)
    if error:
        return None
    matches = [p for p in pagos if _digits(p.get('referencia')).endswith(key) and isinstance(p.get('uso'), dict)]
    exact = [p for p in matches if _same_amount(p.get('monto'), amount)]
    chosen = (exact or matches)[:1]
    return chosen[0]['uso'] if chosen else None


# ─── Verificar el pago de una orden ──────────────────────────────────────────

def _claim_if_covers(order, digits, amount, bank, order_day):
    """Referencias solo aprueba con el monto exacto. Si el cliente pagó de más (o menos, dentro de la tolerancia de pagos de
    Admin → Configuración, la misma regla que con Pabilo), se busca ese pago en la lista del banco y se toma para esta orden con «asignar», igual que el botón «Asignar pago
    a mano». Solo si hay un único pago con esa referencia, del día de la orden o del anterior. Devuelve el resultado (verificado,
    o el aviso con cuánto falta), o None si no se pudo saber más (queda el aviso de siempre)."""
    from .payment_verification import PABILO_MIN_ACCEPTANCE_RATIO, _covers_order, find_order_using_payment_id
    from .timezone import now_ve, to_ve
    info = BANKS[bank]
    pagos = []
    seen_ids = set()
    for query in _reference_query_keys(digits):
        rows, error = list_payments(q=query, por_pagina=20, bank=bank)
        if error:
            return None
        for pago in rows:
            pid = pago.get('id')
            if pid is not None and pid not in seen_ids:
                seen_ids.add(pid)
                pagos.append(pago)
    days = {
        order_day.isoformat(),
        (order_day - timedelta(days=1)).isoformat(),
        (order_day + timedelta(days=1)).isoformat(),
        (to_ve(datetime.utcnow()) or now_ve()).date().isoformat(),
    }
    matches = [p for p in pagos if p.get('id') is not None and str(p.get('fecha') or '')[:10] in days
               and _digits(p.get('referencia')).lstrip('0').endswith(digits.lstrip('0'))]
    # Ya tomado para esta orden en un intento anterior (se cortó antes de guardarlo en la tienda): se da por verificado.
    mine = [p for p in matches if REMAINDER_SUFFIX_RE.sub('', str((p.get('uso') or {}).get('orden_id') or '')) == str(order.order_number)]
    available = [p for p in matches if str(p.get('estado') or '').lower() == 'disponible']
    if mine:
        pago = mine[0]
    elif len(available) == 1:
        pago = available[0]
    elif len(available) > 1:
        # Varios pagos sin usar terminan igual (referencias con pocas cifras
        # útiles, p. ej. "000000069" termina en "69"): solo se toma si UNO
        # coincide exactamente con el monto de la orden. Si hay dos o ninguno,
        # queda ambiguo y no se adivina.
        exact = [p for p in available if _same_amount(p.get('monto'), amount)]
        if len(exact) != 1:
            return None
        pago = exact[0]
    else:
        # El pago existe pero ya lo tomó otra orden/plataforma: se dice dónde
        # para que el admin no pierda tiempo buscándolo.
        used = [p for p in matches if str(p.get('estado') or '').lower() == 'usado']
        if not available and used:
            pago_usado = used[0]
            uso = pago_usado.get('uso') if isinstance(pago_usado.get('uso'), dict) else None
            where = describe_use(uso)
            admin_detail = (f'El pago {info["de"]} de Bs {pago_usado.get("monto")} ya se usó en '
                            f'{where or "otra orden"}. No se puede usar en esta orden.')
            return _result(
                'Esa referencia ya fue usada en otra orden o sistema. No se puede usar en esta orden; un operador la revisará.',
                bank, ok=False, used_by=where, admin_detail=admin_detail,
                response={'codigo': 'usado', 'pago': pago_usado},
            )
        return None
    try:
        paid = Decimal(str(pago.get('monto'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None
    verification_id = f'{bank}:{pago["id"]}'
    if find_order_using_payment_id(verification_id, order.id) is not None:
        return None
    # Se toma el pago en Referencias aunque no alcance: así queda reservado
    # para esta orden y el cliente puede completar el resto sin que otro lo use.
    if not mine:
        _data, error = _referencias_call('POST', ASSIGN_PATH, bank, body={'pago_id': int(pago['id']), 'orden_id': str(order.order_number)},
                                         forbidden=_permission_message('Gestionar pagos', bank))
        if error:
            return _result(f'El pago {info["de"]} de Bs {paid} se encontró, pero no se pudo tomar en Referencias: '
                           f'{error}', bank, ok=False)
    covered, missing = _covers_order(order, paid)
    if not covered:
        missing = (missing if missing is not None else (amount - paid)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        detail = (f'El pago {info["de"]} existe por Bs {paid} y la orden pide Bs {amount} '
                  f'(faltan Bs {missing}). La orden queda esperando el pago restante.')
        return _result(detail, bank, ok=True, verified=False, underpaid=True, verification_id=verification_id,
                       is_new=not mine, expected_amount=str(amount), reported_amount=str(paid),
                       missing_amount=str(missing), resolved_reference=str(pago.get('referencia') or '') or digits,
                       resolved_reference_source='manual', note=detail, response={'codigo': 'asignado', 'pago': pago})
    extra = (paid - amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    tolerance_pct = int((Decimal('1') - PABILO_MIN_ACCEPTANCE_RATIO) * 100)
    detail = (f'Pagó Bs {paid} y la orden era de Bs {amount} (Bs {extra} de más).' if extra >= 0 else
              f'Pagó Bs {paid} y la orden era de Bs {amount} (Bs {-extra} menos, dentro de la tolerancia de {tolerance_pct} %).')
    return _result(f'Pago verificado correctamente en {info["label"]} (Referencias). {detail}', bank, verified=True,
                   verification_id=verification_id, is_new=not mine, expected_amount=str(amount), minimum_amount=str(amount),
                   reported_amount=str(paid), resolved_reference=str(pago.get('referencia') or '') or digits,
                   resolved_reference_source='manual', note=detail, response={'codigo': 'asignado', 'pago': pago})


# ── Comprobante de Mercantil en Bancamiga (referencia cambiada por el banco) ──
# Cuando el cliente paga a Bancamiga desde Mercantil, el comprobante de
# Mercantil trae una referencia que al llegar a Bancamiga/Referencias queda con
# otro número. Si la IA detecta que el comprobante es de Mercantil, se guarda
# en la orden la fecha, hora y monto exactos y se busca un único pago
# disponible que coincida. Solo aplica al método Bancamiga (Referencias).
MERCANTIL_STRICT_BEFORE_MINUTES = 1
MERCANTIL_STRICT_AFTER_MINUTES = 1
MERCANTIL_WIDE_BEFORE_MINUTES = 2
MERCANTIL_WIDE_AFTER_MINUTES = 5
MERCANTIL_WIDEN_AFTER_SECONDS = 15 * 60
# El comprobante debe ser de un pago cercano a la creación de la orden (en hora
# de Venezuela): así no se puede inventar una fecha/hora lejana para "cazar"
# el pago de otro cliente con el mismo monto.
MERCANTIL_MAX_CAPTURE_AGE_MINUTES = 30
MERCANTIL_MAX_FUTURE_MINUTES = 5
# Tope de consultas a la lista de Referencias por orden (con espera creciente)
# y tope global para no saturar la API ni el lock de verificación.
MERCANTIL_FAST_LOOKUPS = 8
MERCANTIL_FAST_INTERVAL_SECONDS = 15
MERCANTIL_SLOW_INTERVAL_SECONDS = 120
MERCANTIL_MAX_LOOKUPS = 55


def _plain_bank_text(value):
    text = str(value or '').strip().lower()
    return (text.replace('á', 'a').replace('é', 'e').replace('í', 'i')
            .replace('ó', 'o').replace('ú', 'u'))


def is_mercantil_bank(value):
    return 'mercantil' in _plain_bank_text(value)


def _parse_capture_meta(order):
    raw = getattr(order, 'capture_payment_meta', None)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_capture_meta(order, meta):
    if isinstance(meta, dict):
        try:
            order.capture_payment_meta = json.dumps(meta, ensure_ascii=False, sort_keys=True)[:4000]
        except Exception:
            pass


def build_capture_meta(extraction, reference=''):
    """Arma el JSON interno del comprobante a partir de lo que devolvió la IA."""
    if not isinstance(extraction, dict) or not extraction.get('ok'):
        return None
    amount = None
    raw_amount = extraction.get('amount')
    if raw_amount is not None:
        try:
            value = Decimal(str(raw_amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if value > 0:
                amount = value
        except (InvalidOperation, TypeError, ValueError):
            amount = None
    kind = str(extraction.get('kind') or '').strip().lower()[:20]
    currency = str(extraction.get('currency') or '').strip().lower()[:10]
    if currency not in ('bs', 'usd'):
        currency = ''
    payee_verified = False
    try:
        from . import receipt_check
        instructions = ''
        try:
            from ..models import Setting
            row = Setting.query.filter_by(key='support_ai_instructions').first()
            instructions = (row.value or '').strip() if row else ''
        except Exception:
            instructions = ''
        comparison = receipt_check.compare_with_our_data({
            'kind': kind,
            'currency': currency,
            'payee_phone': extraction.get('payee_phone') or '',
            'payee_id': extraction.get('payee_id') or '',
            'payee_bank': extraction.get('payee_bank') or '',
            'payee_account': extraction.get('payee_account') or '',
        }, instructions)
        payee_verified = comparison.get('verdict') == 'ours'
    except Exception:
        payee_verified = False
    return {
        'issuer_bank': str(extraction.get('issuer_bank') or '').strip()[:60],
        'date': str(extraction.get('date') or '').strip()[:10],
        'time': str(extraction.get('time') or '').strip()[:5],
        'amount': f'{amount:.2f}' if amount is not None else '',
        'currency': currency,
        'kind': kind,
        'reference': str(extraction.get('reference') or reference or '').strip()[:100],
        'payee_verified': bool(payee_verified),
        'checked_at': datetime.utcnow().isoformat(timespec='seconds'),
    }


def capture_meta_json(extraction, reference=''):
    meta = build_capture_meta(extraction, reference)
    if meta is None:
        return None
    try:
        return json.dumps(meta, ensure_ascii=False, sort_keys=True)[:4000]
    except Exception:
        return None


def mercantil_capture_note(meta_json):
    """Nota interna corta cuando el capture es de Mercantil (para el admin)."""
    if not meta_json:
        return ''
    try:
        meta = json.loads(meta_json) if isinstance(meta_json, str) else meta_json
    except Exception:
        return ''
    if not isinstance(meta, dict) or not is_mercantil_bank(meta.get('issuer_bank')):
        return ''
    pieces = []
    if meta.get('date'):
        pieces.append(str(meta['date']))
    if meta.get('time'):
        pieces.append(str(meta['time']))
    when = ' '.join(pieces).strip() or 'sin fecha/hora'
    amount = meta.get('amount') or ''
    detail = f'fecha/hora {when}' + (f', monto Bs {amount}' if amount else '')
    if meta.get('payee_verified'):
        tail = 'Se buscará automáticamente el pago si la referencia no coincide.'
    else:
        tail = 'No se comprobó que el pago sea a los datos de la tienda; no se emparejará automáticamente.'
    return f'[Referencias (Bancamiga)] Comprobante de Mercantil detectado ({detail}). {tail}'


def _ensure_order_capture_meta(order):
    """Devuelve los datos del capture. Si la orden es anterior a esta función
    (no tiene meta guardada) relee su capture UNA sola vez y lo guarda."""
    meta = _parse_capture_meta(order)
    if meta:
        return meta
    capture_path = str(getattr(order, 'payment_capture', '') or '').strip()
    checked = {'checked_at': datetime.utcnow().isoformat(timespec='seconds')}
    if not capture_path:
        return {}
    try:
        from .reference_extraction import extract_reference_from_image_path
        upload_folder = current_app.config.get('UPLOAD_FOLDER', '')
        absolute_path = os.path.join(upload_folder, capture_path) if upload_folder else ''
        if not absolute_path or not os.path.exists(absolute_path):
            checked['extract_error'] = 'capture_missing'
            _save_capture_meta(order, checked)
            return checked
        extraction = extract_reference_from_image_path(absolute_path)
        built = build_capture_meta(
            extraction,
            reference=getattr(order, 'ai_extracted_reference', '') or getattr(order, 'payment_reference', '') or '',
        )
        if built is None:
            checked['extract_error'] = 'ai_failed'
            _save_capture_meta(order, checked)
            return checked
        _save_capture_meta(order, built)
        try:
            note = mercantil_capture_note(order.capture_payment_meta)
            if note and note not in (order.notes or ''):
                order.notes = ((order.notes or '') + '\n' + note).strip() if order.notes else note
        except Exception:
            pass
        return built
    except Exception:
        checked['extract_error'] = 'exception'
        _save_capture_meta(order, checked)
        return checked


def _meta_amount(meta):
    try:
        value = Decimal(str(meta.get('amount') or '')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return value if value > 0 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _parse_date_text(value):
    text = str(value or '').strip()
    if not text:
        return None
    if 'T' in text:
        text = text.split('T')[0]
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y', '%Y/%m/%d'):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def _parse_time_text(value):
    text = str(value or '').strip().lower()
    if not text:
        return None
    clean = text.replace('.', '').replace(' ', '')
    match = re.match(r'^(\d{1,2}):(\d{2})(?::\d{2})?(am|pm)?$', clean)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    ampm = match.group(3)
    if ampm:
        if hour == 12:
            hour = 0
        if ampm == 'pm':
            hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def _parse_payment_datetime(pago):
    fecha = str(pago.get('fecha') or '').strip()
    hora = str(pago.get('hora') or '').strip()
    if ('T' in fecha or ' ' in fecha) and not hora:
        parts = fecha.replace('T', ' ').split()
        fecha = parts[0] if parts else ''
        hora = parts[1] if len(parts) > 1 else ''
    day = _parse_date_text(fecha)
    hm = _parse_time_text(hora)
    if day is None or hm is None:
        return None
    return datetime(day.year, day.month, day.day, hm[0], hm[1])


def _capture_datetime(meta):
    day = _parse_date_text(meta.get('date'))
    hm = _parse_time_text(meta.get('time'))
    if day is None or hm is None:
        return None
    return datetime(day.year, day.month, day.day, hm[0], hm[1])


def _payment_mine_for_order(pago, order):
    uso = pago.get('uso') if isinstance(pago.get('uso'), dict) else {}
    used_order = str(uso.get('orden_id') or '').strip()
    if not used_order:
        return False
    return REMAINDER_SUFFIX_RE.sub('', used_order) == str(order.order_number)


def _mercantil_search_payments(order, bank, center, before_min, after_min, amount):
    """Busca en la lista de Referencias los pagos del rango de fecha/hora con
    el monto exacto. Devuelve (disponibles, no_disponibles, error)."""
    start = center - timedelta(minutes=before_min)
    end = center + timedelta(minutes=after_min)
    dates = []
    day = start.date()
    while day <= end.date():
        dates.append(day.isoformat())
        day += timedelta(days=1)
    rows_by_id = {}
    for date_str in dates:
        rows, error = list_payments(fecha=date_str, por_pagina=100, bank=bank)
        if error:
            return [], [], error
        for pago in rows:
            pid = pago.get('id')
            if pid is not None and pid not in rows_by_id:
                rows_by_id[pid] = pago
        # Si el día tiene muchos movimientos (la API puede topar la página), se
        # apoya también en la búsqueda por monto del mismo día.
        if len(rows) >= 45:
            q_values = [f'{amount:.2f}']
            if amount == amount.to_integral_value():
                q_values.append(str(int(amount)))
            for q_value in q_values:
                extra, extra_error = list_payments(q=q_value, fecha=date_str, por_pagina=100, bank=bank)
                if extra_error:
                    continue
                for pago in extra:
                    pid = pago.get('id')
                    if pid is not None and pid not in rows_by_id:
                        rows_by_id[pid] = pago
    available = []
    unavailable = []
    for pago in rows_by_id.values():
        if not _same_amount(pago.get('monto'), amount):
            continue
        pay_dt = _parse_payment_datetime(pago)
        if pay_dt is None:
            continue
        diff_minutes = int((pay_dt.replace(second=0, microsecond=0) - center).total_seconds() // 60)
        if diff_minutes < -before_min or diff_minutes > after_min:
            continue
        estado = str(pago.get('estado') or '').strip().lower()
        if estado == 'disponible' or _payment_mine_for_order(pago, order):
            available.append(pago)
        else:
            unavailable.append(pago)
    return available, unavailable, ''


def _try_mercantil_match(order, bank, info):
    """Empareja la orden con un pago de Bancamiga usando fecha, hora y monto
    del comprobante de Mercantil. Devuelve el resultado de verificación si hay
    algo que reportar, o None para seguir con el flujo normal."""
    meta = _parse_capture_meta(order)
    if not meta:
        meta = _ensure_order_capture_meta(order)
    if not isinstance(meta, dict) or meta.get('extract_error'):
        return None
    if not is_mercantil_bank(meta.get('issuer_bank')):
        return None
    # El emparejamiento automático solo se permite si el comprobante también
    # demuestra que el pago fue hecho a NUESTROS datos (teléfono/cédula/banco
    # de Bancamiga). Si no se pudo comprobar, no se adivina.
    if not meta.get('payee_verified'):
        return None
    currency = str(meta.get('currency') or '').strip().lower()
    if currency and currency != 'bs':
        return None
    center = _capture_datetime(meta)
    amount = _meta_amount(meta)
    if center is None or amount is None:
        return None

    from .timezone import now_ve_naive, to_ve
    created_ve = to_ve(order.created_at) if order.created_at else None
    created_local = created_ve.replace(tzinfo=None) if created_ve else now_ve_naive()
    if (center > created_local + timedelta(minutes=MERCANTIL_MAX_FUTURE_MINUTES)
            or center < created_local - timedelta(minutes=MERCANTIL_MAX_CAPTURE_AGE_MINUTES)):
        return None

    now = datetime.utcnow()
    created = order.created_at or now
    elapsed = max((now - created).total_seconds(), 0)
    if elapsed >= MERCANTIL_WIDEN_AFTER_SECONDS:
        before_min, after_min, phase = (MERCANTIL_WIDE_BEFORE_MINUTES, MERCANTIL_WIDE_AFTER_MINUTES, 'ampliado')
    else:
        before_min, after_min, phase = (MERCANTIL_STRICT_BEFORE_MINUTES, MERCANTIL_STRICT_AFTER_MINUTES, 'inicial')

    lookups = int(meta.get('lookups') or 0)
    if lookups >= MERCANTIL_MAX_LOOKUPS:
        return None
    interval = MERCANTIL_FAST_INTERVAL_SECONDS if lookups < MERCANTIL_FAST_LOOKUPS else MERCANTIL_SLOW_INTERVAL_SECONDS
    try:
        last_lookup = datetime.fromisoformat(str(meta.get('last_lookup_at') or ''))
    except ValueError:
        last_lookup = None
    if (last_lookup is not None and meta.get('last_phase') == phase
            and (now - last_lookup).total_seconds() < interval):
        return None
    meta['last_lookup_at'] = now.isoformat(timespec='seconds')
    meta['last_phase'] = phase
    from .locks import check_rate_limit
    if (not check_rate_limit('mercantil_lookup_all', 30, 60)
            or not check_rate_limit('mercantil_lookup_all_h', 300, 3600)):
        _save_capture_meta(order, meta)
        return None
    meta['lookups'] = lookups + 1
    _save_capture_meta(order, meta)

    available, unavailable, error = _mercantil_search_payments(
        order, bank, center, before_min, after_min, amount
    )
    if error:
        meta['last_error'] = str(error)[:200]
        _save_capture_meta(order, meta)
        return None

    mine = [p for p in available if _payment_mine_for_order(p, order)]
    if len(available) > 1 and not mine:
        return _result(
            f'Se encontraron {len(available)} pagos disponibles de Bancamiga con el monto Bs {amount:.2f} '
            'en el rango de fecha/hora del comprobante de Mercantil. No se asigna ninguno automáticamente '
            'para no confundir el pago de otra orden; la orden queda pendiente.',
            bank, ok=True, verified=False,
            response={'codigo': 'mercantil_ambiguo', 'candidatos': [p.get('id') for p in available[:5]]},
        )
    if not available:
        if unavailable:
            pago = unavailable[0]
            where = describe_use(pago.get('uso') if isinstance(pago.get('uso'), dict) else None)
            estado = str(pago.get('estado') or '').strip().lower() or 'no disponible'
            motivo = f' ya se usó en {where}' if estado == 'usado' and where else f' está en estado "{estado}"'
            admin_detail = (
                f'Se encontró un pago de Bancamiga que coincide con el comprobante de Mercantil '
                f'(Bs {pago.get("monto")}, {pago.get("fecha") or ""} {pago.get("hora") or ""}), pero{motivo}. '
                'No se puede usar en esta orden; queda pendiente.'
            )
            return _result(
                'El pago que coincide con el comprobante no está disponible (puede estar usado o en revisión). '
                'La orden queda pendiente.',
                bank, ok=True, verified=False, admin_detail=admin_detail,
                response={'codigo': 'mercantil_no_disponible', 'pago': pago},
            )
        return None

    pago = mine[0] if mine else available[0]
    from .payment_verification import PABILO_MIN_ACCEPTANCE_RATIO, _covers_order, find_order_using_payment_id
    try:
        paid = Decimal(str(pago.get('monto'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None
    verification_id = f'{bank}:{pago["id"]}'
    other = find_order_using_payment_id(verification_id, order.id)
    if other is not None:
        return _result(
            'Ese pago ya cuenta en otra orden y no se puede usar en esta. La orden queda pendiente.',
            bank, ok=True, verified=False,
            admin_detail=f'Ese pago de Mercantil ya cuenta en la orden #{other.order_number}: no se puede usar en esta.',
            response={'codigo': 'mercantil_usado', 'pago': pago},
        )
    is_mine = bool(mine)
    if not is_mine:
        _data, assign_error = _referencias_call(
            'POST', ASSIGN_PATH, bank,
            body={'pago_id': int(pago['id']), 'orden_id': str(order.order_number)},
            forbidden=_permission_message('Gestionar pagos', bank),
        )
        if assign_error:
            return _result(
                f'El pago de Mercantil que coincide con el comprobante (Bs {paid}) se encontró, '
                f'pero no se pudo tomar en Referencias: {assign_error}. La orden queda pendiente.',
                bank, ok=True, verified=False, response={'codigo': 'mercantil_sin_asignar', 'pago': pago},
            )
    reference_out = str(pago.get('referencia') or '').strip() or str(order.payment_reference or '')
    when = f'{pago.get("fecha") or ""} {pago.get("hora") or ""}'.strip()
    note = (
        f'[Referencias (Bancamiga)] Pago #{pago["id"]} de Bs {paid}'
        + (f' ({when})' if when else '')
        + ' emparejado automáticamente con el comprobante de Mercantil por fecha, hora y monto; '
        + f'referencia en Bancamiga: {reference_out}.'
    )
    if note not in (order.notes or ''):
        order.notes = ((order.notes or '') + '\n' + note).strip() if order.notes else note

    order_amount = expected_bs(order) or amount
    covered, missing = _covers_order(order, paid)
    if not covered:
        missing = (missing if missing is not None else (order_amount - paid)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        detail = (f'El pago de Mercantil existe por Bs {paid} y la orden pide Bs {order_amount} '
                  f'(faltan Bs {missing}). La orden queda esperando el pago restante.')
        return _result(
            detail, bank, ok=True, verified=False, underpaid=True,
            verification_id=verification_id, is_new=not is_mine,
            expected_amount=str(order_amount), minimum_amount=str(order_amount), reported_amount=str(paid),
            missing_amount=str(missing), resolved_reference=reference_out,
            resolved_reference_source='mercantil', note=detail,
            response={'codigo': 'mercantil_asignado', 'pago': pago},
        )
    extra = paid - order_amount
    tolerance_pct = int((Decimal('1') - PABILO_MIN_ACCEPTANCE_RATIO) * 100)
    detail = (f'Pagó Bs {paid} y la orden era de Bs {order_amount} (Bs {extra} de más).' if extra >= 0 else
              f'Pagó Bs {paid} y la orden era de Bs {order_amount} (Bs {-extra} menos, dentro de la tolerancia de {tolerance_pct} %).')
    return _result(
        f'Pago verificado correctamente en {info["label"]} (Referencias). Pago de Mercantil emparejado por fecha, hora y monto. {detail}',
        bank, verified=True, verification_id=verification_id, is_new=not is_mine,
        expected_amount=str(order_amount), minimum_amount=str(order_amount), reported_amount=str(paid),
        resolved_reference=reference_out, resolved_reference_source='mercantil', note=detail,
        response={'codigo': 'mercantil_asignado', 'pago': pago},
    )


def verify_order_by_referencias(order):
    """Pregunta a Referencias por el pago de esta orden. Devuelve el mismo tipo de resultado que `verify_order_payment` (Pabilo)."""
    from .payment_verification import _covers_order, find_order_using_payment_id, get_order_reference_candidates
    from .timezone import now_ve, to_ve

    bank = order_bank(order) or DEFAULT_BANK
    info = BANKS[bank]
    base_url, api_key = get_referencias_env(bank)
    if not base_url or not api_key:
        return _result(f'Falta la clave de Referencias {info["de"]} en el servidor ({info["config_key"]}): no se puede verificar '
                       f'el pago solo. Un operador lo revisa a mano.', bank, ok=False, requestable=False)

    # Órdenes anteriores a esta función: se relee el capture UNA sola vez para
    # ver si es de Mercantil; las nuevas ya lo traen guardado desde el checkout.
    _ensure_order_capture_meta(order)

    # Los ceros de la izquierda CUENTAN: "000001694" es una referencia de 7
    # caracteres, aunque sus cifras útiles sean 4. El mínimo de 5 es sobre lo
    # escrito (y nunca se acepta una referencia totalmente en ceros). Para una
    # referencia así, /verificar-pago la rechaza por corta, pero la lista del
    # banco sí la encuentra por el final de 6: ese camino se usa más abajo.
    digit_refs = [(c, _digits(c['reference'])) for c in get_order_reference_candidates(order)]
    candidates = []
    for candidate, digits in digit_refs + [(c, d[-6:]) for c, d in digit_refs]:
        if len(digits) >= REFERENCE_MIN_DIGITS and digits.strip('0') and all(
            digits != c['digits'] for c in candidates
        ):
            candidates.append({**candidate, 'digits': digits})
    if not candidates:
        alt = _try_mercantil_match(order, bank, info)
        if alt is not None:
            return alt
        return _result(f'La referencia {info["de"]} es muy corta o no se leyó (mínimo {REFERENCE_MIN_DIGITS} números): no se '
                       'consulta. Un operador la revisa a mano.', bank, ok=False, requestable=False)

    amount = expected_bs(order)
    if amount is None:
        return _result(f'La orden no tiene un monto válido en Bs para comparar con el pago {info["de"]}.', bank,
                       ok=False, requestable=False)

    headers = {'X-API-Key': api_key, 'Content-Type': 'application/json'}
    order_day = (to_ve(order.created_at) or now_ve()).date()
    # NO se envía fecha: el cliente no la escribe y /verificar-pago la exige
    # para las referencias de 5 cifras. Esas se buscan en la lista del banco
    # por la referencia (los últimos 6) y se toman si hay un único pago
    # disponible que cubra la orden. Con 6+ cifras /verificar-pago funciona
    # sin fecha. Así todo se verifica solo por la referencia.
    last_soft = None
    used_result = None      # "ya usado": manda sobre los demás avisos (salvo que otra referencia del comprobante sí sea válida)
    manual_result = None    # el primer aviso para revisar a mano (monto distinto, revisión, anterior al corte...)
    skip = set()    # referencias que ya dieron una respuesta definitiva
    claim_checked = set()   # finales de 6 ya buscados en la lista durante este intento
    for candidate in candidates:
        if candidate['digits'] in skip:
            continue
        # Con 5 cifras útiles o menos, /verificar-pago pide fecha. Como no se
        # manda fecha, se busca directo en la lista por la referencia.
        if len(candidate['digits'].lstrip('0')) < 6:
            claim_key = candidate['digits'][-6:]
            if claim_key not in claim_checked:
                claim_checked.add(claim_key)
                claimed = _claim_if_covers(order, candidate['digits'], amount, bank, order_day)
                if claimed is not None:
                    if claimed.get('verified') or claimed.get('underpaid'):
                        return {**claimed, 'resolved_reference_source': candidate['source']}
                    skip.add(candidate['digits'])
                    manual_result = manual_result or {
                        **claimed, 'response': {'codigo': 'lista', 'referencia': candidate['digits']},
                    }
                    continue
            skip.add(candidate['digits'])
            last_soft = _result(f'El pago todavía no aparece en {info["label"]} (Referencias). Se vuelve a intentar solo.', bank)
            continue
        body = {'referencia': candidate['digits'], 'monto': f'{amount:.2f}', 'orden_id': str(order.order_number)}
        try:
            resp = requests.post(f'{base_url}{VERIFY_PATH}', json=body, headers=headers, timeout=TIMEOUT)
        except requests.RequestException:
            return _result('No se pudo consultar Referencias en este momento. Se vuelve a intentar solo.', bank)
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return _result(f'Referencias respondió HTTP {resp.status_code} sin datos. Se vuelve a intentar solo.', bank)

        code = str(data.get('codigo') or '').strip().lower()
        pago = data.get('pago') if isinstance(data.get('pago'), dict) else {}
        safe = {'codigo': code, 'mensaje': str(data.get('mensaje') or '')[:300], 'pago': pago, 'http': resp.status_code,
                'referencia': candidate['digits']}

        if resp.status_code in (401, 403):
            return _result(_http_message(resp.status_code, bank), bank, ok=False, response=safe)
        if resp.status_code == 429:
            return _result('Referencias pidió esperar un momento (muchas consultas). Se vuelve a intentar solo.', bank,
                           rate_limited=True, response=safe)

        if data.get('ok') and code in ('aprobado', 'ya_aprobado'):
            pago_id = str(pago.get('id') or '').strip()
            raw_reported = pago.get('monto')
            try:
                reported = Decimal(str(raw_reported)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            except (InvalidOperation, TypeError, ValueError):
                reported = None
            bank_reference = str(pago.get('referencia') or '').strip() or candidate['reference']
            source_message = ' Se usó la referencia extraída del comprobante.' if candidate['source'] == 'ai' else ''
            verification_id = f'{bank}:{pago_id}' if pago_id else f'{bank}:orden:{order.order_number}'
            # "ya_aprobado" solo dice que la orden ya tenía un pago aprobado,
            # NO que ese pago cubra el total. Referencias siempre informa el
            # monto: sin él no se puede comprobar nada y no se aprueba.
            if reported is None:
                return _result(
                    'Referencias confirmó el pago, pero no informó el monto. '
                    'Sin el monto no se puede comprobar que cubra la orden: un operador lo revisa a mano.',
                    bank, ok=False, response=safe,
                )
            covered, missing = _covers_order(order, reported)
            if not covered:
                missing = (missing if missing is not None else (amount - reported)).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP
                )
                detail = (f'El pago {info["de"]} existe por Bs {reported} y la orden pide Bs {amount} '
                          f'(faltan Bs {missing}). La orden queda esperando el pago restante.')
                return _result(
                    detail, bank, ok=True, verified=False, underpaid=True,
                    verification_id=verification_id, is_new=code == 'aprobado',
                    expected_amount=str(amount), minimum_amount=str(amount), reported_amount=str(reported),
                    missing_amount=str(missing), resolved_reference=bank_reference,
                    resolved_reference_source=candidate['source'], response=safe,
                )
            other = find_order_using_payment_id(verification_id, order.id) if pago_id else None
            if other is not None:
                return _result(
                    f'Ese pago ya cuenta en la orden #{other.order_number}: no se puede usar en esta. '
                    'Un operador debe revisarlo.', bank, ok=False, response=safe,
                )
            return _result(
                f'Pago verificado correctamente en {info["label"]} (Referencias). Monto: Bs {reported}.{source_message}'.strip(),
                bank,
                verified=True,
                verification_id=verification_id,
                is_new=code == 'aprobado',
                expected_amount=str(amount), minimum_amount=str(amount), reported_amount=str(reported),
                resolved_reference=bank_reference, resolved_reference_source=candidate['source'],
                response=safe,
            )

        if code == 'usado':
            # Quién lo usó (el nombre de su clave de API en Referencias) y en qué orden: con eso se le explica al cliente.
            skip.add(candidate['digits'])
            if used_result is None:
                uso = _use_from_response(data, pago) or _lookup_use(candidate['digits'], amount, bank)
                where = describe_use(uso)
                admin_detail = (f'ATENCIÓN, PAGO YA USADO: esa referencia {info["de"]} ya se usó en {where}. '
                                if where else
                                f'ATENCIÓN, PAGO YA USADO: esa referencia {info["de"]} ya la usó otra orden. ')
                used_result = _result(
                    'Esa referencia ya fue usada en otra orden o sistema. No se aprueba sola: '
                    'un operador debe revisarlo con el cliente.',
                    bank, ok=False, used_by=where,
                    admin_detail=admin_detail + 'No se aprueba sola: un operador debe revisarlo con el cliente.',
                    response={**safe, 'uso': uso},
                )
            continue   # se prueba la otra referencia (la del comprobante), si hay

        if code in ('monto_no_coincide', 'falta_fecha', 'ref_corta'):
            claimed = _claim_if_covers(order, candidate['digits'], amount, bank, order_day)
            if claimed is not None and (claimed.get('verified') or claimed.get('underpaid')):
                return {**claimed, 'resolved_reference_source': candidate['source']}
            if claimed is not None:
                skip.add(candidate['digits'])
                manual_result = manual_result or {**claimed, 'response': safe}
                continue

        if code in RETRY_CODES or (not code and resp.status_code >= 500):
            # Referencias responde "no_encontrado" también cuando el pago SÍ
            # existe pero con otro monto (filtra por el monto exacto). Antes de
            # darlo por ausente, se busca ese pago en la lista del banco y se
            # aplica la misma tolerancia que con Pabilo. Así un pago con una
            # diferencia pequeña (por la tasa) se toma solo en vez de quedar
            # esperando a que un operador lo asigne a mano.
            if code == 'no_encontrado':
                claim_key = candidate['digits'][-6:]
                if claim_key not in claim_checked:
                    claim_checked.add(claim_key)
                    claimed = _claim_if_covers(order, candidate['digits'], amount, bank, order_day)
                    if claimed is not None:
                        if claimed.get('verified') or claimed.get('underpaid'):
                            return {**claimed, 'resolved_reference_source': candidate['source']}
                        skip.add(candidate['digits'])
                        manual_result = manual_result or {**claimed, 'response': safe}
                        continue
            last_soft = _result(f'El pago todavía no aparece en {info["label"]} (Referencias). Se vuelve a intentar solo.', bank,
                                response=safe)
            continue   # probar la otra fecha o la otra referencia, si hay

        skip.add(candidate['digits'])
        if manual_result is None:
            template = MANUAL_MESSAGES.get(code)
            message = template.format(de=info['de']) if template else (
                f"Referencias no aprobó el pago: {safe['mensaje'] or 'sin detalle'} (HTTP {resp.status_code}). Un operador lo revisa a mano.")
            manual_result = _result(message, bank, ok=False, response=safe)

    alt = _try_mercantil_match(order, bank, info)
    if alt is not None and (alt.get('verified') or alt.get('underpaid')):
        return alt
    fallback = (used_result or manual_result or last_soft
                or _result(f'No se pudo consultar una referencia {info["de"]} válida para esta orden.', bank, ok=False))
    if alt is not None and not (used_result or manual_result):
        return alt
    return fallback


def verify_remainder_by_referencias(order, reference):
    """Verifica un pago RESTANTE de Bancamiga (el segundo pago con el que el
    cliente completa lo que faltaba). No compara contra el total: solo
    confirma que el pago existe en Referencias, lo reserva para esta orden
    como `<orden>-R1` y devuelve cuánto trae. El caller suma el monto a lo ya
    pagado y decide si la orden quedó cubierta."""
    from .payment_verification import _remainder_payment_id_problem, _split_list
    from .timezone import now_ve, to_ve

    bank = order_bank(order) or DEFAULT_BANK
    info = BANKS[bank]
    base_url, api_key = get_referencias_env(bank)
    if not base_url or not api_key:
        return {'ok': False, 'verified': False,
                'message': f'Falta la clave de Referencias {info["de"]} en el servidor ({info["config_key"]}).'}
    digits = _digits(reference)
    if len(digits.lstrip('0')) < REFERENCE_MIN_DIGITS:
        return {'ok': False, 'verified': False,
                'message': f'La referencia del pago restante debe tener al menos {REFERENCE_MIN_DIGITS} números.'}

    order_day = (to_ve(order.created_at) or now_ve()).date()
    days = {
        order_day.isoformat(),
        (order_day - timedelta(days=1)).isoformat(),
        (order_day + timedelta(days=1)).isoformat(),
        (to_ve(datetime.utcnow()) or now_ve()).date().isoformat(),
    }
    keys = _reference_query_keys(digits)

    candidates = []
    seen = set()
    for key in keys:
        pagos, error = list_payments(q=key, por_pagina=20, bank=bank)
        if error:
            return {'ok': False, 'verified': False, 'message': error}
        for pago in pagos:
            if not isinstance(pago, dict) or pago.get('id') is None:
                continue
            pid = pago.get('id')
            if pid in seen:
                continue
            ref_digits = _digits(pago.get('referencia'))
            if not ref_digits.lstrip('0').endswith(key.lstrip('0')):
                continue
            if str(pago.get('fecha') or '')[:10] not in days:
                continue
            seen.add(pid)
            candidates.append(pago)

    other_problem = None
    blocked_ids = set()
    for pago in candidates:
        verification_id = f'{bank}:{pago["id"]}'
        problem = _remainder_payment_id_problem(order, verification_id, {'codigo': 'listado', 'pago': pago})
        if problem:
            if problem.get('same_payment'):
                return problem
            blocked_ids.add(verification_id)
            other_problem = other_problem or problem

    # Un intento anterior ya lo asignó a esta orden pero la tienda no llegó a
    # guardarlo (se cortó la respuesta): se reconoce y se da por verificado.
    mine = [
        p for p in candidates
        if f'{bank}:{p["id"]}' not in blocked_ids
        and REMAINDER_SUFFIX_RE.search(str((p.get('uso') or {}).get('orden_id') or ''))
        and REMAINDER_SUFFIX_RE.sub('', str((p.get('uso') or {}).get('orden_id') or '')) == str(order.order_number)
    ]
    available = [p for p in candidates
                 if str(p.get('estado') or '').lower() == 'disponible'
                 and f'{bank}:{p["id"]}' not in blocked_ids]
    if mine:
        pago = mine[0]
    elif len(available) == 1:
        pago = available[0]
    elif len(available) > 1:
        return {'ok': False, 'verified': False,
                'message': 'Hay más de un pago con esa referencia. Un operador lo revisa a mano.'}
    else:
        return other_problem or {
            'ok': True, 'verified': False,
            'message': 'El pago restante todavía no aparece en Referencias. Se vuelve a intentar.',
        }

    try:
        amount = Decimal(str(pago.get('monto'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        amount = None
    if amount is None or amount <= 0:
        return {'ok': False, 'verified': False,
                'message': 'Referencias no informó un monto válido para ese pago.'}

    verification_id = f'{bank}:{pago["id"]}'
    if not mine:
        orden_id = f'{order.order_number}-R{len(_split_list(order.remainder_verification_ids)) + 1}'
        _data, error = _referencias_call('POST', ASSIGN_PATH, bank,
                                         body={'pago_id': int(pago['id']), 'orden_id': orden_id},
                                         forbidden=_permission_message('Gestionar pagos', bank))
        if error:
            return {'ok': False, 'verified': False,
                    'message': f'El pago restante se encontró, pero no se pudo tomar en Referencias: {error}'}

    reference_out = str(pago.get('referencia') or '').strip() or digits
    return {
        'ok': True, 'verified': True, 'verification_id': verification_id,
        'reported_amount': str(amount), 'resolved_reference': reference_out,
        'message': f'Pago restante verificado en {info["label"]} (Referencias). Monto: Bs {amount}.',
        'response': {'codigo': 'asignado', 'pago': pago},
    }


# ─── Estado de la conexión (Admin → APIs) ────────────────────────────────────

def referencias_status(bank=DEFAULT_BANK):
    """¿La clave funciona? Si puede verificar pagos, el resumen de hoy y el estado de cada cuenta (en el BDV, el lector que
    entra al banco: conectado, datos rechazados, pausado...). Nunca devuelve la clave. (dict, http_status)"""
    bank = normalize_bank(bank)
    base_url, api_key = get_referencias_env(bank)
    if not base_url or not api_key:
        return {'ok': False, 'error': f'Todavía no hay clave de Referencias {BANKS[bank]["de"]} en el VPS.'}, 400
    headers = {'X-API-Key': api_key}

    # ¿Puede verificar? Un pedido vacío responde 400 (faltan datos) con el permiso, 403 sin él y 401 con una clave mala.
    try:
        probe = requests.post(f'{base_url}{VERIFY_PATH}', json={}, headers=headers, timeout=15)
    except requests.RequestException:
        return {'ok': False, 'error': 'No se pudo conectar con Referencias. Prueba de nuevo en un rato.'}, 502
    if probe.status_code == 401:
        return {'ok': False, 'error': _http_message(401, bank)}, 502
    can_verify = False if probe.status_code == 403 else (True if probe.status_code in (400, 404, 422) else None)

    summary = accounts = None
    try:
        resp = requests.get(f'{base_url}{SUMMARY_PATH}', headers=headers, timeout=15)
        data = resp.json() if resp.status_code == 200 else None
        if isinstance(data, dict) and isinstance(data.get('resumen'), dict):
            r = data['resumen']
            summary = {
                'pagos_hoy': r.get('pagos_hoy'), 'disponibles_hoy': r.get('disponibles_hoy'),
                'ultimo_envio_bot': r.get('ultimo_envio_bot'),
                'cuentas': [
                    {'alias': c.get('alias'), 'banco': c.get('banco'), 'ultimos_digitos': c.get('ultimos_digitos'), 'activo': c.get('activo')}
                    for c in (r.get('cuentas') or []) if isinstance(c, dict)
                ],
            }
        resp = requests.get(f'{base_url}{ACCOUNTS_PATH}', headers=headers, timeout=15)
        data = resp.json() if resp.status_code == 200 else None
        if isinstance(data, dict) and isinstance(data.get('cuentas'), list):
            accounts = []
            for c in data['cuentas']:
                if not isinstance(c, dict):
                    continue
                lector = c.get('lector') if isinstance(c.get('lector'), dict) else {}
                accounts.append({
                    'alias': c.get('alias'), 'ultimos_digitos': c.get('ultimos_digitos'), 'activo': c.get('activo'),
                    'conectada': c.get('conectada'), 'ultimo_envio': c.get('ultimo_envio'),
                    'lector_estado': lector.get('estado'), 'lector_mensaje': lector.get('mensaje'),
                    'lector_ultima_lectura': lector.get('ultima_lectura'), 'lector_encendido': lector.get('encendido'),
                })
    except (requests.RequestException, ValueError):
        pass
    return {'ok': True, 'banco': BANKS[bank]['label'], 'can_verify': can_verify, 'summary': summary, 'accounts': accounts}, 200


# ─── Asignar un pago a mano (Admin → orden) ──────────────────────────────────
# Para cuando la verificación sola no sirve: un pago restante, o el banco cambió la referencia que le dio al cliente.
# El admin busca el pago en los movimientos del banco y lo asigna a la orden. En Referencias un pago asignado queda USADO
# para siempre: no se puede volver a asignar a ninguna otra orden (responde 409).

def _permission_message(permission, bank):
    info = BANKS[normalize_bank(bank)]
    return (f'La clave de Referencias {info["de"]} no tiene el permiso «{permission}». Crea una clave de API de Referencias '
            f'{info["de"]} con «Verificar pagos», «Ver pagos» y «Gestionar pagos» y colócala con {info["command"]}.')


def _referencias_call(method, path, bank, params=None, body=None, forbidden=''):
    """(datos, error). `error` vacío = la llamada salió bien."""
    info = BANKS[normalize_bank(bank)]
    base_url, api_key = get_referencias_env(bank)
    if not base_url or not api_key:
        return None, f'Todavía no hay clave de Referencias {info["de"]} en el VPS ({info["command"]}).'
    headers = {'X-API-Key': api_key}
    try:
        if method == 'POST':
            resp = requests.post(f'{base_url}{path}', json=body or {}, headers=headers, timeout=TIMEOUT)
        else:
            resp = requests.get(f'{base_url}{path}', params=params or {}, headers=headers, timeout=TIMEOUT)
    except requests.RequestException:
        return None, 'No se pudo conectar con Referencias. Prueba de nuevo en un rato.'
    try:
        data = resp.json()
    except ValueError:
        data = None
    if resp.status_code == 401:
        return None, _http_message(401, bank)
    if resp.status_code == 403:
        return None, forbidden or _http_message(403, bank)
    if resp.status_code == 429:
        return None, 'Referencias pidió esperar un momento (muchas consultas). Prueba de nuevo en un minuto.'
    if not isinstance(data, dict):
        return None, f'Referencias respondió HTTP {resp.status_code} sin datos.'
    if resp.status_code >= 400 or data.get('ok') is False:
        return None, str(data.get('mensaje') or data.get('error') or f'Referencias respondió HTTP {resp.status_code}.')
    return data, ''


def list_payments(q='', fecha='', estado='', por_pagina=50, bank=DEFAULT_BANK):
    """Pagos del banco en Referencias (GET /api/v1/referencias/pagos). `q` = final de la referencia o monto. (pagos, error)"""
    params = {k: v for k, v in (('q', q), ('fecha', fecha), ('estado', estado), ('por_pagina', por_pagina)) if v}
    data, error = _referencias_call('GET', LIST_PATH, bank, params=params, forbidden=_permission_message('Ver pagos', bank))
    if error:
        return [], error
    return [p for p in data.get('pagos') or [] if isinstance(p, dict)], ''


def get_payment(pago_id, bank=DEFAULT_BANK):
    """Un pago con su uso (GET /api/v1/referencias/pagos/<id>). (pago, error)"""
    data, error = _referencias_call('GET', f'{LIST_PATH}/{int(pago_id)}', bank, forbidden=_permission_message('Ver pagos', bank))
    if error:
        return None, error
    pago = data.get('pago') if isinstance(data.get('pago'), dict) else data
    return (pago, '') if pago.get('id') is not None else (None, 'Referencias no devolvió ese pago.')


def payment_view(pago, current_order=None):
    """Lo que el admin necesita ver de un pago: datos, estado y dónde se usó (su orden de la tienda o el sistema que lo usó)."""
    uso = pago.get('uso') if isinstance(pago.get('uso'), dict) else {}
    orden_id = str(uso.get('orden_id') or '').strip()
    local = _local_order(orden_id) if orden_id else None
    return {
        'id': pago.get('id'),
        'referencia': str(pago.get('referencia') or ''),
        'fecha': str(pago.get('fecha') or ''),
        'hora': str(pago.get('hora') or ''),
        'monto': pago.get('monto'),
        'estado': str(pago.get('estado') or '').lower(),
        'cuenta': str(pago.get('cuenta') or ''),
        'uso': {
            'orden_id': orden_id,
            'origen': str(uso.get('origen') or ''),
            'usado_en': str(uso.get('usado_en') or ''),
            'hecho_por': str(uso.get('hecho_por') or ''),
            'plataforma': str(uso.get('plataforma') or ''),
            'misma_plataforma': bool(uso.get('misma_plataforma')),
            'api': api_name(uso.get('hecho_por')) or str(uso.get('plataforma') or ''),
            'descripcion': describe_use(uso),
            'esta_orden': bool(local is not None and current_order is not None and local.id == current_order.id),
            'restante': bool(orden_id and REMAINDER_SUFFIX_RE.search(orden_id)),
            'local_id': local.id if local is not None else None,
            'local_number': local.order_number if local is not None else None,
        } if orden_id else None,
    }


def order_reference_keys(order):
    """Finales de 6 dígitos de las referencias que conoce la orden (la del cliente, la del comprobante y las de pagos restantes)."""
    from .payment_verification import MIN_REFERENCE_LENGTH, counted_remainder_references
    keys = []
    for ref in [order.payment_reference, order.ai_extracted_reference] + counted_remainder_references(order):
        digits = _digits(ref)
        if len(digits) >= MIN_REFERENCE_LENGTH and digits.strip('0'):
            key = digits[-MIN_REFERENCE_LENGTH:]
            if key not in keys:
                keys.append(key)
    return keys


def payment_uses_for_order(order):
    """Los pagos del banco de la orden que coinciden con sus referencias, con su estado y dónde se usaron. (vistas, error)"""
    bank = order_bank(order) or DEFAULT_BANK
    found, error = {}, ''
    for key in order_reference_keys(order):
        pagos, error = list_payments(q=key, por_pagina=20, bank=bank)
        if error:
            break
        for pago in pagos:
            if _digits(pago.get('referencia')).endswith(key):
                found.setdefault(pago.get('id'), pago)
    return [payment_view(p, order) for p in found.values()], error


def assignment_kind(order):
    """'pago' si la orden todavía no tiene pago, 'restante' si está esperando lo que falta, None si ya está pagada o cerrada."""
    if order.status != 'pending':
        return None
    if order.awaiting_payment_completion:
        return 'restante'
    if order.payment_verified_at:
        return None
    return 'pago'


def assign_payment_to_order(order, pago_id, admin_name=''):
    """Asigna a mano un pago del banco de la orden: primero en Referencias (queda USADO por esta orden) y luego en la tienda,
    igual que si se hubiera verificado solo (o como pago restante). {'ok', 'message'}"""
    from ..models import db
    from .payment_verification import (
        _covers_order, _get_expected_order_amount, _split_list, apply_auto_discount_to_underpaid_order,
        apply_underpaid_verification, find_order_using_payment_id, order_payment_ids, record_remainder_reference,
        stamp_verified_payment,
    )

    bank = order_bank(order) or DEFAULT_BANK
    kind = assignment_kind(order)
    if kind is None:
        return {'ok': False, 'message': 'Esta orden ya tiene su pago completo (o no está pendiente): no hace falta asignar otro.'}
    pago, error = get_payment(pago_id, bank)
    if error:
        return {'ok': False, 'message': error}

    view = payment_view(pago, order)
    estado = view['estado']
    if estado != 'disponible':
        if estado == 'usado':
            where = (view['uso'] or {}).get('descripcion') or 'otra orden'
            return {'ok': False, 'message': f'Ese pago ya se usó en {where}: no se puede volver a asignar.'}
        reasons = {
            'revision': 'Ese pago está en revisión en Referencias: resuélvelo allá primero.',
            'bloqueado': 'Ese pago es anterior a la fecha de corte de la cuenta: desbloquéalo en Referencias primero.',
        }
        return {'ok': False, 'message': reasons.get(estado, f'Ese pago no está disponible (estado: {estado or "desconocido"}).')}

    verification_id = f'{bank}:{view["id"]}'
    if verification_id in order_payment_ids(order):
        return {'ok': False, 'message': 'Ese pago ya cuenta en esta orden: no se puede sumar dos veces.'}
    other = find_order_using_payment_id(verification_id, order.id)
    if other is not None:
        return {'ok': False, 'message': f'Ese pago ya cuenta en la orden #{other.order_number}.'}
    try:
        amount = Decimal(str(view['monto'])).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        amount = Decimal('0')
    if amount <= 0:
        return {'ok': False, 'message': 'Referencias no informó un monto válido para ese pago.'}

    orden_id = str(order.order_number)
    if kind == 'restante':
        orden_id = f'{order.order_number}-R{len(_split_list(order.remainder_verification_ids)) + 1}'
    data, error = _referencias_call('POST', ASSIGN_PATH, bank, body={'pago_id': int(view['id']), 'orden_id': orden_id},
                                    forbidden=_permission_message('Gestionar pagos', bank))
    if error:
        return {'ok': False, 'message': error}

    reference = view['referencia'] or str(view['id'])
    expected, _ = _get_expected_order_amount(order)
    if kind == 'pago':
        verification = {
            'verified': True, 'verification_id': verification_id, 'resolved_reference': reference,
            'reported_amount': str(amount), 'expected_amount': str(expected) if expected is not None else '',
        }
        covered, missing = _covers_order(order, amount)
        if not covered:
            if apply_auto_discount_to_underpaid_order(order, amount):
                covered = True
        if covered:
            stamp_verified_payment(order, verification)
            result = 'La orden quedó pagada. Ya puedes aprobarla.'
        else:
            verification['missing_amount'] = str(missing) if missing is not None else ''
            covered, missing = apply_underpaid_verification(order, verification)
            result = (f'Falta Bs {missing}: la orden quedó esperando el pago restante.' if not covered
                      else 'La orden quedó pagada. Ya puedes aprobarla.')
    else:
        record_remainder_reference(order, reference, verification_id)
        paid = (Decimal(str(order.paid_amount_bs or 0)) + amount).quantize(Decimal('0.01'))
        order.paid_amount_bs = paid
        covered, missing = _covers_order(order, paid)
        if not covered:
            if apply_auto_discount_to_underpaid_order(order, paid):
                covered = True
        if covered:
            order.awaiting_payment_completion = False
            order.payment_verified_at = order.payment_verified_at or datetime.utcnow()
            result = f'Con este pago restante la orden quedó pagada (total Bs {paid}). Ya puedes aprobarla.'
        else:
            result = f'Pago restante sumado (total Bs {paid}). Todavía falta Bs {missing}.'

    when = f'{view["fecha"]} {view["hora"]}'.strip()
    note = (f'[Admin] Pago {bank_label(bank)} asignado a mano{" por " + admin_name if admin_name else ""} como '
            f'{"pago de la orden" if kind == "pago" else "pago restante"}: ref {reference}, Bs {amount}'
            f'{" (" + when + ")" if when else ""}, pago #{view["id"]} de Referencias ({orden_id}). {result}')
    order.notes = ((order.notes or '') + '\n' + note).strip()
    order.updated_at = datetime.utcnow()
    db.session.commit()
    return {'ok': True, 'message': result, 'kind': kind}
