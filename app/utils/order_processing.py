import json
from datetime import datetime, timedelta
from uuid import uuid4

import requests
from flask import current_app

from ..models import (
    Affiliate, AffiliateCommission, CentralOneItemMapping, Order, PackageDeliveryPlan, Pin,
    RevendedoresItemMapping, db,
)
from .locks import acquire_lock, release_lock
from .code_crypto import decrypt_code, decrypt_code_checked, encrypt_code
from .minigames import ensure_minigame_opportunity
from .notifications import notify_order_approved, notify_order_completed, notify_order_needs_player_fix
from .order_pause import order_paused_now, paused_result
from .order_states import order_blocked_cause, order_needs_player_fix
from .points import award_points_for_order
from .provider_switch import backup_enabled

# TTL del lock de aprobación por orden: cubre el peor caso realista (un
# intento de VPS/Revendedores de 120s más margen) para que, si el worker
# muere a mitad de camino, el lock se libere solo y la orden no quede
# bloqueada para siempre en lugar de solo "pendiente".
ORDER_APPROVE_LOCK_TTL_SECONDS = 300

# Proveedores de recarga automática. Cada paquete elige uno principal y, si
# quiere, otro de respaldo (PackageDeliveryPlan).
PROVIDER_REVENDEDORES = 'revendedores'
PROVIDER_CENTRALONE = 'centralone'
PROVIDER_LABELS = {
    PROVIDER_REVENDEDORES: 'Revendedores',
    PROVIDER_CENTRALONE: 'Central One',
}

# Lock de la entrega de UNA orden: el scheduler, el botón Aprobar, el polling
# del admin y el webhook pueden coincidir; sin él dos de ellos podían decidir
# a la vez pasar al respaldo y recargar dos veces. Cubre la llamada más larga
# (120 s de Revendedores) más margen.
ORDER_DELIVERY_LOCK_TTL_SECONDS = 300

_ROUTE_CAUSE_TEXT = {
    'balance': 'sin saldo',
    'stock': 'sin stock',
    'config': 'no está configurado o su llave no sirve',
    'mapping': 'el producto ya no existe o no se pudo armar la recarga',
    'rejected': 'rechazó la recarga',
}


def is_affiliate_self_purchase(order, affiliate):
    """La compra la hizo el propio afiliado: el correo del pedido es el del afiliado."""
    buyer = (getattr(order, 'email', None) or '').strip().lower()
    owner = (getattr(affiliate, 'email', None) or '').strip().lower()
    return bool(buyer and owner and buyer == owner)


def process_affiliate_commission(order):
    if not order.affiliate_id:
        return
    # Una sola comisión por orden aunque el flujo de aprobación se repita.
    if AffiliateCommission.query.filter_by(order_id=order.id).first():
        return
    affiliate = Affiliate.query.get(order.affiliate_id)
    if not affiliate or not affiliate.is_active:
        return
    if is_affiliate_self_purchase(order, affiliate):
        # El afiliado puede usar su propio código (tiene el descuento), pero comprarse a sí mismo no le genera comisión.
        note = '[Afiliado] Compra del propio afiliado con su código: tiene el descuento y no genera comisión.'
        if note not in (order.notes or ''):
            order.notes = ((order.notes or '') + '\n' + note).strip()
        return
    commission_amount = round(float(order.amount) * float(affiliate.commission_rate) / 100, 2)
    commission = AffiliateCommission(
        affiliate_id=affiliate.id,
        order_id=order.id,
        amount=commission_amount,
    )
    affiliate.balance = float(affiliate.balance) + commission_amount
    affiliate.total_earned = float(affiliate.total_earned) + commission_amount
    db.session.add(commission)


def order_qualifies_for_auto_fulfillment(order):
    """True si la orden puede completarse SOLA (stock de PINs propio o
    mapeo de algún proveedor) sin que un admin tenga que hacer la recarga a
    mano (p.ej. Zinli, o un juego al que le quitaron el mapeo).

    La usan tanto el auto-verify de Pabilo como el de Binance Pay para
    decidir si, al confirmarse el pago, la orden puede aprobarse y
    entregarse sola o si debe quedar 'pending' para que el admin la
    procese manualmente.
    """
    if not order:
        return False
    has_mapping = bool(get_order_delivery_routes(order))
    category_slug = (order.game.category.slug if order.game and order.game.category else '').lower()
    uses_pin_stock = bool(order.package and order.package.is_automated) or category_slug == 'tarjetas'
    return has_mapping or uses_pin_stock


def get_order_auto_mappings(order_obj):
    try:
        if not order_obj or not order_obj.package_id:
            return []
        mapping = RevendedoresItemMapping.query.filter_by(
            store_package_id=int(order_obj.package_id),
            active=True,
            auto_enabled=True,
        ).first()
        if not mapping:
            return []

        items = []
        rows = sorted(mapping.items, key=lambda row: row.sort_order or 0) if mapping.items else []
        if rows:
            for row in rows:
                if not row.catalog_item:
                    continue
                items.extend([row.catalog_item] * max(1, int(row.quantity or 1)))
        else:
            # Mapeo viejo, guardado antes del editor con cantidades: solo
            # tiene las 2 casillas fijas, sin filas en mapping.items.
            for attr_name in ('catalog_item', 'catalog_item_2'):
                item = getattr(mapping, attr_name, None)
                if item:
                    items.append(item)

        return items
    except Exception:
        return []


def get_order_centralone_items(order_obj):
    """Productos de Central One que entregan el paquete de la orden, repetidos
    según su cantidad: [(producto, {campo: valor fijo}), ...]. Vacío si el
    paquete no tiene un mapeo de Central One activo y automático."""
    try:
        if not order_obj or not order_obj.package_id:
            return []
        mapping = CentralOneItemMapping.query.filter_by(
            store_package_id=int(order_obj.package_id),
            active=True,
            auto_enabled=True,
        ).first()
        if not mapping:
            return []

        items = []
        for row in sorted(mapping.items or [], key=lambda r: r.sort_order or 0):
            if not row.catalog_item:
                continue
            try:
                defaults = json.loads(row.target_defaults or '') or {}
            except (TypeError, ValueError):
                defaults = {}
            if not isinstance(defaults, dict):
                defaults = {}
            items.extend([(row.catalog_item, defaults)] * max(1, int(row.quantity or 1)))
        return items
    except Exception:
        return []


def get_order_delivery_routes(order_obj):
    """Proveedores que pueden entregar esta orden, en orden: [principal] o
    [principal, respaldo]. Sin plan guardado el paquete se entrega como
    siempre (Revendedores) y sin respaldo."""
    try:
        if not order_obj or not order_obj.package_id:
            return []
        available = {
            PROVIDER_REVENDEDORES: bool(get_order_auto_mappings(order_obj)),
            PROVIDER_CENTRALONE: bool(get_order_centralone_items(order_obj)),
        }
        plan = PackageDeliveryPlan.query.filter_by(store_package_id=int(order_obj.package_id)).first()
        preferred = [plan.primary_provider, plan.backup_provider] if plan else [PROVIDER_REVENDEDORES, PROVIDER_CENTRALONE]

        # Interruptor manual: las órdenes NUEVAS (sin proveedor guardado en su
        # estado) prueban primero el respaldo. Solo aplica a paquetes que de
        # verdad tengan un respaldo configurado; los demás siguen igual.
        if plan and plan.backup_provider and backup_enabled():
            preferred = [plan.backup_provider, plan.primary_provider]

        routes = []
        for code in preferred:
            if available.get(code) and code not in routes:
                routes.append(code)

        # Una orden que YA empezó con un proveedor debe poder terminarlo aunque
        # el mapeo del paquete cambie después (por ejemplo, al pasar el respaldo
        # a principal). Si no, quedaría trabada esperando que el admin la revise.
        state_provider = _state_provider(_load_delivery_state(order_obj))
        if state_provider and available.get(state_provider) and state_provider not in routes:
            routes.insert(0, state_provider)
        if not plan:
            return [state_provider] if state_provider and state_provider in routes else routes[:1]
        return routes
    except Exception:
        return []


def get_order_backup_provider(order_obj):
    """Código del otro proveedor disponible para una orden, o ''.

    Normalmente es el `backup_provider` del plan. Para una orden que ya empezó
    con un proveedor que después salió del plan (por ejemplo, al pasar el
    respaldo a principal), devuelve el otro proveedor disponible para que el
    admin todavía pueda usar el botón de emergencia.
    """
    try:
        if not order_obj or not order_obj.package_id:
            return ''
        plan = PackageDeliveryPlan.query.filter_by(store_package_id=int(order_obj.package_id)).first()
        routes = get_order_delivery_routes(order_obj)
        code = (plan.backup_provider or '').strip() if plan else ''
        if code in PROVIDER_LABELS and code in routes:
            return code
        current = _state_provider(_load_delivery_state(order_obj))
        if current:
            for route in routes:
                if route != current and route in PROVIDER_LABELS:
                    return route
        return ''
    except Exception:
        return ''


def get_order_effective_provider(order_obj):
    """Proveedor que la orden está usando o usaría primero si aún no empezó."""
    try:
        state = _load_delivery_state(order_obj)
        provider = _state_provider(state)
        if provider:
            return provider
        routes = get_order_delivery_routes(order_obj)
        return routes[0] if routes else ''
    except Exception:
        return ''


def manual_backup_blocker(order_obj):
    """Motivo por el que NO se debe mandar a mano al respaldo, o ''.

    A diferencia de `delivery_reset_blocker`, deja pasar los intentos en curso
    o dudosos: ese es justo el caso del botón de emergencia (el principal tarda
    y el admin decide entregar por el respaldo). Lo que sí bloquea es una
    entrega YA confirmada, un código ya entregado o un PIN reservado.
    """
    try:
        state = _load_delivery_state(order_obj)
        steps = [s for s in (state.get('steps') or []) if isinstance(s, dict)]
        delivered = sum(1 for s in steps if s.get('success'))
        if delivered:
            return f'ya tiene {delivered} recarga(s) confirmada(s) por el proveedor'
        if state.get('success'):
            return 'la orden ya figura como entregada'
        if getattr(order_obj, 'pin_delivered', None):
            return 'ya tiene un código entregado al cliente'
        if Pin.query.filter_by(order_id=order_obj.id, is_used=False).first():
            return 'hay un PIN reservado sin confirmar'
        return ''
    except Exception:
        return 'no se pudo revisar el estado de la entrega'


