from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timedelta
import hashlib
import json
import os
import re
import threading
import time
from uuid import uuid4
from flask import (
    Blueprint, render_template, request, redirect,
    url_for, flash, session, abort, current_app, jsonify, after_this_request
)
from flask_login import current_user, login_user, logout_user
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from werkzeug.utils import secure_filename
from ..utils.upload_guard import looks_like_markup
from ..models import db, Game, Package, Order, Affiliate, AffiliateCommission, Pin, PaymentMethod, User, Discount
from ..models import Setting
from ..models import OrderMiniGameOpportunity
from ..utils.availability import get_purchase_block_reason
from ..utils.order_processing import (
    approve_order,
    delivery_reset_blocker,
    order_qualifies_for_auto_fulfillment,
    reset_order_delivery_for_player_fix,
)
from ..utils.order_states import order_blocked_cause, order_needs_player_fix
from ..utils.order_pause import CUSTOMER_MESSAGE as PAUSED_CUSTOMER_MESSAGE, order_paused_now
from ..utils.minigames import (
    ensure_minigame_opportunity,
    get_order_minigame_state,
    play_order_minigame,
    select_order_minigame,
)
from ..utils.points import (
    get_player_points_balance,
    get_points_enabled_games, get_points_redeem_enabled_games, get_points_redeem_options,
    get_points_spin_cost, redeem_points_for_package, spend_points_and_spin,
)
from ..utils.order_refunds import format_refund_amount, refund_for_order
from ..utils.order_states import LIVE_PAYMENT_STATUSES
from ..utils.payment_verification import (
    AUTO_DISCOUNT_CODE,
    AUTO_DISCOUNT_NOTE_MARKER,
    PABILO_MIN_ACCEPTANCE_RATIO,
    apply_auto_discount_to_underpaid_order,
    apply_underpaid_verification,
    record_remainder_reference,
    remainder_reference_problem,
    _get_expected_order_amount,
    find_reference_conflict,
    is_auto_verify_enabled,
    normalize_bs_integer_amount,
    normalize_reference_key,
    normalize_reference_last5,
    payment_method_uses_payer_identity_verification,
    same_bank_reference,
    stamp_verified_payment,
    underpaid_payment_note,
    verify_order_payment,
    verify_remainder_reference,
)
from ..utils.binance_pay import (
    is_binance_auto_enabled,
    is_binance_auto_reference,
    generate_binance_auto_code,
    start_order_verification,
)
from ..utils.timezone import now_ve_naive
from ..utils.notifications import notify_order_created
from ..utils.player_field import clean_value, field_kind, stores_in_email, validate_value
from ..utils.zone_rules import clean_zone, zone_digits, zone_problem
from ..utils.locks import acquire_lock, check_rate_limit, client_ip, release_lock
from ..utils.order_access import is_own_order, reference_tail_matches, remember_own_order
from ..utils.email_domains import email_domain_problem
from ..utils.order_blocks import active_block as active_order_block


def _can_modify_order(order):
    """True si este navegador/cliente puede MODIFICAR la orden (corregir ID,
    etc.): la creó en este navegador, pertenece a la cuenta logueada, o ya
    desbloqueó la orden con los últimos dígitos de su referencia."""
    if order is None:
        return False
    try:
        if is_own_order(order.order_number):
            return True
    except Exception:
        pass
    try:
        if current_user and current_user.is_authenticated and current_user.__class__.__name__ == 'User':
            if getattr(order, 'user_id', None) and order.user_id == current_user.id:
                return True
            if getattr(order, 'account_user_id', None) and order.account_user_id == current_user.id:
                return True
    except Exception:
        pass
    return False


def _digits_only(value):
    return ''.join(ch for ch in str(value or '') if ch.isdigit())


def _normalize_payer_phone(value):
    return _digits_only(value)[:20]


def _get_game_player_input_type(game):
    """'none' (tarjetas) o el tipo del producto: numeric, email, username, phone o text (también en Wallet)."""
    return field_kind(game)


def _normalize_game_player_id(game, value):
    kind = field_kind(game)
    return clean_value(kind, str(value or '').strip())
from ..utils.reference_extraction import extract_reference_from_image_bytes, extract_reference_from_image_path
from ..utils.receipt_payment_match import evaluate_receipt_method_mismatch
from ..utils.receipt_notice import build_receipt_notice, extraction_is_clear_not_receipt, not_receipt_message
from ..utils.referencias_pagos import capture_meta_json, mercantil_capture_note
from ..utils.auth_accounts import attach_matching_orders_to_customer, extract_customer_identifier_for_game, get_or_create_scoped_customer, is_account_user

checkout_bp = Blueprint('checkout_bp', __name__)

# Límite de intentos automáticos por orden (1 al crearla + reintentos del
# scheduler de recuperación en segundo plano, espaciados por el cooldown de
# abajo). Con 540 intentos cada 20 s la orden se sigue revisando ~3 horas: el
# bot del banco puede tardar mucho en subir el pago a Referencias. El botón
# manual del admin siempre puede reintentar (force=True) sin importar este
# límite.
AUTO_VERIFY_MAX_ATTEMPTS = 540
AUTO_VERIFY_COOLDOWN_SECONDS = 20
# Con el pago ya confirmado, cada cuánto se reintenta la ENTREGA (p. ej. si
# el proveedor se quedó sin saldo). No se vuelve a preguntar a Pabilo.
DELIVERY_RETRY_SECONDS = 5 * 60
# La página de la orden pregunta cada pocos segundos mientras el cliente está
# esperando. Lo que llega por la ruta pública respeta este mínimo y este tope:
# sin ellos, un script podía consultar a Pabilo sin parar (cada consulta gasta
# créditos y toma el lock global, así que además frenaba la verificación de las
# órdenes de los demás). 1800 intentos cada 6 s = ~3 horas.
CUSTOMER_VERIFY_MIN_INTERVAL_SECONDS = 6
CUSTOMER_VERIFY_MAX_ATTEMPTS = 1800

# Topes por IP. El dueño pidió 3 por minuto y 30 por hora: bajan el flood sin
# castigar a un cliente normal (varios clientes comparten IP en datos móviles).
ORDERS_PER_IP_PER_MINUTE = 3
ORDERS_PER_IP_PER_HOUR = 30
COMPLETE_PAYMENT_PER_ORDER_PER_HOUR = 12
COMPLETE_PAYMENT_PER_IP_PER_HOUR = 40
# Corrección del ID cuando el proveedor lo rechazó: por orden y por IP.
FIX_PLAYER_ID_PER_ORDER_PER_HOUR = 6
FIX_PLAYER_ID_PER_IP_PER_HOUR = 20
AUTO_VERIFY_PER_IP_PER_MINUTE = 120

# Lock en base de datos: solo 1 solicitud a Pabilo al mismo tiempo. Un
# threading.Lock() normal no alcanza porque en producción la app corre con
# varios workers de Gunicorn (procesos separados, cada uno con su propio
# Lock que no se coordina con los demás).
PABILO_VERIFY_LOCK_KEY = 'pabilo_verify_global'
PABILO_VERIFY_LOCK_TTL_SECONDS = 45

PAYMENT_METHODS = [
    ('pago_movil', 'Pago Móvil'),
    ('zelle', 'Zelle'),
    ('binance', 'Binance Pay'),
    ('efectivo', 'Efectivo'),
]


def _normalize_bs_checkout_amount(value):
    normalized = normalize_bs_integer_amount(value)
    return normalized if normalized is not None else 0


def save_capture(file):
    if not file or file.filename == '':
        return None
    if looks_like_markup(file):
        # "comprobante.png" que por dentro es HTML/SVG con código: no se guarda
        return None
    filename = secure_filename(file.filename)
    ts = now_ve_naive().strftime('%Y%m%d%H%M%S%f')
    filename = f"{ts}_{filename}"
    folder = os.path.join(current_app.config['UPLOAD_FOLDER'], 'captures')
    os.makedirs(folder, exist_ok=True)
    file.save(os.path.join(folder, filename))
    return 'captures/' + filename


def is_allowed_capture_file(filename):
    allowed_extensions = current_app.config.get('ALLOWED_IMAGE_EXTENSIONS') or set()
    return '.' in str(filename or '') and filename.rsplit('.', 1)[1].lower() in allowed_extensions


def extract_reference_from_saved_capture(relative_capture_path):
    if not relative_capture_path:
        return {'ok': False, 'reference': '', 'message': 'No hay comprobante para analizar.'}

    absolute_path = os.path.join(current_app.config['UPLOAD_FOLDER'], relative_capture_path)
    return extract_reference_from_image_path(absolute_path)


def order_qualifies_for_auto_verify(order):
    return order_qualifies_for_auto_fulfillment(order)


def order_supports_background_payment_verification(order):
    if not order:
        return False

    payment_method_code = (order.payment_method or '').strip().lower()
    if not payment_method_code:
        return False

    payment_method = PaymentMethod.query.filter_by(code=payment_method_code).first()
    if not payment_method:
        return False

    # Binance Pay se verifica con la API de Binance (por la referencia), igual que el banco con Pabilo.
    if getattr(payment_method, 'binance_verify', False):
        return True
    # Bancamiga se verifica con Referencias (3S Revendedores).
    if getattr(payment_method, 'bancamiga_verify', False):
        return True

    return bool((payment_method.pabilo_user_bank_id or '').strip())


def _verification_provider_label(order):
    """Quién verifica el pago de esta orden (para los avisos): Binance, Referencias (Bancamiga) o Pabilo."""
    method = PaymentMethod.query.filter_by(code=(order.payment_method or '').strip().lower()).first()
    if method is not None and getattr(method, 'binance_verify', False):
        return 'Binance'
    if method is not None and getattr(method, 'bancamiga_verify', False):
        return 'Referencias (Bancamiga)'
    return 'Pabilo'


def _store_raw_pabilo_response(order, verification):
    """Guarda la última respuesta cruda de Pabilo en la orden, para poder
    diagnosticar un monto o estado raro con datos reales en vez de adivinar
    (se pisa cada vez, no es un historial)."""
    response = verification.get('response') if verification else None
    if response is None:
        return
    try:
        order.payment_verification_raw_response = json.dumps(response, default=str)[:20000]
    except Exception:
        pass


