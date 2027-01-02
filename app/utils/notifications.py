"""
Dispatcher de notificaciones de alto nivel.
Llamar estas funciones después de eventos del ciclo de vida de la orden.
"""

import logging
import os
from html import escape as _esc

from flask import current_app, url_for

from app.utils.email import send_email_async, get_setting
from app.utils.support import DEFAULT_CLIENT_NAME
from app.utils.email_templates import (
    build_order_created_email,
    build_order_approved_email,
    build_order_completed_pin_email,
    build_order_player_fix_email,
    build_order_rejected_email,
    build_order_refunded_email,
    build_admin_new_order_email,
)
from app.utils.push_notifications import (
    send_push_to_order_subscribers_async,
    send_push_to_chat_subscribers_async,
)

logger = logging.getLogger(__name__)


def _app():
    """Obtiene el objeto app real de Flask para hilos asíncronos."""
    return current_app._get_current_object()


def _resolve_upload_attachment(relative_path):
    relative_path = str(relative_path or '').strip()
    if not relative_path:
        return None

    upload_root = current_app.config.get('UPLOAD_FOLDER', '')
    absolute_path = os.path.join(upload_root, relative_path)
    if not os.path.isfile(absolute_path):
        logger.warning('Adjunto de orden no encontrado: %s', absolute_path)
        return None

    return {
        'path': absolute_path,
        'filename': os.path.basename(relative_path),
    }


def notify_order_created(order, package, game):
    """Envía correo al cliente + admin cuando se crea una nueva orden."""
    app = _app()

    # Correo al cliente
    if order.email:
        subject, html, text = build_order_created_email(order, package, game)
        send_email_async(app, order.email, subject, html, text)

    # Correo al admin
    admin_email = get_setting('admin_notify_email', '') or app.config.get('ADMIN_NOTIFY_EMAIL', '')
    if admin_email:
        subject, html, text = build_admin_new_order_email(order, package, game)
        send_email_async(app, admin_email, subject, html, text)


def _order_status_url(order):
    try:
        return url_for('checkout_bp.order_status', order_number=order.order_number)
    except Exception:
        return '/'


def notify_order_approved(order, package, game, delivery_proof_path=None):
    """Avisa al cliente (correo + push) cuando la orden es aprobada (sin PIN)."""
    app = _app()
    if order.email:
        attachment = _resolve_upload_attachment(delivery_proof_path or getattr(order, 'delivery_proof', ''))
        subject, html, text = build_order_approved_email(order, package, game, has_delivery_proof=bool(attachment))
        send_email_async(app, order.email, subject, html, text, attachments=[attachment] if attachment else None)

    send_push_to_order_subscribers_async(
        app, order.id,
        '¡Tu pago fue confirmado!',
        f'Tu orden #{order.order_number} de {game.name} está aprobada y en proceso.',
        url=_order_status_url(order),
    )


def notify_order_completed(order, package, game, pin_code=None):
    """Avisa al cliente (correo + push) cuando la orden se completa.

    El código real solo se incluye si el juego y el paquete están activos; si
    el juego está apagado se avisa que está cifrado. `pin_code` se mantiene por
    compatibilidad con los llamadores, pero la decisión la toma la orden.
    """
    app = _app()
    from .code_crypto import customer_code_for_order
    customer_code, code_available, code_message = customer_code_for_order(order)
    codes_hidden = bool(getattr(order, 'codes_hidden', False))
    code_locked = bool(order.pin_delivered) and not codes_hidden and not code_available
    email_code = customer_code if (code_available and not codes_hidden) else None
    if order.email:
        subject, html, text = build_order_completed_pin_email(
            order, package, game,
            email_code,
            codes_hidden=codes_hidden,
            code_locked=code_locked,
        )
        send_email_async(app, order.email, subject, html, text)

    if codes_hidden:
        push_title = 'Orden completada'
        push_body = (
            f'Tu orden #{order.order_number} de {game.name} se completó. '
            'El código no está disponible por seguridad; escríbenos por soporte.'
        )
    elif code_locked:
        push_title = 'Orden completada'
        push_body = (
            f'Tu orden #{order.order_number} de {game.name} se completó. '
            'El código está cifrado porque el juego está desactivado; se mostrará cuando vuelva a estar activo.'
        )
    else:
        push_title = '¡Tu recarga está lista! 🎉'
        push_body = f'Tu orden #{order.order_number} de {game.name} ya se completó.'
    send_push_to_order_subscribers_async(
        app, order.id,
        push_title,
        push_body,
        url=_order_status_url(order),
    )