def _rev_step_was_ambiguous(step):
    """True si algún intento de este paso terminó sin saber si Revendedores
    recargó o no (timeout, error de red, "procesando" sin confirmar). Mientras
    haya duda NO se puede pasar la orden a otro proveedor: se entregaría dos
    veces. Los pasos guardados antes de existir este dato se juzgan por sus
    intentos: si todos fueron rechazos explícitos por saldo, no hay duda."""
    if not isinstance(step, dict):
        return False
    if 'ambiguous_attempt' in step:
        return bool(step.get('ambiguous_attempt'))
    # Paso guardado antes de existir la marca: si Revendedores respondió un
    # rechazo definitivo (ID inválido, paquete de baja, 'fallida'), esa
    # respuesta fue síncrona y explícita: no hay duda, y el admin tiene que
    # poder corregir el ID como siempre pudo.
    if step.get('blocked_cause'):
        return False
    attempts = int(step.get('rev_attempt') or 0)
    return attempts > int(step.get('transient_failures') or 0) and not step.get('success')


def _rev_rejection_flags(steps, step_index, step, cause):
    """Señales para el despachador: Revendedores rechazó de forma definitiva
    y, si no hubo ninguna recarga ni duda, la orden puede pasar al respaldo."""
    steps_done = sum(1 for s in steps if s.get('success'))
    return {
        'provider': 'revendedores',
        'definitive_rejection': True,
        'rejection_cause': cause,
        'steps_done': steps_done,
        'safe_to_switch': step_index == 0 and steps_done == 0 and not step.get('ambiguous_attempt'),
    }


def _order_is_code_section(order):
    """La orden es de la sección de códigos de la web (categoría 'tarjetas')."""
    category = order.game.category if order.game else None
    return bool(category and (category.slug or '').lower() == 'tarjetas')


def _save_revendedores_codes(order, raw_codes):
    """Guarda en la orden el código que Revendedores devuelve en `redeemed_pin`.

    Solo para la sección de códigos (tarjetas): en las recargas por ID ese
    campo trae un recibo, no un código. Sin esto la orden quedaba 'completada'
    y pagada, pero el cliente nunca veía su código. Se guarda cifrado, igual
    que los PINs propios, y sin repetir códigos ya guardados.
    """
    if not _order_is_code_section(order):
        return
    codes = [c.strip() for c in str(raw_codes or '').split('\n') if c.strip()]
    if not codes:
        return
    existing = order.pin_delivered or ''
    ok, plain = decrypt_code_checked(existing)
    if existing and not ok:
        # No se pudo descifrar con la clave actual: no se reescribe la orden
        # para no borrar los códigos que ya tenía.
        current_app.logger.error(
            'No se pudo descifrar el código de la orden %s; no se agregan los códigos de Revendedores.',
            getattr(order, 'id', '?'),
        )
        return
    current = [c for c in plain.split('\n') if c.strip()]
    for code in codes:
        if code not in current:
            current.append(code)
    order.pin_delivered = encrypt_code('\n'.join(current))


def _load_revendedores_auto_response(order, catalog_items, base_state=None):
    auto_resp = {}
    if isinstance(base_state, dict):
        auto_resp = dict(base_state)
    else:
        try:
            auto_resp = json.loads(order.automation_response or '{}')
        except Exception:
            auto_resp = {}

    existing_steps = auto_resp.get('steps') if isinstance(auto_resp.get('steps'), list) else []
    steps = []

    for idx, item in enumerate(catalog_items):
        current = existing_steps[idx] if idx < len(existing_steps) and isinstance(existing_steps[idx], dict) else {}
        steps.append({
            'slot': idx + 1,
            'catalog_id': item.id,
            'remote_product_id': item.remote_product_id,
            'remote_product_name': item.remote_product_name or '',
            'remote_package_id': item.remote_package_id,
            'remote_package_name': item.remote_package_name or '',
            'success': bool(current.get('success')),
            'pending_verification': bool(current.get('pending_verification')),
            'rev_attempt': int(current.get('rev_attempt') or 0),
            'external_order_id': current.get('external_order_id') or '',
            'player_name': current.get('player_name') or '',
            'reference_no': current.get('reference_no') or '',
            'order_id': current.get('order_id'),
            'error': current.get('error') or '',
            'verified': bool(current.get('verified')),
            'blocked_cause': current.get('blocked_cause') or '',
            # Reintento automático de rechazos temporales (proveedor sin saldo).
            'transient_failures': int(current.get('transient_failures') or 0),
            'retry_after': current.get('retry_after') or '',
            'first_transient_at': current.get('first_transient_at') or '',
            'ambiguous_attempt': _rev_step_was_ambiguous(current),
        })

    if not existing_steps and auto_resp.get('source') == 'revendedores_api' and steps:
        steps[0].update({
            'success': bool(auto_resp.get('success')),
            'pending_verification': bool(auto_resp.get('pending_verification')),
            'rev_attempt': int(auto_resp.get('rev_attempt') or 0),
            'external_order_id': auto_resp.get('external_order_id') or '',
            'player_name': auto_resp.get('player_name') or '',
            'reference_no': auto_resp.get('reference_no') or '',
            'order_id': auto_resp.get('order_id'),
            'error': auto_resp.get('error') or '',
            'verified': bool(auto_resp.get('verified')),
            'blocked_cause': auto_resp.get('blocked_cause') or '',
        })

    auto_resp['source'] = 'revendedores_api'
    auto_resp['steps'] = steps
    auto_resp['pending_verification'] = any(step.get('pending_verification') for step in steps)
    auto_resp['current_step_index'] = next((idx for idx, step in enumerate(steps) if not step.get('success')), None)
    auto_resp['step_count'] = len(steps)
    return auto_resp


MAX_REV_RETRIES = 3
REV_STATUS_CHECK_TIMEOUT = 15

# Errores de Revendedores que no tiene sentido reintentar: el problema no es
# la red ni un pico de carga, es un dato que no va a cambiar solo. Antes todos
# estos quemaban los 3 intentos automáticos (con su espera) antes de rendirse,
# y al admin le llegaba un mensaje genérico de "reintentos agotados" en vez
# del motivo real. Casos vistos en producción: mapeos que apuntan a paquetes
# que Revendedores ya dio de baja, IDs de jugador inválidos y saldo agotado.
_REV_NON_RETRYABLE_PATTERNS = (
    ('no encontrado', 'mapping'),
    ('inactivo', 'mapping'),
    ('not found', 'mapping'),
    ('id de jugador inválido', 'player'),
    ('id de jugador invalido', 'player'),
    ('verifica el id de jugador', 'player'),
    ('verifica el id del jugador', 'player'),
    ('verificar el id de jugador', 'player'),
    ('verificar el id del jugador', 'player'),
    ('invalid player', 'player'),
    ('usuario no existe', 'player'),
    ('user id não existe', 'player'),
    ('user id nao existe', 'player'),
)

# Mensajes (de cualquier proveedor) que significan que el ID/zona del jugador
# no sirve y hay que pedirle al cliente que lo corrija. Se compara en
# minúsculas y sin tildes para atrapar variantes de redacción.
_PLAYER_ERROR_PATTERNS = (
    'id de jugador inválido', 'id de jugador invalido',
    'id del jugador inválido', 'id del jugador invalido',
    'verifica el id de jugador', 'verifica el id del jugador',
    'verificar el id de jugador', 'verificar el id del jugador',
    'revisa el id de jugador', 'revisa el id del jugador',
    'id de jugador no existe', 'id de jugador no encontrado',
    'id del jugador no existe', 'id del jugador no encontrado',
    'usuario no existe', 'jugador no existe', 'jugador no encontrado',
    'invalid player', 'player not found', 'player does not exist',
    'player_id not found', 'invalid player id', 'invalid_player',
    'player_not_found', 'target_not_found', 'invalid_target',
    'user id não existe', 'user id nao existe',
    'zona inválida', 'zona invalida', 'invalid zone', 'invalid_zone',
    'servidor inválido', 'servidor invalido', 'invalid server',
)

_REV_NON_RETRYABLE_HINTS = {
    'mapping': (
        'El paquete ya no existe en Revendedores. Vuelve a sincronizar el catálogo '
        '(Admin → Revendedores → Sincronizar) y revisa el mapeo de este paquete.'
    ),
    'player': 'El cliente puede corregir el ID desde su orden; si no, verifica el ID del jugador antes de reintentar.',
    'balance': 'Recarga saldo en Revendedores y vuelve a darle Aprobar: la aprobación manual reintenta esta recarga.',
}

# Rechazos TEMPORALES: el proveedor no pudo en ese momento (sin saldo, de su
# lado o del nuestro, o saturado). Antes se trataban como definitivos y la
# orden quedaba bloqueada para siempre: cuando el proveedor volvía a tener
# saldo, las órdenes nuevas salían solas pero las viejas se quedaban
# pendientes. Ahora se reintentan solas cada REV_TRANSIENT_RETRY_SECONDS
# durante REV_TRANSIENT_MAX_HOURS.
_REV_TRANSIENT_PATTERNS = (
    'intenta nuevamente', 'intente nuevamente', 'intentalo nuevamente', 'inténtalo nuevamente',
    'try again', 'no se pudo completar', 'saldo insuficiente', 'insufficient credits',
    'insufficient balance', 'sin saldo', 'temporalmente', 'temporarily', 'timeout',
    # Canje de Free Fire ID en duda en Hype («... para evitar doble canje»).
    # Seguro de reintentar desde 2026-12-18: Revendedores deja el PIN reservado
    # para ese jugador y el reintento usa EL MISMO PIN (un PIN se canjea una
    # sola vez), así que no hay doble entrega.
    'doble canje', 'sin confirmacion final', 'sin respuesta final',
    # Hype (canje de Free Fire ID) puede responder un error temporal DESPUÉS
    # de enviar el canje: es un intento en duda (pudo o no haberse canjeado).
    # Se reintenta solo, siempre consultando antes el estado del intento.
    'error temporal', 'hyper respondio', 'despues de enviar el canje',
    # Respuesta genérica de Revendedores cuando la recarga falla en su lado
    # («Recharge status='error'»). Antes se tomaba como rechazo definitivo y
    # había que confirmar a mano en Revendedores; ahora se reintenta solo
    # consultando antes el estado del intento (ver _rev_transient_is_ambiguous).
    "recharge status='error'", 'recharge status="error"',
)
REV_TRANSIENT_RETRY_SECONDS = 30
REV_TRANSIENT_MAX_HOURS = 24