def auto_verify_and_process_order(order, force=False, customer_request=False):
    payment_verify_allowed = order_supports_background_payment_verification(order)
    auto_approve_allowed = order_qualifies_for_auto_verify(order)

    if not order or order.status != 'pending' or not is_auto_verify_enabled() or not payment_verify_allowed:
        return {'checked': False, 'verified': False, 'message': '', 'stop_polling': True}

    # Pausa de emergencia: ni se verifica el pago ni se manda nada al proveedor. Al cliente se le dice (sin hablar de "pausa") que la están revisando.
    if order_paused_now(order):
        return {
            'checked': False,
            'verified': bool(order.payment_verified_at),
            'payment_verified': bool(order.payment_verified_at),
            'message': PAUSED_CUSTOMER_MESSAGE,
            'stop_polling': False,
            'next_retry_in_seconds': 120,
            'noop': True,
            'paused': True,
        }

    if order_needs_player_fix(order):
        # El proveedor rechazó el ID/zona: no se vuelve a consultar ni a
        # reintentar solo hasta que el cliente lo corrija en su orden.
        return {
            'ok': True,
            'checked': False,
            'verified': True,
            'payment_verified': True,
            'blocked_cause': 'player',
            'message': 'El ID de jugador no es válido. Corrígelo en tu orden para reintentar la recarga.',
            'stop_polling': True,
            'noop': True,
        }

    if order.awaiting_payment_completion:
        # Si el pago que dejó la orden incompleta en realidad cubre el precio con el código
        # automático, se aplica aquí (también sirve para órdenes que quedaron esperando antes de esta regla).
        if apply_auto_discount_to_underpaid_order(order, order.paid_amount_bs):
            order.awaiting_payment_completion = False
            order.payment_verified_at = order.payment_verified_at or datetime.utcnow()
            db.session.commit()
            return auto_verify_and_process_order(order, force=True)
        # Ya sabemos que ese pago no alcanza: reintentar la MISMA referencia
        # no cambia nada. Queda esperando a que el cliente suba el pago
        # restante en /order/<numero>/complete-payment.
        return {
            'checked': False,
            'verified': False,
            'underpaid': True,
            'message': 'Esperando que completes el pago restante.',
            'stop_polling': True,
        }

    if order.payment_verified_at and not auto_approve_allowed:
        return {
            'ok': True,
            'checked': True,
            'verified': True,
            'payment_verified': True,
            'manual_review_required': True,
            'message': f'Pago verificado en {_verification_provider_label(order)}. La orden sigue pendiente de revisión manual.',
            'stop_polling': True,
            # No hubo trabajo nuevo: el revisor automático no debe gastar un turno en esta orden.
            'noop': True,
        }

    if order.payment_verified_at:
        # El pago YA está confirmado y lo que falló fue la entrega (p. ej. el
        # proveedor sin saldo). No se vuelve a preguntar a Pabilo: antes se
        # re-verificaba el primer pago, y en un pago incompleto eso borraba
        # lo ya sumado del pago restante y le volvía a pedir dinero al
        # cliente. Solo se reintenta la entrega, como mucho cada 5 minutos.
        # La página del cliente SÍ sigue consultando (sin volver a mandar nada
        # al proveedor) para mostrar la entrega en cuanto el webhook o el
        # scheduler la confirmen; antes se quedaba congelada en "procesando".
        if (not force or customer_request) and order.payment_last_verification_at:
            elapsed = (datetime.utcnow() - order.payment_last_verification_at).total_seconds()
            if elapsed < DELIVERY_RETRY_SECONDS:
                return {
                    'checked': False,
                    'verified': True,
                    'payment_verified': True,
                    'message': 'Pago confirmado. La recarga se está procesando.',
                    'stop_polling': False if customer_request else True,
                    'next_retry_in_seconds': (
                        CUSTOMER_VERIFY_MIN_INTERVAL_SECONDS if customer_request
                        else int(DELIVERY_RETRY_SECONDS - elapsed) + 1
                    ),
                }
        order.payment_last_verification_at = datetime.utcnow()
        db.session.commit()
        approval = approve_order(order)
        approval['checked'] = True
        approval['verified'] = True
        approval['payment_verified'] = True
        # Si el proveedor sigue procesando, la página sigue consultando para
        # mostrar el cambio; si ya terminó (o requiere al admin), se detiene.
        still_processing = bool(customer_request and approval.get('pending_verification'))
        approval['stop_polling'] = not still_processing
        if still_processing:
            approval['next_retry_in_seconds'] = CUSTOMER_VERIFY_MIN_INTERVAL_SECONDS
        return approval

    attempts = int(order.payment_verification_attempts or 0)
    if customer_request:
        if attempts >= CUSTOMER_VERIFY_MAX_ATTEMPTS:
            return {
                'checked': False,
                'verified': False,
                'message': 'Tu pago todavía no aparece. Escríbenos por soporte con tu número de orden.',
                'stop_polling': True,
            }
        if order.payment_last_verification_at:
            elapsed = (datetime.utcnow() - order.payment_last_verification_at).total_seconds()
            if elapsed < CUSTOMER_VERIFY_MIN_INTERVAL_SECONDS:
                return {
                    'checked': False,
                    'verified': False,
                    'message': 'Verificando tu pago automáticamente...',
                    'stop_polling': False,
                    'next_retry_in_seconds': int(CUSTOMER_VERIFY_MIN_INTERVAL_SECONDS - elapsed) + 1,
                }
    elif attempts >= AUTO_VERIFY_MAX_ATTEMPTS and not force and not order.payment_verified_at:
        return {
            'checked': False,
            'verified': False,
            'message': 'Se alcanzó el máximo de intentos automáticos de verificación para esta orden.',
            'stop_polling': True,
        }

    if not force and order.payment_last_verification_at:
        elapsed = (datetime.utcnow() - order.payment_last_verification_at).total_seconds()
        if elapsed < AUTO_VERIFY_COOLDOWN_SECONDS:
            wait_seconds = int(AUTO_VERIFY_COOLDOWN_SECONDS - elapsed)
            if wait_seconds < 5:
                wait_seconds = 5
            return {
                'checked': False,
                'verified': False,
                'message': f'Esperando {wait_seconds}s para el siguiente intento automático.',
                'stop_polling': False,
                'next_retry_in_seconds': wait_seconds,
            }

    # Si otro pedido ya está verificándose (en este worker o en otro), este
    # queda en cola para el siguiente ciclo.
    lock_holder = uuid4().hex
    if not acquire_lock(PABILO_VERIFY_LOCK_KEY, PABILO_VERIFY_LOCK_TTL_SECONDS, lock_holder):
        return {
            'checked': False,
            'verified': False,
            'message': 'Hay otra orden verificándose en este momento. Tu orden quedó en cola.',
            'stop_polling': False,
            'next_retry_in_seconds': 10,
        }

    try:
        verification = verify_order_payment(order)
        provider_label = verification.get('provider') or 'Pabilo'
        order.payment_verification_attempts = attempts + 1
        order.payment_last_verification_at = datetime.utcnow()
        _store_raw_pabilo_response(order, verification)

        if verification.get('underpaid'):
            auto_discount = apply_auto_discount_to_underpaid_order(order, verification.get('reported_amount'))
            if auto_discount:
                verification['verified'] = True
                verification['auto_discount_applied'] = auto_discount

        if verification.get('verified'):
            stamp_verified_payment(order, verification)
            pabilo_note = f'[{provider_label}] Pago verificado automáticamente.'
            if verification.get('verification_id'):
                pabilo_note = f"{pabilo_note} ID: {verification['verification_id']}"
            if verification.get('auto_discount_applied'):
                pabilo_note += f" Código {verification['auto_discount_applied']['discount_code']} aplicado automáticamente por pago incompleto."
            existing_notes = order.notes or ''
            if pabilo_note not in existing_notes:
                order.notes = (existing_notes + '\n' + pabilo_note).strip()

            if not auto_approve_allowed:
                ensure_minigame_opportunity(order)
                # Los puntos y la barra de Recarga Acumulada NO se dan aquí (pago verificado): se dan cuando el pedido queda entregado o el admin lo aprueba
                # (order_processing.award_points_for_order). Si el pedido se rechaza, no queda nada que quitar.
                manual_note = f'[{provider_label}] Orden manual: pago verificado sin aprobación automática.'
                if manual_note not in (order.notes or ''):
                    order.notes = ((order.notes or '') + '\n' + manual_note).strip()
                db.session.commit()
                return {
                    'ok': True,
                    'checked': True,
                    'verified': True,
                    'payment_verified': True,
                    'manual_review_required': True,
                    'message': f'Pago verificado en {provider_label}. La orden sigue pendiente de revisión manual.',
                    'stop_polling': True,
                }

            db.session.commit()
            approval = approve_order(order)
            approval['checked'] = True
            approval['verified'] = approval.get('ok', False)
            approval['payment_verified'] = approval.get('ok', False)
            approval['stop_polling'] = True
            return approval

        if verification.get('underpaid'):
            # El proveedor SÍ confirmó que esta referencia existe (solo que el monto
            # no alcanza): queda guardada en la orden de inmediato para que
            # nadie la reuse en otra orden, y la orden pasa a esperar el pago
            # restante sin perder lo que ya se hubiera sumado antes.
            covered, missing = apply_underpaid_verification(order, verification)
            if covered:
                db.session.commit()
                return auto_verify_and_process_order(order, force=True)
            underpaid_note = underpaid_payment_note(order, verification, missing)
            existing_notes = order.notes or ''
            if underpaid_note not in existing_notes:
                order.notes = (existing_notes + '\n' + underpaid_note).strip()
            db.session.commit()
            return {
                'ok': True,
                'checked': True,
                'verified': False,
                'payment_verified': False,
                'underpaid': True,
                'missing_amount': verification.get('missing_amount'),
                'message': verification.get('message', ''),
                'stop_polling': True,
            }

        if verification.get('message') or verification.get('admin_detail'):
            existing_notes = order.notes or ''
            auto_note = f"[{provider_label}] {verification.get('admin_detail') or verification['message']}"
            if auto_note not in existing_notes:
                order.notes = (existing_notes + '\n' + auto_note).strip()
                db.session.commit()

        # `checked` = se hizo una consulta real. Una referencia demasiado corta o ausente se descarta SIN llamar a Pabilo
        # (requestable=False): no debe gastar un turno del revisor de fondo, que tiene solo 25 por ciclo.
        verification['checked'] = verification.get('requestable') is not False
        verification['payment_verified'] = False
        verification['stop_polling'] = False
        if verification.get('rate_limited'):
            verification['next_retry_in_seconds'] = AUTO_VERIFY_COOLDOWN_SECONDS
        elif customer_request:
            # El cliente está mirando la página: se reintenta rápido.
            verification['next_retry_in_seconds'] = CUSTOMER_VERIFY_MIN_INTERVAL_SECONDS
        else:
            verification['next_retry_in_seconds'] = AUTO_VERIFY_COOLDOWN_SECONDS

        if int(order.payment_verification_attempts or 0) >= AUTO_VERIFY_MAX_ATTEMPTS:
            verification['stop_polling'] = True

        db.session.commit()
        return verification
    finally:
        release_lock(PABILO_VERIFY_LOCK_KEY, lock_holder)


def _start_immediate_payment_check(order_id, app):
    """Primer chequeo del pago ~1 s después de crear la orden.

    Antes, si el cliente cerraba la página o compraba desde el chat, la orden
    esperaba al siguiente ciclo del scheduler (hasta ~20-40 s). Este hilo hace
    la primera consulta enseguida; el scheduler sigue como respaldo.
    """
    def _run():
        time.sleep(1)
        try:
            with app.app_context():
                order = db.session.get(Order, order_id)
                if order is not None and order.status == 'pending':
                    auto_verify_and_process_order(order)
        except Exception:
            pass

    threading.Thread(
        target=_run,
        daemon=True,
        name=f'verify-order-{order_id}',
    ).start()


def find_existing_pending_order(package_id, payment_method, user_id=None, player_id=None, email=None, reference=None):
    """Devuelve una orden pendiente reciente SOLO si es del mismo pago
    (misma referencia). Antes bastaba el ID de jugador (público) o el correo y
    se devolvía el número de orden de otra persona."""
    ref = str(reference or '').strip()
    if not ref:
        return None
    cutoff = datetime.utcnow() - timedelta(hours=2)
    rows = (Order.query
            .filter(Order.package_id == package_id,
                    Order.payment_method == payment_method,
                    Order.status == 'pending',
                    Order.created_at >= cutoff)
            .order_by(Order.id.desc()).limit(20).all())
    for order in rows:
        if same_bank_reference(order.payment_reference or '', ref):
            return order
    return None


def resolve_discount_code(code):
    normalized_code = (code or '').strip().upper()
    if not normalized_code:
        return None, None

    discount = Discount.query.filter_by(code=normalized_code, is_active=True).first()
    affiliate = Affiliate.query.filter_by(code=normalized_code, is_active=True).first()
    return discount, affiliate


def _code_already_used_by_player(discount_id=None, affiliate_id=None, player_id=None, email=None):
    """True si este ID de jugador (o este correo, para wallet/tarjetas) ya
    tiene una orden pendiente/aprobada/completada con este código de
    descuento o de afiliado — para los códigos marcados 'un uso por ID',
    pensados para regalar solo a usuarios nuevos."""
    if not discount_id and not affiliate_id:
        return False

    identity_filters = []
    player_id = (player_id or '').strip()
    email = (email or '').strip()
    if player_id:
        identity_filters.append(Order.player_id == player_id)
    if email:
        identity_filters.append(Order.email == email)
    if not identity_filters:
        return False

    query = Order.query.filter(Order.status.in_(['pending', 'approved', 'completed']))
    if discount_id:
        query = query.filter(Order.discount_id == discount_id)
    else:
        query = query.filter(Order.affiliate_id == affiliate_id)
    query = query.filter(or_(*identity_filters))
    return db.session.query(query.exists()).scalar()


def get_checkout_discount_result(code, package_price, player_id=None, email=None):
    discount, affiliate = resolve_discount_code(code)
    original_amount = float(package_price or 0)

    result = {
        'discount': None,
        'affiliate': None,
        'discount_amount': 0.0,
        'error': '',
    }

    if not code:
        return result

    if discount:
        if not discount.is_valid_for_amount(package_price):
            result['error'] = 'Este código de descuento ya no está disponible, expiró o no aplica para este monto.'
            return result

        if discount.one_per_player and _code_already_used_by_player(
            discount_id=discount.id, player_id=player_id, email=email
        ):
            result['error'] = 'Este código ya fue usado con este ID. Solo se puede usar una vez por jugador.'
            return result

        result['discount'] = discount
        result['discount_amount'] = float(discount.calculate_discount(package_price))
        return result

    if affiliate:
        # El afiliado SÍ puede usar su propio código (decisión del dueño: da el mismo descuento que el código principal de la tienda). Antes se
        # rechazaba aquí por el correo, pero la pantalla ya había mostrado el descuento: el cliente pagaba el precio con descuento y la orden salía
        # por el precio lleno (pago incompleto). Lo que NO se hace es pagarle comisión por comprarse a sí mismo (ver process_affiliate_commission).
        rate = float(affiliate.client_discount_rate or 0)
        if rate <= 0:
            rate = float(affiliate.commission_rate or 0)
        if rate > 0:
            if affiliate.one_per_player and _code_already_used_by_player(
                affiliate_id=affiliate.id, player_id=player_id, email=email
            ):
                result['error'] = 'Este código ya fue usado con este ID. Solo se puede usar una vez por jugador.'
                return result

            raw_discount = original_amount * rate / 100.0
            discount_amount = round(raw_discount, 2)
            if raw_discount > 0 and discount_amount <= 0:
                discount_amount = 0.01
            if discount_amount > original_amount:
                discount_amount = round(original_amount, 2)
            result['affiliate'] = affiliate
            result['discount_amount'] = discount_amount
            return result

    result['error'] = 'Este código no es válido o ya no está activo.'
    return result


def order_matches_checkout_attempt(order, package, payment_method, payment_reference, checkout_data, is_wallet=False):
    if not order or not package:
        return False

    expected_method = (payment_method or '').strip().lower()
    actual_method = (order.payment_method or '').strip().lower()
    if expected_method != actual_method:
        return False

    if int(order.package_id or 0) != int(package.id):
        return False

    expected_reference = normalize_reference_key(payment_reference)
    actual_reference = normalize_reference_key(order.payment_reference)
    if expected_reference and actual_reference != expected_reference:
        return False

    expected_player_id = '' if is_wallet else (checkout_data.get('player_id') or '').strip()
    actual_player_id = (order.player_id or '').strip()
    if expected_player_id != actual_player_id:
        return False

    expected_email = ((checkout_data.get('player_id') if is_wallet else checkout_data.get('email')) or '').strip().lower()
    actual_email = (order.email or '').strip().lower()
    if expected_email != actual_email:
        return False

    expected_zone_id = ''
    if not is_wallet and package.game and package.game.requires_zone_id:
        expected_zone_id = (checkout_data.get('zone_id') or '').strip()

    actual_zone_id = (order.zone_id or '').strip()
    if expected_zone_id != actual_zone_id:
        return False

    return True


def get_package_checkout_price(package, payment_method_config):
    if not package:
        return 0.0

    if payment_method_config and (payment_method_config.account_currency or '').strip().lower() == 'usd':
        usd_price = getattr(package, 'usd_price', None)
        if usd_price is not None:
            return float(usd_price)

    return float(package.price or 0)


def get_package_bs_fixed_price(package):
    """Precio exclusivo en Bs del paquete (bypasea la tasa USD/Bs), o None
    si el paquete no tiene uno configurado."""
    if not package:
        return None
    bs_price = getattr(package, 'bs_price', None)
    if bs_price is None:
        return None
    try:
        value = float(bs_price)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def apply_package_bs_fixed_price(bs_fixed_price, original_amount, discount_amount):
    """Aplica al precio fijo en Bs del paquete el mismo % de descuento que
    ya se calculó en el dominio USD (original_amount/discount_amount), y
    redondea al entero de Bs que espera Pabilo. Devuelve (bs_original,
    bs_discount, bs_final), los tres ya normalizados."""
    discount_ratio = 0.0
    if original_amount and original_amount > 0:
        discount_ratio = max(min(discount_amount / original_amount, 1.0), 0.0)

    bs_discount = round(bs_fixed_price * discount_ratio, 2)
    bs_final = max(bs_fixed_price - bs_discount, 0.0)
    return (
        _normalize_bs_checkout_amount(bs_fixed_price),
        _normalize_bs_checkout_amount(bs_discount),
        _normalize_bs_checkout_amount(bs_final),
    )


