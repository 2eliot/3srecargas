"""Lógica del chat de soporte.

Todo lo que no sea HTTP vive aquí para que las rutas del cliente
(`routes/support.py`) y las del admin (`routes/admin_support.py`) compartan
las mismas reglas: sin esto, el límite de mensajes o el auto-etiquetado
acabarían implementados dos veces y divergiendo.

La decisión de fondo: para abrir un chat el cliente solo escribe su nombre.
Un nombre no verifica nada — van a llegar tres "José" —, así que la
identificación se arma por otros dos caminos: el contexto que la propia
página aporta sin preguntar (número de orden si escribe desde el estado de
su pedido, contacto recordado del último checkout) y, cuando eso no
alcanza, el admin vinculando la orden y etiquetando a mano.
"""

import logging
import os
import re
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import func
from werkzeug.utils import secure_filename

from .upload_guard import looks_like_markup

from ..models import (
    db, Order, SupportChat, SupportChatTag, SupportMessage, SupportTag,
)
from .timezone import format_ve, now_ve_naive

logger = logging.getLogger(__name__)

# ─── Límites ─────────────────────────────────────────────────────────────────
#
# El formulario pasó de tres campos obligatorios a uno solo. Esa fricción
# funcionaba como filtro anti-basura sin que nadie la hubiera diseñado para
# eso, así que al quitarla hay que reponer el filtro explícitamente.
#
# Los contadores se calculan con consultas, no en memoria: con `gunicorn -w 3`
# un contador de proceso deja pasar el triple de lo que dice permitir.

# Formatos que se aceptan en el chat. Las imagenes reutilizan la lista de
# la tienda; el video se suma aparte porque una recarga que no entro se
# demuestra mucho mejor grabando la pantalla del juego que describiendola.
EXTRA_VIDEO_EXTENSIONS = {'mp4', 'webm', 'mov', 'm4v'}
MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024

MAX_NAME_LENGTH = 40
MIN_NAME_LENGTH = 2
# El chat ya no pide el nombre: quien no lo da queda como "Cliente" y el
# código (#ABCD) es lo que lo distingue en la bandeja.
DEFAULT_CLIENT_NAME = 'Cliente'
MAX_BODY_LENGTH = 2000
MAX_NEW_CHATS_PER_IP_PER_HOUR = 3
# El cliente ve su conversación hasta 24 h después del último mensaje; pasado ese tiempo desaparece
# de SU navegador (el equipo conserva el chat completo en el panel).
CLIENT_VISIBLE_HOURS = 24
MAX_MESSAGES_PER_CHAT_PER_MINUTE = 10
CLOSED_CHAT_RETENTION_DAYS = 90

OPEN_STATUSES = ('open', 'waiting_client')

# Caracteres de control y marcas de dirección: invisibles al leer, pero
# sirven para falsear un nombre en la bandeja del admin.
#
# Hay dos variantes a propósito. La de una línea se lo lleva todo, salto
# incluido, porque un nombre con saltos rompe la bandeja. La de varias
# líneas respeta \n y \t: el rango \x00-\x1f los incluye, y usarla para el
# cuerpo de los mensajes borraba los saltos que la gente escribía — todo
# el texto llegaba pegado en un solo párrafo.
_CONTROL_RANGE = '\x00-\x08\x0b\x0c\x0e-\x1f\x7f'
_BIDI_MARKS = '​-‏‪-‮⁦-⁩'

# En los mensajes (no en los nombres) se deja pasar el "unidor de cero ancho" U+200D: es lo que une varios emojis
# en uno solo (👩‍💻, 👨‍👩‍👧, ❤️‍🔥). Sin él esos emojis se partían en dos. Todo lo demás de la lista sigue fuera.
_BIDI_MARKS_BODY = '\u200b\u200c\u200e\u200f\u202a-\u202e\u2066-\u2069'

_INVISIBLE_CHARS = re.compile('[' + _CONTROL_RANGE + '\x09\x0a\x0d' + _BIDI_MARKS + ']')
_INVISIBLE_CHARS_MULTILINE = re.compile('[' + _CONTROL_RANGE + _BIDI_MARKS_BODY + ']')

# Más de dos saltos seguidos es alguien aporreando Enter, no un párrafo.
_BLANK_LINE_RUN = re.compile(r'\n{3,}')
_WHITESPACE_RUN = re.compile(r'\s+')