def _rev_transient_is_ambiguous(message):
    """True si el error temporal ocurrió DESPUÉS de enviar el canje/recarga:
    el intento pudo haberse completado. Antes de generar otro intento hay que
    confirmar en el proveedor cómo terminó el anterior."""
    text = str(message or '').strip().lower()
    return any(needle in text for needle in (
        'doble canje', 'sin confirmacion final', 'sin respuesta final',
        'error temporal', 'hyper respondio', 'despues de enviar el canje',
        "recharge status='error'", 'recharge status="error"',
    ))


def _rev_retry_every_label(seconds=None):
    """Texto para las notas: 60 -> '60 segundos', 120 -> '2 minutos'."""
    seconds = max(1, int(REV_TRANSIENT_RETRY_SECONDS if seconds is None else seconds))
    if seconds % 60 == 0 and seconds >= 120:
        return f'{seconds // 60} minutos'
    return f'{seconds} segundos'


def is_transient_revendedores_error(message):
    text = str(message or '').strip().lower()
    return bool(text) and any(needle in text for needle in _REV_TRANSIENT_PATTERNS)


def _fold_error_text(message):
    text = str(message or '').strip().lower()
    for accented, plain in (
        ('á', 'a'), ('é', 'e'), ('í', 'i'), ('ó', 'o'), ('ú', 'u'), ('ü', 'u'), ('ñ', 'n'),
    ):
        text = text.replace(accented, plain)
    return text


def classify_player_error(message):
    """True si el mensaje del proveedor indica ID/zona de jugador inválida."""
    text = _fold_error_text(message)
    if not text:
        return False
    return any(needle in text for needle in _PLAYER_ERROR_PATTERNS)


def classify_revendedores_error(message):
    """Devuelve la causa si el error es definitivo, o None si vale reintentar."""
    text = _fold_error_text(message)
    if not text:
        return None
    if classify_player_error(text):
        return 'player'
    for needle, cause in _REV_NON_RETRYABLE_PATTERNS:
        if _fold_error_text(needle) in text:
            return cause
    return None


def _player_target_sig(order):
    return f'{str(getattr(order, "player_id", "") or "").strip()}|{str(getattr(order, "zone_id", "") or "").strip()}'


def notify_player_fix_once(order, auto_resp):
    """Avisa al cliente (correo, campana y push) que debe corregir su ID.
    Se hace una sola vez por bloqueo/ID: si el scheduler vuelve a tocar la
    orden bloqueada no repite el aviso."""
    sig = _player_target_sig(order)
    if auto_resp.get('player_fix_notified_sig') == sig:
        return False
    auto_resp['player_fix_notified_sig'] = sig
    try:
        notify_order_needs_player_fix(order)
    except Exception:
        try:
            current_app.logger.warning(
                '[Order] no se pudo avisar al cliente que corrija el ID de la orden %s',
                getattr(order, 'order_number', '?'), exc_info=True,
            )
        except Exception:
            pass
    return True


def reset_order_delivery_for_player_fix(order):
    """Limpia el bloqueo por ID inválido para reintentar con el ID corregido.

    No borra `automation_response` completo: conserva los pasos ya entregados,
    los contadores de intentos y el historial. Así el próximo intento de
    Revendedores usa un `external_order_id` nuevo (no reutiliza el del ID
    equivocado) y Central One genera una llave de idempotencia nueva. El pago
    verificado, el descuento y los montos no se tocan."""
    try:
        state = json.loads(order.automation_response or '{}')
    except (TypeError, ValueError):
        state = {}
    if not isinstance(state, dict) or not state:
        order.automation_response = None
        return
    steps = state.get('steps') if isinstance(state.get('steps'), list) else []
    cleared = 0
    for step in steps:
        if not isinstance(step, dict):
            continue
        if str(step.get('blocked_cause') or '').strip().lower() != 'player':
            continue
        step.update({
            'blocked_cause': '',
            'error': '',
            'pending_verification': False,
            'ambiguous_attempt': False,
            'retry_after': '',
            'next_check_at': '',
            'external_order_id': '',
            'remote_order_id': '',
            'idempotency_key': '',
        })
        cleared += 1
    if not cleared:
        idx = state.get('current_step_index')
        if isinstance(idx, int) and 0 <= idx < len(steps) and isinstance(steps[idx], dict):
            step = steps[idx]
            if not step.get('success'):
                step.update({
                    'blocked_cause': '', 'error': '', 'pending_verification': False,
                    'ambiguous_attempt': False, 'retry_after': '', 'next_check_at': '',
                    'external_order_id': '', 'remote_order_id': '', 'idempotency_key': '',
                })
    state['blocked_cause'] = ''
    state['last_error'] = ''
    # Estados viejos planos (sin lista `steps`): limpian también el intento
    # anterior de arriba para no reutilizar su external_order_id.
    state['external_order_id'] = ''
    state['error'] = ''
    state['pending_verification'] = any(bool(s.get('pending_verification')) for s in steps if isinstance(s, dict))
    state.pop('player_fix_notified_sig', None)
    order.automation_response = json.dumps(state)


def _check_revendedores_attempt_status(base_url, api_key, external_order_id):
    """Consulta en Revendedores el estado real de un intento previo.

    Se usa antes de disparar un nuevo intento de recarga: si el intento
    anterior en realidad sí se procesó del lado de Revendedores (pero
    nuestra respuesta se perdió por timeout, caída del worker, etc.),
    evita ejecutar una segunda recarga duplicada para el mismo paso.

    Devuelve (datos, respondio): `datos` es el intento si Revendedores lo
    encontró (None si no existe allá); `respondio` es False cuando no se pudo
    preguntar (red, timeout, respuesta rara). Son casos distintos: "no
    existe" permite un intento nuevo, "no se sabe" no.
    """
    if not external_order_id:
        return None, True
    try:
        resp = requests.get(
            f'{base_url}/api/v1/order-status',
            params={'external_order_id': external_order_id},
            headers={'X-API-Key': api_key},
            timeout=REV_STATUS_CHECK_TIMEOUT,
        )
        data = resp.json()
    except Exception:
        return None, False
    if not isinstance(data, dict) or not data.get('ok'):
        return None, False
    if not data.get('found'):
        return None, True
    return data, True


def _paused_mid_queue(order, auto_resp, step_index):
    """La orden se pausó en medio de la cola de Revendedores: se guarda lo que YA se entregó (para que al reanudar no se repita) y se detiene sin mandar nada más."""
    if _state_has_activity(auto_resp):
        auto_resp['pending_verification'] = True
        auto_resp['current_step_index'] = step_index
        order.automation_response = json.dumps(auto_resp)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
    return paused_result(order)