def get_game_bs_rate(game, fallback_rate=0.0):
    if not game:
        return float(fallback_rate or 0.0)
    return game.get_bs_rate(fallback_rate)


def compute_checkout_quote(package, game, method, usd_rate, discount_code, player_id=None, email=None, binance_auto=False):
    """Lo que el cliente tiene que pagar por este paquete, ahora mismo.

    Es el mismo cálculo que hacía la vista JSON del checkout; se sacó a una
    función para poder compararlo con lo que el navegador mostró (ver
    stage=init): una pestaña abierta hace días calcula el total con la
    tasa y los precios de cuando se abrió, y hasta ahora el servidor no
    se enteraba.
    """
    display_currency = 'bs'
    if binance_auto:
        # Binance auto se muestra y cobra en USDT.
        display_currency = 'usd'
    elif method and (method.account_currency or '').lower() == 'usd':
        display_currency = 'usd'

    package_checkout_price = get_package_checkout_price(package, method)
    package_bs_rate = get_game_bs_rate(game, usd_rate)
    original_amount = float(package_checkout_price)

    discount_result = get_checkout_discount_result(
        discount_code, package_checkout_price, player_id=player_id, email=email,
    )
    discount_amount = discount_result['discount_amount']
    final_amount = max(original_amount - discount_amount, 0.0)

    bs_fixed_price = get_package_bs_fixed_price(package) if display_currency == 'bs' else None

    if display_currency == 'usd':
        display_amount = final_amount
        original_display = original_amount
        discount_display = discount_amount
    elif bs_fixed_price is not None:
        # El paquete tiene precio exclusivo en Bs: no se multiplica por la
        # tasa, se cobra ese monto fijo (con el mismo % de descuento).
        original_display, discount_display, display_amount = apply_package_bs_fixed_price(
            bs_fixed_price, original_amount, discount_amount,
        )
    elif method and not bool(method.uses_rate):
        display_amount = _normalize_bs_checkout_amount(final_amount)
        original_display = _normalize_bs_checkout_amount(original_amount)
        discount_display = _normalize_bs_checkout_amount(discount_amount)
    else:
        # Mantener consistente el monto mostrado con el monto que se guarda en la orden
        # para evitar discrepancias al verificar en Pabilo.
        display_amount = _normalize_bs_checkout_amount(final_amount * package_bs_rate)
        original_display = _normalize_bs_checkout_amount(original_amount * package_bs_rate)
        discount_display = _normalize_bs_checkout_amount(discount_amount * package_bs_rate)

    return {
        'display_currency': display_currency,
        'display_amount': display_amount,
        'original_display': original_display,
        'discount_display': discount_display,
        'final_amount': final_amount,
        'original_amount': original_amount,
        'discount_amount': discount_amount,
        'discount_result': discount_result,
    }


def _parse_seen_amount(raw):
    try:
        value = float(str(raw or '').replace(',', '.').strip())
    except (TypeError, ValueError):
        return None
    if value != value or value < 0:   # NaN o negativo
        return None
    return value


def _format_quote_amount(amount, currency):
    if currency == 'usd':
        return '$' + format(float(amount), '.2f')
    return 'Bs ' + format(int(round(float(amount))), ',').replace(',', '.')


# Diferencia relativa a partir de la cual el monto visto se considera de
# otra tasa. El redondeo del descuento de afiliado a centavos produce
# diferencias de 0,2-0,5 %; un cambio de tasa real es de 1 % o más.
STALE_AMOUNT_RATIO = 0.01


def seen_amount_is_stale(seen_amount, seen_currency, seen_usd, quote):
    """True si lo que mostró el navegador viene de otra tasa/precio.

    Compara en la moneda que vio el cliente; si esa no coincide con la del
    servidor (p. ej. Binance auto en USDT), compara el total en USD.
    """
    if seen_amount is not None and seen_currency == quote['display_currency']:
        actual = float(quote['display_amount'])
        if actual <= 0:
            return False
        return abs(seen_amount - actual) / actual > STALE_AMOUNT_RATIO
    if seen_usd is not None:
        actual = float(quote['final_amount'])
        if actual <= 0:
            return False
        return abs(seen_usd - actual) / actual > STALE_AMOUNT_RATIO
    return False


def _get_active_session_affiliate_code():
    code = (session.get('affiliate_code', '') or '').strip().upper()
    if not code:
        return ''

    affiliate = Affiliate.query.filter_by(code=code, is_active=True).first()
    if affiliate:
        return affiliate.code

    session.pop('affiliate_code', None)
    return ''


