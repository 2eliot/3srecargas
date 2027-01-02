"""Campana de notificaciones de la tienda.

La campana del header junta tres tipos de avisos, todos con los más nuevos
primero:

* Novedades (`SiteNotification`): las escribe el admin y las ven todos.
* Mensajes a una orden (`OrderNotification`): los escribe el admin desde la
  orden y solo los ve quien hizo esa compra en ese navegador.
* Estado de las órdenes de ese navegador: no se guardan, se calculan en el
  momento a partir de la orden. Así la campana siempre dice cómo va el pedido
  (verificando pago, en proceso, pago incompleto, lista o rechazada) sin
  depender de cada lugar del código que cambia el estado.

El navegador manda los números de las órdenes que hizo ahí (la página de la
orden solo los registra si la compra se hizo en ese navegador). Una orden de
otra persona no sale aunque alguien conozca su correo o su ID.
"""
import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import joinedload

from ..models import Order, OrderNotification, SiteNotification
from .order_states import order_blocked_cause

ORDER_NUMBER_RE = re.compile(r'^[0-9A-Za-z]{4,20}$')
MAX_ORDERS = 15
FEED_MAX = 40
BROADCAST_MAX = 20
# Pasado este tiempo una orden terminada deja de aparecer; las pendientes se
# siguen mostrando mientras no terminen.
RECENT_ORDER_DAYS = 30
BROADCAST_DAYS = 60

TITLE_MAX = 120
BODY_MAX = 400


def clean_link(value):
    """Link de un aviso: una ruta de la tienda ("/promos/...") o una dirección
    http(s). Devuelve '' si está vacío, None si no es válido (por ejemplo
    "javascript:..."), para que nadie cuele código en la campana."""
    link = str(value or '').strip()
    if not link:
        return ''
    if link.startswith('/') and not link.startswith('//'):
        return link[:300]
    if re.match(r'^https?://[^\s/]+', link, re.I):
        return link[:300]
    return None


def _iso(moment):
    return (moment or datetime.utcnow()).isoformat() + 'Z'


def _is_code_section(order):
    category = order.game.category if order.game else None
    return bool(category and (category.slug or '').lower() == 'tarjetas')


def _missing_bs(order):
    from .payment_verification import _get_expected_order_amount
    expected, error = _get_expected_order_amount(order)
    if error or expected is None:
        return None
    missing = expected - Decimal(str(order.paid_amount_bs or 0))
    return str(missing.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)) if missing > 0 else None


def order_status_item(order):
    """Aviso con el estado ACTUAL de la orden (uno por orden)."""
    number = order.order_number
    game = order.game.name if order.game else ''
    package = order.package.name if order.package else ''
    what = f'{game} · {package}' if game and package else (game or package or 'tu recarga')
    base = {'kind': 'order', 'order_number': number, 'url': f'/order/{number}'}

    def item(state, level, title, body, moment):
        return {**base, 'id': f'order-{order.id}-{state}', 'order_state': state, 'level': level, 'title': title,
                'body': body, 'moment': moment or order.updated_at or order.created_at}

    if order.status == 'completed':
        if getattr(order, 'codes_hidden', False):
            return item('completed', 'warning', 'Orden completada',
                        f'Tu orden #{number} ({what}) se completó, pero el código no está disponible por seguridad. Escríbenos por soporte para revisarlo.',
                        order.updated_at)
        if order.pin_delivered and _is_code_section(order):
            from .code_crypto import customer_code_for_order
            _code, code_available, _msg = customer_code_for_order(order)
            if not code_available:
                return item('completed', 'warning', 'Orden completada',
                            f'Tu orden #{number} ({what}) se completó, pero el código está cifrado porque el juego está desactivado. Se mostrará cuando vuelva a estar activo.',
                            order.updated_at)
            return item('completed', 'success', '¡Tu código está listo!',
                        f'Tu orden #{number} ({what}) está lista. Ábrela para ver tu código.', order.updated_at)
        return item('completed', 'success', '¡Tu recarga está lista! 🎉',
                    f'Tu orden #{number} ({what}) se completó. Si no la ves en el juego, reinícialo.', order.updated_at)
    if order.status == 'rejected':
        reason = (order.reject_reason or '').strip()
        body = f'Tu orden #{number} ({what}) no se pudo procesar.'
        body += f' Motivo: {reason}' if reason else ' Escríbenos por soporte si crees que es un error.'
        rejected = item('rejected', 'danger', 'Tu orden fue rechazada', body, order.updated_at)
        rejected['reject_reason'] = reason
        return rejected
    if order.status == 'refunded':
        return item('refunded', 'info', 'Te devolvimos tu dinero 💸',
                    f'Tu orden #{number} ({what}) fue devuelta. Abre tu orden para ver el comprobante de la devolución.',
                    order.updated_at)
    if order.status in ('pending', 'approved') and order_blocked_cause(order) == 'player':
        label = (order.game.player_label if order.game else '') or 'ID de jugador'
        fix = item(
            'player', 'warning', f'Corrige tu {label}',
            f'El juego rechazó el {label} de tu orden #{number} ({what}). Tu pago ya está confirmado: '
            'toca aquí, escribe el dato correcto y la recarga se reintenta automáticamente.',
            order.updated_at,
        )
        fix['url'] = f'/order/{number}#corregir-id'
        fix['action_label'] = 'Corregir ID >'
        return fix
    if order.awaiting_payment_completion:
        missing = _missing_bs(order)
        body = (f'A tu orden #{number} le faltan Bs {missing}. Toca aquí para subir el pago restante y completarla.'
                if missing else f'El pago de tu orden #{number} llegó incompleto. Toca aquí para subir el pago restante.')
        incomplete = item('incomplete', 'warning', 'Tu pago está incompleto', body,
                          order.payment_last_verification_at or order.updated_at)
        incomplete['url'] = f'/order/{number}#completar-pago'
        incomplete['action_label'] = 'Completar pago ›'
        if missing:
            incomplete['missing_amount'] = missing
        return incomplete
    if order.status == 'approved' or order.payment_verified_at:
        return item('processing', 'info', 'Tu recarga está en proceso',
                    f'Ya confirmamos el pago de tu orden #{number} ({what}). Estamos haciendo la recarga; te avisamos cuando esté lista.',
                    order.payment_verified_at or order.updated_at)
    return item('verifying', 'info', 'Estamos verificando tu pago',
                f'Recibimos tu orden #{number} ({what}). Estamos verificando el pago; puedes seguir el proceso en tu orden.',
                order.created_at)