def process_revendedores_queue(order, base_state=None, force=False):
    """Avanza la cola de recargas de Revendedores para `order`.

    Hace como máximo UNA llamada de red por invocación (una consulta de
    estado, o un intento de recarga) y regresa de inmediato — nunca
    reintenta en un loop bloqueante dentro del mismo request. Los
    reintentos posteriores los dispara quien vuelva a llamar a esta
    función: el scheduler de recuperación en segundo plano, el polling de
    /admin/orders, o una aprobación manual. Esto evita que un solo request
    HTTP quede bloqueado varios minutos esperando 2-3 intentos seguidos
    (lo cual, con el timeout por defecto de Gunicorn de 30s, terminaba
    matando el worker a mitad de la operación).

    `force=True` (usado por approve_order, es decir una acción explícita:
    aprobación manual o el primer intento automático tras verificar el
    pago) ignora el límite de reintentos y siempre intenta una vez más.
    `force=False` (usado por el scheduler y el polling pasivo) respeta el
    límite para no bombardear Revendedores indefinidamente si un paso
    quedó roto de forma permanente.
    """
    catalog_items = get_order_auto_mappings(order)
    if not catalog_items:
        return None

    base_url, api_key, _, recharge_path = get_revendedores_env()
    auto_resp = _load_revendedores_auto_response(order, catalog_items, base_state=base_state)
    steps = auto_resp.get('steps') or []

    if not base_url or not api_key:
        auto_resp['pending_verification'] = False
        auto_resp['last_error'] = 'Revendedores API no configurada.'
        order.automation_response = json.dumps(auto_resp)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
        return {
            'ok': False,
            'changed': False,
            'pending_verification': False,
            'message': 'Revendedores API no configurada.',
            'category': 'warning',
            'provider': 'revendedores',
            'definitive_rejection': True,
            'rejection_cause': 'config',
            'steps_done': sum(1 for s in steps if s.get('success')),
            'safe_to_switch': not any(s.get('success') or s.get('external_order_id') for s in steps),
        }

    for step_index, step in enumerate(steps):
        if step.get('success'):
            continue

        # Pausa de emergencia: se revisa antes de CADA paso, también el 2.º o 3.º de una orden con varios pasos.
        if order_paused_now(order):
            return _paused_mid_queue(order, auto_resp, step_index)

        # Si este paso ya quedó marcado como rechazo DEFINITIVO (ID
        # inválido, paquete dado de baja), no se vuelve a llamar a
        # Revendedores aunque se dispare este proceso otra vez (p.ej. el
        # admin le da "Aprobar" de nuevo esperando que ahora sí funcione).
        # Antes esto SÍ se reintentaba en cada llamada nueva, aunque la
        # nota ya dijera "no se reintenta automáticamente" — de ahí que la
        # misma nota apareciera duplicada varias veces. Se limpia solo si
        # se corrige el ID del jugador (eso borra automation_response, ver
        # order_update_player_id).
        #
        # Excepción: los bloqueos que en realidad eran TEMPORALES — por
        # saldo (402) o "No se pudo completar la recarga. Intenta nuevamente
        # en unos minutos", que es lo que responde el proveedor sin saldo —
        # se arreglan sin tocar la orden (recargando la billetera), así que
        # se desbloquean y pasan al reintento automático cada
        # REV_TRANSIENT_RETRY_SECONDS; una aprobación explícita (force) lo
        # intenta ya. No duplica recargas: un intento rechazado nunca creó
        # la orden del lado de Revendedores, el chequeo de order-status de
        # abajo lo confirma antes del POST, y el intento nuevo lleva otro
        # external_order_id (-s{paso}-{n}).
        blocked_cause = step.get('blocked_cause')
        if blocked_cause and blocked_cause not in ('player', 'mapping') and (
                blocked_cause == 'balance' or is_transient_revendedores_error(step.get('error'))):
            step['blocked_cause'] = ''
            auto_resp['blocked_cause'] = ''
            if not step.get('first_transient_at'):
                step['first_transient_at'] = datetime.utcnow().isoformat()
            if force:
                retry_no = int(step.get('rev_attempt') or 0) + 1
                order.notes = ((order.notes or '') + f'\n[Revendedores API][Paso {step_index + 1}] Reintento manual (intento {retry_no}) tras rechazo por saldo insuficiente.').strip()
            blocked_cause = ''

        if blocked_cause:
            if blocked_cause == 'player' and notify_player_fix_once(order, auto_resp):
                order.automation_response = json.dumps(auto_resp)
                order.updated_at = datetime.utcnow()
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
            hint = _REV_NON_RETRYABLE_HINTS.get(blocked_cause) or 'Corrige el ID del jugador (u otro dato) antes de reintentar.'
            return {
                'ok': False,
                'changed': False,
                'pending_verification': False,
                'current_step_index': step_index,
                'blocked_cause': blocked_cause,
                'message': (
                    f"Revendedores ya rechazó esta recarga en el paso {step_index + 1}: {step.get('error') or 'rechazo definitivo'}. "
                    + hint
                ),
                'category': 'danger',
                **_rev_rejection_flags(steps, step_index, step, blocked_cause),
            }

        # Si el paso ya tenía un intento previo (procesando, error de red,
        # error de la API), confirmar con Revendedores antes de generar uno
        # nuevo — así no duplicamos la recarga si aquel intento sí se
        # procesó pero no llegamos a registrar el éxito de nuestro lado.
        previous_ext_id = step.get('external_order_id') or ''
        if previous_ext_id:
            confirmed, answered = _check_revendedores_attempt_status(base_url, api_key, previous_ext_id)
            if not answered and step.get('ambiguous_attempt'):
                # El intento anterior quedó en duda (timeout, error de red,
                # "procesando") y ahora tampoco se pudo preguntar cómo
                # terminó. Antes se mandaba igual un intento nuevo: si el
                # anterior sí había recargado, el cliente recibía DOS veces.
                # Se espera y se vuelve a preguntar en el próximo ciclo.
                step['pending_verification'] = True
                auto_resp['pending_verification'] = True
                auto_resp['current_step_index'] = step_index
                auto_resp['external_order_id'] = previous_ext_id
                order.automation_response = json.dumps(auto_resp)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                return {
                    'ok': False,
                    'changed': False,
                    'pending_verification': True,
                    'current_step_index': step_index,
                    'message': (f'No se pudo confirmar con Revendedores cómo terminó el intento anterior del paso '
                                f'{step_index + 1} ({previous_ext_id}). No se manda otra recarga hasta saberlo; '
                                'se vuelve a revisar sola.'),
                    'category': 'warning',
                }
            if confirmed:
                confirmed_status = (confirmed.get('status') or '').strip().lower()
                confirmed_order = confirmed.get('order') or {}

                if confirmed_status == 'completada':
                    _save_revendedores_codes(order, confirmed_order.get('redeemed_pin'))
                    step.update({
                        'success': True,
                        'pending_verification': False,
                        'player_name': confirmed_order.get('player_name', step.get('player_name', '')),
                        'reference_no': confirmed_order.get('reference_no', step.get('reference_no', '')),
                        'verified': True,
                        'error': '',
                    })
                    order.notes = ((order.notes or '') + f'\n[Revendedores API][Paso {step_index + 1}] Confirmado como completado al reintentar (intento previo {previous_ext_id}).').strip()
                    continue  # este paso ya quedó resuelto, seguir con el siguiente

                if confirmed_status == 'procesando':
                    auto_resp['pending_verification'] = True
                    auto_resp['current_step_index'] = step_index
                    auto_resp['external_order_id'] = previous_ext_id
                    order.automation_response = json.dumps(auto_resp)
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                    return {
                        'ok': False,
                        'changed': False,
                        'pending_verification': True,
                        'current_step_index': step_index,
                        'message': f'La recarga del paso {step_index + 1} sigue en estado "procesando" en Revendedores.',
                        'category': 'warning',
                    }

                # 'fallida' u otro estado → confirmado que el intento
                # anterior no se completó (y Revendedores ya reembolsó su
                # saldo). Antes se generaba un intento nuevo a ciegas, aunque
                # el motivo fuera un ID inválido (el intento nuevo iba a
                # fallar igual). Si el error confirma que el problema es el
                # ID/zona, se bloquea para que el cliente lo corrija.
                if confirmed_status == 'fallida':
                    confirmed_error = str(confirmed_order.get('error') or '').strip()
                    if classify_player_error(confirmed_error):
                        step.update({
                            'success': False,
                            'pending_verification': False,
                            'error': confirmed_error,
                            'blocked_cause': 'player',
                            'ambiguous_attempt': False,  # se confirmó que no recargó
                            'order_id': confirmed_order.get('id') or step.get('order_id'),
                            'reference_no': confirmed_order.get('reference_no') or step.get('reference_no', ''),
                        })
                        auto_resp['pending_verification'] = False
                        auto_resp['current_step_index'] = step_index
                        auto_resp['external_order_id'] = previous_ext_id
                        auto_resp['last_error'] = confirmed_error
                        auto_resp['blocked_cause'] = 'player'
                        note = (
                            f'[Revendedores API][Paso {step_index + 1}] Revendedores confirmó que el intento '
                            f'{previous_ext_id} falló: {confirmed_error}. No se reintenta automáticamente; '
                            'el cliente puede corregir el ID desde su orden.'
                        )
                        if note not in (order.notes or ''):
                            order.notes = ((order.notes or '') + '\n' + note).strip()
                        notify_player_fix_once(order, auto_resp)
                        order.automation_response = json.dumps(auto_resp)
                        order.updated_at = datetime.utcnow()
                        db.session.commit()
                        hint = _REV_NON_RETRYABLE_HINTS.get('player', '')
                        return {
                            'ok': False,
                            'changed': False,
                            'pending_verification': False,
                            'current_step_index': step_index,
                            'blocked_cause': 'player',
                            'message': (
                                f'Revendedores confirmó que la recarga del paso {step_index + 1} falló: '
                                f'{confirmed_error}. {hint}'
                            ).strip(),
                            'category': 'danger',
                            **_rev_rejection_flags(steps, step_index, step, 'player'),
                        }
                    step['ambiguous_attempt'] = False  # se confirmó que no recargó

        # Rechazo temporal anterior: se espera REV_TRANSIENT_RETRY_SECONDS
        # entre intentos (sin llamar a Revendedores), y tras
        # REV_TRANSIENT_MAX_HOURS se deja para revisión manual. El admin
        # ("Aprobar") siempre puede forzar un intento ya.
        if not force and step.get('retry_after'):
            try:
                retry_after = datetime.fromisoformat(step['retry_after'])
            except (TypeError, ValueError):
                retry_after = None
            if retry_after and datetime.utcnow() < retry_after:
                return {
                    'ok': False,
                    'changed': False,
                    'pending_verification': True,
                    'current_step_index': step_index,
                    'message': (f'El proveedor no pudo completar la recarga hace poco; '
                                f'se reintentará sola en {_rev_retry_every_label()}.'),
                    'category': 'warning',
                }
        if not force and step.get('first_transient_at'):
            try:
                first_transient = datetime.fromisoformat(step['first_transient_at'])
            except (TypeError, ValueError):
                first_transient = None
            if first_transient and datetime.utcnow() - first_transient > timedelta(hours=REV_TRANSIENT_MAX_HOURS):
                return {
                    'ok': False,
                    'changed': False,
                    'pending_verification': False,
                    'current_step_index': step_index,
                    'message': (f'El proveedor no pudo completar esta recarga durante {REV_TRANSIENT_MAX_HOURS} h: '
                                'se dejó de reintentar sola. Dale "Aprobar" para intentarlo de nuevo.'),
                    'category': 'danger',
                }

        prior_attempts = int(step.get('rev_attempt') or 0)
        # Los rechazos temporales no gastan los reintentos normales.
        counted_attempts = prior_attempts - int(step.get('transient_failures') or 0)
        if not force and counted_attempts >= MAX_REV_RETRIES:
            auto_resp['pending_verification'] = False
            auto_resp['current_step_index'] = step_index
            auto_resp['last_error'] = step.get('error') or 'Se agotaron los reintentos automáticos.'
            order.automation_response = json.dumps(auto_resp)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
            return {
                'ok': False,
                'changed': False,
                'pending_verification': False,
                'current_step_index': step_index,
                'message': (
                    f'Se agotaron los {MAX_REV_RETRIES} reintentos automáticos en el paso {step_index + 1}: '
                    f'{step.get("error") or "sin detalle"}. Requiere revisión manual.'
                ),
                'category': 'danger',
            }

        rev_attempt = prior_attempts + 1
        ext_order_id = f'{order.order_number}-s{step_index + 1}-{rev_attempt}'

        rev_payload = {
            'product_id': step.get('remote_product_id'),
            'package_id': step.get('remote_package_id'),
            'player_id': str(order.player_id or '').strip(),
            'external_order_id': ext_order_id,
        }
        if order.zone_id:
            rev_payload['player_id2'] = str(order.zone_id).strip()

        try:
            resp = requests.post(
                f'{base_url}{recharge_path}',
                json=rev_payload,
                headers={'X-API-Key': api_key, 'Content-Type': 'application/json'},
                timeout=120,
            )
            # Revendedores siempre responde JSON, incluso en 4xx/5xx (402
            # saldo insuficiente, 422 recarga fallida, etc.) — hay que
            # parsearlo siempre. Antes esto se saltaba cuando resp.ok era
            # False, así que el campo 'status': 'fallida' nunca se leía y
            # una recarga rechazada de forma definitiva (ID inválido, sin
            # stock...) se trataba igual que un timeout de red ambiguo.
            try:
                rev_data = resp.json()
            except Exception:
                rev_data = {}
            rev_ok = rev_data.get('ok', False)
            rev_status = (rev_data.get('status') or '').strip().lower()

            # ⚠️ La API whitelabel responde el 202 "en proceso" con ok=False,
            # status='procesando' y pending=True (juegos dinámicos que el
            # proveedor confirma después). NO es un fallo: antes esto caía en
            # la rama de error de abajo, anotaba "Intento N falló: your
            # request has been submited..." y quemaba un reintento, aunque la
            # recarga siguiera viva y terminara completándose. El webhook de
            # Revendedores o el scheduler confirman después vía order-status.
            if rev_status == 'procesando' or rev_data.get('pending'):
                player_name = rev_data.get('player_name', '')
                ref_no = rev_data.get('reference_no', '')
                step.update({
                    'success': False,
                    'pending_verification': True,
                    'rev_attempt': rev_attempt,
                    'external_order_id': ext_order_id,
                    'player_name': player_name,
                    'reference_no': ref_no,
                    'order_id': rev_data.get('order_id'),
                    'error': 'Recarga aceptada pero en estado "procesando" en Revendedores. Verificar manualmente.',
                    'ambiguous_attempt': True,  # aceptada: aún puede completarse
                })
                auto_resp['pending_verification'] = True
                auto_resp['current_step_index'] = step_index
                auto_resp['external_order_id'] = ext_order_id
                auto_resp['last_error'] = step['error']
                order.automation_response = json.dumps(auto_resp)
                order.notes = ((order.notes or '') + f'\n[Revendedores API][Paso {step_index + 1}] Recarga en estado "procesando" (intento {rev_attempt}). Ref: {ref_no or "N/A"}, Player: {player_name or "N/A"}. Pendiente de verificación.').strip()
                db.session.commit()
                return {
                    'ok': False,
                    'changed': False,
                    'pending_verification': True,
                    'current_step_index': step_index,
                    'message': f'Revendedores aceptó la recarga en el paso {step_index + 1} pero está en estado "procesando". Verifica manualmente antes de continuar.',
                    'category': 'warning',
                }

            if rev_ok:
                # rev_status vacío (API antigua) o 'completada' → éxito real
                player_name = rev_data.get('player_name', '')
                ref_no = rev_data.get('reference_no', '')
                _save_revendedores_codes(order, rev_data.get('redeemed_pin'))
                step.update({
                    'success': True,
                    'pending_verification': False,
                    'rev_attempt': rev_attempt,
                    'external_order_id': ext_order_id,
                    'player_name': player_name,
                    'reference_no': ref_no,
                    'order_id': rev_data.get('order_id'),
                    'verified': True,
                    'error': '',
                })
                retry_suffix = f' (intento {rev_attempt})' if rev_attempt > 1 else ''
                note = f"[Revendedores API][Paso {step_index + 1}] Ref: {ref_no}, Player: {player_name}{retry_suffix}" if (ref_no or player_name) else f"[Revendedores API][Paso {step_index + 1}] Recarga completada{retry_suffix}."
                order.notes = ((order.notes or '') + '\n' + note).strip()
                continue  # éxito → pasar al siguiente paso

            # Revendedores respondió con error para este intento. Cuando ya
            # trae 'status': 'fallida' es un rechazo definitivo y
            # sincrónico (Revendedores ya reembolsó su saldo del lado de
            # ellos) — no ambiguo como un timeout, así que no vale la pena
            # reintentar solo: el mismo player_id va a fallar otra vez.
            rev_error = rev_data.get('error') or (resp.text[:200] if not rev_data else 'Error desconocido')
            rev_reported_status = str(rev_data.get('status') or '').strip().lower()
            non_retryable_cause = classify_revendedores_error(rev_error)

            # Se detiene aquí sin importar `force`: force solo debía saltar
            # el LÍMITE de reintentos para fallas ambiguas, no hacer que
            # ignoremos un rechazo que Revendedores mismo acaba de
            # confirmar como definitivo. Si alguien quiere reintentar de
            # todas formas (ID corregido u otro motivo), tendrá que
            # disparar una nueva acción explícita — el próximo intento
            # arrancará limpio porque este paso queda con external_order_id
            # fijado, y el chequeo de arriba lo confirmará como 'fallida'
            # antes de generar uno nuevo.
            #
            # Además del 'fallida' explícito, se corta también cuando el texto
            # del error identifica una causa que no se arregla reintentando
            # (paquete dado de baja, ID inválido, saldo agotado): reintentar
            # solo retrasaba el aviso al admin.
            # Rechazo TEMPORAL (sin saldo, "intenta nuevamente"): no se
            # bloquea; se reintenta solo cada REV_TRANSIENT_RETRY_SECONDS.
            # Seguro: un intento 'fallido' no cobró nada, y el siguiente usa
            # otro external_order_id.
            if not non_retryable_cause and is_transient_revendedores_error(rev_error):
                now = datetime.utcnow()
                step.update({
                    'rev_attempt': rev_attempt,
                    'external_order_id': ext_order_id,
                    'error': rev_error,
                    'success': False,
                    'pending_verification': True,
                    'blocked_cause': '',
                    'transient_failures': int(step.get('transient_failures') or 0) + 1,
                    'retry_after': (now + timedelta(seconds=REV_TRANSIENT_RETRY_SECONDS)).isoformat(),
                    # Un error temporal después de enviar el canje deja el intento
                    # en duda: no se genera otro sin confirmar antes su estado.
                    'ambiguous_attempt': bool(step.get('ambiguous_attempt')) or _rev_transient_is_ambiguous(rev_error),
                })
                if not step.get('first_transient_at'):
                    step['first_transient_at'] = now.isoformat()
                auto_resp['pending_verification'] = True
                auto_resp['current_step_index'] = step_index
                auto_resp['external_order_id'] = ext_order_id
                auto_resp['last_error'] = rev_error
                auto_resp['blocked_cause'] = ''
                order.automation_response = json.dumps(auto_resp)
                # Una sola nota aunque se reintente muchas veces.
                transient_note = (f'[Revendedores API][Paso {step_index + 1}] El proveedor no pudo completar la recarga '
                                  f'(posible falta de saldo): {rev_error}. Se reintentará sola cada '
                                  f'{_rev_retry_every_label()} durante {REV_TRANSIENT_MAX_HOURS} h.')
                if transient_note not in (order.notes or ''):
                    order.notes = ((order.notes or '') + '\n' + transient_note).strip()
                db.session.commit()
                return {
                    'ok': False,
                    'changed': False,
                    'pending_verification': True,
                    'current_step_index': step_index,
                    'message': (f'El proveedor no pudo completar la recarga ahora ({rev_error}). '
                                f'Se reintentará sola cada {_rev_retry_every_label()}.'),
                    'category': 'warning',
                    **_rev_rejection_flags(steps, step_index, step, 'balance'),
                }

            if rev_reported_status == 'fallida' or non_retryable_cause:
                cause = non_retryable_cause or 'rejected'
                hint = _REV_NON_RETRYABLE_HINTS.get(cause, '')
                step.update({
                    'rev_attempt': rev_attempt,
                    'external_order_id': ext_order_id,
                    'error': rev_error,
                    'success': False,
                    'pending_verification': False,
                    'blocked_cause': cause,
                    'ambiguous_attempt': False if cause == 'player' else bool(step.get('ambiguous_attempt')),
                })
                auto_resp['pending_verification'] = False
                auto_resp['current_step_index'] = step_index
                auto_resp['last_error'] = rev_error
                auto_resp['blocked_cause'] = cause
                if cause == 'player':
                    notify_player_fix_once(order, auto_resp)
                    order.updated_at = datetime.utcnow()
                order.automation_response = json.dumps(auto_resp)
                rejection_note = f'[Revendedores API][Paso {step_index + 1}] Revendedores rechazó la recarga: {rev_error}. No se reintenta automáticamente.' + (f' {hint}' if hint else '')
                existing_notes = order.notes or ''
                if rejection_note not in existing_notes:
                    order.notes = (existing_notes + '\n' + rejection_note).strip()
                db.session.commit()
                return {
                    'ok': False,
                    'changed': False,
                    'pending_verification': False,
                    'current_step_index': step_index,
                    'blocked_cause': non_retryable_cause or 'rejected',
                    'message': (
                        f'Revendedores rechazó la recarga en el paso {step_index + 1}: {rev_error}. '
                        + (hint or 'Verifica el ID del jugador u otros datos y reintenta manualmente.')
                    ),
                    'category': 'danger',
                    **_rev_rejection_flags(steps, step_index, step, non_retryable_cause or 'rejected'),
                }

            step['rev_attempt'] = rev_attempt
            step['external_order_id'] = ext_order_id
            step['error'] = rev_error
            step['success'] = False
            step['pending_verification'] = True
            step['ambiguous_attempt'] = True

            auto_resp['pending_verification'] = True
            auto_resp['current_step_index'] = step_index
            auto_resp['external_order_id'] = ext_order_id
            auto_resp['last_error'] = rev_error
            order.automation_response = json.dumps(auto_resp)
            will_retry = rev_attempt < MAX_REV_RETRIES or force
            order.notes = ((order.notes or '') + f'\n[Revendedores API][Paso {step_index + 1}] Intento {rev_attempt} falló: {rev_error}.' + (' Se reintentará automáticamente.' if will_retry else ' Reintentos agotados, requiere revisión manual.')).strip()
            db.session.commit()
            return {
                'ok': False,
                'changed': False,
                'pending_verification': True,
                'current_step_index': step_index,
                'message': f'Revendedores reportó error en el paso {step_index + 1} (intento {rev_attempt}/{MAX_REV_RETRIES}): {rev_error}.',
                'category': 'warning',
            }

        except Exception as exc:
            step['rev_attempt'] = rev_attempt
            step['external_order_id'] = ext_order_id
            step['error'] = str(exc)
            step['success'] = False
            step['pending_verification'] = True
            step['ambiguous_attempt'] = True

            auto_resp['pending_verification'] = True
            auto_resp['current_step_index'] = step_index
            auto_resp['external_order_id'] = ext_order_id
            auto_resp['last_error'] = str(exc)
            order.automation_response = json.dumps(auto_resp)
            will_retry = rev_attempt < MAX_REV_RETRIES or force
            order.notes = ((order.notes or '') + f'\n[Revendedores API][Paso {step_index + 1}] Intento {rev_attempt} falló (error de red): {exc}.' + (' Se reintentará automáticamente.' if will_retry else ' Reintentos agotados, requiere revisión manual.')).strip()
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
            return {
                'ok': False,
                'changed': False,
                'pending_verification': True,
                'current_step_index': step_index,
                'message': f'Error contactando Revendedores API en el paso {step_index + 1} (intento {rev_attempt}/{MAX_REV_RETRIES}): {exc}.',
                'category': 'warning',
            }

    auto_resp['pending_verification'] = False
    auto_resp['current_step_index'] = None
    auto_resp['success'] = True
    order.status = 'completed'
    ensure_minigame_opportunity(order)
    award_points_for_order(order)
    order.automation_response = json.dumps(auto_resp)
    order.updated_at = datetime.utcnow()
    process_affiliate_commission(order)
    db.session.commit()
    try:
        # En la sección de códigos el correo lleva el código que entregó Revendedores.
        rev_code = (decrypt_code(order.pin_delivered) or None) if _order_is_code_section(order) else None
        notify_order_completed(order, order.package, order.game, pin_code=rev_code)
    except Exception:
        pass
    return {
        'ok': True,
        'changed': True,
        'pending_verification': False,
        'message': f'Orden #{order.order_number} completada vía Revendedores API en {len(steps)} paso(s).',
        'category': 'success',
    }