@checkout_bp.route('/checkout/<int:package_id>', methods=['GET', 'POST'])
def checkout(package_id):
    package = Package.query.filter_by(id=package_id, is_active=True).first_or_404()
    game = package.game
    # "is_wallet" = el dato del cliente es un correo de Wallet y se guarda en el campo "correo" de la orden (como Zinli desde siempre).
    # Un producto de Wallet con tipo ID, usuario o teléfono guarda su dato en "dato de la cuenta", como los juegos.
    is_wallet = stores_in_email(game)

    aff_from_query = (request.args.get('aff') or request.args.get('affiliate_code') or '').strip()
    if aff_from_query:
        aff_match = Affiliate.query.filter_by(code=aff_from_query, is_active=True).first()
        if aff_match:
            session['affiliate_code'] = aff_match.code

    usd_rate_setting = Setting.query.filter_by(key='usd_rate_bs').first()
    usd_rate = float(usd_rate_setting.value) if usd_rate_setting else 0.0

    checkout_data = session.get('checkout_data') or {}
    checkout_confirm_tokens = session.get('checkout_confirm_tokens') or {}
    pkg_key = str(package_id)

    # Cambio automático de método desde la pantalla de pago (cuando la IA detecta
    # que el comprobante no corresponde al método elegido).
    method_override = (request.args.get('payment_method') or '').strip().lower()
    if request.method == 'GET' and method_override:
        override_method = PaymentMethod.query.filter_by(code=method_override, is_active=True).first()
        current_method_code = (
            ((checkout_data.get(pkg_key) or {}).get('payment_method') or session.get('last_payment_method') or '')
            .strip().lower()
        )
        if override_method and override_method.code.lower() != current_method_code:
            entry = dict(checkout_data.get(pkg_key) or {})
            entry['payment_method'] = override_method.code
            checkout_data[pkg_key] = entry
            session['checkout_data'] = checkout_data
            session['last_payment_method'] = override_method.code
            flash(
                f'Cambiamos automáticamente tu método de pago a {override_method.name} '
                'porque el comprobante corresponde a ese método.',
                'warning',
            )
            return redirect(url_for('checkout_bp.checkout', package_id=package_id))

    # El código se guarda por paquete en checkout_data cuando vienes desde index
    affiliate_code = ((checkout_data.get(pkg_key) or {}).get('affiliate_code') or '').strip()
    if not affiliate_code:
        affiliate_code = _get_active_session_affiliate_code()

    # El index integrado envía stage=init por fetch y espera JSON en vez de
    # los redirects/flashes clásicos (que quedan como fallback sin JS).
    wants_json = (
        request.args.get('format') == 'json'
        or request.form.get('ajax') == '1'
    )

    def _init_error(message):
        if wants_json:
            return jsonify({'ok': False, 'message': message}), 400
        flash(message, 'danger')
        return redirect(url_for('main_bp.index'))

    # La vitrina ya pinta en gris los paquetes agotados, pero hasta aquí eso
    # era solo cosmético: entrando directo a /checkout/<id>, o con una
    # pestaña abierta desde antes de que se acabara el stock, la compra se
    # aceptaba igual y la orden quedaba trabada sin códigos que entregar.
    block_reason = get_purchase_block_reason(package)
    if block_reason:
        return _init_error(block_reason)

    if request.method == 'POST':
        stage = request.form.get('stage', '').strip()

        # Paso 1: viene desde index y solo guarda datos en sesión
        if stage != 'confirm':
            if active_order_block(client_ip()):
                return _init_error(
                    'Por seguridad, esta conexión no puede crear órdenes nuevas por ahora. '
                    'Puedes entrar a la web y hablar con soporte si crees que es un error.'
                )
            player_id = request.form.get('player_id', '').strip()
            player_nickname = request.form.get('player_nickname', '').strip()
            zone_id = request.form.get('zone_id', '').strip()[:30]
            # Un correo y un teléfono nunca llevan comillas, < > ni espacios raros: se limpian al entrar (el admin ve estos datos).
            email = re.sub(r'[\s<>"\'`\\,;]', '', request.form.get('email', ''))[:120]
            phone = re.sub(r'[^0-9+\-\s().]', '', request.form.get('phone', '')).strip()[:30]
            payment_method = request.form.get('payment_method', '').strip()

            if email:
                _email_problem = email_domain_problem(email)
                if _email_problem:
                    return _init_error(_email_problem)
            if player_id and _get_game_player_input_type(game) == 'email':
                _email_problem = email_domain_problem(player_id)
                if _email_problem:
                    return _init_error(_email_problem)
            aff_code = request.form.get('affiliate_code', '').strip()
            if not aff_code:
                aff_code = _get_active_session_affiliate_code()

            if not payment_method:
                return _init_error('Debes seleccionar un método de pago.')

            # ¿El total que el cliente tiene delante es el de hoy? Las pestañas
            # que llevan días abiertas calculan los Bs con la tasa de cuando se
            # abrieron (se vieron compras con tasa 920-930 cuando la real era
            # 945), y el vigía de aquellas versiones nunca las recarga porque
            # tienen el ID escrito o un paquete elegido. La única forma de
            # avisarles es aquí, antes de que paguen. Solo se frena cuando la
            # diferencia es de tasa de verdad (más de 1 %): las diferencias de
            # redondeo del descuento (0,2-0,5 %) siguen pasando.
            seen_amount = _parse_seen_amount(request.form.get('seen_amount'))
            seen_usd = _parse_seen_amount(request.form.get('seen_usd'))
            stale_reason = ''
            new_label = ''
            if wants_json and seen_amount is None and seen_usd is None and not request.form.get('client_version'):
                # El index de antes del 3-sep no manda ni el monto visto ni su
                # versión: esa pestaña lleva días abierta sí o sí.
                stale_reason = 'sin monto visto (index anterior al 3-sep)'
            elif seen_amount is not None or seen_usd is not None:
                try:
                    seen_currency = (request.form.get('seen_currency') or 'bs').strip().lower()
                    init_method = PaymentMethod.query.filter_by(code=payment_method.lower()).first()
                    init_binance_auto = (
                        payment_method.lower() == 'binance'
                        and is_binance_auto_enabled(current_app._get_current_object())
                    )
                    quote = compute_checkout_quote(
                        package, game, init_method, usd_rate,
                        ((aff_code or '').strip()).upper(),
                        player_id=player_id if not is_wallet else None,
                        email=player_id if is_wallet else email,
                        binance_auto=init_binance_auto,
                    )
                    if seen_amount_is_stale(seen_amount, seen_currency, seen_usd, quote):
                        new_label = _format_quote_amount(quote['display_amount'], quote['display_currency'])
                        stale_reason = (
                            'visto=%s %s usd_visto=%s actual=%s %s usd_actual=%.2f codigo=%r' % (
                                seen_amount, seen_currency, seen_usd,
                                quote['display_amount'], quote['display_currency'],
                                quote['final_amount'], (aff_code or ''),
                            )
                        )
                except Exception:
                    current_app.logger.exception('[checkout] no se pudo comparar el precio visto')

            stale_note = ''
            if stale_reason:
                # No se frena: el cliente ya pagó cuando llega aquí (los datos
                # de pago se muestran antes de tocar el servidor). La orden se
                # crea con el precio actual y el admin ve en la nota lo que el
                # cliente tenía en pantalla, para decidir con el comprobante.
                current_app.logger.warning(
                    '[checkout] pagina vieja: paquete=%s metodo=%s %s ua=%s',
                    package.id, payment_method, stale_reason, (request.user_agent.string or '')[:80],
                )
                if new_label and seen_amount is not None:
                    seen_label = _format_quote_amount(seen_amount, seen_currency)
                    stale_note = (
                        'Pestaña vieja: el cliente veía ' + seen_label
                        + ' y el precio actual era ' + new_label + '. Revisar el monto del comprobante.'
                    )
                else:
                    stale_note = 'Pestaña anterior al 3-sep: el monto que vio el cliente no se conoce. Revisar el comprobante.'

            category_slug = (game.category.slug if game.category else '').lower()
            tarjetas_without_id = category_slug == 'tarjetas'
            _verification_unavailable = False

            if not tarjetas_without_id:
                player_id = _normalize_game_player_id(game, player_id)
                _field_problem = validate_value(_get_game_player_input_type(game), player_id)
                if _field_problem:
                    return _init_error(_field_problem)

            if is_wallet:
                if not player_id:
                    return _init_error('Debes ingresar tu correo electrónico.')
            elif tarjetas_without_id:
                if not email:
                    return _init_error('Debes ingresar el correo de entrega para esta tarjeta o gift card.')
            elif not tarjetas_without_id:
                if not player_id:
                    return _init_error(f'{game.player_label} es obligatorio.')
                # La zona es obligatoria en los juegos que la piden (Zone ID / Servidor): sin ella el proveedor no puede recargar y la orden se queda trabada.
                zone_id = clean_zone(game, zone_id)
                if game.requires_zone_id and not zone_id:
                    return _init_error(f'Debes ingresar tu {(game.zone_id_label or "").strip() or "Zone ID"}: sin ese dato no se puede hacer la recarga.')
                # Mobile Legends: la zona son solo números, máximo 4 (los que salen al lado del ID, entre paréntesis).
                _zone_problem = zone_problem(game, zone_id)
                if _zone_problem:
                    return _init_error(_zone_problem)
                # Solo se recarga a IDs verificados en los juegos con verificador. El nick
                # del formulario no cuenta como prueba: se confirma aquí, en el servidor.
                # Si el verificador está caído (`error`), NO se bloquea la compra: la
                # orden se crea y queda anotada para que el admin revise el ID. Solo se
                # rechaza cuando el verificador respondió que ese ID no existe.
                from .verify import require_verified_player, VERIFIED_PLAYER_ERRORS
                _ver_estado, _ver_nick = require_verified_player(game.id, player_id)
                if _ver_estado == 'not_found':
                    return _init_error(VERIFIED_PLAYER_ERRORS['not_found'])
                _verification_unavailable = _ver_estado == 'error'
                if _ver_estado == 'ok':
                    player_nickname = _ver_nick
                elif _verification_unavailable:
                    # Sin verificación no se guarda un nick que no se pudo
                    # confirmar para ESTE ID (podría ser el de otro jugador).
                    player_nickname = ''

            checkout_data[pkg_key] = {
                'player_id': player_id,
                'player_nickname': player_nickname,
                'zone_id': zone_id,
                'email': email,
                'phone': phone,
                'payment_method': payment_method,
                'affiliate_code': aff_code,
                'stale_note': stale_note,
                'verification_unavailable': _verification_unavailable,
            }

            identity_meta = extract_customer_identifier_for_game(game, player_id=player_id, email=email)
            identifier_value = (identity_meta.get('identifier') or '').strip()
            if identifier_value and current_user.__class__.__name__ != 'AdminUser':
                scoped_user = get_or_create_scoped_customer(
                    scope_key=identity_meta['scope_key'],
                    scope_label=identity_meta['scope_label'],
                    raw_identifier=identifier_value,
                    account_kind=identity_meta['account_kind'],
                    contact_email=email,
                    phone=phone,
                )
                if scoped_user:
                    attach_matching_orders_to_customer(scoped_user, game.id, identifier_value, identity_meta['account_kind'])
                    # Una CUENTA registrada conserva su sesión (si no, comprar la sacaría de su perfil): la orden queda
                    # a nombre del cliente de ese ID y la cuenta la ve cuando enlaza el ID.
                    if not is_account_user(current_user):
                        if current_user.is_authenticated and current_user.__class__.__name__ == 'User' and current_user.id != scoped_user.id:
                            logout_user()
                        login_user(scoped_user)

            session['checkout_data'] = checkout_data
            session['last_payment_method'] = payment_method
            if wants_json:
                return jsonify({'ok': True})
            return redirect(url_for('checkout_bp.checkout', package_id=package_id))

        # Paso 2: confirmación (solo capture) -> crea la orden
        # Desde el chat de soporte (ajax=1) este paso responde en JSON; en la tienda
        # sigue igual que siempre: mensaje y vuelta a la pantalla de pago / de la orden.
        confirm_warnings = []

        def _confirm_fail(message, category='danger', code=''):
            if wants_json:
                return jsonify({'ok': False, 'message': message, 'code': code}), 400
            flash(message, category)
            return redirect(url_for('checkout_bp.checkout', package_id=package_id))

        def _confirm_ok(order_number, message='', category='info'):
            if wants_json:
                return jsonify({
                    'ok': True,
                    'order_number': order_number,
                    'order_url': url_for('checkout_bp.order_status', order_number=order_number),
                    'message': message,
                    'warnings': confirm_warnings,
                })
            if message:
                flash(message, category)
            return redirect(url_for('checkout_bp.order_status', order_number=order_number))

        submitted_confirm_token = (request.form.get('confirm_token') or '').strip()
        expected_confirm_token = (checkout_confirm_tokens.get(pkg_key) or '').strip()
        if not submitted_confirm_token or not expected_confirm_token or submitted_confirm_token != expected_confirm_token:
            return _confirm_fail('La confirmación de pago expiró o ya fue usada. Recarga la página e intenta de nuevo.', code='token_expired')

        # Un reintento de una orden que YA se creó con esta misma confirmación (doble toque, red lenta) no gasta cupo:
        # más abajo simplemente se le devuelve esa orden.
        _order_ip = client_ip()
        _existing_order = Order.query.filter_by(idempotency_key=submitted_confirm_token).first()
        _already_created = _existing_order is not None
        if _already_created:
            # Repetición de una confirmación ya usada: se resuelve AQUÍ, sin guardar el comprobante nuevo ni llamar a la IA de lectura
            # (antes eso corría en cada repetición y, como estas repeticiones no gastan cupo, se podían usar para llenar el disco y gastar
            # la cuota de la IA sin límite).
            _early_data = checkout_data.get(pkg_key) or {}
            _early_method = (_early_data.get('payment_method') or '').strip()
            if _early_method:
                _early_reference = (request.form.get('payment_reference') or '').strip()
                if _early_method.lower() == 'binance' and is_binance_auto_enabled(current_app._get_current_object()):
                    _early_reference = ((session.get('binance_codes') or {}).get(pkg_key) or _early_reference).strip().upper()
                if order_matches_checkout_attempt(
                    _existing_order, package, _early_method, _early_reference, _early_data, is_wallet=is_wallet,
                ):
                    remember_own_order(_existing_order.order_number)
                    return _confirm_ok(_existing_order.order_number)
                checkout_confirm_tokens.pop(pkg_key, None)
                session['checkout_confirm_tokens'] = checkout_confirm_tokens
                return _confirm_fail('La confirmación anterior ya fue usada para otra orden. Recarga la página y confirma nuevamente para generar una orden nueva.', 'warning')
        if not _already_created and active_order_block(_order_ip):
            return _confirm_fail(
                'Por seguridad, esta conexión no puede crear órdenes nuevas por ahora. '
                'Puedes entrar a la web y hablar con soporte si crees que es un error.',
                'warning', code='ip_blocked',
            )

        data = checkout_data.get(pkg_key) or {}
        payment_method = (data.get('payment_method') or '').strip()
        if not payment_method:
            if wants_json:
                return _confirm_fail('Tu sesión expiró. Por favor repite el proceso desde la tienda.', code='session_expired')
            flash('Tu sesión expiró. Por favor repite el proceso desde la tienda.', 'danger')
            return redirect(url_for('main_bp.index'))

        _email_problem = email_domain_problem((data.get('email') or '').strip())
        if _email_problem:
            return _confirm_fail(_email_problem, 'danger', code='email_domain')
        if _get_game_player_input_type(game) == 'email':
            _email_problem = email_domain_problem((data.get('player_id') or '').strip())
            if _email_problem:
                return _confirm_fail(_email_problem, 'danger', code='email_domain')
        # La zona también se exige al confirmar: un paso 1 hecho antes de esta regla (pestaña vieja) no puede crear una orden sin zona.
        if not is_wallet and game.requires_zone_id and (data.get('player_id') or '').strip() and not (data.get('zone_id') or '').strip():
            return _confirm_fail(
                f'Debes ingresar tu {(game.zone_id_label or "").strip() or "Zone ID"}: sin ese dato no se puede hacer la recarga. Vuelve a la tienda y complétalo.',
                code='zone_required',
            )
        # Y el formato (Mobile Legends: solo números, máximo 4), por si el paso 1 se hizo antes de esta regla.
        if not is_wallet and (data.get('player_id') or '').strip():
            _zone_problem = zone_problem(game, (data.get('zone_id') or '').strip())
            if _zone_problem:
                return _confirm_fail(_zone_problem + ' Vuelve a la tienda y corrígela.', code='zone_required')
        # Segunda barrera antes de crear la orden (usa la caché del paso 1, no
        # reconsulta). Si en el paso 1 ya se vio que el verificador estaba
        # caído, no se le hace esperar otra vez: la orden se crea y se anota
        # para revisión. Solo se rechaza un ID que el verificador dio como
        # inexistente.
        _verification_unavailable = bool(data.get('verification_unavailable'))
        if not is_wallet and (data.get('player_id') or '').strip() and not _verification_unavailable:
            from .verify import require_verified_player, VERIFIED_PLAYER_ERRORS
            _ver_estado, _ver_nick = require_verified_player(game.id, data.get('player_id'))
            if _ver_estado == 'not_found':
                return _confirm_fail(VERIFIED_PLAYER_ERRORS['not_found'], 'danger')
            if _ver_estado == 'ok':
                data['player_nickname'] = _ver_nick
            elif _ver_estado == 'error':
                _verification_unavailable = True
        if _verification_unavailable:
            data['player_nickname'] = ''

        # Tope de creación: se cuenta aquí, después de validar correo, zona e ID
        # (así un cliente que corrige un dato no gasta cupo) y antes de guardar
        # el comprobante, para que un flood no llene el disco.
        if not check_rate_limit(f'order_create:{_order_ip}', ORDERS_PER_IP_PER_MINUTE, 60):
            return _confirm_fail(
                'Demasiadas órdenes seguidas desde tu conexión. Espera un momento e inténtalo de nuevo.',
                'warning', code='rate_limited',
            )
        if not check_rate_limit(f'order_create_h:{_order_ip}', ORDERS_PER_IP_PER_HOUR, 3600):
            return _confirm_fail(
                'Llegaste al máximo de órdenes por hora desde tu conexión. Espera un rato e inténtalo de nuevo.',
                'warning', code='rate_limited',
            )

        method_config = PaymentMethod.query.filter_by(code=payment_method.lower()).first()
        uses_payer_identity_verification = payment_method_uses_payer_identity_verification(method_config)

        # ── Detect Binance Pay auto-verification flow ──────────────────────────
        _binance_auto = (
            payment_method.lower() == 'binance'
            and is_binance_auto_enabled(current_app._get_current_object())
        )

        capture_path = None
        payer_dni_type = None
        payer_dni_number = None
        payer_phone = None
        manual_payment_reference = ''
        if _binance_auto:
            # For Binance auto, capture is not required.
            # The payment_reference is the 6-char code stored in the session.
            binance_codes = session.get('binance_codes') or {}
            payment_reference_input = (
                binance_codes.get(pkg_key)
                or (request.form.get('payment_reference') or '').strip().upper()
            )
            if not payment_reference_input or not is_binance_auto_reference(payment_reference_input):
                return _confirm_fail('Código Binance inválido. Por favor recarga la página e intenta de nuevo.', 'danger')

            # El comprobante es opcional en Binance, pero si el cliente lo
            # adjunta se guarda igual: sirve de respaldo para que el admin
            # pueda revisar el pago a mano cuando el cliente olvida escribir
            # el código en la nota del beneficiario.
            capture_file = request.files.get('payment_capture')
            if capture_file and capture_file.filename and is_allowed_capture_file(capture_file.filename):
                capture_path = save_capture(capture_file)
        else:
            capture_file = request.files.get('payment_capture')
            if not capture_file or not capture_file.filename:
                return _confirm_fail('Debes adjuntar el comprobante de pago antes de confirmar la orden.', 'danger')

            if not is_allowed_capture_file(capture_file.filename):
                return _confirm_fail('El comprobante debe ser una imagen valida (png, jpg, jpeg, gif o webp).', 'danger')

            capture_path = save_capture(capture_file)
            if not capture_path:
                return _confirm_fail('Hubo un problema al subir el comprobante. Intenta nuevamente.', 'danger')

            if uses_payer_identity_verification:
                payer_dni_type = (request.form.get('payer_dni_type') or 'V').strip().upper()[:2]
                if payer_dni_type not in {'V', 'E', 'J', 'G', 'P'}:
                    payer_dni_type = 'V'
                payer_dni_number = _digits_only(request.form.get('payer_dni_number') or '')[:20]
                payer_phone = _normalize_payer_phone(request.form.get('payer_phone') or '')
                manual_payment_reference = (request.form.get('payment_reference') or '').strip()

                if len(payer_phone) < 10:
                    return _confirm_fail('Debes ingresar el telefono del cliente para validar el pago.', 'danger')

                if not payer_dni_number:
                    return _confirm_fail('Debes ingresar la cedula del cliente para validar el pago.', 'danger')

                payment_reference_input = manual_payment_reference
            else:
                payment_reference_input = (request.form.get('payment_reference') or '').strip()
                if not payment_reference_input:
                    return _confirm_fail(
                        'Debes ingresar la referencia del pago. Sin la referencia no se puede verificar la orden.',
                        'danger',
                    )

        ai_extracted_reference = ''
        extraction_result = {}
        if capture_path:
            extraction_result = extract_reference_from_saved_capture(capture_path)
            if not _binance_auto:
                ai_extracted_reference = str(extraction_result.get('reference') or '').strip()[:255]
                if not ai_extracted_reference:
                    ai_extracted_reference = str(request.form.get('ai_extracted_reference') or '').strip()[:255]

        # Si la IA esta SEGURA de que la foto no es un comprobante (selfie,
        # paisaje, captura de juego...), no se crea la orden. Si tiene duda,
        # se acepta como siempre para no bloquear comprobantes reales.
        if extraction_is_clear_not_receipt(extraction_result):
            if capture_path:
                try:
                    os.remove(os.path.join(current_app.config['UPLOAD_FOLDER'], capture_path))
                except OSError:
                    pass
            return _confirm_fail(
                not_receipt_message(extraction_result),
                'danger', code='not_receipt',
            )

        # Si la IA reconocio con claridad que el comprobante es de otro metodo
        # (por ejemplo Binance vs Pago Movil/Bancamiga), no se crea la orden con
        # el metodo equivocado. Si hay un metodo activo que corresponde, se deja
        # seleccionado para que el cliente solo vuelva a subir el comprobante.
        receipt_mismatch = evaluate_receipt_method_mismatch(method_config, extraction_result) if extraction_result else None
        if receipt_mismatch:
            target_code = (receipt_mismatch.get('suggested_method_code') or '').strip()
            target_method = PaymentMethod.query.filter_by(code=target_code, is_active=True).first() if target_code else None
            if capture_path:
                try:
                    os.remove(os.path.join(current_app.config['UPLOAD_FOLDER'], capture_path))
                except OSError:
                    pass
            if target_method and target_method.code.lower() != payment_method.lower():
                entry = dict(checkout_data.get(pkg_key) or {})
                entry['payment_method'] = target_method.code
                checkout_data[pkg_key] = entry
                session['checkout_data'] = checkout_data
                session['last_payment_method'] = target_method.code
                checkout_confirm_tokens.pop(pkg_key, None)
                session['checkout_confirm_tokens'] = checkout_confirm_tokens
                return _confirm_fail(
                    receipt_mismatch.get('message') or f'Cambiamos tu metodo de pago a {target_method.name}.',
                    'warning', code='method_switched',
                )
            return _confirm_fail(
                receipt_mismatch.get('message') or 'El comprobante no corresponde al metodo de pago seleccionado.',
                'danger', code='method_mismatch',
            )

        # Dos envíos del MISMO pago a la vez (dos pestañas, un doble toque, o alguien probando) pasaban
        # los dos la revisión de "referencia repetida" antes de que cualquiera guardara su orden, y un solo
        # pago abría varias órdenes. Se atiende de uno en uno por referencia: el segundo espera a que el
        # primero termine y entonces ya ve su orden (misma llave -> la devuelve; otra llave -> "referencia
        # ya registrada"). El candado se suelta al terminar la petición; si algo falla, caduca solo.
        reference_lock_key = normalize_reference_key(payment_reference_input)
        if reference_lock_key:
            reference_lock = f'checkout_ref:{reference_lock_key}'[:100]
            reference_holder = uuid4().hex
            for _attempt in range(30):
                if acquire_lock(reference_lock, 30, reference_holder):
                    break
                time.sleep(0.15)
            else:
                return _confirm_fail(
                    'Tu pago se está registrando en este momento. Espera unos segundos y revisa tus notificaciones antes de intentar de nuevo.',
                    'warning', code='busy')

            @after_this_request
            def _release_reference_lock(response):
                release_lock(reference_lock, reference_holder)
                return response

        existing_by_token = Order.query.filter_by(idempotency_key=submitted_confirm_token).first()
        if existing_by_token:
            if order_matches_checkout_attempt(
                existing_by_token,
                package,
                payment_method,
                payment_reference_input,
                data,
                is_wallet=is_wallet,
            ):
                remember_own_order(existing_by_token.order_number)
                return _confirm_ok(existing_by_token.order_number)

            checkout_confirm_tokens.pop(pkg_key, None)
            session['checkout_confirm_tokens'] = checkout_confirm_tokens
            return _confirm_fail('La confirmación anterior ya fue usada para otra orden. Recarga la página y confirma nuevamente para generar una orden nueva.', 'warning')

        if not uses_payer_identity_verification:
            existing_ref = find_reference_conflict(
                reference=payment_reference_input,
                payment_method_code=payment_method,
                statuses=list(LIVE_PAYMENT_STATUSES),   # incluye las devueltas: ese pago ya se usó (y se le devolvió al cliente)
            )
            if existing_ref:
                return _confirm_fail('Esta referencia ya fue registrada en otra orden activa o ya aprobada. Verifica tu pago e intenta nuevamente.', code='reference_in_use')

        aff_code = (data.get('affiliate_code') or '').strip()
        if not aff_code:
            aff_code = _get_active_session_affiliate_code()
        affiliate = None
        player_id_value = (data.get('player_id') or '').strip()
        if _get_game_player_input_type(game) != 'none':
            player_id_value = _normalize_game_player_id(game, player_id_value)

        payment_reference = payment_reference_input[:255]
        payment_reference_last5 = normalize_reference_last5(payment_reference) if payment_reference else None

        # Asociar usuario si está autenticado y es un cliente (no admin)
        user_id = None
        customer_user = None
        if is_account_user(current_user):
            # La orden se guarda a nombre del cliente de ese ID (igual que si comprara sin cuenta), no de la cuenta.
            identity_meta = extract_customer_identifier_for_game(game, player_id=data.get('player_id') or '', email=data.get('email') or '')
            if (identity_meta.get('identifier') or '').strip():
                customer_user = get_or_create_scoped_customer(
                    scope_key=identity_meta['scope_key'],
                    scope_label=identity_meta['scope_label'],
                    raw_identifier=identity_meta['identifier'],
                    account_kind=identity_meta['account_kind'],
                    contact_email=(data.get('email') or '').strip(),
                    phone=(data.get('phone') or '').strip(),
                )
            user_id = customer_user.id if customer_user else None
        elif current_user.is_authenticated and current_user.__class__.__name__ == 'User':
            customer_user = current_user
            user_id = current_user.id

        customer_phone = (data.get('phone') or '').strip()
        if not customer_phone and customer_user:
            customer_phone = (customer_user.phone or '').strip()

        # Evita múltiples órdenes pendientes del mismo checkout.
        # Si ya existe una reciente con la misma identidad, se reutiliza.
        existing_pending = find_existing_pending_order(
            package_id=package.id,
            payment_method=payment_method,
            user_id=user_id,
            player_id=player_id_value if not is_wallet else None,
            email=player_id_value if is_wallet else (data.get('email') or '').strip(),
            reference=payment_reference_input,
        )
        if existing_pending:
            return _confirm_ok(existing_pending.order_number, 'Ya tienes una orden pendiente para esta compra. Te llevamos a su estado.', 'info')

        # Procesar descuento si hay código (descuento explícito o código de afiliado)
        discount_code = ((data.get('affiliate_code') or aff_code or '').strip()).upper()
        package_checkout_price = get_package_checkout_price(package, method_config)
        package_bs_rate = get_game_bs_rate(game, usd_rate)
        original_amount = float(package_checkout_price)
        discount_result = get_checkout_discount_result(
            discount_code, package_checkout_price,
            player_id=player_id_value if not is_wallet else None,
            email=player_id_value if is_wallet else (data.get('email') or '').strip(),
        )
        discount = discount_result['discount']
        affiliate = discount_result['affiliate']
        discount_amount = discount_result['discount_amount']

        # Un código que no aplica NO cancela la compra. Antes esto hacía
        # flash() + redirect al index y el cliente perdía la orden completa
        # después de haber pagado y copiado su referencia: bastaba con que
        # escribiera cualquier cosa en el campo de descuento (por ejemplo su
        # referencia) o que arrastrara un ?aff= viejo. Ahora el código se
        # descarta, se cobra el precio lleno y la orden sigue su curso.
        if discount_code and discount_result['error']:
            if pkg_key in checkout_data:
                checkout_data[pkg_key] = {
                    **checkout_data.get(pkg_key, {}),
                    'affiliate_code': '',
                }
                session['checkout_data'] = checkout_data
            session.pop('affiliate_code', None)
            aff_code = ''
            discount = None
            affiliate = None
            discount_amount = 0.0
            if wants_json:
                confirm_warnings.append(f"{discount_result['error']} Tu orden se registró sin descuento.")
            else:
                flash(f"{discount_result['error']} Tu orden se registró sin descuento.", 'warning')

        if discount:
            discount.used_count = int(discount.used_count or 0) + 1
        
        final_amount = max(original_amount - discount_amount, 0.0)

        payment_currency = 'usd'
        payment_amount = round(final_amount, 2)
        # Binance auto siempre se maneja en USD/USDT.
        if not _binance_auto and method_config and (method_config.account_currency or '').lower() == 'bs':
            payment_currency = 'bs'
            bs_fixed_price = get_package_bs_fixed_price(package)
            if bs_fixed_price is not None:
                _, _, payment_amount = apply_package_bs_fixed_price(
                    bs_fixed_price, original_amount, discount_amount,
                )
            elif bool(method_config.uses_rate):
                payment_amount = _normalize_bs_checkout_amount(final_amount * package_bs_rate)
            else:
                payment_amount = _normalize_bs_checkout_amount(final_amount)

        # Datos del comprobante para emparejar pagos de Mercantil en Bancamiga
        # cuando el banco cambia la referencia (solo método Bancamiga).
        _capture_meta_json = None
        if method_config is not None and getattr(method_config, 'bancamiga_verify', False) and extraction_result:
            _capture_meta_json = capture_meta_json(
                extraction_result,
                reference=ai_extracted_reference or payment_reference_input or '',
            )

        # Nota interna (el cliente no la ve): deja rastro de que el ID no se
        # pudo verificar cuando el verificador estaba caído, para que el admin
        # lo revise antes de entregar. Se suma a la nota de pestaña vieja.
        _order_notes = (data.get('stale_note') or '').strip()
        if _verification_unavailable:
            _verification_note = (
                'Verificación de ID no disponible al crear la orden '
                '(el verificador no respondió). Revisar el ID antes de entregar.'
            )
            _order_notes = f'{_order_notes}\n{_verification_note}'.strip() if _order_notes else _verification_note
        if _capture_meta_json:
            _mercantil_note = mercantil_capture_note(_capture_meta_json)
            if _mercantil_note:
                _order_notes = f'{_order_notes}\n{_mercantil_note}'.strip() if _order_notes else _mercantil_note

        order = Order(
            game_id=game.id,
            package_id=package.id,
            user_id=user_id,
            # La CUENTA que compró (con la sesión abierta), a cualquier ID que recargue: es su historial de compras y suma a su nivel.
            # `user_id` sigue siendo el cliente del ID: el historial del ID no depende de qué cuenta le recargó.
            account_user_id=current_user.id if is_account_user(current_user) else None,
            discount_id=discount.id if discount else None,
            player_id=player_id_value if not is_wallet else None,
            player_nickname=(data.get('player_nickname') or '').strip() or None,
            zone_id=(data.get('zone_id') or '').strip() if (not is_wallet and game.requires_zone_id) else None,
            email=player_id_value if is_wallet else (data.get('email') or '').strip(),
            phone=customer_phone or None,
            payment_method=payment_method,
            payment_reference=payment_reference,
            payment_reference_last5=payment_reference_last5 or None,
            ai_extracted_reference=ai_extracted_reference or None,
            payment_amount=payment_amount,
            payment_currency=payment_currency,
            capture_payment_meta=_capture_meta_json,
            payer_dni_type=payer_dni_type,
            payer_dni_number=payer_dni_number,
            payer_phone=payer_phone,
            amount=final_amount,
            original_amount=original_amount,
            discount_amount=discount_amount,
            payment_capture=capture_path,
            affiliate_code=aff_code or None,
            affiliate_id=affiliate.id if affiliate else None,
            idempotency_key=submitted_confirm_token,
            status='pending',
            notes=(_order_notes or None),
            client_ip=_order_ip or None,
            user_agent=((request.user_agent.string or '')[:512] or None),
        )
        db.session.add(order)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            existing_by_token = Order.query.filter_by(idempotency_key=submitted_confirm_token).first()
            if existing_by_token:
                if order_matches_checkout_attempt(
                    existing_by_token,
                    package,
                    payment_method,
                    payment_reference_input,
                    data,
                    is_wallet=is_wallet,
                ):
                    remember_own_order(existing_by_token.order_number)
                    return _confirm_ok(existing_by_token.order_number)

                checkout_confirm_tokens.pop(pkg_key, None)
                session['checkout_confirm_tokens'] = checkout_confirm_tokens
                return _confirm_fail('La confirmación anterior ya fue usada para otra orden. Recarga la página y confirma nuevamente para generar una orden nueva.', 'warning')
            return _confirm_fail('No se pudo confirmar la orden. Intenta nuevamente.', 'danger')

        try:
            notify_order_created(order, package, game)
        except Exception:
            pass

        if _binance_auto:
            # Launch a dedicated per-order verification thread.
            # The Binance API is only called from THIS point, never at startup.
            _app = current_app._get_current_object()
            start_order_verification(order, _app)
            # Remove the used code from session so a fresh one is generated next time.
            binance_codes = session.get('binance_codes') or {}
            binance_codes.pop(pkg_key, None)
            session['binance_codes'] = binance_codes
        elif order_supports_background_payment_verification(order):
            # Chequeo inmediato (Pabilo/Bancamiga): si el cliente cierra la
            # página o compra desde el chat, no hay que esperar el tick del
            # scheduler. El hilo espera 1 s para no frenar el redirect.
            _start_immediate_payment_check(order.id, current_app._get_current_object())
        # No se llama a auto_verify_and_process_order aquí de forma síncrona
        # a propósito: cuando Pabilo confirma el pago casi al instante, la
        # verificación + recarga terminaban completándose ANTES del
        # redirect, así que el cliente llegaba a la pestaña de estado con
        # la orden ya en 'completed' y nunca veía la animación de pasos
        # (buscando pago / confirmado / validando / conectando / entregado)
        # — solo un salto directo a "completada". Ahora el primer chequeo va
        # en un hilo a 1 s y el JS de la página también pregunta a 1 s; el
        # scheduler en segundo plano (utils/order_scheduler.py) sigue como
        # respaldo aunque el cliente cierre la pestaña.

        checkout_data.pop(pkg_key, None)
        session['checkout_data'] = checkout_data
        checkout_confirm_tokens.pop(pkg_key, None)
        session['checkout_confirm_tokens'] = checkout_confirm_tokens
        session.pop('affiliate_code', None)
        remember_own_order(order.order_number)
        return _confirm_ok(order.order_number)

    db_methods = PaymentMethod.query.filter_by(is_active=True).order_by(PaymentMethod.sort_order).all()
    if db_methods:
        payment_methods = [(m.code, m.name) for m in db_methods]
    else:
        payment_methods = PAYMENT_METHODS

    selected_method_code = ((checkout_data.get(pkg_key) or {}).get('payment_method') or '').strip().lower()
    if not selected_method_code:
        selected_method_code = (session.get('last_payment_method') or '').strip().lower()
    selected_method = None
    if selected_method_code:
        selected_method = PaymentMethod.query.filter_by(code=selected_method_code).first()

    checkout_payment_video = {
        'enabled': False,
        'title': '',
        'message': '',
        'cta': '',
        'file': '',
    }
    if selected_method_code:
        configured_method_setting = Setting.query.filter_by(key='checkout_payment_video_method').first()
        configured_method_code = (configured_method_setting.value if configured_method_setting else '').strip().lower()
        if configured_method_code and configured_method_code == selected_method_code:
            video_file_setting = Setting.query.filter_by(key='checkout_payment_video_file').first()
            video_file_value = (video_file_setting.value if video_file_setting else '').strip()
            if video_file_value:
                title_setting = Setting.query.filter_by(key='checkout_payment_video_title').first()
                message_setting = Setting.query.filter_by(key='checkout_payment_video_message').first()
                cta_setting = Setting.query.filter_by(key='checkout_payment_video_cta').first()
                checkout_payment_video = {
                    'enabled': True,
                    'title': (title_setting.value if title_setting and title_setting.value else 'Mira cómo pagar con este método'),
                    'message': (message_setting.value if message_setting and message_setting.value else 'Reproduce este video corto antes de continuar para evitar errores al pagar.'),
                    'cta': (cta_setting.value if cta_setting and cta_setting.value else 'Entendido, continuar'),
                    'file': video_file_value,
                }

    # El video propio del método de pago tiene prioridad sobre el global
    if selected_method and (selected_method.tutorial_video or '').strip():
        checkout_payment_video = {
            'enabled': True,
            'title': f'Cómo pagar con {selected_method.name}',
            'message': checkout_payment_video.get('message') or 'Reproduce este video corto antes de continuar para evitar errores al pagar.',
            'cta': checkout_payment_video.get('cta') or 'Entendido, continuar',
            'file': selected_method.tutorial_video.strip(),
        }

    # ── Binance Pay auto-verification ──────────────────────────────────────────
    _app = current_app._get_current_object()
    binance_auto = (
        selected_method_code == 'binance'
        and is_binance_auto_enabled(_app)
    )

    # Calcular descuento si hay código (descuento explícito o afiliado)
    discount_code = ((affiliate_code or _get_active_session_affiliate_code() or '').strip()).upper()
    _preview_pkg_data = checkout_data.get(pkg_key) or {}
    _preview_player_id = (_preview_pkg_data.get('player_id') or '').strip()
    quote = compute_checkout_quote(
        package, game, selected_method, usd_rate, discount_code,
        player_id=_preview_player_id if not is_wallet else None,
        email=_preview_player_id if is_wallet else (_preview_pkg_data.get('email') or '').strip(),
        binance_auto=binance_auto,
    )
    display_currency = quote['display_currency']
    display_amount = quote['display_amount']
    original_display = quote['original_display']
    discount_display = quote['discount_display']
    discount_amount = quote['discount_amount']

    pkg_data = checkout_data.get(pkg_key) or {}
    player_nickname = (pkg_data.get('player_nickname') or '').strip()
    player_id_val = (pkg_data.get('player_id') or '').strip()

    confirm_token = checkout_confirm_tokens.get(pkg_key)
    if not confirm_token:
        confirm_token = uuid4().hex
        checkout_confirm_tokens[pkg_key] = confirm_token
        session['checkout_confirm_tokens'] = checkout_confirm_tokens

    binance_code = None
    binance_wallet = ''
    binance_codes = session.get('binance_codes') or {}
    if binance_auto:
        # Reuse or generate a code for this package session
        # The payment_reference is the 6-digit code stored in the session.
        existing_code = binance_codes.get(pkg_key)
        if existing_code and is_binance_auto_reference(existing_code):
            binance_code = existing_code
        else:
            binance_code = generate_binance_auto_code(_app)
            binance_codes[pkg_key] = binance_code
            session['binance_codes'] = binance_codes
        # Wallet address to show to customer
        wallet_setting = Setting.query.filter_by(key='binance_wallet_address').first()
        binance_wallet = wallet_setting.value if wallet_setting else ''

    if wants_json:
        return jsonify({
            'ok': True,
            'package_id': package.id,
            'package_name': package.name,
            'game_name': game.name,
            'is_wallet': is_wallet,
            'display_currency': display_currency,
            'display_amount': display_amount,
            'original_amount': original_display,
            'discount_amount': discount_display,
            'has_discount': discount_amount > 0,
            'confirm_token': confirm_token,
            'binance_auto': binance_auto,
            'binance_code': binance_code,
            'binance_wallet': binance_wallet,
            'payer_verification': bool(selected_method and selected_method.pabilo_requires_phone_dni),
            'selected_method_code': selected_method_code,
            'selected_method_name': selected_method.name if selected_method else '',
            'payment_video': checkout_payment_video,
            'confirm_url': url_for('checkout_bp.checkout', package_id=package.id),
            'extract_url': url_for('checkout_bp.extract_payment_reference'),
        })

    return render_template(
        'checkout.html',
        package=package,
        game=game,
        is_wallet=is_wallet,
        payment_methods=payment_methods,
        affiliate_code=affiliate_code,
        usd_rate=usd_rate,
        selected_method=selected_method,
        display_currency=display_currency,
        display_amount=display_amount,
        original_amount=original_display,
        discount_amount=discount_display,
        has_discount=discount_amount > 0,
        player_nickname=player_nickname,
        player_id_val=player_id_val,
        confirm_token=confirm_token,
        binance_auto=binance_auto,
        binance_code=binance_code,
        binance_wallet=binance_wallet,
        checkout_payment_video=checkout_payment_video,
    )