def notify_order_rejected(order, package, game, reason=''):
    """Avisa al cliente (correo + push) cuando la orden es rechazada."""
    app = _app()
    reason_text = (reason or getattr(order, 'reject_reason', '') or '').strip()
    if order.email:
        subject, html, text = build_order_rejected_email(order, package, game, reason_text)
        send_email_async(app, order.email, subject, html, text)

    game_name = game.name if game else 'tu recarga'
    push_body = f'Tu orden #{order.order_number} de {game_name} fue rechazada.'
    if reason_text:
        push_body += f' Motivo: {reason_text}'
    else:
        push_body += ' Contáctanos si crees que es un error.'
    if len(push_body) > 220:
        push_body = push_body[:217].rstrip() + '…'
    send_push_to_order_subscribers_async(
        app, order.id,
        'Tu orden fue rechazada',
        push_body,
        url=_order_status_url(order),
    )


def _order_public_url(order, anchor=''):
    """URL absoluta de la orden para correos/push. Usa el host del request si
    existe; en segundo plano (scheduler) usa la URL pǧblica configurada o el
    dominio principal de la tienda."""
    path = f'/order/{order.order_number}' + (f'#{anchor}' if anchor else '')
    try:
        from flask import has_request_context, request
        if has_request_context():
            base = request.host_url.rstrip('/') or ''
            if base.startswith('http://') and 'localhost' not in base and '127.0.0.1' not in base:
                base = 'https://' + base[len('http://'):]
            return base + path
    except Exception:
        pass
    base = (get_setting('public_base_url', '') or get_setting('support_site_url', '')
            or current_app.config.get('PUBLIC_BASE_URL', '') or 'https://3srecargas.com').strip().rstrip('/')
    return base + path


def notify_order_needs_player_fix(order):
    """Avisa al cliente (correo + push) que el proveedor rechazó el ID/zona de
    su recarga y que debe corregirlo en su orden; el pago sigue confirmado."""
    app = _app()
    game = getattr(order, 'game', None)
    package = getattr(order, 'package', None)
    label = (game.player_label if game else '') or 'ID de jugador'
    order_url = _order_public_url(order, anchor='corregir-id')
    if order.email:
        subject, html, text = build_order_player_fix_email(order, package, game, order_url)
        send_email_async(app, order.email, subject, html, text)

    game_name = game.name if game else 'tu recarga'
    push_body = (
        f'Tu orden #{order.order_number} de {game_name} necesita que corrijas tu {label}. '
        'Tu pago ya está confirmado: toca aquí para corregirlo y reintentar.'
    )
    if len(push_body) > 220:
        push_body = push_body[:217].rstrip() + '…'
    send_push_to_order_subscribers_async(
        app, order.id,
        'Corrige el ID de tu recarga',
        push_body,
        url=f'/order/{order.order_number}#corregir-id',
    )


def notify_order_refunded(order, package, game, refund):
    """Avisa al cliente (correo con el comprobante adjunto si lo hay + push) que se le devolvió el dinero de la orden."""
    app = _app()
    if order.email:
        attachment = _resolve_upload_attachment(getattr(refund, 'proof', ''))
        subject, html, text = build_order_refunded_email(order, package, game, refund, has_proof=bool(attachment))
        send_email_async(app, order.email, subject, html, text, attachments=[attachment] if attachment else None)

    send_push_to_order_subscribers_async(
        app, order.id,
        'Te devolvimos tu dinero 💸',
        f'Tu orden #{order.order_number} de {game.name} fue devuelta. Abre tu orden para ver el comprobante.',
        url=_order_status_url(order),
    )