def _load_delivery_state(order):
    try:
        state = json.loads(order.automation_response or '{}')
    except (TypeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _state_provider(state):
    """Proveedor que ya está trabajando en la orden ('' si aún no hay)."""
    provider = str(state.get('provider') or '').strip()
    if provider in PROVIDER_LABELS:
        return provider
    # Órdenes de antes del respaldo: solo existía Revendedores.
    return PROVIDER_REVENDEDORES if state.get('source') == 'revendedores_api' else ''


def _state_has_activity(state):
    """Hay una recarga hecha, en curso o dudosa en el estado de la orden."""
    for step in state.get('steps') or []:
        if not isinstance(step, dict):
            continue
        if (step.get('success') or step.get('pending_verification') or step.get('rev_attempt')
                or step.get('external_order_id') or step.get('remote_order_id') or step.get('idempotency_key')):
            return True
    return False


def delivery_reset_blocker(order):
    """Motivo por el que NO se puede reiniciar la entrega de esta orden, o ''.

    Cambiar el ID del jugador o el paquete borra o rehace el estado de la
    entrega. Si ya se entregó una parte, o hay una recarga en curso o sin
    confirmar, reiniciarla mandaría esas recargas otra vez."""
    state = _load_delivery_state(order)
    steps = [s for s in (state.get('steps') or []) if isinstance(s, dict)]
    delivered = sum(1 for s in steps if s.get('success'))
    if delivered:
        return f'esta orden ya tiene {delivered} recarga(s) entregada(s) por el proveedor'
    for step in steps:
        in_flight_co = bool(step.get('remote_order_id')) or bool(step.get('idempotency_key') and step.get('pending_verification'))
        if in_flight_co or (state.get('source') == 'revendedores_api' and _rev_step_was_ambiguous(step)):
            return 'hay una recarga en curso o sin confirmar con el proveedor'
    if Pin.query.filter_by(order_id=order.id, is_used=False).first():
        return 'hay un PIN reservado de un canje que no se pudo confirmar'
    return ''


def _run_provider_engine(provider, order, base_state, force):
    if provider == PROVIDER_CENTRALONE:
        from .central_one import process_centralone_queue
        return process_centralone_queue(order, base_state=base_state, force=force)
    return process_revendedores_queue(order, base_state=base_state, force=force)


def _fallback_allowed(result):
    """El proveedor confirmó que NO entregó nada y, además, el motivo no es
    del cliente (un ID inválido lo rechazaría cualquier proveedor)."""
    return bool(
        result
        and not result.get('ok')
        and result.get('definitive_rejection')
        and result.get('safe_to_switch')
        and result.get('rejection_cause') != 'player'
    )


def _provider_configured(provider):
    """Si el respaldo no tiene llave, saltar a él solo deja la orden parada en
    un proveedor muerto (y, con un 'sin saldo' de Revendedores, corta el
    reintento cada 5 min que hoy la mantiene viva hasta que se recargue saldo)."""
    try:
        if provider == PROVIDER_CENTRALONE:
            from .central_one import get_centralone_env
            base_url, api_key = get_centralone_env()
            return bool(base_url and api_key)
        base_url, api_key, _, _ = get_revendedores_env()
        return bool(base_url and api_key)
    except Exception:
        return False


def _switch_provider(order, old, new, result, force):
    """Pasa la orden del proveedor `old` al de respaldo `new` y lo intenta ya.

    Solo se llega aquí cuando `old` confirmó que no hizo ninguna recarga, así
    que el cliente no recibe el paquete dos veces. Del proveedor anterior
    queda un resumen en `history` para auditar qué pasó."""
    state = _load_delivery_state(order)
    now_iso = datetime.utcnow().isoformat()
    cause = result.get('rejection_cause') or 'rejected'
    history = list(state.get('history') or [])
    history.append({
        'provider': old,
        'at': now_iso,
        'cause': cause,
        'reason': (result.get('message') or '')[:300],
        'steps': state.get('steps') or [],
    })
    new_state = {
        'provider': new,
        'fallback_from': old,
        'fallback_at': now_iso,
        'history': history[-3:],
    }
    order.automation_response = json.dumps(new_state)
    cause_text = _ROUTE_CAUSE_TEXT.get(cause, 'rechazó la recarga')
    note = (f'[Respaldo] {PROVIDER_LABELS[old]} no pudo entregar esta orden ({cause_text}) y confirmó que no '
            f'recargó nada. Se intenta con {PROVIDER_LABELS[new]}.')
    if note not in (order.notes or ''):
        order.notes = ((order.notes or '') + '\n' + note).strip()
    db.session.commit()

    new_result = _run_provider_engine(new, order, new_state, force)
    if new_result is None:
        return result
    new_result['fallback_used'] = True
    new_result['fallback_from'] = old
    new_result['message'] = (
        f'{PROVIDER_LABELS[old]} no pudo ({cause_text}); la orden pasó a {PROVIDER_LABELS[new]}. '
        + (new_result.get('message') or '')
    ).strip()
    return new_result


def process_order_delivery(order, base_state=None, force=False, force_provider=None):
    """Punto de entrada de la entrega automática de una orden.

    Elige el proveedor (el principal del paquete, o el que ya esté trabajando
    en la orden), avanza su cola de recargas y, si ese proveedor confirma que
    NO entregó nada, pasa la orden al de respaldo. Nunca vuelve al anterior:
    una vez que el respaldo toma la orden, solo él puede entregarla.

    Devuelve el mismo diccionario que `process_revendedores_queue`, o None si
    la orden no tiene ninguna entrega automática configurada.
    """
    routes = get_order_delivery_routes(order)
    if not routes:
        if not _state_provider(_load_delivery_state(order)):
            return None
        # Se quitó el mapeo mientras la orden estaba en curso: seguir sin él
        # podría repetir una recarga ya hecha. Se deja para el admin.
        if _state_has_activity(_load_delivery_state(order)):
            return {
                'ok': False, 'changed': False, 'pending_verification': False,
                'message': ('Esta orden ya tenía una recarga en curso y se quitó el mapeo del paquete. '
                            'Revisa la orden a mano para no recargarla dos veces.'),
                'category': 'danger',
            }
        return None

    # Pausa de emergencia: con la orden en pausa no se manda NADA al proveedor (ni recargas ni consultas) hasta que el admin la reanude.
    if order_paused_now(order):
        return paused_result(order)

    lock_key = f'order_delivery:{order.id}'
    lock_holder = uuid4().hex
    if not acquire_lock(lock_key, ORDER_DELIVERY_LOCK_TTL_SECONDS, lock_holder):
        return {
            'ok': False,
            'changed': False,
            'pending_verification': True,
            'message': 'Esta orden se está procesando en este momento. Se vuelve a revisar sola en unos segundos.',
            'category': 'warning',
        }

    try:
        # Con el lock en la mano, el estado se lee de nuevo: otro proceso pudo
        # avanzar la orden mientras esperábamos.
        db.session.refresh(order)
        if order.status != 'pending':
            return {
                'ok': False, 'changed': False, 'pending_verification': False,
                'message': 'La orden ya no está pendiente.', 'category': 'warning',
            }
        if order.is_paused:
            return paused_result(order)

        state = _load_delivery_state(order)
        provider = _state_provider(state)

        if force_provider:
            wanted = str(force_provider or '').strip()
            if wanted not in PROVIDER_LABELS or wanted not in routes:
                return {
                    'ok': False, 'changed': False, 'pending_verification': False,
                    'message': (f'El proveedor de respaldo {PROVIDER_LABELS.get(wanted, wanted or "?")} '
                                'no está configurado para este paquete.'),
                    'category': 'danger',
                }
            if provider != wanted:
                now_iso = datetime.utcnow().isoformat()
                previous = provider or routes[0]
                history = list(state.get('history') or [])
                history.append({
                    'provider': previous,
                    'at': now_iso,
                    'cause': 'manual_backup',
                    'reason': 'Cambio manual del admin al proveedor de respaldo.',
                    'steps': state.get('steps') or [],
                })
                state = {
                    'provider': wanted,
                    'manual_switch_from': previous,
                    'manual_switch_at': now_iso,
                    'manual_switch': True,
                    'history': history[-3:],
                }
                order.automation_response = json.dumps(state)
                note = (
                    f'[Admin] Aprobación manual con el respaldo: '
                    f'{PROVIDER_LABELS.get(previous, previous)} → {PROVIDER_LABELS[wanted]}. '
                    'El admin confirmó el riesgo de una recarga doble.'
                )
                if note not in (order.notes or ''):
                    order.notes = ((order.notes or '') + '\n' + note).strip()
                order.updated_at = datetime.utcnow()
                db.session.commit()
                provider = wanted

        if provider and provider not in routes:
            if _state_has_activity(state):
                return {
                    'ok': False, 'changed': False, 'pending_verification': False,
                    'message': (f'Esta orden ya tenía una recarga en curso con {PROVIDER_LABELS[provider]} y se '
                                'quitó su mapeo. Revisa la orden a mano para no recargarla dos veces.'),
                    'category': 'danger',
                }
            provider = ''
        if not provider:
            provider = routes[0]

        base = dict(state)
        base['provider'] = provider
        result = _run_provider_engine(provider, order, base, force)

        tried = {provider} | {h.get('provider') for h in state.get('history') or [] if isinstance(h, dict)}
        if force_provider:
            # Elección manual: si el respaldo falla, la orden NO vuelve sola al
            # principal que el admin estaba evitando. El admin decide después.
            remaining = []
        else:
            remaining = [code for code in routes[routes.index(provider) + 1:] if code not in tried] if provider in routes else []
        if remaining and _fallback_allowed(result) and _provider_configured(remaining[0]):
            return _switch_provider(order, provider, remaining[0], result, force)
        return result
    finally:
        release_lock(lock_key, lock_holder)


def get_revendedores_env():
    base_url = current_app.config.get('REVENDEDORES_BASE_URL', '').rstrip('/')
    api_key = current_app.config.get('REVENDEDORES_API_KEY', '')
    catalog_path = '/api/v1/products'
    recharge_path = '/api/v1/recharge'
    return base_url, api_key, catalog_path, recharge_path


def approve_order(order, delivery_proof_path=None, force_provider=None):
    """Aprueba/completa una orden pendiente.

    Protegido con un lock por orden en la BD: dos disparadores casi
    simultáneos para la misma orden (p.ej. el poll automático del cliente
    y un admin haciendo clic en "Aprobar" a la vez, o dos pestañas de
    admin abiertas) ya no pueden ejecutar ambos la recarga externa — el
    segundo simplemente se encuentra la orden bloqueada y no hace nada.
    Sin esto, ambos podían leer status == 'pending' antes de que
    cualquiera confirmara el cambio y terminar disparando la recarga dos
    veces.
    """
    if order.status != 'pending':
        return {
            'ok': False,
            'changed': False,
            'message': 'Solo se pueden aprobar órdenes pendientes.',
            'category': 'warning',
        }

    # Pausa de emergencia: una orden pausada no se aprueba ni se manda al proveedor hasta que el admin la reanude.
    if order_paused_now(order):
        return paused_result(order)

    lock_key = f'order_approve:{order.id}'
    lock_holder = uuid4().hex
    if not acquire_lock(lock_key, ORDER_APPROVE_LOCK_TTL_SECONDS, lock_holder):
        return {
            'ok': False,
            'changed': False,
            'message': 'Esta orden ya se está procesando en este momento (otra solicitud en curso). Intenta de nuevo en unos segundos.',
            'category': 'warning',
        }

    try:
        db.session.refresh(order)
        if order.status != 'pending':
            return {
                'ok': False,
                'changed': False,
                'message': 'Solo se pueden aprobar órdenes pendientes.',
                'category': 'warning',
            }
        if order.is_paused:
            return paused_result(order)
        return _approve_order_locked(order, delivery_proof_path=delivery_proof_path, force_provider=force_provider)
    finally:
        release_lock(lock_key, lock_holder)


def force_approve_order_manually(order, admin_note=''):
    """Aprueba una orden pendiente sin pasar por el bot ni por Revendedores.

    Es el botón de emergencia: cuando la API falla o el proveedor se queda
    sin saldo, el admin hace la recarga por fuera de la web con otro
    proveedor y necesita marcar la orden como completada a mano, sin que el
    sistema intente recargarla también — de ahí que use el MISMO lock que
    `approve_order` (evita chocar con un intento automático en curso) y deje
    la orden en 'completed' en vez de 'pending', que es justo lo que hace
    que el scheduler de recuperación deje de tocarla (solo mira pendientes).
    Si había un PIN propio reservado para esta orden, se libera al stock:
    la recarga real se hizo con otro proveedor, no con ese PIN.
    """
    if order.status != 'pending':
        return {
            'ok': False,
            'changed': False,
            'message': 'Solo se pueden forzar órdenes pendientes.',
            'category': 'warning',
        }

    lock_key = f'order_approve:{order.id}'
    lock_holder = uuid4().hex
    if not acquire_lock(lock_key, ORDER_APPROVE_LOCK_TTL_SECONDS, lock_holder):
        return {
            'ok': False,
            'changed': False,
            'message': 'Esta orden ya se está procesando en este momento (otra solicitud en curso). Intenta de nuevo en unos segundos.',
            'category': 'warning',
        }

    try:
        db.session.refresh(order)
        if order.status != 'pending':
            return {
                'ok': False,
                'changed': False,
                'message': 'Solo se pueden forzar órdenes pendientes.',
                'category': 'warning',
            }

        reserved_pin = Pin.query.filter_by(order_id=order.id, is_used=False).first()
        if reserved_pin:
            reserved_pin.order_id = None

        note = '[Admin] Recarga forzada manualmente (hecha con un proveedor externo a la web).'
        if admin_note:
            note += f' {admin_note}'
        order.notes = ((order.notes or '') + '\n' + note).strip()

        order.status = 'completed'
        order.automation_response = json.dumps({
            'success': True,
            'manual_override': True,
            'message': 'Aprobada manualmente por el admin: recarga realizada por fuera de la web.',
        })
        ensure_minigame_opportunity(order)
        award_points_for_order(order)
        order.updated_at = datetime.utcnow()
        process_affiliate_commission(order)
        db.session.commit()
        try:
            notify_order_completed(order, order.package, order.game)
        except Exception:
            pass
        return {
            'ok': True,
            'changed': True,
            'message': f'Orden #{order.order_number} aprobada manualmente y sacada de la cola.',
            'category': 'success',
        }
    finally:
        release_lock(lock_key, lock_holder)


def deliver_prize_to_player(game, package, player_id, zone_id=None, note='', reference_prefix='PREMIO', email=None,
                            client_ip=None, user_agent=None):
    """Entrega un premio (minijuego ganado o canje de puntos) a un ID real.

    `email`: el correo al que llega el premio. Se guarda en la orden (el de un Wallet de correo, y el de una TARJETA de regalo, que no tiene ID: su
    código le llega al correo de quien la canjeó).

    Crea una orden interna de $0 y la manda por el MISMO camino de entrega
    automática que cualquier compra real (PIN propio o Revendedores), en
    vez de reinventar la lógica de fulfillment. Así el premio queda
    visible en Órdenes para auditoría, y si no hay stock en el momento,
    la orden simplemente se queda 'pending' para que el admin la resuelva
    a mano — igual que le pasaría a cualquier compra normal sin stock.

    Devuelve (order, approval_dict).
    """
    if not game or not package:
        return None, {
            'ok': False, 'changed': False,
            'message': 'Falta el juego o el paquete premio configurado para esta entrega.',
            'category': 'danger',
        }

    clean_player_id = str(player_id or '').strip()
    clean_email = str(email or '').strip() or None
    is_card = (game.category.slug if game.category else '').lower() == 'tarjetas'
    # Una tarjeta de regalo no pide ID: basta el correo al que se manda su código.
    if not clean_player_id and not (is_card and clean_email):
        return None, {
            'ok': False, 'changed': False,
            'message': 'No hay un ID de jugador válido para entregar el premio.',
            'category': 'danger',
        }

    order = Order(
        game_id=game.id,
        package_id=package.id,
        player_id=clean_player_id or None,
        email=clean_email,
        zone_id=(str(zone_id or '').strip() or None),
        payment_method='prize',
        payment_reference=f'{reference_prefix}-{uuid4().hex[:10].upper()}',
        amount=0,
        original_amount=0,
        discount_amount=0,
        status='pending',
        notes=note or 'Premio entregado automáticamente.',
        client_ip=(str(client_ip or '').strip()[:64] or None),
        user_agent=(str(user_agent or '').strip()[:512] or None),
    )
    db.session.add(order)
    db.session.commit()

    approval = approve_order(order)
    return order, approval


def _claim_pin_for_order(package, order):
    """Reserva de forma atómica un PIN libre del stock para `order`.

    El lock por orden de `approve_order` impide que la MISMA orden se
    procese dos veces, pero no que dos órdenes distintas del mismo paquete
    avancen a la vez (cliente + admin, o el scheduler y una aprobación
    manual). Antes ambas leían el mismo "primer PIN sin usar" y se lo
    llevaban las dos: el bot redimía el PIN para el primer jugador y la
    segunda orden fallaba con un PIN ya quemado.

    El UPDATE condicional (`order_id IS NULL AND is_used = 0`) es atómico
    tanto en SQLite como en Postgres: solo una de las dos transacciones ve
    filas afectadas y la otra vuelve a intentar con el siguiente PIN.
    """
    for _ in range(10):
        candidate = (
            Pin.query
            .filter(
                Pin.package_id == package.id,
                Pin.is_used.is_(False),
                Pin.order_id.is_(None),
            )
            .order_by(Pin.created_at.asc())
            .first()
        )
        if candidate is None:
            return None

        try:
            claimed = (
                db.session.query(Pin)
                .filter(
                    Pin.id == candidate.id,
                    Pin.is_used.is_(False),
                    Pin.order_id.is_(None),
                )
                .update({'order_id': order.id}, synchronize_session=False)
            )
            if claimed:
                db.session.commit()
                return Pin.query.get(candidate.id)
            db.session.rollback()
        except Exception:
            db.session.rollback()
            return None
    return None


def _resolve_ambiguous_redeem(order, pin, reason):
    """Resuelve un canje del que no sabemos si consumió el PIN.

    El bot expone `POST /redeem/verify`, que consulta en el proveedor si un
    PIN ya fue canjeado **sin** canjearlo, y responde
    `{'status': 'used'|'available'|'unknown', ...}`. Preguntarle es la única
    forma de no equivocarse en los dos sentidos: dar por perdida una recarga
    que sí se hizo, o devolver al stock un PIN ya quemado que haría fallar a
    la siguiente orden.
    """
    verify_url = current_app.config.get('VPS_VERIFY_URL')
    status = 'unknown'
    if verify_url:
        try:
            resp = requests.post(
                verify_url,
                json={
                    'pin_key': str(decrypt_code(pin.code)).strip(),
                    'player_id': str(order.player_id or '').strip(),
                    'request_id': order.order_number,
                    'verify_only': True,
                },
                timeout=current_app.config.get('VPS_VERIFY_TIMEOUT', 60),
                headers={'Content-Type': 'application/json'},
            )
            data = resp.json() if resp.ok else {}
            status = str(data.get('status') or '').strip().lower() or 'unknown'
            if not status or status == 'unknown':
                if data.get('already_redeemed') or data.get('used'):
                    status = 'used'
                elif data.get('pin_still_valid'):
                    status = 'available'
        except Exception as exc:
            order.notes = ((order.notes or '') + f'\n[VPS] No se pudo verificar si el PIN se consumió: {exc}').strip()

    if status == 'used':
        # La recarga sí ocurrió: se consuma el PIN y se completa la orden en
        # vez de dejar al cliente esperando algo que ya recibió.
        pin.is_used = True
        pin.used_at = datetime.utcnow()
        pin.order_id = order.id
        order.status = 'completed'
        ensure_minigame_opportunity(order)
        award_points_for_order(order)
        order.pin_id = pin.id
        order.pin_delivered = encrypt_code(pin.code)
        order.automation_response = json.dumps({
            'success': True,
            'message': f'{reason} Verificado después: el PIN sí fue canjeado.',
        })
        order.updated_at = datetime.utcnow()
        order.notes = ((order.notes or '') + f'\n[VPS] {reason} La verificación posterior confirmó que el PIN sí se canjeó; orden completada.').strip()
        process_affiliate_commission(order)
        db.session.commit()
        try:
            notify_order_completed(order, order.package, order.game)
        except Exception:
            pass
        return {
            'ok': True,
            'changed': True,
            'message': f'Orden #{order.order_number} completada: el PIN sí se canjeó pese al error inicial.',
            'category': 'success',
        }

    if status == 'available':
        # Confirmado que el PIN sigue intacto: se puede devolver al stock.
        _release_pin(pin)
        order.notes = ((order.notes or '') + f'\n[VPS] {reason} El PIN sigue sin canjear y volvió al stock.').strip()
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
        return {
            'ok': False,
            'changed': False,
            'message': f'{reason} El PIN no se consumió y volvió al stock. La orden sigue pendiente.',
            'category': 'danger',
        }

    # No se pudo determinar: el PIN queda reservado a esta orden, nunca de
    # vuelta al stock, para que nadie más se lo lleve.
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
    return {
        'ok': False,
        'changed': False,
        'message': (
            f'{reason} No se pudo confirmar si el PIN que termina en {decrypt_code(pin.code)[-4:]} se canjeó, así que quedó '
            f'reservado para la orden #{order.order_number}. Revísalo antes de reintentar.'
        ),
        'category': 'danger',
    }


def _release_pin(pin):
    """Devuelve al stock un PIN reservado cuya redención no se completó."""
    if pin is None or pin.is_used:
        return
    try:
        pin.order_id = None
        db.session.commit()
    except Exception:
        db.session.rollback()


def _approve_order_locked(order, delivery_proof_path=None, force_provider=None):
    if force_provider:
        # Aprobación manual con el respaldo: no se toca el stock de PINs ni el
        # proveedor principal. El estado se escribe dentro del lock de entrega.
        result = process_order_delivery(order, force=True, force_provider=force_provider)
        if result:
            return result
        return {
            'ok': False,
            'changed': False,
            'message': 'Este paquete no tiene una entrega automática configurada para usar el respaldo.',
            'category': 'danger',
        }

    package = order.package
    category_slug = (order.game.category.slug if order.game and order.game.category else '').lower()
    has_auto_route = bool(get_order_delivery_routes(order))

    # Qué vía usa cada paquete lo decide el admin con el interruptor
    # "Automatizado ⚡ (usa stock de PINs)". Antes esa elección no servía de
    # nada: el mapeo de Revendedores se consultaba PRIMERO y siempre
    # retornaba, así que un paquete marcado para stock y con PINs cargados
    # se recargaba igual por Revendedores y el bot nunca se usaba.
    #
    # Ahora manda la configuración: con stock disponible se usa el bot, y si
    # el stock se agotó Revendedores queda como respaldo para que la orden no
    # se trabe (que es justamente lo que el mapeo permite cubrir).
    #
    # Antes de tomar un PIN: si esta orden ya tiene uno reservado de un canje
    # dudoso (el bot no respondió o dio un resultado ambiguo), se aclara ese
    # primero. Antes el reintento (el scheduler lo hace cada 5 minutos en las
    # órdenes pagadas) tomaba OTRO PIN sin mirar el reservado, y si el
    # primero sí se había canjeado el cliente recibía dos recargas.
    if package.is_automated and category_slug != 'tarjetas':
        reserved_pin = Pin.query.filter_by(order_id=order.id, is_used=False).first()
        if reserved_pin:
            outcome = _resolve_ambiguous_redeem(
                order, reserved_pin, 'Había un PIN reservado de un intento anterior sin confirmar.'
            )
            db.session.refresh(reserved_pin)
            if order.status != 'pending' or reserved_pin.order_id is not None:
                # Ya se completó (el PIN sí se canjeó) o sigue sin saberse:
                # no se toca otro PIN.
                return outcome
            # Confirmado que no se canjeó y volvió al stock: se sigue normal.

    pin = _claim_pin_for_order(package, order) if package.is_automated else None

    if pin is None and has_auto_route:
        result = process_order_delivery(order, force=True)
        if result:
            return result

    if package.is_automated and pin is None:
        return {
            'ok': False,
            'changed': False,
            'message': 'Sin stock de códigos para este paquete. Carga PINs primero.',
            'category': 'danger',
        }

    needs_pin_delivery = package.is_automated or category_slug == 'tarjetas'
    if needs_pin_delivery and pin is None:
        pin = _claim_pin_for_order(package, order)
        if not pin:
            return {
                'ok': False,
                'changed': False,
                'message': 'Sin stock de códigos para este paquete. Carga PINs primero.',
                'category': 'danger',
            }

    # El bot canjea el PIN en la cuenta del jugador. Las tarjetas no tienen
    # jugador (no se pide ID): su PIN se le entrega al cliente tal cual, aunque
    # el paquete esté marcado como automatizado. Mandarlas al bot hacía que
    # fallaran con "player_id must NOT have fewer than 1 characters".
    redeem_via_bot = package.is_automated and category_slug != 'tarjetas'

    if redeem_via_bot:
        vps_url = current_app.config.get('VPS_REDEEM_URL')
        vps_timeout = current_app.config.get('VPS_TIMEOUT', 120)

        payload = {
            'pin_key': str(decrypt_code(pin.code)).strip(),
            'player_id': str(order.player_id).strip(),
            'full_name': current_app.config.get('VPS_FULL_NAME', 'Usuario Recarga'),
            'birth_date': current_app.config.get('VPS_BIRTH_DATE', '01/01/1995'),
            'country': current_app.config.get('VPS_COUNTRY', 'Venezuela'),
            'request_id': order.order_number,
        }

        try:
            resp = requests.post(
                vps_url,
                json=payload,
                timeout=vps_timeout,
                headers={'Content-Type': 'application/json'},
            )

            try:
                data = resp.json()
            except Exception:
                data = {}

            mensaje = data.get('message') or data.get('mensaje') or data.get('error') or ''
            player_name = data.get('player_name') or data.get('nombre_jugador') or ''

            # Solo se da por buena una confirmación EXPLÍCITA del bot. Antes,
            # un 200 cuyo cuerpo no fuera JSON (una página de error de nginx,
            # un servicio equivocado escuchando en ese puerto, un proxy en
            # medio) caía en la rama `not data` y se trataba como éxito: se
            # quemaba el PIN y la orden se marcaba completada sin que nadie
            # hubiera recargado nada.
            exito = bool(
                resp.ok
                and (
                    data.get('success') is True
                    or data.get('exito') is True
                    or str(data.get('status') or '').strip().lower() in ('ok', 'success', 'completed', 'completada')
                )
            )

            if not exito and not data:
                mensaje = mensaje or (
                    f'El servicio de automatización respondió HTTP {resp.status_code} sin un JSON válido. '
                    f'Verifica que VPS_REDEEM_URL ({vps_url}) apunte al bot de recargas.'
                )

            if exito:
                pin.is_used = True
                pin.used_at = datetime.utcnow()
                pin.order_id = order.id
                order.status = 'completed'
                ensure_minigame_opportunity(order)
                award_points_for_order(order)
                order.pin_id = pin.id
                order.pin_delivered = encrypt_code(pin.code)
                order.automation_response = json.dumps({
                    'success': True,
                    'message': mensaje,
                    'player_name': player_name,
                })
                order.updated_at = datetime.utcnow()
                process_affiliate_commission(order)
                db.session.commit()
                try:
                    notify_order_completed(order, order.package, order.game)
                except Exception:
                    pass
                extra = f' (Jugador: {player_name})' if player_name else ''
                return {
                    'ok': True,
                    'changed': True,
                    'message': f'Orden #{order.order_number} completada vía automatización.{extra}',
                    'category': 'success',
                }

            # El bot distingue un rechazo limpio de un resultado AMBIGUO: con
            # `manual_review: true` la validación ya se envió al proveedor y
            # el PIN pudo consumirse igual. Devolver ese PIN al stock le
            # entregaría un código quemado a la siguiente orden, así que se
            # resuelve preguntándole al propio bot si se usó.
            if data.get('manual_review'):
                return _resolve_ambiguous_redeem(
                    order, pin, mensaje or 'Resultado ambiguo del bot de recargas.'
                )

            # Rechazo limpio: el PIN nunca se usó, vuelve al stock.
            _release_pin(pin)
            return {
                'ok': False,
                'changed': False,
                'message': (
                    f'Redención fallida: {mensaje or "Error desconocido del VPS"}. '
                    'El PIN se mantiene en stock. La orden sigue pendiente.'
                ),
                'category': 'danger',
            }
        except requests.exceptions.Timeout:
            # También ambiguo: la petición llegó al bot y pudo haber redimido
            # el PIN aunque no alcanzáramos a leer la respuesta.
            return _resolve_ambiguous_redeem(
                order, pin, f'El bot de recargas no respondió en {vps_timeout}s.'
            )
        except requests.exceptions.ConnectionError:
            # Nunca se estableció la conexión: el PIN con seguridad no se usó.
            _release_pin(pin)
            return {
                'ok': False,
                'changed': False,
                'message': (
                    f'No se pudo conectar al bot de recarga en {vps_url}. '
                    'Verifica que el servicio esté activo en el VPS y que VPS_REDEEM_URL apunte a él.'
                ),
                'category': 'danger',
            }
        except Exception as exc:
            return {
                'ok': False,
                'changed': False,
                'message': (
                    f'Error inesperado al contactar el VPS: {exc}. '
                    f'El PIN que termina en {decrypt_code(pin.code)[-4:]} quedó reservado para la orden #{order.order_number}.'
                ),
                'category': 'danger',
            }

    if needs_pin_delivery:
        pin.is_used = True
        pin.used_at = datetime.utcnow()
        pin.order_id = order.id
        order.status = 'completed'
        ensure_minigame_opportunity(order)
        award_points_for_order(order)
        order.pin_id = pin.id
        order.pin_delivered = encrypt_code(pin.code)
        order.updated_at = datetime.utcnow()
        process_affiliate_commission(order)
        db.session.commit()
        try:
            notify_order_completed(order, order.package, order.game, pin_code=decrypt_code(pin.code))
        except Exception:
            pass
        return {
            'ok': True,
            'changed': True,
            'message': f'Orden #{order.order_number} completada y PIN entregado.',
            'category': 'success',
        }

    order.status = 'approved'
    if delivery_proof_path:
        order.delivery_proof = delivery_proof_path
    order.updated_at = datetime.utcnow()
    # El pago ya está confirmado aunque la recarga sea manual: el cliente
    # no debería perder su giro gratis ni sus puntos solo porque este
    # producto no tiene entrega automática.
    ensure_minigame_opportunity(order)
    award_points_for_order(order)
    process_affiliate_commission(order)
    db.session.commit()
    try:
        notify_order_approved(order, order.package, order.game, delivery_proof_path=delivery_proof_path)
    except Exception:
        pass
    return {
        'ok': True,
        'changed': True,
        'message': f'Orden #{order.order_number} aprobada.',
        'category': 'success',
    }