@checkout_bp.route('/checkout/<int:package_id>/binance-code')
def binance_auto_code(package_id):
    """Entrega el código Binance de este paquete sin exigir el paso de pago.

    El código se guarda en la sesión igual que en el checkout normal, así que
    se mantiene estable mientras dure la sesión de compra: el cliente lo ve
    apenas selecciona Binance, paga con él, y al confirmar la orden se usa
    exactamente ese mismo código para la verificación automática.
    """
    package = Package.query.filter_by(id=package_id, is_active=True).first_or_404()

    _app = current_app._get_current_object()
    if not is_binance_auto_enabled(_app):
        return jsonify({'ok': False, 'enabled': False, 'code': '', 'wallet': ''})

    pkg_key = str(package_id)
    binance_codes = session.get('binance_codes') or {}
    existing_code = binance_codes.get(pkg_key)

    if existing_code and is_binance_auto_reference(existing_code):
        code = existing_code
    else:
        # Dirección pública que fabrica un código por visita: se limita por
        # IP (solo al generar uno nuevo; quien ya tiene código en su sesión
        # no gasta cupo) para que nadie la use como fuente masiva de valores.
        if not check_rate_limit(f'binance_code_ip:{client_ip()}', BINANCE_CODES_PER_MINUTE, 60):
            return jsonify({'ok': False, 'enabled': True, 'code': '', 'wallet': '',
                            'error': 'Demasiadas solicitudes seguidas. Espera un momento.'}), 429
        code = generate_binance_auto_code(_app)
        binance_codes[pkg_key] = code
        session['binance_codes'] = binance_codes

    wallet_setting = Setting.query.filter_by(key='binance_wallet_address').first()

    return jsonify({
        'ok': True,
        'enabled': True,
        'code': code,
        'wallet': wallet_setting.value if wallet_setting else '',
    })