class SupportError(Exception):
    """Fallo esperable que la ruta traduce a un mensaje para el cliente."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


# ─── Saneado de entrada ──────────────────────────────────────────────────────

def clean_email(raw):
    """Correo opcional. Si viene mal escrito se descarta en silencio en vez
    de bloquear el chat: quien escribe a soporte tiene un problema ya, y
    negarle la entrada por una arroba de mas seria el peor momento."""
    value = _INVISIBLE_CHARS.sub('', str(raw or '')).strip().lower()
    if not value or len(value) > 255:
        return None
    if '@' not in value or '.' not in value.rsplit('@', 1)[-1]:
        return None
    return value


def clean_name(raw):
    """Nombre opcional: si no viene (o es muy corto) queda "Cliente"."""
    # Se sustituye por espacio, no por nada: quitando el salto a secas,
    # un nombre con salto de linea quedaba pegado sin separacion.
    name = _INVISIBLE_CHARS.sub(' ', str(raw or ''))
    name = _WHITESPACE_RUN.sub(' ', name).strip()
    if len(name) < MIN_NAME_LENGTH:
        return DEFAULT_CLIENT_NAME
    return name[:MAX_NAME_LENGTH]


def clean_body(raw, allow_empty=False):
    body = str(raw or '').replace('\r\n', '\n').replace('\r', '\n')
    body = _INVISIBLE_CHARS_MULTILINE.sub('', body)
    body = _BLANK_LINE_RUN.sub('\n\n', body).strip()
    if not body and not allow_empty:
        raise SupportError('Escribe un mensaje.')
    return body[:MAX_BODY_LENGTH]


def _clean_context_value(raw, limit):
    value = _INVISIBLE_CHARS.sub('', str(raw or '')).strip()
    return value[:limit] if value else None


# ─── Contexto: lo que se sabe del cliente sin preguntarle ────────────────────

def apply_context(chat, context):
    """Guarda el contexto que la página aporta sola y, si trae número de
    orden, intenta vincular la orden real.

    Nada de esto es de fiar: viene del navegador y cualquiera puede mandar
    el número de orden de otro. Por eso el número solo sirve para *sugerir*
    la orden, y los datos sensibles del pedido no se le devuelven nunca al
    cliente — solo se le muestran al admin, que decide.
    """
    context = context if isinstance(context, dict) else {}

    chat.context_order_number = _clean_context_value(context.get('order_number'), 20)
    chat.context_player_id = _clean_context_value(context.get('player_id'), 100)
    chat.context_email = _clean_context_value(context.get('email'), 255)
    chat.context_phone = _clean_context_value(context.get('phone'), 50)
    chat.context_game = _clean_context_value(context.get('game'), 120)
    chat.context_package = _clean_context_value(context.get('package'), 160)
    chat.context_page = _clean_context_value(context.get('page'), 255)

    if chat.context_order_number:
        order = Order.query.filter_by(order_number=chat.context_order_number).first()
        if order:
            # Solo se guarda como contexto/sugerencia para el admin. NO se copia
            # order.user_id al chat: el número de orden viene del navegador y
            # no prueba propiedad (antes exponía las demás órdenes del dueño).
            chat.order_id = order.id


def find_matching_orders(chat, limit=5):
    """Órdenes que probablemente sean de quien escribe. Solo para el panel
    del admin: es una sugerencia para vincular, no una identificación."""
    filters = []
    if chat.context_order_number:
        filters.append(Order.order_number == chat.context_order_number)
    if chat.context_email:
        filters.append(func.lower(Order.email) == chat.context_email.lower())
    if chat.context_phone:
        filters.append(Order.phone == chat.context_phone)
    if chat.context_player_id:
        filters.append(Order.player_id == chat.context_player_id)

    if not filters:
        return []

    from sqlalchemy import or_
    return (Order.query
            .filter(or_(*filters))
            .order_by(Order.created_at.desc())
            .limit(limit)
            .all())


def search_orders(term, limit=10):
    """Buscador manual del hilo: número de orden, ID de jugador, correo o
    teléfono. Es la vía principal para identificar a quien llegó sin
    contexto alguno."""
    term = str(term or '').strip()
    if len(term) < 3:
        return []

    from sqlalchemy import or_
    like = f'%{term}%'
    return (Order.query
            .filter(or_(
                Order.order_number.ilike(like),
                Order.player_id.ilike(like),
                Order.email.ilike(like),
                Order.phone.ilike(like),
                Order.player_nickname.ilike(like),
            ))
            .order_by(Order.created_at.desc())
            .limit(limit)
            .all())


# ─── Etiquetas ───────────────────────────────────────────────────────────────

def get_tag(slug):
    return SupportTag.query.filter_by(slug=slug).first()


def add_tag(chat, tag, admin_id=None):
    """Pega una etiqueta al chat. Idempotente: el UNIQUE de la tabla puente
    ya lo impide a nivel de BD, pero comprobarlo antes evita ensuciar la
    sesión con un IntegrityError en el camino normal."""
    if not tag:
        return False
    existing = SupportChatTag.query.filter_by(chat_id=chat.id, tag_id=tag.id).first()
    if existing:
        return False
    db.session.add(SupportChatTag(chat_id=chat.id, tag_id=tag.id, admin_id=admin_id))
    return True


def remove_tag(chat, tag):
    if not tag:
        return False
    deleted = SupportChatTag.query.filter_by(chat_id=chat.id, tag_id=tag.id).delete()
    return bool(deleted)


def sync_unidentified_tag(chat):
    """"Sin identificar" es la cola de trabajo del admin, así que se
    mantiene sola: entra cuando no se sabe de quién es el chat y sale en
    cuanto se vincula una orden o una cuenta."""
    tag = get_tag('sin-identificar')
    if not tag:
        return
    if chat.is_identified:
        remove_tag(chat, tag)
    else:
        add_tag(chat, tag)


def apply_auto_tags(chat):
    """Etiqueta de error deducida del estado de la orden vinculada.

    Solo corre al abrir el chat y nunca pisa una etiqueta de error que ya
    esté puesta: si el admin ya clasificó el caso, su criterio manda sobre
    la deducción automática.
    """
    sync_unidentified_tag(chat)

    if not chat.order_id or chat.tags_of_kind('error'):
        return

    order = chat.order or Order.query.get(chat.order_id)
    if not order:
        return

    created = order.created_at or datetime.utcnow()
    stale = (datetime.utcnow() - created) > timedelta(minutes=30)

    slug = None
    if order.status == 'rejected':
        slug = 'pago-no-verificado'
    elif order.status == 'pending' and stale:
        slug = 'pago-no-verificado'
    elif order.status == 'approved' and stale:
        slug = 'recarga-no-llego'

    if slug:
        add_tag(chat, get_tag(slug))


def link_order(chat, order, admin_id=None):
    """Vincula una orden al chat desde el admin y deja constancia en el
    propio hilo — un mensaje de sistema, para que quede el rastro de
    cuándo se supo de quién era este chat."""
    chat.order_id = order.id
    if order.user_id:
        chat.user_id = order.user_id
    sync_unidentified_tag(chat)
    add_system_message(chat, f'Orden {order.order_number} vinculada a este chat.')
    db.session.commit()
    return chat


# ─── Chats ───────────────────────────────────────────────────────────────────

def get_chat_by_token(token):
    token = str(token or '').strip()
    if not token or len(token) > 64:
        return None
    return SupportChat.query.filter_by(public_token=token).first()


def client_view_expired(chat):
    """True si ya pasaron 24 h desde el último mensaje (del cliente, del equipo o de la IA;
    los avisos del sistema no cuentan) y el cliente ya no debe ver este chat."""
    last = chat.last_message_at or chat.created_at
    return bool(last and datetime.utcnow() - last > timedelta(hours=CLIENT_VISIBLE_HOURS))


def get_client_chat(token):
    """El chat que un navegador puede ver con su token: el de siempre, salvo que ya haya
    pasado el tiempo de `CLIENT_VISIBLE_HOURS`. Devuelve (chat, expirado)."""
    chat = get_chat_by_token(token)
    if chat and client_view_expired(chat):
        return None, True
    return chat, False


def _count_recent_chats_from_ip(client_ip):
    if not client_ip:
        return 0
    since = datetime.utcnow() - timedelta(hours=1)
    return (SupportChat.query
            .filter(SupportChat.client_ip == client_ip,
                    SupportChat.created_at >= since)
            .count())


def start_chat(name=None, context=None, client_ip=None, user_agent=None, user_id=None,
               email=None):
    """Abre el chat. No se pide nada: el nombre y el correo son opcionales."""
    name = clean_name(name)

    if _count_recent_chats_from_ip(client_ip) >= MAX_NEW_CHATS_PER_IP_PER_HOUR:
        raise SupportError(
            'Abriste varios chats seguidos. Espera un momento o continúa en el que ya tienes abierto.',
            status=429,
        )

    chat = SupportChat(
        client_name=name,
        client_ip=(client_ip or '')[:45] or None,
        user_agent=(user_agent or '')[:255] or None,
        user_id=user_id,
        client_email=clean_email(email),
        status='open',
        last_message_at=datetime.utcnow(),
    )
    db.session.add(chat)
    db.session.flush()  # necesita id para las etiquetas

    apply_context(chat, context)
    apply_auto_tags(chat)

    # Sin nombre, "Cliente inició…" suena raro: el aviso lo ve el cliente en su chat.
    add_system_message(chat, 'Chat de soporte iniciado.' if name == DEFAULT_CLIENT_NAME
                       else f'{name} inició un chat de soporte.')
    db.session.commit()
    return chat


def reopen_or_start(token, name=None, context=None, client_ip=None, user_agent=None,
                    user_id=None, email=None):
    """Un navegador tiene un solo chat vivo: si ya lo tiene, se reabre en
    vez de crear otro. Sin esto, cerrar y volver a abrir el modal llenaría
    la bandeja de hilos vacíos del mismo cliente."""
    chat, _expired = get_client_chat(token)
    if chat and not chat.is_blocked and chat.status in OPEN_STATUSES:
        # Si antes no dejo correo y ahora si, se aprovecha.
        nuevo = clean_email(email)
        if nuevo and not chat.client_email:
            chat.client_email = nuevo
            db.session.commit()
        return chat, False
    return start_chat(name, context, client_ip, user_agent, user_id, email), True


def _messages_in_last_minute(chat):
    since = datetime.utcnow() - timedelta(minutes=1)
    return (SupportMessage.query
            .filter(SupportMessage.chat_id == chat.id,
                    SupportMessage.sender == 'client',
                    SupportMessage.created_at >= since)
            .count())


def add_system_message(chat, body):
    """Nota automática del sistema. No cuenta como no leída para nadie:
    nadie tiene que responderle al sistema."""
    message = SupportMessage(chat_id=chat.id, sender='system', body=body)
    db.session.add(message)
    return message


def add_auto_reply(chat, body, action_url=None, action_label=None):
    """Respuesta automática del asistente (sin IA) con un botón de acción.
    No cierra el chat ni le quita lo pendiente al equipo: el mensaje del
    cliente sigue en la bandeja por si necesita que una persona lo revise."""
    body = clean_body(body, allow_empty=bool(action_url))
    message = SupportMessage(
        chat_id=chat.id, sender='admin', is_ai=True, body=body,
        action_url=action_url, action_label=(action_label or '')[:60] or None,
    )
    db.session.add(message)
    chat.unread_client = (chat.unread_client or 0) + 1
    chat.last_message_at = datetime.utcnow()
    db.session.commit()
    return message


def add_client_message(chat, body, attachment=None):
    if chat.is_blocked:
        raise SupportError('Este chat fue cerrado por el equipo de soporte.', status=403)

    body = clean_body(body, allow_empty=bool(attachment))

    if _messages_in_last_minute(chat) >= MAX_MESSAGES_PER_CHAT_PER_MINUTE:
        raise SupportError('Vas muy rápido. Espera unos segundos antes de enviar otro mensaje.',
                           status=429)

    message = SupportMessage(chat_id=chat.id, sender='client', body=body, attachment=attachment)
    db.session.add(message)

    # Un mensaje del cliente reabre el hilo: si el admin lo había cerrado y
    # el problema seguía, vuelve a la bandeja en vez de perderse.
    if chat.status == 'closed':
        chat.closed_at = None
    chat.status = 'open'
    chat.unread_admin = (chat.unread_admin or 0) + 1
    chat.last_message_at = datetime.utcnow()

    db.session.commit()
    return message


SIGNATURE_SETTING_KEY = 'support_signature'


def get_support_signature():
    """Firma que se agrega sola al final de cada respuesta del admin (ej.
    "— Equipo 3S Recargas"), para que el cliente sepa quién le contesta sin
    que haya que escribirla a mano en cada mensaje."""
    from ..models import Setting
    row = Setting.query.filter_by(key=SIGNATURE_SETTING_KEY).first()
    return (row.value or '').strip() if row else ''


def save_support_signature(text):
    from ..models import Setting
    text = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
    text = _INVISIBLE_CHARS_MULTILINE.sub('', text).strip()[:300]

    row = Setting.query.filter_by(key=SIGNATURE_SETTING_KEY).first()
    if not row:
        row = Setting(key=SIGNATURE_SETTING_KEY, value=text,
                      description='Firma agregada sola al final de cada respuesta de soporte.')
        db.session.add(row)
    else:
        row.value = text
    db.session.commit()
    return text


def add_admin_message(chat, body, admin_id=None, attachment=None):
    body = clean_body(body, allow_empty=bool(attachment))

    signature = get_support_signature()
    if body and signature:
        body = (body + '\n\n' + signature)[:MAX_BODY_LENGTH]

    message = SupportMessage(chat_id=chat.id, sender='admin', body=body,
                             admin_id=admin_id, attachment=attachment)
    db.session.add(message)

    # Una persona del equipo tomó el chat: el asistente deja de responder
    # aquí (se puede volver a encender desde el hilo en el admin).
    chat.ai_active = False
    chat.status = 'waiting_client'
    chat.unread_client = (chat.unread_client or 0) + 1
    chat.unread_admin = 0
    chat.last_message_at = datetime.utcnow()

    db.session.commit()
    return message


def delete_message(message, admin_id=None):
    """'Eliminar para todos': borra el adjunto de disco (si tiene) y deja el
    mensaje marcado — se sigue sirviendo, pero como "Mensaje eliminado" en
    vez de su contenido real, a ambos lados del chat.

    Solo tiene sentido para mensajes del propio admin (arrepentirse de algo
    que mandaste); borrar lo que escribió el cliente no es el caso de uso
    ("me equivoqué en un mensaje") y ocultaría contexto real del reclamo.
    """
    if message.sender != 'admin':
        raise SupportError('Solo se pueden eliminar mensajes enviados por soporte.', status=403)
    if message.is_deleted:
        return message

    if message.attachment:
        path = os.path.join(current_app.config.get('UPLOAD_FOLDER', ''), message.attachment)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            logger.warning('No se pudo borrar el adjunto eliminado %s', path)

    message.is_deleted = True
    message.deleted_at = datetime.utcnow()
    message.body = ''
    message.attachment = None
    db.session.commit()
    return message


def recently_deleted_ids(chat, minutes=10):
    """IDs de mensajes borrados hace poco en este chat, para que quien ya
    tenía el mensaje original pintado en pantalla (llegó por un poll
    anterior a que se borrara) lo actualice también, no solo quien todavía
    no lo había recibido."""
    cutoff = datetime.utcnow() - timedelta(minutes=minutes)
    rows = (SupportMessage.query
            .filter(SupportMessage.chat_id == chat.id,
                    SupportMessage.is_deleted.is_(True),
                    SupportMessage.deleted_at.isnot(None),
                    SupportMessage.deleted_at >= cutoff)
            .with_entities(SupportMessage.id)
            .all())
    return [r[0] for r in rows]


def send_quick_reply(chat, quick_reply, admin_id=None):
    """Envía una respuesta rápida como mensaje del admin. Si tiene adjunto,
    se copia a un archivo propio de este mensaje (no se reutiliza el mismo
    path del catálogo): así, si alguien borra el mensaje enviado, no se
    lleva por delante el adjunto de la respuesta rápida guardada."""
    attachment = None
    if quick_reply.attachment:
        src = os.path.join(current_app.config.get('UPLOAD_FOLDER', ''), quick_reply.attachment)
        if os.path.isfile(src):
            ext = quick_reply.attachment.rsplit('.', 1)[-1] if '.' in quick_reply.attachment else 'bin'
            filename = f"{now_ve_naive().strftime('%Y%m%d%H%M%S%f')}_qr.{ext}"
            folder = os.path.join(current_app.config['UPLOAD_FOLDER'], 'support')
            os.makedirs(folder, exist_ok=True)
            dest = os.path.join(folder, filename)
            with open(src, 'rb') as fsrc, open(dest, 'wb') as fdst:
                fdst.write(fsrc.read())
            attachment = 'support/' + filename

    return add_admin_message(chat, quick_reply.body, admin_id=admin_id, attachment=attachment)


def close_chat(chat, by_admin=False, admin_id=None):
    # El cierre se decide en la base (UPDATE condicionado) y no en la copia que ya tenía este proceso: con un doble toque o dos procesos a
    # la vez, solo el primero cierra y avisa; antes cada uno dejaba su aviso "El chat fue cerrado por soporte." y salía repetido.
    closed_now = (SupportChat.query
                  .filter(SupportChat.id == chat.id, SupportChat.status != 'closed')
                  .update({'status': 'closed', 'closed_at': datetime.utcnow(), 'unread_admin': 0}, synchronize_session=False))
    if closed_now:
        add_system_message(chat, 'El chat fue cerrado por soporte.' if by_admin
                           else 'El cliente cerró el chat.')
    db.session.commit()
    db.session.refresh(chat)
    return chat


def reopen_chat(chat):
    chat.status = 'open'
    chat.closed_at = None
    add_system_message(chat, 'El chat fue reabierto.')
    db.session.commit()
    return chat


MAX_NOTE_LENGTH = 4000


def save_admin_note(chat, text, admin_id=None):
    """Guarda (o borra, si llega vacía) la nota interna del chat.

    Es lo que el admin escribe para acordarse del caso: de qué orden era y
    qué falló de verdad. Las etiquetas clasifican; la nota cuenta la
    historia que ninguna etiqueta del catálogo cubre.
    """
    text = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
    text = _INVISIBLE_CHARS_MULTILINE.sub('', text).strip()[:MAX_NOTE_LENGTH]

    chat.admin_note = text or None
    chat.admin_note_at = datetime.utcnow() if text else None
    chat.admin_note_admin_id = admin_id if text else None
    db.session.commit()
    return chat


IDLE_CLOSE_SETTING_KEY = 'support_idle_close_minutes'
DEFAULT_IDLE_CLOSE_MINUTES = 120   # antes 10: el chat se cerraba en plena compra mientras el cliente pagaba en su banco; el admin lo cambia en Soporte → Etiquetas


def get_idle_close_minutes():
    """Minutos de silencio del cliente antes de cerrar el chat.

    Ajustable sin desplegar: en hora punta conviene cerrar antes para que
    la bandeja no se llene de hilos que ya no contesta nadie, y de
    madrugada conviene lo contrario. 0 desactiva el cierre automático.
    """
    from ..models import Setting
    row = Setting.query.filter_by(key=IDLE_CLOSE_SETTING_KEY).first()
    try:
        value = int((row.value if row else '').strip())
    except (AttributeError, TypeError, ValueError):
        return DEFAULT_IDLE_CLOSE_MINUTES
    return max(0, value)


def close_idle_chats(minutes=None):
    """Cierra los chats donde soporte ya respondió y el cliente se fue.

    Solo toca los que están en 'waiting_client': ahí la pelota es del
    cliente. Un chat en 'open' significa que quien no ha contestado eres
    tú, y cerrarlo por "inactividad" seria taparse el propio retraso.

    No es definitivo: si el cliente vuelve y escribe, `add_client_message`
    reabre el hilo con todo su historial.
    """
    minutes = get_idle_close_minutes() if minutes is None else minutes
    if not minutes:
        return 0

    cutoff = datetime.utcnow() - timedelta(minutes=minutes)
    stale = (SupportChat.query
             .filter(SupportChat.status == 'waiting_client',
                     SupportChat.last_message_at.isnot(None),
                     SupportChat.last_message_at < cutoff)
             .all())

    closed = 0
    for chat in stale:
        # Cierre condicional: si dos procesos barren a la vez (el de fondo y la bandeja del admin), solo UNO gana cada chat y por eso
        # el aviso "Chat cerrado" se escribe una sola vez.
        won = (SupportChat.query
               .filter(SupportChat.id == chat.id, SupportChat.status == 'waiting_client')
               .update({'status': 'closed', 'closed_at': datetime.utcnow(), 'unread_admin': 0}, synchronize_session=False))
        if not won:
            continue
        db.session.refresh(chat)
        add_system_message(
            chat,
            f'Chat cerrado tras {minutes} minutos sin respuesta.'
        )
        closed += 1

    if stale:
        db.session.commit()
    return closed


def mark_read_by_admin(chat):
    if not chat.unread_admin:
        return
    chat.unread_admin = 0
    db.session.commit()


def mark_read_by_client(chat):
    if not chat.unread_client:
        return
    chat.unread_client = 0
    db.session.commit()


def pending_chats_count():
    """Para el badge del sidebar del admin."""
    return (SupportChat.query
            .filter(SupportChat.unread_admin > 0,
                    SupportChat.is_blocked.isnot(True))
            .count())


# ─── Adjuntos ────────────────────────────────────────────────────────────────

def is_video_attachment(path):
    return str(path or '').rsplit('.', 1)[-1].lower() in EXTRA_VIDEO_EXTENSIONS


def save_attachment(file):
    """Misma carpeta base que los comprobantes del checkout pero en su
    propio subdirectorio, para que una purga de soporte no roce jamás una
    captura de pago."""
    if not file or not file.filename:
        return None

    allowed = set(current_app.config.get('ALLOWED_IMAGE_EXTENSIONS') or set())
    allowed |= EXTRA_VIDEO_EXTENSIONS

    name = str(file.filename)
    if '.' not in name or name.rsplit('.', 1)[1].lower() not in allowed:
        raise SupportError('Solo se aceptan imágenes o videos.')
    if looks_like_markup(file):
        raise SupportError('Solo se aceptan imágenes o videos.')

    filename = f"{now_ve_naive().strftime('%Y%m%d%H%M%S%f')}_{secure_filename(name)}"
    folder = os.path.join(current_app.config['UPLOAD_FOLDER'], 'support')
    os.makedirs(folder, exist_ok=True)
    file.save(os.path.join(folder, filename))
    return 'support/' + filename


# ─── Serialización ───────────────────────────────────────────────────────────

def serialize_message(message):
    created = message.created_at or datetime.utcnow()
    return {
        'id': message.id,
        'sender': message.sender,
        'body': message.body or '',
        'attachment': message.attachment or '',
        'is_video': is_video_attachment(message.attachment),
        'is_deleted': bool(message.is_deleted),
        'is_ai': bool(message.is_ai),
        'action_url': message.action_url or '',
        'action_label': message.action_label or '',
        'created_at': created.isoformat() + 'Z',
        # Hora ya lista para pintar, en horario de Venezuela. El ISO se
        # queda por si algun cliente quiere formatear a su manera, pero
        # nadie deberia imprimirlo tal cual.
        'time_label': format_ve(created, '%H:%M'),
    }


def serialize_chat_for_client(chat):
    """Lo que ve el cliente. Deliberadamente escueto: ni etiquetas, ni
    datos de la orden, ni notas internas. Las etiquetas son el cuaderno de
    trabajo del admin y no tienen por qué ser públicas — algunas ("Reincidente")
    serían una grosería si el cliente las viera."""
    from .support_ai import is_typing
    return {
        'code': chat.display_code,
        'name': chat.client_name,
        'status': chat.status,
        'status_label': chat.status_label,
        # "Escribiendo..." mientras el asistente prepara la respuesta.
        'ai_typing': is_typing(chat),
    }


# ─── Mantenimiento ───────────────────────────────────────────────────────────

def purge_old_chats(days=CLOSED_CHAT_RETENTION_DAYS):
    """Borra chats cerrados con más de `days` días. La cascada del modelo
    se lleva mensajes y etiquetas aplicadas; el catálogo no se toca."""
    cutoff = datetime.utcnow() - timedelta(days=days)
    stale = (SupportChat.query
             .filter(SupportChat.status == 'closed',
                     SupportChat.closed_at.isnot(None),
                     SupportChat.closed_at < cutoff)
             .all())

    removed = 0
    for chat in stale:
        for message in chat.messages:
            if not message.attachment:
                continue
            path = os.path.join(current_app.config.get('UPLOAD_FOLDER', ''), message.attachment)
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                logger.warning('No se pudo borrar el adjunto de soporte %s', path)
        db.session.delete(chat)
        removed += 1

    if removed:
        db.session.commit()
    return removed