def _valid_order_numbers(raw_numbers):
    numbers, seen = [], set()
    for raw in raw_numbers if isinstance(raw_numbers, (list, tuple)) else []:
        number = str(raw or '').strip()
        if ORDER_NUMBER_RE.match(number) and number not in seen:
            seen.add(number)
            numbers.append(number)
        if len(numbers) >= MAX_ORDERS:
            break
    return numbers


def support_reply_item(token):
    """Aviso "Soporte te respondió" con un botón para ir al chat: sale cuando el chat de ESTE navegador (se reconoce por su token, el mismo
    secreto que ya lo identifica) tiene respuestas sin leer del equipo o del asistente. Se quita solo cuando el cliente abre el chat y las lee."""
    token = str(token or '').strip()
    if not token or len(token) > 64:
        return None
    from ..models import SupportMessage
    from .support import get_client_chat
    chat, _expired = get_client_chat(token)
    if chat is None or (chat.unread_client or 0) <= 0:
        return None
    last = (
        SupportMessage.query
        .filter(SupportMessage.chat_id == chat.id, SupportMessage.sender == 'admin', SupportMessage.is_deleted.isnot(True))
        .order_by(SupportMessage.id.desc())
        .first()
    )
    if last is None:
        return None
    preview = ' '.join(str(last.body or '').split())[:140] or ('Te enviaron una imagen.' if last.attachment else 'Tienes una respuesta de soporte.')
    return {
        'id': f'support-{chat.id}-{last.id}', 'kind': 'support', 'level': 'info', 'title': 'Soporte te respondió 💬', 'body': preview,
        'url': '/soporte/', 'action_label': 'Ir al chat ›', 'order_number': '', 'moment': last.created_at,
    }


def build_feed(raw_order_numbers, support_token=''):
    """Lista de avisos de la campana, los más nuevos primero. Cada elemento:
    id, kind (broadcast|order|message|support), level, title, body, url, order_number, action_label, at."""
    now = datetime.utcnow()
    entries = []

    support_item = support_reply_item(support_token)
    if support_item:
        entries.append(support_item)

    broadcasts = (
        SiteNotification.query
        .filter(SiteNotification.is_active.is_(True), SiteNotification.created_at >= now - timedelta(days=BROADCAST_DAYS))
        .order_by(SiteNotification.created_at.desc(), SiteNotification.id.desc())
        .limit(BROADCAST_MAX)
        .all()
    )
    for row in broadcasts:
        entries.append({
            'id': f'site-{row.id}', 'kind': 'broadcast', 'level': 'info', 'title': row.title, 'body': row.body,
            'url': row.url or '', 'order_number': '', 'moment': row.created_at,
        })

    numbers = _valid_order_numbers(raw_order_numbers)
    if numbers:
        orders = (
            Order.query
            .options(joinedload(Order.game), joinedload(Order.package))
            .filter(Order.order_number.in_(numbers))
            .all()
        )
        cutoff = now - timedelta(days=RECENT_ORDER_DAYS)
        for order in orders:
            status_item = order_status_item(order)
            still_open = order.status not in ('completed', 'rejected', 'refunded')
            if still_open or (status_item['moment'] and status_item['moment'] >= cutoff):
                entries.append(status_item)

        by_id = {order.id: order for order in orders}
        if by_id:
            messages = (
                OrderNotification.query
                .filter(OrderNotification.order_id.in_(list(by_id)), OrderNotification.created_at >= now - timedelta(days=BROADCAST_DAYS))
                .order_by(OrderNotification.created_at.desc(), OrderNotification.id.desc())
                .limit(30)
                .all()
            )
            for msg in messages:
                number = by_id[msg.order_id].order_number
                entries.append({
                    'id': f'msg-{msg.id}', 'kind': 'message', 'level': 'info', 'title': f'Sobre tu orden #{number}',
                    'body': msg.body, 'url': f'/order/{number}', 'order_number': number, 'moment': msg.created_at,
                })

    entries.sort(key=lambda e: (e['moment'] or now, e['id']), reverse=True)
    feed = []
    for entry in entries[:FEED_MAX]:
        feed.append({
            'id': entry['id'], 'kind': entry['kind'], 'level': entry['level'], 'title': entry['title'],
            'body': entry['body'], 'url': entry['url'], 'order_number': entry['order_number'],
            'order_state': entry.get('order_state', ''), 'missing_amount': entry.get('missing_amount', ''),
            'reject_reason': entry.get('reject_reason', ''),
            'action_label': entry.get('action_label', ''), 'at': _iso(entry['moment']),
        })
    return feed