@checkout_bp.route('/order/<order_number>')
def order_status(order_number):
    order = Order.query.filter_by(order_number=order_number).first_or_404()
    usd_rate_setting = Setting.query.filter_by(key='usd_rate_bs').first()
    usd_rate = float(usd_rate_setting.value) if usd_rate_setting else 0.0
    package_bs_rate = get_game_bs_rate(order.game, usd_rate)
    order_status_image_setting = Setting.query.filter_by(key='order_status_image').first()
    order_status_image = order_status_image_setting.value if order_status_image_setting else ''
    method = PaymentMethod.query.filter_by(code=(order.payment_method or '').strip().lower()).first()
    display_currency = 'bs'
    if method and (method.account_currency or '').lower() == 'usd':
        display_currency = 'usd'
    order_bs_fixed_price = get_package_bs_fixed_price(order.package) if display_currency == 'bs' else None
    if order.payment_amount is not None and (order.payment_currency or '').lower() == display_currency:
        display_amount = float(order.payment_amount)
    elif order_bs_fixed_price is not None:
        display_amount = order_bs_fixed_price
    else:
        base_amount = float(order.amount)
        if display_currency == 'usd':
            display_amount = base_amount
        elif method and not bool(method.uses_rate):
            display_amount = base_amount
        else:
            display_amount = base_amount * package_bs_rate

    # Binance auto order: has a 6-digit numeric reference
    is_binance_auto_order = (
        (order.payment_method or '').lower() == 'binance'
        and is_binance_auto_reference(order.payment_reference or '')
    )
    # Solo mientras el pago todavía no se ha verificado tiene sentido
    # mostrarle al cliente "esperando tu pago en Binance". Una vez que se
    # verificó pero el producto requiere entrega manual, la orden queda
    # 'pending' a propósito para revisión — esa pantalla de espera ya no
    # aplica, debe verse como cualquier otra orden manual pendiente.
    is_binance_awaiting_payment = is_binance_auto_order and not order.payment_verified_at

    auto_verify_enabled = is_auto_verify_enabled()
    payment_auto_verify_allowed = (
        auto_verify_enabled
        and order_supports_background_payment_verification(order)
        and not is_binance_auto_order
    )
    # Don't run Pabilo auto-verify on Binance auto orders; the background thread handles them
    auto_process_allowed = (
        auto_verify_enabled
        and order_qualifies_for_auto_verify(order)
        and not is_binance_auto_order
    )
    minigame_state = get_order_minigame_state(order)

    is_pin_order = bool(order.game and order.game.category and order.game.category.slug == 'tarjetas')
    pin_unlocked = (not is_pin_order) or is_own_order(order.order_number)
    pin_unlock_error = session.pop('pin_unlock_error', None)
    from ..utils.code_crypto import customer_code_for_order
    customer_code, customer_code_available, customer_code_message = customer_code_for_order(
        order, allow_code=pin_unlocked
    )

    missing_amount_bs = None
    if order.awaiting_payment_completion:
        expected_amount, amount_error = _get_expected_order_amount(order)
        if not amount_error and expected_amount is not None:
            already_paid = Decimal(str(order.paid_amount_bs or 0))
            missing_amount_bs = float((expected_amount - already_paid).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
    auto_discount_applied = bool(
        order.discount_id and order.discount
        and (order.discount.code or '').strip().upper() == AUTO_DISCOUNT_CODE
        and AUTO_DISCOUNT_NOTE_MARKER in (order.notes or '')
    )
    needs_player_fix = order_needs_player_fix(order)
    player_field_kind = field_kind(order.game) if order.game else 'numeric'
    player_field_label = (order.game.player_label if order.game else '') or 'ID de jugador'
    zone_label = ((order.game.zone_id_label if order.game else '') or '').strip() or 'Zone ID'
    zone_max_digits = zone_digits(order.game) if order.game else None
    player_verify_available = False
    if order.game:
        from .verify import verifiable_game_ids
        player_verify_available = order.game.id in verifiable_game_ids()

    # Devolución del dinero (utils/order_refunds.py): solo existe en órdenes 'refunded'; el cliente ve el total devuelto y el comprobante.
    refund = refund_for_order(order)
    refund_amount_text = format_refund_amount(refund.amount, refund.currency) if refund else ''

    return render_template(
        'order_status.html',
        order=order,
        refund=refund,
        refund_amount_text=refund_amount_text,
        usd_rate=usd_rate,
        display_currency=display_currency,
        display_amount=display_amount,
        auto_verify_enabled=auto_verify_enabled,
        auto_verify_allowed=payment_auto_verify_allowed,
        auto_process_allowed=auto_process_allowed,
        is_manual_order=not auto_process_allowed and not is_binance_awaiting_payment,
        is_binance_auto_order=is_binance_awaiting_payment,
        order_status_image=order_status_image,
        minigame_state=minigame_state,
        missing_amount_bs=missing_amount_bs,
        auto_discount_applied=auto_discount_applied,
        needs_player_fix=needs_player_fix,
        player_field_kind=player_field_kind,
        player_field_label=player_field_label,
        zone_label=zone_label,
        zone_max_digits=zone_max_digits,
        player_verify_available=player_verify_available,
        can_modify_order=_can_modify_order(order),
        payment_method_details=method,
        pin_unlocked=pin_unlocked,
        pin_unlock_error=pin_unlock_error,
        customer_code=customer_code,
        customer_code_available=customer_code_available,
        customer_code_message=customer_code_message,
        # La campana del header solo sigue las órdenes hechas en este navegador.
        is_own_order=is_own_order(order.order_number),
    )


# Intentos para ver el PIN desde otro equipo: por orden (4 dígitos son 10.000
# combinaciones; con este tope adivinarlos tomaría meses) y por IP.
PIN_UNLOCK_ATTEMPTS_PER_ORDER = 5
PIN_UNLOCK_ATTEMPTS_PER_IP = 15
PIN_UNLOCK_WINDOW_SECONDS = 10 * 60


@checkout_bp.route('/order/<order_number>/ver-pin', methods=['POST'])
def order_unlock_pin(order_number):
    """Muestra el PIN de una gift card en un equipo distinto al de la compra
    si se escriben los últimos dígitos de la referencia con que se pagó."""
    order = Order.query.filter_by(order_number=order_number).first_or_404()
    target = url_for('checkout_bp.order_status', order_number=order.order_number)
    if (not check_rate_limit(f'pin_unlock_order:{order.id}', PIN_UNLOCK_ATTEMPTS_PER_ORDER, PIN_UNLOCK_WINDOW_SECONDS)
            or not check_rate_limit(f'pin_unlock_ip:{client_ip()}', PIN_UNLOCK_ATTEMPTS_PER_IP, PIN_UNLOCK_WINDOW_SECONDS)):
        session['pin_unlock_error'] = 'Demasiados intentos. Espera unos minutos o escríbenos por soporte.'
        return redirect(target)
    if reference_tail_matches(order, request.form.get('reference_tail')):
        remember_own_order(order.order_number)
    else:
        session['pin_unlock_error'] = 'Esos dígitos no coinciden con la referencia de pago de esta orden.'
    return redirect(target)


@checkout_bp.route('/order/<order_number>/auto-verify', methods=['POST'])
def order_auto_verify(order_number):
    order = Order.query.filter_by(order_number=order_number).first_or_404()
    if not check_rate_limit(f'auto_verify_ip:{client_ip()}', AUTO_VERIFY_PER_IP_PER_MINUTE, 60):
        return jsonify({'ok': True, 'checked': False, 'verified': False, 'payment_verified': False,
                        'message': 'Verificando tu pago automáticamente...', 'stop_polling': False,
                        'next_retry_in_seconds': 30}), 429
    auto_verify_allowed = is_auto_verify_enabled() and order_supports_background_payment_verification(order)
    if not auto_verify_allowed:
        return jsonify({
            'ok': True,
            'checked': False,
            'verified': False,
            'payment_verified': False,
            'message': 'Esta orden se procesa manualmente por operador.',
            'stop_polling': True,
            'next_retry_in_seconds': 0,
            'status': order.status,
            'status_label': order.status_label,
            'auto_verify_enabled': is_auto_verify_enabled(),
            'auto_verify_allowed': False,
        })

    # force=True: el cliente lo pidió desde su página, no espera el minuto del
    # scheduler; customer_request le pone su propio mínimo y tope.
    result = auto_verify_and_process_order(order, force=True, customer_request=True)
    db.session.refresh(order)
    return jsonify({
        'ok': result.get('ok', True),
        'checked': result.get('checked', False),
        'verified': result.get('verified', False),
        'payment_verified': result.get('payment_verified', result.get('verified', False)),
        'manual_review_required': result.get('manual_review_required', False),
        'underpaid': result.get('underpaid', False),
        'missing_amount': result.get('missing_amount'),
        'message': PAUSED_CUSTOMER_MESSAGE if result.get('paused') else result.get('message', ''),
        'needs_player_fix': result.get('blocked_cause') == 'player',
        'stop_polling': result.get('stop_polling', False),
        'next_retry_in_seconds': result.get('next_retry_in_seconds', 0),
        'status': order.status,
        'status_label': order.status_label,
        'auto_verify_enabled': is_auto_verify_enabled(),
        'auto_verify_allowed': auto_verify_allowed,
    })


def _same_uploaded_file(relative_a, relative_b):
    """True si los dos comprobantes subidos son el mismo archivo, byte a byte."""
    if not relative_a or not relative_b:
        return False
    digests = []
    for relative in (relative_a, relative_b):
        try:
            with open(os.path.join(current_app.config['UPLOAD_FOLDER'], relative), 'rb') as fh:
                digests.append(hashlib.sha256(fh.read()).hexdigest())
        except OSError:
            return False
    return digests[0] == digests[1]


def _reject_remainder(order, capture_path, reference, reason):
    """Rechaza un "pago restante" que en realidad es un pago ya contado:
    borra el comprobante subido y deja constancia en la orden (una sola vez
    por referencia) para que el admin vea el intento."""
    if capture_path:
        try:
            os.remove(os.path.join(current_app.config['UPLOAD_FOLDER'], capture_path))
        except OSError:
            pass
    note = f"[{_verification_provider_label(order)}] Pago restante RECHAZADO (ref: {reference or 'comprobante'}): {reason}"
    if note not in (order.notes or ''):
        order.notes = ((order.notes or '') + '\n' + note).strip()
    db.session.commit()
    return jsonify({'ok': False, 'message': reason}), 400


@checkout_bp.route('/order/<order_number>/complete-payment', methods=['POST'])
def order_complete_payment(order_number):
    """El cliente sube el pago RESTANTE cuando el primer pago no alcanzaba.
    Verifica solo esa referencia nueva (Pabilo o Referencias/Bancamiga) y, si
    sumada a lo ya confirmado cubre la orden, sigue el mismo camino que una
    verificación normal (aprobación automática o revisión manual)."""
    order = Order.query.filter_by(order_number=order_number).first_or_404()

    if order.status != 'pending' or not order.awaiting_payment_completion:
        return jsonify({
            'ok': False,
            'message': 'Esta orden no está esperando un pago restante.',
        }), 400

    provider_label = _verification_provider_label(order)

    if (not check_rate_limit(f'complete_payment_order:{order.id}', COMPLETE_PAYMENT_PER_ORDER_PER_HOUR, 3600)
            or not check_rate_limit(f'complete_payment_ip:{client_ip()}', COMPLETE_PAYMENT_PER_IP_PER_HOUR, 3600)):
        return jsonify({'ok': False, 'message': 'Demasiados intentos con esta orden. Espera un rato o escríbenos por soporte.'}), 429

    manual_reference = (request.form.get('payment_reference') or '').strip()
    capture_file = request.files.get('payment_capture')
    capture_path = None
    ai_reference = ''

    if capture_file and capture_file.filename:
        if not is_allowed_capture_file(capture_file.filename):
            return jsonify({'ok': False, 'message': 'El comprobante debe ser una imagen PNG, JPG, JPEG, GIF o WEBP.'}), 400
        capture_path = save_capture(capture_file)
        # La misma imagen del primer pago subida otra vez.
        if _same_uploaded_file(capture_path, order.payment_capture):
            return _reject_remainder(
                order, capture_path, manual_reference,
                'Ese comprobante es el mismo del primer pago. Sube el comprobante del NUEVO pago con el que completaste lo que faltaba.',
            )
        extraction = extract_reference_from_saved_capture(capture_path)
        ai_reference = str((extraction or {}).get('reference') or '').strip()
        if extraction:
            if extraction_is_clear_not_receipt(extraction):
                return _reject_remainder(
                    order, capture_path, manual_reference or '',
                    not_receipt_message(extraction),
                )
            order_method = PaymentMethod.query.filter_by(
                code=(order.payment_method or '').strip().lower()
            ).first()
            remainder_mismatch = evaluate_receipt_method_mismatch(order_method, extraction)
            if remainder_mismatch:
                return _reject_remainder(
                    order, capture_path, manual_reference or ai_reference,
                    remainder_mismatch.get('message_fixed') or remainder_mismatch.get('message'),
                )

    candidate_references = []
    rejected_reason = None
    for ref in (manual_reference, ai_reference):
        if not ref or ref in candidate_references:
            continue
        # Ni el primer pago ni un restante ya sumado cuentan otra vez, aunque
        # se escriban distinto (ej. solo los últimos dígitos). Si lo escrito
        # o el comprobante subido son de un pago ya contado, se rechaza todo
        # el envío: antes se probaba con la otra referencia y así se coló el
        # mismo comprobante del primer pago como "pago restante".
        rejected_reason = remainder_reference_problem(order, ref)
        if rejected_reason:
            if ref == ai_reference and ref != manual_reference:
                rejected_reason = (
                    'El comprobante que subiste es de un pago que ya se contó en esta orden. '
                    'Sube el comprobante del NUEVO pago con el que completaste lo que faltaba.'
                )
            break
        candidate_references.append(ref)

    if rejected_reason:
        return _reject_remainder(order, capture_path, ref, rejected_reason)

    if not candidate_references:
        if capture_path:
            delete_path = os.path.join(current_app.config['UPLOAD_FOLDER'], capture_path)
            try:
                os.remove(delete_path)
            except OSError:
                pass
        return jsonify({'ok': False, 'message': 'Ingresa la referencia del pago restante o adjunta el comprobante.'}), 400

    if capture_path:
        order.remainder_capture = capture_path
    if ai_reference:
        order.remainder_ai_extracted_reference = ai_reference

    verification = None
    for candidate in candidate_references:
        verification = verify_remainder_reference(order, candidate)
        if verification.get('verified') or verification.get('same_payment'):
            break

    if not verification:
        return jsonify({'ok': False, 'message': 'No se pudo verificar el pago restante.'})

    if verification.get('same_payment'):
        # Pabilo devolvió el MISMO pago del banco que ya cuenta en la orden.
        db.session.rollback()
        return _reject_remainder(order, capture_path, candidate, verification.get('message'))

    _store_raw_pabilo_response(order, verification)
    order.remainder_reference = verification.get('resolved_reference') or candidate_references[0]

    if not verification.get('verified'):
        db.session.commit()
        return jsonify({
            'ok': verification.get('ok', False),
            'verified': False,
            'message': verification.get('message', 'El pago restante todavía no aparece verificado en Pabilo.'),
        })

    # Última defensa: la referencia que Pabilo resolvió podría ser una ya
    # contada (o la del primer pago) aunque el cliente la escribiera distinto.
    problem = remainder_reference_problem(order, order.remainder_reference)
    if problem:
        resolved = order.remainder_reference
        db.session.rollback()
        return _reject_remainder(order, capture_path, resolved, problem)

    new_amount = Decimal(str(verification.get('reported_amount') or '0'))
    already_paid = Decimal(str(order.paid_amount_bs or 0))
    total_paid = already_paid + new_amount
    order.paid_amount_bs = total_paid
    record_remainder_reference(order, order.remainder_reference, verification.get('verification_id'))

    note = f"[{provider_label}] Pago restante verificado: Bs {new_amount} (ref: {order.remainder_reference}). Total acumulado: Bs {total_paid}."
    order.notes = ((order.notes or '') + '\n' + note).strip()

    expected_amount, amount_error = _get_expected_order_amount(order)
    covers_total = (
        not amount_error
        and expected_amount is not None
        and total_paid >= (expected_amount * PABILO_MIN_ACCEPTANCE_RATIO).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    )
    if not covers_total:
        if apply_auto_discount_to_underpaid_order(order, total_paid):
            covers_total = True

    if not covers_total:
        still_missing = (expected_amount - total_paid) if expected_amount is not None else None
        # No se borra remainder_reference: Pabilo SÍ confirmó que ese pago
        # existe (solo que sumado no alcanza), así que debe quedar reservado
        # en la orden — igual que la referencia original — para que nadie
        # pueda reusar ese mismo comprobante real en otra orden mientras
        # esta sigue esperando el resto. Si el cliente manda un tercer pago,
        # este campo se actualiza a esa nueva referencia (la anterior sigue
        # protegida en remainder_references).
        if still_missing is not None:
            still_note = (
                f'[{provider_label}] La orden sigue INCOMPLETA: falta Bs '
                f'{still_missing.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)}. '
                'Las referencias ya verificadas quedan reservadas para esta orden. Esperando el pago restante.'
            )
            order.notes = ((order.notes or '') + '\n' + still_note).strip()
        db.session.commit()
        return jsonify({
            'ok': True,
            'verified': True,
            'covered': False,
            'missing_amount': str(still_missing.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)) if still_missing is not None else None,
            'message': 'Se sumó el pago restante, pero todavía falta completar el monto de la orden.',
        })

    order.awaiting_payment_completion = False
    order.payment_verified_at = datetime.utcnow()
    # Se conserva el id del PRIMER pago (el del restante quedó en
    # remainder_verification_ids): así ninguno de los dos se puede reusar.
    order.payment_verification_id = order.payment_verification_id or verification.get('verification_id')
    complete_note = f'[{provider_label}] Pago completado: el total acumulado ya cubre la orden.'
    if complete_note not in (order.notes or ''):
        order.notes = ((order.notes or '') + '\n' + complete_note).strip()

    auto_approve_allowed = order_qualifies_for_auto_verify(order)
    if not auto_approve_allowed:
        ensure_minigame_opportunity(order)
        # Puntos y barra de Recarga Acumulada: al entregar o aprobar el pedido, no al verificar el pago (ver arriba).
        manual_note = f'[{provider_label}] Orden manual: pago verificado sin aprobación automática.'
        if manual_note not in (order.notes or ''):
            order.notes = ((order.notes or '') + '\n' + manual_note).strip()
        db.session.commit()
        return jsonify({
            'ok': True,
            'verified': True,
            'covered': True,
            'manual_review_required': True,
            'message': 'Pago completado y verificado. La orden sigue pendiente de revisión manual.',
            'status': order.status,
        })

    db.session.commit()
    approval = approve_order(order)
    return jsonify({
        'ok': approval.get('ok', False) or bool(approval.get('paused')),
        'verified': True,
        'covered': True,
        'message': PAUSED_CUSTOMER_MESSAGE if approval.get('paused') else approval.get('message', ''),
        'status': order.status,
    })