# ─── Soporte ─────────────────────────────────────────────────────────────────
#
# Al admin se le avisa solo por correo. `send_push_broadcast` iría a TODOS
# los navegadores suscritos —clientes incluidos—, así que usarlo para un
# aviso interno le mandaría "chat nuevo de soporte" a media Venezuela.

def _support_admin_email():
    app = _app()
    return get_setting('admin_notify_email', '') or app.config.get('ADMIN_NOTIFY_EMAIL', '')


def _support_admin_url(chat):
    try:
        return url_for('admin_support_bp.detail', chat_id=chat.id, _external=True)
    except Exception:
        return f'/admin/soporte/{chat.id}'


def _support_context_lines(chat):
    pairs = [
        ('Orden', chat.context_order_number),
        ('ID de jugador', chat.context_player_id),
        ('Correo', chat.context_email),
        ('Teléfono', chat.context_phone),
        ('Juego', chat.context_game),
        ('Paquete', chat.context_package),
    ]
    return [f'{label}: {value}' for label, value in pairs if value]


def notify_support_chat_opened(chat):
    """Correo al admin cuando se abre un chat nuevo."""
    admin_email = _support_admin_email()
    if not admin_email:
        return

    link = _support_admin_url(chat)
    context = _support_context_lines(chat)
    context_html = ''.join(f'<li>{_esc(line)}</li>' for line in context) or '<li>Sin contexto: llegó desde la portada.</li>'

    subject = f'Nuevo chat de soporte {chat.display_code} — {chat.client_name}'
    html = (
        f'<p><strong>{_esc(chat.client_name)}</strong> abrió el chat {chat.display_code}.</p>'
        f'<ul>{context_html}</ul>'
        f'<p><a href="{link}">Abrir el chat en el panel</a></p>'
    )
    text = '\n'.join([f'{chat.client_name} abrió el chat {chat.display_code}.', *context, link])

    send_email_async(_app(), admin_email, subject, html, text)


def notify_support_client_message(chat, message):
    """Correo al admin cuando el cliente escribe.

    Solo en el primer mensaje sin responder: `unread_admin` vale 1 justo
    ahí. Si el cliente manda cinco mensajes seguidos —lo normal cuando
    alguien está molesto— sale un correo, no cinco.
    """
    if (chat.unread_admin or 0) != 1:
        return

    admin_email = _support_admin_email()
    if not admin_email:
        return

    body = (message.body or '(imagen adjunta)')[:400]
    link = _support_admin_url(chat)
    subject = f'Mensaje de soporte {chat.display_code} — {chat.client_name}'
    html = f'<p><strong>{_esc(chat.client_name)}</strong> escribió:</p><blockquote>{_esc(body)}</blockquote><p><a href="{link}">Responder</a></p>'
    text = f'{chat.client_name} escribió:\n{body}\n\n{link}'

    send_email_async(_app(), admin_email, subject, html, text)


def notify_support_admin_reply(chat, message):
    """Avisa al cliente de que le respondieron: push si aceptó
    notificaciones, y correo si en algún momento dejó uno."""
    app = _app()
    body = (message.body or 'Tienes una respuesta de soporte.')[:120]

    send_push_to_chat_subscribers_async(
        app, chat.id,
        'Soporte te respondió 💬',
        body,
        url='/soporte/',   # al tocar el aviso (o su botón "Ir al chat", ver static/sw.js) se abre el chat, no la portada
    )

    # Prioridad al que escribio a proposito para que le avisen; el del
    # contexto es un resto de un checkout anterior y puede estar viejo.
    email = (chat.client_email or chat.context_email
             or (chat.order.email if chat.order else ''))
    if not email:
        return

    subject = f'Soporte 3S Recargas respondió tu chat {chat.display_code}'
    # Sin nombre ("Cliente") el saludo suena mejor sin él.
    hello = 'Hola' if chat.client_name == DEFAULT_CLIENT_NAME else f'Hola {chat.client_name}'
    html = (
        f'<p>{_esc(hello)}, respondimos tu consulta:</p>'
        f'<blockquote>{_esc(body)}</blockquote>'
        '<p>Entra a la tienda y abre el chat de soporte para continuar.</p>'
    )
    text = f'{hello}, respondimos tu consulta:\n{body}'
    send_email_async(app, email, subject, html, text)