def _customer_player_fix_message(order, approval):
    """Mensaje para el cliente al corregir el ID (sin nombres ni detalles
    internos del proveedor)."""
    if order.status == 'completed':
        return '¡Listo! Tu recarga se completó con el ID corregido.'
    if approval.get('paused'):
        return PAUSED_CUSTOMER_MESSAGE
    blocked = order_blocked_cause(order) if order.status == 'pending' else ''
    if blocked == 'player':
        return 'El proveedor volvió a rechazar el ID. Revisa que sea el correcto e inténtalo de nuevo.'
    if blocked:
        return 'Guardamos tu ID corregido. Nuestro equipo revisará tu orden.'
    if order.status == 'approved':
        return '¡Listo! Guardamos tu ID corregido y tu recarga sigue en proceso.'
    return 'Guardamos tu ID corregido. Estamos reintentando tu recarga; actualiza en unos segundos.'


@checkout_bp.route('/order/<order_number>/fix-player-id', methods=['POST'])
def order_fix_player_id(order_number):
    """El cliente corrige su ID (y zona si el juego la pide) cuando el
    proveedor rechazó la recarga por ID/zona inválida. Guarda el dato, limpia
    el bloqueo y reintenta la recarga automáticamente. El pago verificado, el
    descuento y los montos no se tocan."""
    order = Order.query.filter_by(order_number=order_number).first_or_404()
    if order.status != 'pending' or not order_needs_player_fix(order):
        return jsonify({'ok': False, 'message': 'Esta orden no necesita corrección de ID.'}), 400
    if order_paused_now(order):
        return jsonify({'ok': False, 'message': PAUSED_CUSTOMER_MESSAGE}), 400

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}

    # Solo puede modificar la orden quien la creó en este navegador, su cuenta
    # logueada o quien demuestre los últimos dígitos de la referencia pagada.
    # Antes cualquiera con el número de orden podía cambiar el ID y desviar la recarga.
    rate_limited = (
        not check_rate_limit(f'fix_player_order:{order.id}', FIX_PLAYER_ID_PER_ORDER_PER_HOUR, 3600)
        or not check_rate_limit(f'fix_player_ip:{client_ip()}', FIX_PLAYER_ID_PER_IP_PER_HOUR, 3600)
    )
    authorized = _can_modify_order(order)
    if not authorized:
        if rate_limited:
            return jsonify({
                'ok': False,
                'message': 'Demasiados intentos con esta orden. Espera un rato o escríbenos por soporte.',
            }), 429
        if not reference_tail_matches(order, data.get('reference_tail')):
            return jsonify({
                'ok': False,
                'needs_reference_tail': True,
                'message': 'Para cambiar el ID de esta orden necesitas abrirla en el mismo navegador donde la compraste o escribir los últimos dígitos de la referencia con la que pagaste.',
            }), 403
        remember_own_order(order.order_number)

    game = order.game
    if not game:
        return jsonify({'ok': False, 'message': 'No encontramos el juego de esta orden.'}), 400
    kind = field_kind(game)
    if kind == 'none':
        return jsonify({'ok': False, 'message': 'Esta orden no usa ID de jugador.'}), 400

    player_id = clean_value(kind, data.get('player_id', ''))
    if not player_id:
        return jsonify({'ok': False, 'message': f'Escribe tu {game.player_label}.'}), 400
    problem = validate_value(kind, player_id)
    if problem:
        return jsonify({'ok': False, 'message': problem}), 400

    old_player_id = (order.player_id or '').strip()
    old_zone_id = (order.zone_id or '').strip()
    new_zone_id = old_zone_id
    if game.requires_zone_id:
        new_zone_id = clean_zone(game, data.get('zone_id', ''))
        zone_label = ((game.zone_id_label or '').strip() or 'Zone ID')
        if not new_zone_id:
            return jsonify({'ok': False, 'message': f'Debes ingresar tu {zone_label}.'}), 400
        zone_problem_text = zone_problem(game, new_zone_id)
        if zone_problem_text:
            return jsonify({'ok': False, 'message': zone_problem_text}), 400

    if rate_limited:
        return jsonify({
            'ok': False,
            'message': 'Demasiados intentos con esta orden. Espera un rato o escríbenos por soporte.',
        }), 429

    blocker = delivery_reset_blocker(order)
    if blocker:
        return jsonify({
            'ok': False,
            'message': 'Tu orden tiene una recarga en curso. Espera un momento y vuelve a intentarlo.',
        }), 409

    order.player_id = player_id
    if game.requires_zone_id:
        order.zone_id = new_zone_id
    order.player_nickname = None
    reset_order_delivery_for_player_fix(order)

    note_parts = []
    if player_id != old_player_id:
        note_parts.append(f'{game.player_label} actualizado de {old_player_id or "(vacío)"} a {player_id}.')
    else:
        note_parts.append(f'Se reintentó con el mismo {game.player_label} ({player_id}).')
    if new_zone_id != old_zone_id:
        zone_label = ((game.zone_id_label or '').strip() or 'Zone ID')
        note_parts.append(f'{zone_label} actualizado de {old_zone_id or "(vacío)"} a {new_zone_id}.')
    note = '[Cliente] ' + ' '.join(note_parts) + ' Se limpia el bloqueo por ID inválido y se reintenta la recarga automáticamente.'
    if note not in (order.notes or ''):
        order.notes = ((order.notes or '') + '\n' + note).strip()
    order.updated_at = datetime.utcnow()

    if player_id != old_player_id:
        try:
            identity_meta = extract_customer_identifier_for_game(game, player_id=player_id, email=order.email or '')
            identifier_value = (identity_meta.get('identifier') or '').strip()
            if identifier_value:
                scoped_user = get_or_create_scoped_customer(
                    scope_key=identity_meta['scope_key'],
                    scope_label=identity_meta['scope_label'],
                    raw_identifier=identifier_value,
                    account_kind=identity_meta['account_kind'],
                    contact_email=(order.email or '').strip(),
                    phone=(order.phone or '').strip(),
                )
                if scoped_user:
                    order.user_id = scoped_user.id
                    attach_matching_orders_to_customer(
                        scoped_user,
                        game.id,
                        identifier_value,
                        identity_meta['account_kind'],
                    )
        except Exception:
            current_app.logger.exception(
                '[checkout] no se pudo actualizar el cliente tras corregir el ID de la orden %s',
                order.order_number,
            )

    db.session.commit()
    try:
        approval = approve_order(order) or {}
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            '[checkout] error al reintentar la orden %s tras corregir el ID', order.order_number,
        )
        approval = {}
    db.session.refresh(order)
    blocked = order_blocked_cause(order) if order.status == 'pending' else ''
    return jsonify({
        'ok': True,
        'status': order.status,
        'status_label': order.status_label,
        'needs_player_fix': blocked == 'player',
        'message': _customer_player_fix_message(order, approval),
    })


@checkout_bp.route('/order/pending-completion')
def order_pending_completion():
    """Para el popup del storefront: ¿este ID tiene una orden esperando el
    pago restante? Solo dispara si el primer pago SÍ fue verificado por
    Pabilo (insuficiente) -- una orden pendiente sin ningún pago verificado
    nunca entra aquí, a propósito."""
    game_id = (request.args.get('game_id') or '').strip()
    player_id = (request.args.get('player_id') or '').strip()
    if not game_id.isdigit() or not player_id:
        return jsonify({'ok': True, 'has_pending': False})

    order = (
        Order.query
        .filter(
            Order.game_id == int(game_id),
            Order.player_id == player_id,
            Order.status == 'pending',
            Order.awaiting_payment_completion.is_(True),
        )
        .order_by(Order.id.desc())
        .first()
    )
    if not order:
        return jsonify({'ok': True, 'has_pending': False})

    expected_amount, amount_error = _get_expected_order_amount(order)
    already_paid = Decimal(str(order.paid_amount_bs or 0))
    missing_amount = None
    if not amount_error and expected_amount is not None:
        missing_amount = str((expected_amount - already_paid).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    return jsonify({
        'ok': True,
        'has_pending': True,
        'order_number': order.order_number,
        'package_name': order.package.name if order.package else '',
        'player_id': order.player_id or '',
        'player_nickname': order.player_nickname or '',
        'missing_amount': missing_amount,
        'paid_amount': str(already_paid),
        'order_url': url_for('checkout_bp.order_status', order_number=order.order_number),
    })


@checkout_bp.route('/order/<order_number>/status-json')
def order_status_json(order_number):
    """Lightweight endpoint used by Binance auto-verify polling on the order status page."""
    order = Order.query.filter_by(order_number=order_number).first_or_404()
    return jsonify({'status': order.status, 'status_label': order.status_label})


@checkout_bp.route('/order/<order_number>/minigame-state')
def order_minigame_state(order_number):
    order = Order.query.filter_by(order_number=order_number).first_or_404()
    state = get_order_minigame_state(order)
    return jsonify({'ok': True, 'state': state})


@checkout_bp.route('/order/<order_number>/minigame/select', methods=['POST'])
def order_minigame_select(order_number):
    order = Order.query.filter_by(order_number=order_number).first_or_404()
    payload = request.get_json(silent=True) or {}
    game_key = (payload.get('game_key') or '').strip().lower()

    try:
        select_order_minigame(order, game_key)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify({'ok': False, 'message': str(exc), 'state': get_order_minigame_state(order, create_if_needed=False)}), 400

    return jsonify({'ok': True, 'state': get_order_minigame_state(order)})


@checkout_bp.route('/order/<order_number>/minigame/play', methods=['POST'])
def order_minigame_play(order_number):
    order = Order.query.filter_by(order_number=order_number).first_or_404()
    payload = request.get_json(silent=True) or {}
    game_key = (payload.get('game_key') or '').strip().lower()
    choice_index = payload.get('choice_index')

    try:
        play_order_minigame(order, game_key, choice_index=choice_index)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify({'ok': False, 'message': str(exc), 'state': get_order_minigame_state(order, create_if_needed=False)}), 400

    return jsonify({'ok': True, 'state': get_order_minigame_state(order)})


@checkout_bp.route('/api/points/games')
def points_games():
    return jsonify({'ok': True, 'games': get_points_enabled_games(), 'spin_cost': get_points_spin_cost()})


@checkout_bp.route('/api/points/balance', methods=['POST'])
def points_balance():
    payload = request.get_json(silent=True) or {}
    try:
        game_id = int(payload.get('game_id'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'message': 'Elige un juego válido.'}), 400

    player_id = str(payload.get('player_id') or '').strip()
    if not player_id:
        return jsonify({'ok': False, 'message': 'Ingresa el ID del juego.'}), 400

    game = Game.query.filter_by(id=game_id, is_active=True).first()
    if not game:
        return jsonify({'ok': False, 'message': 'Juego no encontrado.'}), 404

    # El ID tiene que existir de verdad en el juego (cuando hay verificador
    # configurado) antes de dejar consultar saldo — evita que alguien
    # consulte/gire con un ID inventado. De paso, el nombre real se le
    # muestra al cliente junto al ID para que confirme que es el suyo.
    from .verify import verifiable_game_ids, verify_player_nick
    player_nick = None
    if game_id in verifiable_game_ids():
        verify_payload, verify_status = verify_player_nick(player_id, str(game_id), mode='auto')
        if not verify_payload.get('ok'):
            return jsonify({
                'ok': False,
                'message': verify_payload.get('error') or 'No se pudo verificar tu ID.',
            }), verify_status
        player_nick = verify_payload.get('nick')

    balance = get_player_points_balance(game_id, player_id)
    return jsonify({
        'ok': True,
        'game_id': game_id,
        'game_name': game.name,
        'player_id': player_id,
        'player_nick': player_nick,
        'balance': balance,
        'spin_cost': get_points_spin_cost(),
    })


@checkout_bp.route('/api/points/wallet')
def points_wallet():
    """Saldo de la bolsa de puntos de la CUENTA de quien tiene la sesión abierta (solo cuentas). La ventana "Canjear puntos" lo muestra en el botón
    "Puntos de mi cuenta", que lleva a la tienda de puntos (/tiendapuntos)."""
    from ..utils import account_points
    from ..utils.auth_accounts import is_account_user

    user = current_user if current_user.is_authenticated else None
    is_account = is_account_user(user)
    response = jsonify({'ok': True, 'logged_in': is_account, 'balance': account_points.balance(user.id) if is_account else 0})
    response.headers['Cache-Control'] = 'no-store'
    return response


POINTS_ACTIONS_PER_MINUTE = 12
# Códigos nuevos de Binance por IP y por minuto (clientes reales piden 1 por compra).
BINANCE_CODES_PER_MINUTE = 30
# Lecturas de comprobante por IP y por minuto (cada una gasta IA; un cliente
# real la usa una o dos veces por compra).
OCR_EXTRACT_PER_MINUTE = 15


@checkout_bp.route('/api/points/spin', methods=['POST'])
def points_spin():
    if not check_rate_limit(f'points_action:{client_ip()}', POINTS_ACTIONS_PER_MINUTE, 60):
        return jsonify({'ok': False, 'message': 'Demasiados intentos seguidos. Espera un momento.'}), 429
    payload = request.get_json(silent=True) or {}
    try:
        game_id = int(payload.get('game_id'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'message': 'Elige un juego válido.'}), 400

    player_id = str(payload.get('player_id') or '').strip()

    try:
        result = spend_points_and_spin(game_id, player_id)
    except ValueError as exc:
        db.session.rollback()
        return jsonify({'ok': False, 'message': str(exc)}), 400
    except Exception as exc:
        db.session.rollback()
        return jsonify({'ok': False, 'message': f'No se pudo procesar el giro: {exc}'}), 500

    return jsonify({'ok': True, 'result': result})


@checkout_bp.route('/api/points/redeem-games')
def points_redeem_games():
    return jsonify({'ok': True, 'games': get_points_redeem_enabled_games()})


@checkout_bp.route('/api/points/redeem-options')
def points_redeem_options():
    try:
        game_id = int(request.args.get('game_id'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'message': 'Elige un juego válido.'}), 400

    options = get_points_redeem_options(game_id)
    return jsonify({
        'ok': True,
        'options': [
            {'option_id': o.id, 'package_name': o.package.name, 'points_cost': o.points_cost}
            for o in options
        ],
    })


@checkout_bp.route('/api/points/redeem', methods=['POST'])
def points_redeem():
    if not check_rate_limit(f'points_action:{client_ip()}', POINTS_ACTIONS_PER_MINUTE, 60):
        return jsonify({'ok': False, 'message': 'Demasiados intentos seguidos. Espera un momento.'}), 429
    payload = request.get_json(silent=True) or {}
    try:
        game_id = int(payload.get('game_id'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'message': 'Elige un juego válido.'}), 400

    player_id = str(payload.get('player_id') or '').strip()
    try:
        option_id = int(payload.get('option_id'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'message': 'Elige qué paquete quieres canjear.'}), 400

    try:
        result = redeem_points_for_package(game_id, player_id, option_id)
    except ValueError as exc:
        db.session.rollback()
        return jsonify({'ok': False, 'message': str(exc)}), 400
    except Exception as exc:
        db.session.rollback()
        return jsonify({'ok': False, 'message': f'No se pudo procesar el canje: {exc}'}), 500

    return jsonify({'ok': True, 'result': result})


@checkout_bp.route('/api/extract-payment-reference', methods=['POST'])
def extract_payment_reference():
    # Esta lectura de comprobante llama a un servicio de IA que cuesta por
    # imagen. Sin límite, cualquiera podía dispararla en bucle y disparar el
    # gasto. Un cliente real la usa una o dos veces por compra.
    if not check_rate_limit(f'ocr_ref_ip:{client_ip()}', OCR_EXTRACT_PER_MINUTE, 60):
        return jsonify({'ok': False, 'reference': '', 'message': 'Demasiadas solicitudes seguidas. Espera un momento.'}), 429

    capture_file = request.files.get('payment_capture')
    if not capture_file or not capture_file.filename:
        return jsonify({'ok': False, 'reference': '', 'message': 'Debes adjuntar un comprobante.'}), 400

    if not is_allowed_capture_file(capture_file.filename):
        return jsonify({'ok': False, 'reference': '', 'message': 'Solo se aceptan imagenes png, jpg, jpeg, gif o webp.'}), 400

    extraction_result = extract_reference_from_image_bytes(
        capture_file.read(),
        mime_type=capture_file.mimetype or 'image/jpeg',
        filename=capture_file.filename,
    )

    method_code = (request.form.get('payment_method') or '').strip().lower()
    selected_method = PaymentMethod.query.filter_by(code=method_code, is_active=True).first() if method_code else None
    receipt_notice = build_receipt_notice(extraction_result, selected_method)
    receipt_mismatch = None if receipt_notice.get('not_receipt') else evaluate_receipt_method_mismatch(selected_method, extraction_result)

    status_code = 200 if extraction_result.get('ok') else 503
    return jsonify({
        'ok': extraction_result.get('ok', False),
        'reference': extraction_result.get('reference', ''),
        'message': extraction_result.get('message', ''),
        'kind': extraction_result.get('kind', ''),
        'currency': extraction_result.get('currency', ''),
        'is_receipt': receipt_notice.get('is_receipt'),
        'saw': receipt_notice.get('saw', ''),
        'not_receipt': receipt_notice.get('not_receipt', False),
        'not_receipt_message': receipt_notice.get('not_receipt_message', ''),
        'needs_manual_reference': receipt_notice.get('needs_manual_reference', False),
        'no_reference_message': receipt_notice.get('no_reference_message', ''),
        'mismatch': bool(receipt_mismatch),
        'mismatch_message': (receipt_mismatch or {}).get('message', ''),
        'mismatch_message_fixed': (receipt_mismatch or {}).get('message_fixed', ''),
        'suggested_method_code': (receipt_mismatch or {}).get('suggested_method_code', ''),
        'suggested_method_name': (receipt_mismatch or {}).get('suggested_method_name', ''),
    }), status_code
