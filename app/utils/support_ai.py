"""Asistente de IA (Gemini, DeepSeek u otra compatible) para el chat de soporte.

Atiende consultas sobre pedidos (en qué estado está, si falta dinero, si la
referencia todavía no aparece en el banco, si el ID fue rechazado, o qué hacer
si la recarga salió completada y no se ve), sobre la tienda (juegos, paquetes y
precios, métodos de pago) y puede crear una orden desde el chat con el
comprobante de pago que el cliente envió, siempre validando en el servidor que
el pago sea a los datos de la tienda, no tenga otra orden, el monto cubra el
paquete y el ID exista y el cliente lo confirme. Todo lo que dice sale de la
base de datos (herramientas), nunca de lo que "se imagina" el modelo.

Seguridad:
- El link de una orden solo se envía si el cliente demostró que es suya:
  dio el número de orden o la referencia del pago (o el comprobante), o el
  chat ya venía con esa orden. Con solo el ID de jugador (que en los juegos
  es público) se le dice el estado, pero no se le manda el link, porque la
  página de la orden muestra el correo del cliente.
- Nunca se le pasan al modelo correos, teléfonos ni notas internas.
- Un comprobante lo lee el servidor (ver receipt_check.py): referencia, monto, si ese
  pago ya está en una orden y si se pagó a los datos de la tienda. Si NO está en el
  sistema y SÍ es a nuestros datos, el servidor (no el modelo) adjunta el botón para
  crear la orden en el chat con ese comprobante.

Cuando no puede resolver (lo pide el cliente, ID inválido, orden rechazada,
o varios intentos sin encontrar su pedido) pasa el chat a un humano: se
apaga la IA en ese chat y se le pone la etiqueta configurada en el admin.

Además clasifica cada chat según su caso con las etiquetas que el admin ya
tiene (Pago no verificado, Recarga no llegó, ID incorrecto...): solo puede
PONER etiquetas existentes (herramienta etiquetar_chat o el campo `etiqueta`
de pasar_a_humano); no las crea, no las quita y "Sin identificar" lo mantiene
el sistema (support.sync_unidentified_tag).
"""

import json
import re
import threading
import unicodedata
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

import requests
from flask import current_app

from ..models import Order, Setting, SupportChat, SupportMessage, SupportTag, db
from . import receipt_check
from .locks import acquire_lock, release_lock
from .order_states import order_blocked_cause
from .support import DEFAULT_CLIENT_NAME, add_tag
from .timezone import format_ve

DEEPSEEK_URL = 'https://api.deepseek.com/chat/completions'
# Gemini habla el mismo formato (OpenAI) por esta dirección: así el asistente usa la
# MISMA llave que la tienda ya tiene para leer comprobantes (GEMINI_API_KEY).
GEMINI_OPENAI_URL = 'https://generativelanguage.googleapis.com/v1beta/openai/chat/completions'
DEFAULT_MODEL = 'deepseek-chat'
PROVIDERS = ('gemini', 'deepseek', 'custom')
PROVIDER_NAMES = {'gemini': 'Gemini', 'deepseek': 'DeepSeek', 'custom': 'la IA'}
DEFAULT_MAX_FAILED = 3
# Cada llamada a la IA reenvía todo el hilo que se le manda: pocos mensajes y cortos = menos tokens por respuesta.
HISTORY_MESSAGES = 10
HISTORY_BODY_CHARS = 500
# Topes de respuestas automáticas: cada una cuesta una llamada a la IA y sin tope alguien podría escribir sin parar para inflar la cuenta.
# Pasado el tope atiende una persona. El de por día lo fija el dueño en el admin (Soporte → Asistente IA).
MAX_AI_REPLIES_PER_CHAT_PER_10_MIN = 6
MAX_AI_REPLIES_PER_CHAT_PER_HOUR = 12
DEFAULT_DAILY_LIMIT = 300
DAILY_LIMIT_MIN, DAILY_LIMIT_MAX = 10, 5000
# Mismo mensaje seguido: a la 3.ª vez se le avisa SIN gastar IA y si sigue igual el chat pasa a una persona (la IA deja de responder ahí).
REPEAT_LIMIT = 3
REPEAT_WINDOW_MINUTES = 30
REPEAT_NOTICE_TEXT = ('Veo que estás repitiendo el mismo mensaje. Cuéntame en una frase qué necesitas: un pedido, un pago o un precio. '
                      'Si ya pagaste, envíame la foto del comprobante.')
REPEAT_HANDOFF_TEXT = 'Te paso con un agente de nuestro equipo, en breve te responden por aquí.'
# Temas ajenos a la tienda: el texto lo pone el sistema (no el modelo, que podría ponerse a conversar). A la 3.ª vez el chat pasa a una persona.
OFFTOPIC_TEXT = ('Solo puedo ayudarte con temas de la tienda: pedidos, pagos, comprobantes, precios, paquetes y recargas. '
                 'Cuéntame qué necesitas de eso.')
OFFTOPIC_LIMIT = 3
MAX_TOOL_ROUNDS = 6
REQUEST_TIMEOUT = 45
TYPING_SECONDS = 90
REFERENCE_MIN_DIGITS = 5
# Tope de TODA la tienda para buscar un pedido por su referencia (menú de estado + foto del comprobante + asistente).
REFERENCE_LOOKUPS_ALL_PER_MINUTE = 30
REFERENCE_LOOKUPS_ALL_PER_HOUR = 240

SETTING_KEYS = {
    'enabled': 'support_ai_enabled',
    'provider': 'support_ai_provider',
    # Cada proveedor tiene SU llave, para que una nunca viaje al servicio de otro:
    # DeepSeek usa `api_key`, la IA propia usa `custom_api_key` y Gemini no guarda
    # ninguna (usa la del servidor, la de los comprobantes).
    'api_key': 'support_ai_api_key',
    'custom_api_key': 'support_ai_custom_api_key',
    'model': 'support_ai_model',
    'handoff_tag_id': 'support_ai_handoff_tag_id',
    'max_failed': 'support_ai_max_failed',
    'daily_limit': 'support_ai_daily_limit',
    'instructions': 'support_ai_instructions',
    # Solo para la opción "otra IA" (p. ej. Ollama en una PC propia:
    # http://IP:11434/v1/chat/completions).
    'base_url': 'support_ai_base_url',
}


# ─── Configuración (admin → Soporte → Asistente IA) ─────────────────────────

def _setting(key, default=''):
    row = Setting.query.filter_by(key=SETTING_KEYS[key]).first()
    return (row.value or '').strip() if row and row.value is not None else default


def _gemini_key():
    """La llave de Gemini del servidor: la misma que lee los comprobantes."""
    return str(current_app.config.get('GEMINI_API_KEY') or '').strip()


def gemini_key_configured():
    return bool(_gemini_key())


def _gemini_models():
    from .reference_extraction import GEMINI_MODEL_CANDIDATES
    return list(GEMINI_MODEL_CANDIDATES)


def _infer_provider(saved_url):
    """Para ajustes guardados antes de existir el selector de proveedor."""
    saved_url = (saved_url or '').strip()
    if saved_url.startswith('https://api.deepseek.com'):
        return 'deepseek'
    if not saved_url or saved_url.startswith('https://generativelanguage.googleapis.com'):
        return 'gemini'
    return 'custom'


def get_ai_settings():
    try:
        max_failed = int(_setting('max_failed') or DEFAULT_MAX_FAILED)
    except ValueError:
        max_failed = DEFAULT_MAX_FAILED
    try:
        daily_limit = int(_setting('daily_limit') or DEFAULT_DAILY_LIMIT)
    except ValueError:
        daily_limit = DEFAULT_DAILY_LIMIT
    tag_id = _setting('handoff_tag_id')
    saved_url = _setting('base_url')
    provider = _setting('provider')
    if provider not in PROVIDERS:
        provider = _infer_provider(saved_url)
    saved_key = _setting('api_key')
    custom_key = _setting('custom_api_key')
    # Ajustes de antes del selector: una IA propia con llave la guardaba en `api_key`.
    if provider == 'custom' and not custom_key and not _setting('provider'):
        custom_key = saved_key
    model = _setting('model')

    if provider == 'gemini':
        base_url, api_key = GEMINI_OPENAI_URL, _gemini_key()
        # Un modelo de otro proveedor guardado de antes no sirve aquí.
        if not model.lower().startswith('gemini'):
            model = ''
    elif provider == 'deepseek':
        base_url, api_key = DEEPSEEK_URL, saved_key
        if not model or model.lower().startswith('gemini'):
            model = DEFAULT_MODEL
    else:
        base_url, api_key = saved_url or DEEPSEEK_URL, custom_key
        model = model or DEFAULT_MODEL

    return {
        'enabled': _setting('enabled') == '1',
        'provider': provider,
        'api_key': api_key,              # la que se usa de verdad
        'saved_api_key': saved_key,      # la de DeepSeek guardada en el panel
        'saved_custom_key': custom_key,  # la de la IA propia guardada en el panel
        'model': model or _gemini_models()[0],
        'model_is_default': not model if provider == 'gemini' else False,
        'handoff_tag_id': int(tag_id) if tag_id.isdigit() else None,
        'max_failed': max(1, min(max_failed, 10)),
        'daily_limit': max(DAILY_LIMIT_MIN, min(daily_limit, DAILY_LIMIT_MAX)),
        'instructions': _setting('instructions'),
        'base_url': base_url,
    }


def normalize_base_url(url):
    url = (url or '').strip()
    if not url:
        return DEEPSEEK_URL
    if not re.match(r'^https?://', url):
        raise ValueError('La URL de la IA debe empezar con http:// o https://')
    # Si pegan solo la base (…/v1), se completa la ruta del chat.
    if not url.rstrip('/').endswith('/chat/completions'):
        url = url.rstrip('/') + '/chat/completions'
    return url[:300]


def uses_deepseek(settings):
    return settings['provider'] == 'deepseek'


def save_ai_settings(enabled, api_key, model, handoff_tag_id, max_failed, instructions, base_url=None, provider=None,
                     custom_api_key=None, daily_limit=None):
    if provider not in PROVIDERS:
        # Sin proveedor (llamadas de antes del selector): DeepSeek salvo que traigan otra URL.
        provider = _infer_provider(base_url) if (base_url or '').strip() else 'deepseek'
    model = (model or '').strip()[:60]
    # Modelo de otro proveedor (se queda en el campo al cambiar de opción): se descarta.
    if (provider == 'gemini' and not model.lower().startswith('gemini')) or \
            (provider == 'deepseek' and model.lower().startswith('gemini')):
        model = ''
    values = {
        'provider': provider,
        'model': model,
        'handoff_tag_id': str(handoff_tag_id or ''),
        'max_failed': str(max_failed or DEFAULT_MAX_FAILED),
        'instructions': (instructions or '').strip()[:3000],
        'enabled': '1' if enabled else '',
        'base_url': (normalize_base_url(base_url) if provider == 'custom'
                     else GEMINI_OPENAI_URL if provider == 'gemini' else DEEPSEEK_URL),
    }
    if daily_limit:      # sin número (llamadas de antes o campo vacío) se deja el que ya había
        values['daily_limit'] = str(max(DAILY_LIMIT_MIN, min(int(daily_limit), DAILY_LIMIT_MAX)))
    # La clave solo se cambia si escribieron una nueva: el campo se muestra
    # vacío para no dejarla a la vista en el panel. Cada proveedor guarda la suya
    # y Gemini ninguna. (Sin `custom_api_key`, una llamada de antes con IA propia
    # trae su llave en `api_key`.)
    if provider == 'deepseek':
        typed, key_name = api_key, 'api_key'
    elif provider == 'custom':
        typed, key_name = (custom_api_key if custom_api_key is not None else api_key), 'custom_api_key'
    else:
        typed, key_name = '', ''
    if typed and typed.strip():
        values[key_name] = typed.strip()[:200]
    for key, value in values.items():
        row = Setting.query.filter_by(key=SETTING_KEYS[key]).first()
        if row:
            row.value = value
        else:
            db.session.add(Setting(key=SETTING_KEYS[key], value=value))
    db.session.commit()


def _has_credentials(s):
    # DeepSeek y Gemini exigen llave; una IA propia (Ollama) normalmente no.
    return bool(s['api_key']) or s['provider'] == 'custom'


def is_ai_available():
    s = get_ai_settings()
    return s['enabled'] and _has_credentials(s)


def _headers(api_key):
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    return headers


# ─── Qué pasa con una orden (en palabras para el cliente) ───────────────────

def _money(value):
    return str(Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def _automation(order):
    try:
        return json.loads(order.automation_response or '{}') or {}
    except (TypeError, ValueError):
        return {}


def _missing_amount_bs(order):
    from .payment_verification import _get_expected_order_amount
    expected, error = _get_expected_order_amount(order)
    if error or expected is None:
        return None
    missing = expected - Decimal(str(order.paid_amount_bs or 0))
    return _money(missing) if missing > 0 else None


def _support_schedule():
    row = Setting.query.filter_by(key='support_schedule').first()
    return (row.value or '').strip() if row else ''


def describe_order(order):
    """Estado de la orden explicado para el cliente. Es lo único que el
    modelo sabe de ella: un código de situación, qué decirle y qué debe
    hacer."""
    blocked = order_blocked_cause(order)
    age = datetime.utcnow() - (order.created_at or datetime.utcnow())
    situation, what, next_step = 'desconocido', '', ''

    if order.status == 'completed':
        situation = 'completada'
        what = 'La recarga ya fue enviada a su cuenta.'
        next_step = ('Si no la ve: cerrar sesión y volver a entrar o reiniciar el juego; a veces tarda unos minutos '
                     'en reflejarse. Si después de 30 minutos no aparece, pasarlo con un agente.')
    elif order.status == 'rejected':
        situation = 'rechazada'
        what = 'La orden fue rechazada.'
        next_step = 'Un agente debe revisar el caso: pasarlo a humano.'
    elif order.status == 'refunded':
        situation = 'devuelta'
        what = 'A esta orden se le devolvió el dinero al cliente (devolución). Ese pago ya no se puede usar en otra orden.'
        next_step = 'Decirle que se le devolvió su dinero y que puede ver el comprobante en su orden. Si tiene dudas, pasarlo a humano.'
    elif order.status == 'approved':
        if blocked == 'player':
            situation = 'id_invalido'
            what = 'El pago está confirmado, pero el juego rechazó el ID de jugador (ID/zona inválida).'
            next_step = ('Decirle que entre a su orden con el enlace, escriba el ID/zona correcto y la recarga se '
                         'reintenta automáticamente. Enviarle el link de la orden.')
        elif blocked:
            situation = 'recarga_detenida'
            what = 'El pago está confirmado, pero la recarga se detuvo y necesita revisión del equipo.'
            next_step = 'Pasarlo a humano.'
        else:
            situation = 'recarga_en_proceso'
            what = 'El pago está confirmado y la recarga se está procesando.'
            next_step = 'Normalmente llega en pocos minutos. Si pasan más de 30 minutos, pasarlo a humano.'
    elif blocked == 'player' and order.status == 'pending':
        situation = 'id_invalido'
        what = 'El pago está confirmado, pero el juego rechazó el ID de jugador (ID/zona inválida).'
        next_step = ('Decirle que entre a su orden con el enlace, escriba el ID/zona correcto y la recarga se '
                     'reintenta automáticamente. Enviarle el link de la orden.')
    elif order.awaiting_payment_completion:
        missing = _missing_amount_bs(order)
        situation = 'falta_dinero'
        what = ('El pago llegó incompleto: el banco reportó menos de lo que cuesta el pedido'
                + (f' (faltan Bs {missing}).' if missing else '.'))
        next_step = ('Entrar al link de su orden y pagar ahí el monto restante; al confirmarse el pago la recarga '
                     'se hace automáticamente.')
    elif order.payment_verified_at:
        schedule = _support_schedule()
        situation = 'pago_confirmado_recarga_manual'
        what = 'El pago está confirmado. Este producto se recarga a mano por el equipo.'
        next_step = 'Se procesa en orden de llegada' + (f' dentro del horario: {schedule}.' if schedule else '.')
    elif (order.payment_verification_attempts or 0) >= 2 and age > timedelta(minutes=10):
        situation = 'referencia_no_encontrada'
        what = f'Todavía no encontramos el pago en el banco con la referencia que registró.'
        next_step = ('Verificar que la referencia y el monto sean correctos (a veces el banco tarda unos minutos). '
                     'Si está seguro de que pagó, que envíe el comprobante; si sigue sin aparecer, pasarlo a humano.')
    else:
        situation = 'verificando_pago'
        what = 'Estamos verificando el pago.'
        next_step = 'Suele tardar unos minutos. Puede seguir el estado en el link de su orden.'

    return {
        'numero_orden': order.order_number,
        'juego': order.game.name if order.game else '',
        'paquete': order.package.name if order.package else '',
        'id_jugador': order.player_id or '',
        'fecha': format_ve(order.created_at, '%d/%m/%Y %I:%M %p') if order.created_at else '',
        'referencia_registrada_ultimos_digitos': (order.payment_reference or '')[-6:],
        'situacion': situation,
        'que_pasa': what,
        'que_debe_hacer': next_step,
        'datos_obligatorios': 'ID de jugador y comprobante de pago usado en la orden',
    }


# ─── Búsqueda de órdenes con permiso ────────────────────────────────────────

def _digits(value):
    return re.sub(r'\D', '', str(value or ''))


def _verified_ids(chat):
    ids = {int(x) for x in (chat.ai_verified_orders or '').split(',') if x.strip().isdigit()}
    if chat.order_id:
        ids.add(chat.order_id)
    if chat.context_order_number:
        order = Order.query.filter_by(order_number=chat.context_order_number).first()
        if order:
            ids.add(order.id)
    return ids


def _mark_verified(chat, orders):
    ids = _verified_ids(chat) | {o.id for o in orders}
    chat.ai_verified_orders = ','.join(str(i) for i in sorted(ids))[-500:]


def _owned_by_chat_user(chat, order):
    return bool(chat.user_id and order.user_id == chat.user_id)


def search_orders_for_chat(chat, order_number=None, reference=None, player_id=None):
    """Busca las órdenes y marca como 'comprobadas' las que el cliente
    identificó con un dato que solo tiene quien pagó (número de orden o
    referencia)."""
    since = datetime.utcnow() - timedelta(days=60)
    found, proven = [], []

    number = _digits(order_number)
    if number:
        order = Order.query.filter_by(order_number=number).first()
        if order:
            found.append(order)
            proven.append(order)

    ref = _digits(reference)
    proven_by_ref = []
    # La búsqueda por referencia comparte el tope de TODA la tienda con el menú de estado y la foto del comprobante (ver
    # reference_lookup_budget_ok): un número de 5 dígitos no debe poder adivinarse repartiendo intentos entre muchas rutas o conexiones.
    # Además se aplican los mismos topes por IP/chat que al menú de estado para que el chat no sirva de atajo.
    ref_allowed = False
    if len(ref) >= REFERENCE_MIN_DIGITS:
        from .locks import check_rate_limit
        ip_key = str(getattr(chat, 'client_ip', '') or 'noip')[:60]
        ip_ok = (check_rate_limit(f'support_ai_ref_ip:{ip_key}', 4, 60)
                 and check_rate_limit(f'support_ai_ref_ip_h:{ip_key}', 20, 3600))
        chat_ok = check_rate_limit(f'support_ai_ref_chat:{chat.id}', 6, 60)
        ref_allowed = bool(ip_ok and chat_ok and reference_lookup_budget_ok())
    if ref_allowed:
        # La misma regla de la tienda para "es la misma operación": iguales, o una es el final de la otra.
        for order in receipt_check.reference_orders(ref, limit=3, since=since):
            if order not in found:
                found.append(order)
            proven.append(order)
            proven_by_ref.append(order.id)

    pid = str(player_id or '').strip()
    if pid:
        rows = (Order.query
                .filter(Order.player_id == pid, Order.created_at >= datetime.utcnow() - timedelta(days=30))
                .order_by(Order.created_at.desc()).limit(3).all())
        for order in rows:
            if order not in found:
                found.append(order)

    if proven:
        _mark_verified(chat, proven)
    verified = _verified_ids(chat)
    results = []
    for order in found[:5]:
        info = describe_order(order)
        can_link = order.id in verified or _owned_by_chat_user(chat, order)
        info['puedo_enviar_link'] = can_link
        if not can_link:
            # El número de orden es la llave de la página: no se le enseña al
            # modelo (ni al cliente) si solo se buscó por ID de jugador público.
            info['numero_orden'] = 'oculto hasta verificar el comprobante'
        if order.id not in proven_by_ref:
            # Los últimos dígitos de la referencia son el segundo dato con el que se desbloquea un PIN o se prueba que un ID es tuyo:
            # solo se le muestran a quien acaba de escribir esa referencia. Con solo el ID de jugador, el número de orden o una sesión sin
            # clave (entrar con un ID) no se sabe si quien escribe es quien pagó.
            info.pop('referencia_registrada_ultimos_digitos', None)
        results.append(info)
    return results


def reference_lookup_budget_ok():
    """Tope de TODA la tienda (todas las conexiones juntas) para buscar un pedido por los últimos 5 dígitos de su referencia, repartido entre el
    menú de estado, la foto del comprobante y el asistente. Se llama DESPUÉS de los topes por IP de cada ruta, así una sola conexión
    no puede gastarlo sola. Devuelve False cuando se agotó (el que pregunta recibe "intenta en unos minutos")."""
    from .locks import check_rate_limit
    minute_ok = check_rate_limit('support_ref_lookup_all', REFERENCE_LOOKUPS_ALL_PER_MINUTE, 60)
    hour_ok = check_rate_limit('support_ref_lookup_all_h', REFERENCE_LOOKUPS_ALL_PER_HOUR, 3600)
    return bool(minute_ok and hour_ok)


def orders_already_known(chat):
    """Órdenes que el chat ya trae (vino desde la página de su orden, o el
    admin la vinculó): se le dan al modelo desde el principio."""
    known = [Order.query.get(i) for i in _verified_ids(chat)]
    known += (Order.query.filter_by(user_id=chat.user_id).order_by(Order.created_at.desc()).limit(3).all()
              if chat.user_id else [])
    seen, out = set(), []
    for order in known:
        if order and order.id not in seen:
            seen.add(order.id)
            info = describe_order(order)
            info['puedo_enviar_link'] = True
            # Sin los últimos dígitos de la referencia: ese dato abre PINs y prueba "este ID es mío", y estas órdenes llegan por una sesión
            # sin clave o por un número de orden que el navegador mandó sin prueba.
            info.pop('referencia_registrada_ultimos_digitos', None)
            out.append(info)
    return out[:4]


# ─── Mensajes del asistente ─────────────────────────────────────────────────

def add_ai_message(chat, body, action_url=None, action_label=None):
    from .support import clean_body
    message = SupportMessage(
        chat_id=chat.id, sender='admin', is_ai=True,
        body=clean_body(body, allow_empty=bool(action_url)),
        action_url=action_url, action_label=(action_label or '')[:60] or None,
    )
    db.session.add(message)
    chat.status = 'waiting_client'
    chat.unread_client = (chat.unread_client or 0) + 1
    # Lo que la IA ya respondió no queda como pendiente para el equipo.
    chat.unread_admin = 0
    chat.last_message_at = datetime.utcnow()
    return message


def hand_off_to_human(chat, reason=''):
    """Apaga la IA en este chat, le pone la etiqueta configurada y lo deja
    como pendiente para el equipo (con aviso por correo)."""
    from .support import add_system_message, add_tag
    from .notifications import notify_support_client_message

    chat.ai_active = False
    chat.ai_handoff_at = datetime.utcnow()
    settings = get_ai_settings()
    tag = SupportTag.query.get(settings['handoff_tag_id']) if settings['handoff_tag_id'] else None
    if tag:
        add_tag(chat, tag)
    add_system_message(chat, 'El asistente pasó este chat a un agente humano.' + (f' Motivo: {reason}' if reason else ''))
    chat.status = 'open'
    chat.unread_admin = max(1, chat.unread_admin or 0)
    db.session.commit()
    last = (SupportMessage.query.filter_by(chat_id=chat.id, sender='client')
            .order_by(SupportMessage.id.desc()).first())
    if last:
        try:
            notify_support_client_message(chat, last)
        except Exception:
            pass


# ─── Etiquetas por caso ─────────────────────────────────────────────────────

# "Sin identificar" no se le deja a la IA: la mantiene sola `support.sync_unidentified_tag` (entra y sale según se sepa de quién es el chat).
AUTO_TAG_SLUGS = ('sin-identificar',)


def assignable_tags():
    """Etiquetas activas del catálogo que la IA puede poner. Solo las que ya existen: la IA no crea, edita ni quita etiquetas."""
    return (SupportTag.query
            .filter(SupportTag.is_active.is_(True), ~SupportTag.slug.in_(AUTO_TAG_SLUGS))
            .order_by(SupportTag.kind, SupportTag.sort_order, SupportTag.id).all())


def find_assignable_tag(name):
    """La etiqueta que corresponde a lo que escribió el modelo (por nombre o por slug, sin importar mayúsculas ni tildes), o None."""
    wanted = _norm(name)
    if not wanted:
        return None
    for tag in assignable_tags():
        # También vale "Nombre (Tipo)" tal como se ve en la lista del admin y en las reglas.
        if wanted in (_norm(tag.name), _norm(tag.slug), _norm(f'{tag.name} {tag.kind_label}')):
            return tag
    return None


MANUAL_PENDING_SITUATION = 'pago_confirmado_recarga_manual'     # ver describe_order: pagó, y la recarga la hace una persona del equipo


def auto_tag_manual_orders(chat, infos):
    """Pedido de recarga MANUAL con el pago ya confirmado: el sistema (no el modelo) le pone al chat la etiqueta "<JUEGO> (Pendiente)" del
    juego del pedido (TIKTOK (Pendiente), ZINLI (Pendiente)...) para que la asistente humana lo vea en su bandeja y haga la recarga. El nombre del
    juego se toma sin lo que va entre paréntesis ("TIKTOK (Monedas)" → "TIKTOK"). Solo con pedidos que el cliente demostró que son suyos
    (`puedo_enviar_link`). Si ese juego no tiene etiqueta, no hace nada: si el dueño crea "Telegram (Pendiente)", "Binance (Pendiente)"..., se usa sola."""
    for info in infos or []:
        if info.get('situacion') != MANUAL_PENDING_SITUATION or not info.get('puedo_enviar_link'):
            continue
        base = re.sub(r'\s*\([^)]*\)\s*$', '', str(info.get('juego') or '')).strip()
        tag = find_assignable_tag(f'{base} (Pendiente)') if base else None
        if tag:
            add_tag(chat, tag)


# ─── Catálogo para el asistente ─────────────────────────────────────────────

MAX_CATALOG_PACKAGES = 40


def _norm(text):
    return re.sub(r'[^a-z0-9]+', ' ', str(text or '').lower()).strip()


def catalog_for_ai(game_query=None):
    """Lo que ve el asistente cuando pregunta por precios. Usa las mismas
    funciones que el menú de botones del chat (y por lo tanto la misma
    fuente que la tienda), así que no puede dar un precio distinto."""
    from . import support_bot

    games = support_bot.list_games()
    wanted = _norm(game_query)
    matches = []
    if wanted:
        matches = [g for g in games if _norm(g['name']) == wanted or _norm(g['slug']) == wanted]
        if not matches:
            matches = [g for g in games if wanted in _norm(g['name']) or _norm(g['name']) in wanted]
    if len(matches) != 1:
        return {
            'juegos': [{'nombre': g['name'], 'categoria': g['category']} for g in games],
            'nota': ('Estos son los juegos que se venden. Para ver precios, llama otra vez con el nombre '
                     'exacto de uno.' if games else 'Ahora mismo no hay juegos disponibles.'),
        }

    data = support_bot.game_packages(matches[0]['id'])
    if not data or data.get('error'):
        return {'error': (data or {}).get('error') or 'No se pudo consultar el juego.'}
    # Solo las monedas en que se puede pagar ahora (según los métodos de pago activos);
    # si un paquete no tiene precio en ellas, se da el que tenga.
    currencies = data.get('currencies') or {'usd': True, 'bs': True}
    packages = []
    for p in data['packages'][:MAX_CATALOG_PACKAGES]:
        item = {'nombre': p['name'], 'disponible': p['available'], 'nota': p['note']}
        if currencies['usd'] and p['usd'] is not None:
            item['precio_usd'] = p['usd']
        if currencies['bs'] and p['bs'] is not None:
            item['precio_bs'] = p['bs']
        if 'precio_usd' not in item and 'precio_bs' not in item:
            if p['usd'] is not None:
                item['precio_usd'] = p['usd']
            elif p['bs'] is not None:
                item['precio_bs'] = p['bs']
        packages.append(item)
    accepted = ' y '.join(name for key, name in (('usd', 'dólares ($)'), ('bs', 'bolívares (Bs)')) if currencies[key])
    return {
        'juego': data['game']['name'],
        'paquetes': packages,
        'nota': f'Se paga en {accepted}. Los montos en Bs usan la tasa de hoy: el total exacto se ve al pagar.',
    }


def payment_methods_for_ai():
    from . import support_bot
    methods = support_bot.payment_methods()
    return {
        'metodos': methods,
        'nota': 'Los datos para pagar (cuenta, teléfono...) se muestran al cliente en la tienda al pagar: no los des tú.',
    } if methods else {'metodos': [], 'nota': 'Ahora mismo no hay métodos de pago disponibles.'}


# ─── Herramientas para comprobar ID, monto y crear la orden desde el chat ────

def _search_norm(text):
    folded = unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode('ascii').lower()
    return re.sub(r'[^a-z0-9]+', ' ', folded).strip()


def _resolve_game_for_ai(game_query):
    from . import support_bot
    games = support_bot.list_games()
    raw = str(game_query or '').strip()
    wanted = _search_norm(game_query)
    if not wanted:
        return None, games
    exact = [g for g in games if str(g.get('id')) == raw
             or _search_norm(g.get('name')) == wanted or _search_norm(g.get('slug')) == wanted]
    if len(exact) == 1:
        return exact[0], games
    partial = [g for g in games if wanted in _search_norm(g.get('name'))
               or _search_norm(g.get('name')) in wanted]
    if len(partial) == 1:
        return partial[0], games
    return None, games


def _resolve_package_for_ai(game_id, package_query):
    from ..models import Package
    raw = str(package_query or '').strip()
    packages = (Package.query
                .filter_by(game_id=game_id, is_active=True)
                .order_by(Package.price.asc(), Package.id.asc()).all())
    if raw.isdigit():
        by_id = [p for p in packages if str(p.id) == raw]
        if len(by_id) == 1:
            return by_id[0], packages
    wanted = _search_norm(package_query)
    if not wanted:
        return None, packages
    exact = [p for p in packages if _search_norm(p.name) == wanted]
    if len(exact) == 1:
        return exact[0], packages
    partial = [p for p in packages if wanted in _search_norm(p.name)
               or _search_norm(p.name) in wanted]
    if len(partial) == 1:
        return partial[0], packages
    return None, packages


def verify_player_id_for_ai(game_query, player_id, zone=''):
    """Verifica un ID de jugador y devuelve el nombre para que el cliente confirme."""
    from . import support_bot
    from ..models import Game
    from ..routes.verify import require_verified_player
    from .player_field import clean_value, display_label, field_kind, stores_in_email, validate_value
    from .zone_rules import clean_zone, zone_label, zone_problem

    game_info, games = _resolve_game_for_ai(game_query)
    if not game_info:
        return {'ok': False, 'error': 'No identifiqué ese juego. Pregúntale al cliente de qué juego es la recarga.',
                'juegos': [g['name'] for g in games]}
    game = db.session.get(Game, game_info['id'])
    if not game:
        return {'ok': False, 'error': 'No encontré ese juego en la tienda.'}
    raw = str(player_id or '').strip()
    label = display_label(game)
    kind = field_kind(game)
    id_kind = game_info.get('id_kind') or 'player'
    if id_kind == 'none':
        if not raw:
            return {'ok': False, 'juego': game.name, 'id_kind': 'none',
                    'error': 'Ese producto no pide ID de jugador: pide el correo de entrega.'}
        return {'ok': True, 'juego': game.name, 'id_jugador': raw.lower(), 'nick': '', 'verificado': False,
                'id_kind': 'none', 'nota': 'Producto sin ID de jugador: el dato es el correo de entrega.'}
    if not raw:
        return {'ok': False, 'juego': game.name, 'error': f'Falta el {label}.'}
    if id_kind == 'email' or stores_in_email(game):
        cleaned = clean_value('email', raw.lower())
    else:
        cleaned = clean_value(kind, raw)
    problem = validate_value('email' if (id_kind == 'email' or stores_in_email(game)) else kind, cleaned)
    if not cleaned:
        problem = f'Falta el {label}.'
    if problem:
        return {'ok': False, 'juego': game.name, 'error': problem}
    zone_clean = ''
    if game.requires_zone_id:
        zone_clean = clean_zone(game, zone)
        if not zone_clean:
            return {'ok': False, 'juego': game.name, 'id_jugador': cleaned, 'necesita_zona': True,
                    'zona_label': zone_label(game),
                    'error': f'Falta {zone_label(game)}. Pídesela al cliente antes de crear la orden.'}
        zproblem = zone_problem(game, zone_clean)
        if zproblem:
            return {'ok': False, 'juego': game.name, 'id_jugador': cleaned, 'error': zproblem}
    try:
        estado, nick = require_verified_player(game.id, cleaned)
    except Exception:
        estado, nick = 'error', ''
    if estado == 'not_found':
        return {'ok': False, 'juego': game.name, 'id_jugador': cleaned, 'estado': estado,
                'error': f'No encontramos ese ID en {game.name}. Pídele al cliente que revise el ID.'}
    if estado == 'ok':
        return {'ok': True, 'juego': game.name, 'id_jugador': cleaned, 'zona': zone_clean,
                'nick': nick, 'estado': 'ok', 'verificado': True,
                'nota': f'El ID existe y su nombre es {nick}. Muéstrale el nombre al cliente y pídele que confirme que es su cuenta antes de crear la orden.'}
    if id_kind == 'email':
        return {'ok': True, 'juego': game.name, 'id_jugador': cleaned, 'zona': zone_clean,
                'nick': '', 'estado': 'skip', 'verificado': False,
                'nota': 'Este producto no tiene nombre de jugador: el ID es el correo. Confírmalo con el cliente.'}
    return {'ok': True, 'juego': game.name, 'id_jugador': cleaned, 'zona': zone_clean,
            'nick': '', 'estado': estado or 'error', 'verificado': False,
            'nota': 'No se pudo verificar el nombre del ID ahora. Dile al cliente que no pudimos mostrar el nombre; puede continuar y la orden se revisará antes de entregar.'}


def packages_by_amount_for_ai(amount, currency='', game_query=''):
    """Busca paquetes activos cuyo precio real coincida con el monto del comprobante."""
    from . import support_bot
    try:
        value = float(str(amount).replace(',', '.'))
    except (TypeError, ValueError):
        return {'encontrados': [], 'error': 'El monto no es un número válido.'}
    if value <= 0:
        return {'encontrados': [], 'error': 'El monto debe ser mayor que cero.'}
    curr = _search_norm(currency)
    if curr in ('usd', 'usdt', 'dolar', 'dolares', '$'):
        curr = 'usd'
    elif curr in ('bs', 'ves', 'bolivar', 'bolivares'):
        curr = 'bs'
    else:
        return {'encontrados': [], 'error': 'Indica si el monto es en Bs o en dólares (usd).'}
    games = support_bot.list_games()
    if game_query:
        game_info, _games = _resolve_game_for_ai(game_query)
        if not game_info:
            return {'encontrados': [], 'juego_no_encontrado': True,
                    'juegos': [g['name'] for g in games],
                    'nota': 'No identifiqué ese juego. Pregúntale al cliente de qué juego es.'}
        games_to_check = [game_info]
    else:
        games_to_check = games
    matches = []
    for g in games_to_check:
        data = support_bot.game_packages(g['id'])
        if not data or data.get('error'):
            continue
        for p in data.get('packages') or []:
            price_raw = p.get('bs') if curr == 'bs' else p.get('usd')
            if price_raw is None:
                continue
            try:
                price = float(price_raw)
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            diff = abs(price - value)
            tolerance = 0.011 if curr == 'usd' else max(0.01, price * 0.01)
            if diff <= tolerance + 1e-9:
                matches.append({
                    'juego_id': g['id'],
                    'juego': g['name'],
                    'paquete_id': p.get('id'),
                    'paquete': p.get('name'),
                    'precio': round(price, 2),
                    'moneda': curr,
                    'diferencia': round(diff, 2),
                    'coincide_exacto': diff <= 0.011,
                    'disponible': bool(p.get('available')),
                    'nota': p.get('note') or '',
                })
    matches.sort(key=lambda x: (x['diferencia'], not x['disponible'], x['juego'], str(x['paquete'])))
    return {
        'monto': round(value, 2),
        'moneda': curr,
        'encontrados': matches[:10],
        'total': len(matches),
        'nota': ('Hay una coincidencia; propónsela al cliente y pide que confirme juego, paquete e ID.'
                 if len(matches) == 1 else
                 ('Hay varias coincidencias; muéstrales las opciones y pregunta cuál está comprando.'
                  if matches else 'Ningún paquete activo coincide con ese monto. Pregúntale al cliente qué juego y paquete está comprando.')),
    }


def _method_for_receipt_kind(kind):
    from ..models import PaymentMethod
    methods = PaymentMethod.query.filter_by(is_active=True).all()

    def is_binance(m):
        text = _search_norm(' '.join(str(v or '') for v in (m.code, m.name, m.bank_name)))
        return bool(getattr(m, 'binance_verify', False) or 'binance' in text)

    if kind == 'binance':
        found = [m for m in methods if is_binance(m)]
        return found[0] if found else None
    if kind in ('pago_movil', 'transferencia'):
        found = [m for m in methods if getattr(m, 'bancamiga_verify', False)]
        if not found:
            found = [m for m in methods if not is_binance(m)
                     and 'bancamiga' in _search_norm(' '.join(str(v or '') for v in (m.code, m.name, m.bank_name)))]
        return found[0] if found else None
    return None


def _latest_client_confirmation(chat):
    """El último mensaje del cliente debe ser una confirmación explícita (no
    basta con que el modelo llame la herramienta con confirmado=true)."""
    rows = (SupportMessage.query
            .filter(SupportMessage.chat_id == chat.id, SupportMessage.sender == 'client')
            .order_by(SupportMessage.id.desc()).limit(4).all())
    for message in rows:
        if message.is_deleted:
            continue
        text = unicodedata.normalize('NFKD', str(message.body or '')).encode('ascii', 'ignore').decode('ascii').lower()
        text = re.sub(r'\s+', ' ', text).strip()
        if not text:
            return None
        if re.match(r'^(no\b|nunca\b)', text):
            return None
        if re.search(r'\b(si|confirmo|confirmado|confirmada|correcto|correcta|dale|ok|okay|listo|procede|crea|crear|hazlo|acepto)\b', text):
            return message
        return None
    return None


def create_order_from_chat_receipt(chat, args):
    """Crea la orden usando el último comprobante subido en el chat. Todo se
    valida en el servidor y la orden pasa por el mismo checkout de la tienda."""
    import io
    import os
    from . import support_bot
    from ..models import Game, Order, PaymentMethod, db
    from .player_field import clean_value, display_label, field_kind, stores_in_email, validate_value
    from .zone_rules import clean_zone, zone_problem

    if not isinstance(args, dict):
        args = {}
    confirmed = args.get('confirmado')
    if confirmed is not True and str(confirmed).strip().lower() not in ('true', '1', 'si', 'sí', 'yes'):
        return {'ok': False, 'error': 'Antes de crear la orden pide al cliente que confirme el paquete y que el ID y su nombre son correctos. Después llama de nuevo con confirmado=true.'}
    confirmation_msg = _latest_client_confirmation(chat)
    if confirmation_msg is None:
        return {'ok': False, 'error': 'Falta que el cliente confirme en un mensaje. Muéstrale el paquete, el ID y su nombre, y pídele que responda que sí antes de crear la orden.'}
    game_query = args.get('juego')
    package_query = args.get('paquete')
    id_input = str(args.get('id_jugador') or '').strip()
    zone_input = str(args.get('zona') or '').strip()
    email_input = str(args.get('correo') or '').strip()
    if not game_query or not package_query or not id_input:
        return {'ok': False, 'error': 'Faltan datos: necesito juego, paquete e ID de jugador (o correo) para crear la orden.'}

    game_info, games = _resolve_game_for_ai(game_query)
    if not game_info:
        return {'ok': False, 'error': 'No identifiqué ese juego. Pregúntale al cliente cuál es.',
                'juegos': [g['name'] for g in games]}
    game = db.session.get(Game, game_info['id'])
    if not game:
        return {'ok': False, 'error': 'No encontré ese juego en la tienda.'}
    package, packages = _resolve_package_for_ai(game.id, package_query)
    if not package:
        return {'ok': False, 'error': f'No encontré ese paquete en {game.name}. Pregúntale al cliente cuál es.',
                'paquetes': [p.name for p in packages[:60]]}

    # El último comprobante que envió el cliente en este chat (no uno viejo).
    _read_pending_attachments(chat, get_ai_settings()['instructions'])
    receipt_msg = None
    rows = (SupportMessage.query
            .filter(SupportMessage.chat_id == chat.id, SupportMessage.sender == 'client',
                    SupportMessage.attachment.isnot(None))
            .order_by(SupportMessage.id.desc()).limit(4).all())
    for row in rows:
        if not row.is_deleted:
            receipt_msg = row
            break
    if receipt_msg is None:
        return {'ok': False, 'error': 'No hay ningún comprobante de pago en este chat. Pídele al cliente que envíe la foto del comprobante usado en la orden.'}
    note = receipt_check.decode_note(receipt_msg.ai_note)
    if not note or not note.get('read'):
        return {'ok': False, 'error': 'No pude leer el comprobante. Pídele al cliente una foto más clara o pasa a soporte humano.'}
    if note.get('in_system') or note.get('old_order'):
        return {'ok': False, 'error': 'Ese comprobante ya tiene una orden registrada. Usa buscar_ordenes con la referencia y dale el estado; no crees otra.'}
    if note.get('ours') != 'ours':
        return {'ok': False, 'error': 'El comprobante no coincide con los datos de pago de la tienda o no se pudo comprobar. No crees la orden; explica al cliente y pasa a soporte humano.'}
    if not receipt_check.can_invite(note):
        return {'ok': False, 'error': 'Ese comprobante no tiene referencia legible o ya está registrado. Pide otro comprobante o pasa a soporte humano.'}
    if receipt_msg.created_at and receipt_msg.created_at < datetime.utcnow() - timedelta(minutes=receipt_check.INVITE_MAX_AGE_MINUTES):
        return {'ok': False, 'error': 'El comprobante tiene más de 90 minutos. Pídele al cliente uno reciente o pasa a soporte humano.'}
    reference = _digits(note.get('reference'))
    if not reference or receipt_check.reference_orders(reference):
        return {'ok': False, 'error': 'Ese pago ya está registrado en una orden (o la referencia no sirve). Usa buscar_ordenes con la referencia y dale el estado; no crees otra orden.'}
    kind = note.get('kind') or ''
    method = _method_for_receipt_kind(kind)
    if method is None:
        return {'ok': False, 'error': 'No pude confirmar que el comprobante sea de Pago Móvil (Bancamiga) o de Binance Pay, o ese método no está disponible ahora. Pasa a soporte humano.'}
    expected_currency = 'usd' if kind == 'binance' else 'bs'
    if note.get('currency') != expected_currency:
        return {'ok': False, 'error': 'El tipo de comprobante no coincide con su moneda. No crees la orden; pasa a soporte humano.'}
    amount = note.get('amount')
    if not isinstance(amount, (int, float)) or amount <= 0:
        return {'ok': False, 'error': 'No pude leer el monto del comprobante; no puedo crear la orden. Pasa a soporte humano.'}

    fkind = field_kind(game)
    email = email_input
    player_id = ''
    if fkind == 'none':
        if not email and id_input:
            email = id_input.strip().lower()
        if not email:
            return {'ok': False, 'error': 'Ese producto no pide ID de jugador; pide el correo de entrega. Pídeselo al cliente.'}
    elif stores_in_email(game):
        player_id = clean_value('email', id_input.lower())
        if not email:
            email = player_id
        problem = validate_value('email', player_id)
        if not player_id or problem:
            return {'ok': False, 'error': problem or 'Revisa el correo del cliente: no parece válido.'}
    else:
        player_id = clean_value(fkind, id_input)
        problem = validate_value(fkind, player_id)
        if not player_id or problem:
            return {'ok': False, 'error': problem or f'Falta el {display_label(game)}.'}
    zone_clean = ''
    if game.requires_zone_id:
        zone_clean = clean_zone(game, zone_input)
        if not zone_clean:
            return {'ok': False, 'error': f'Falta la zona ({game.zone_id_label or "Zona"}). Pídesela al cliente antes de crear la orden.'}
        zproblem = zone_problem(game, zone_clean)
        if zproblem:
            return {'ok': False, 'error': zproblem}

    # Verificación del ID antes de crear (para mostrar el nombre / rechazar inexistente).
    try:
        from ..routes.verify import require_verified_player
        ver_state, ver_nick = (require_verified_player(game.id, player_id)
                               if fkind not in ('none', 'email') else ('skip', ''))
    except Exception:
        ver_state, ver_nick = 'error', ''
    if ver_state == 'not_found':
        return {'ok': False, 'error': f'No encontramos ese ID de {game.name}. Pídele al cliente el ID correcto antes de crear la orden.'}

    _app = current_app._get_current_object()
    headers = {'User-Agent': (getattr(chat, 'user_agent', '') or 'support-ai')[:200]}
    if getattr(chat, 'client_ip', ''):
        headers['X-Forwarded-For'] = chat.client_ip
    client = _app.test_client()
    init_data = {
        'stage': 'init', 'ajax': '1',
        'player_id': '' if fkind == 'none' else player_id,
        'player_nickname': '',
        'zone_id': zone_clean,
        'email': email,
        'phone': '',
        'payment_method': method.code,
        'affiliate_code': '',
        'client_version': 'support-ai',
    }
    db.session.commit()
    resp = client.post(f'/checkout/{package.id}', data=init_data, headers=headers)
    try:
        data = resp.get_json() or {}
    except Exception:
        data = {}
    if resp.status_code >= 400 or not data.get('ok'):
        return {'ok': False, 'error': data.get('message') or 'No se pudo preparar el checkout de la orden.'}
    resp_q = client.get(f'/checkout/{package.id}?format=json', headers=headers)
    try:
        quote = resp_q.get_json() or {}
    except Exception:
        quote = {}
    if resp_q.status_code >= 400 or not quote.get('ok'):
        return {'ok': False, 'error': quote.get('message') or 'No se pudo calcular el precio del paquete.'}
    if quote.get('payer_verification'):
        return {'ok': False, 'error': 'Ese método pide teléfono y cédula del pagador y este chat no los recolecta. Pasa a soporte humano.'}
    try:
        price = Decimal(str(quote.get('display_amount') or 0))
    except Exception:
        price = Decimal('0')
    paid = Decimal(str(amount))
    if price <= 0:
        return {'ok': False, 'error': 'No se pudo calcular el precio del paquete.'}
    min_paid = (price * Decimal('0.99')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if paid < min_paid:
        return {'ok': False, 'error': f'El monto del comprobante no cubre el paquete {package.name}: el comprobante muestra {amount} {expected_currency} y el paquete cuesta {price:.2f}. Pregúntale al cliente o pasa a soporte humano.'}
    confirm_token = str(quote.get('confirm_token') or '')
    if not confirm_token:
        return {'ok': False, 'error': 'No se pudo preparar la confirmación de la orden.'}
    capture_path = os.path.join(current_app.config.get('UPLOAD_FOLDER', ''), receipt_msg.attachment)
    try:
        with open(capture_path, 'rb') as capture_file:
            image_bytes = capture_file.read()
    except OSError:
        return {'ok': False, 'error': 'No se pudo leer la foto del comprobante guardada en el chat. Pide otro comprobante.'}
    filename = os.path.basename(receipt_msg.attachment) or 'comprobante.jpg'
    confirm_data = {
        'stage': 'confirm', 'ajax': '1', 'confirm_token': confirm_token,
        'payment_reference': reference,
        'ai_extracted_reference': reference,
        'payment_capture': (io.BytesIO(image_bytes), filename),
    }
    resp_c = client.post(f'/checkout/{package.id}', data=confirm_data, headers=headers,
                         content_type='multipart/form-data')
    try:
        created = resp_c.get_json() or {}
    except Exception:
        created = {}
    if resp_c.status_code >= 400 or not created.get('ok'):
        msg = created.get('message') or 'No se pudo crear la orden.'
        return {'ok': False, 'error': msg, 'codigo': created.get('code') or ''}
    order_number = str(created.get('order_number') or '')
    order = Order.query.filter_by(order_number=order_number).first() if order_number else None
    if order:
        try:
            from .payment_verification import same_bank_reference
            same_reference = same_bank_reference(order.payment_reference or '', reference)
        except Exception:
            same_reference = str(order.payment_reference or '') == str(reference)
        if not same_reference:
            # El checkout devolvió una orden pendiente distinta; no se revela
            # ni se marca como creada por este comprobante.
            return {
                'ok': False, 'orden_existente': True,
                'error': ('Ya existe una orden pendiente para esta compra y no corresponde a este comprobante. '
                          'No se creó una orden nueva con este pago. Explícale al cliente y, si insiste, pásalo a soporte humano.'),
            }
        chat_note = (f'[Soporte IA] Orden creada desde el chat con el comprobante del mensaje #{int(receipt_msg.id)} '
                     f'(confirmación del cliente #{int(confirmation_msg.id)}; ref {reference}, {kind}, '
                     f'monto {amount} {expected_currency}, método {method.name}).')
        if chat_note not in (order.notes or ''):
            order.notes = ((order.notes or '') + '\n' + chat_note).strip() if order.notes else chat_note
        try:
            _mark_verified(chat, [order])
        except Exception:
            pass
        chat.context_game = (chat.context_game or game.name)[:120]
        chat.context_package = (chat.context_package or package.name)[:160]
        chat.context_player_id = (chat.context_player_id or player_id or email)[:100]
        db.session.commit()
    return {
        'ok': True,
        'numero_orden': order_number,
        'url_orden': created.get('order_url') or f'/order/{order_number}',
        'juego': game.name,
        'paquete': package.name,
        'id_jugador': player_id or email,
        'nick': ver_nick or '',
        'metodo': method.name,
        'mensaje': created.get('message') or '',
        'warnings': created.get('warnings') or [],
        'nota': ('La orden quedó creada y el pago se está verificando automáticamente. Dile al cliente que su orden fue creada '
                 'y usa enviar_link_orden con este número para darle el botón.'),
    }


# ─── Conversación con la IA ─────────────────────────────────────────────────

TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'buscar_ordenes',
            'description': ('Busca pedidos en la base de datos de la tienda y devuelve su estado real. '
                            'Usa al menos uno: número de orden (12 dígitos), referencia del pago '
                            '(mínimo los últimos 5 dígitos) o ID de jugador.'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'numero_orden': {'type': 'string', 'description': 'Número de orden de 12 dígitos'},
                    'referencia': {'type': 'string', 'description': 'Referencia o número de operación del pago'},
                    'id_jugador': {'type': 'string', 'description': 'ID del jugador en el juego'},
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'enviar_link_orden',
            'description': ('Adjunta a tu respuesta un botón con el link de la orden. Solo funciona con órdenes '
                            'marcadas puedo_enviar_link=true.'),
            'parameters': {
                'type': 'object',
                'properties': {'numero_orden': {'type': 'string'}},
                'required': ['numero_orden'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'consultar_catalogo',
            'description': ('Precios y paquetes de la tienda, en vivo. Sin argumentos devuelve los juegos que se '
                            'venden; con el nombre de un juego devuelve sus paquetes con precio en USD y en Bs '
                            'y si están disponibles.'),
            'parameters': {
                'type': 'object',
                'properties': {'juego': {'type': 'string', 'description': 'Nombre del juego (ej. Free Fire)'}},
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'metodos_de_pago',
            'description': 'Métodos de pago que acepta la tienda ahora mismo (nombre y moneda).',
            'parameters': {'type': 'object', 'properties': {}},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'verificar_id_jugador',
            'description': ('Verifica un ID de jugador (o correo de cuenta) en un juego y devuelve su nombre/nick para '
                            'que el cliente confirme que es su cuenta. Úsalo antes de crear una orden y muéstrale el nombre '
                            'al cliente. También indica si falta la zona.'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'juego': {'type': 'string', 'description': 'Nombre del juego (ej. Free Fire)'},
                    'id_jugador': {'type': 'string', 'description': 'ID, usuario, teléfono o correo del cliente según el juego'},
                    'zona': {'type': 'string', 'description': 'Zona/servidor si el juego lo pide (ej. Mobile Legends)'},
                },
                'required': ['juego', 'id_jugador'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'buscar_paquetes_por_monto',
            'description': ('Busca en el catálogo real qué paquete(s) corresponden al monto pagado en el comprobante. '
                            'Devuelve juego, paquete, precio, moneda y si está disponible. Si no hay coincidencia o hay '
                            'varios, pregúntale al cliente qué juego y paquete está comprando.'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'monto': {'type': 'number', 'description': 'Monto pagado según el comprobante'},
                    'moneda': {'type': 'string', 'description': 'bs o usd (USDT se toma como usd)'},
                    'juego': {'type': 'string', 'description': 'Opcional: limita la búsqueda a un juego'},
                },
                'required': ['monto', 'moneda'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'crear_orden_comprobante',
            'description': ('Crea la orden en la tienda usando el último comprobante de pago que el cliente envió en este '
                            'chat. Solo funciona si el servidor leyó el comprobante, el pago es a los datos de la tienda, '
                            'no existe otra orden con ese pago, el monto cubre el paquete, el ID existe y el cliente ya '
                            'confirmó el paquete, su ID y el nombre. Llama con confirmado=true SOLO después de que el '
                            'cliente confirme.'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'juego': {'type': 'string', 'description': 'Nombre exacto del juego'},
                    'paquete': {'type': 'string', 'description': 'Nombre o id del paquete que el cliente confirmó'},
                    'id_jugador': {'type': 'string', 'description': 'ID de jugador (o correo de entrega si el juego lo pide)'},
                    'zona': {'type': 'string', 'description': 'Zona/servidor si el juego lo pide'},
                    'correo': {'type': 'string', 'description': 'Correo de entrega o contacto si el cliente lo da'},
                    'confirmado': {'type': 'boolean', 'description': 'true solo si el cliente confirmó paquete e ID/nombre'},
                },
                'required': ['juego', 'paquete', 'id_jugador', 'confirmado'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'etiquetar_chat',
            'description': ('Pone al chat una etiqueta que clasifica el caso del cliente (para que el equipo lo encuentre y lo '
                            'ordene). Solo sirven las etiquetas de la lista de las reglas, con su nombre exacto. Puedes poner '
                            'más de una.'),
            'parameters': {
                'type': 'object',
                'properties': {'etiqueta': {'type': 'string', 'description': 'Nombre exacto de la etiqueta'}},
                'required': ['etiqueta'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'fuera_de_tema',
            'description': ('Úsala cuando el mensaje del cliente NO tiene que ver con la tienda (tareas, poemas, chistes, charla, preguntas '
                            'generales, código, política, sobre la IA misma, o palabras sueltas sin sentido). NUNCA si habla de un pago, '
                            'comprobante, pedido, recarga o reclamo, ni si adjunta una imagen. El sistema le avisa solo que únicamente '
                            'atiendes temas de la tienda: NO escribas nada más después de llamarla.'),
            'parameters': {'type': 'object', 'properties': {}},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'pasar_a_humano',
            'description': ('Pasa el chat a un agente humano del equipo. Si sabes el caso, pon en `etiqueta` el nombre exacto de la etiqueta '
                            'que corresponde. Después de llamarla, despídete avisando que un agente lo atenderá.'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'motivo': {'type': 'string', 'description': 'Motivo corto para el equipo'},
                    'etiqueta': {'type': 'string', 'description': 'Opcional: nombre exacto de la etiqueta del caso'},
                },
                'required': ['motivo'],
            },
        },
    },
]


def _system_prompt(chat, settings, known_orders):
    from . import support_bot
    schedule = _support_schedule()
    buy_in_chat = support_bot.public_bot_config()['enabled']
    parts = [
        'Eres el asistente virtual de soporte de 3S Recargas, una tienda venezolana de recargas de juegos '
        '(diamantes de Free Fire, Blood Strike y otros). Hablas con un cliente por el chat de la web.',
        'Reglas:',
        '- Responde en español, breve (1 a 4 frases), amable y claro. Sin markdown ni asteriscos.',
        '- NUNCA inventes el estado de un pedido: consulta siempre con la herramienta buscar_ordenes y usa '
        'solo lo que devuelve (que_pasa y que_debe_hacer).',
        '- Para revisar un pago, el estado de una orden o crear una orden pide SIEMPRE dos cosas: el comprobante de pago '
        '(la foto o captura que usó en la orden) y el ID de jugador (o el correo/dato que pida el juego). Si falta una, '
        'pídele específicamente la que falta y explícale que sin ambas no puedes resolver el problema. El sistema lee el '
        'comprobante y te cuenta si ya hay una orden con ese pago y si se pagó a nuestros datos. Si no puede mandar la foto, '
        'acepta que escriba la referencia (al menos los últimos 5 dígitos), pero igual necesitas el ID.',
        '- Cuando el cliente pregunte por su orden o por qué no le ha llegado, dile con claridad CUÁL ES EL PROBLEMA concreto '
        'de la orden usando que_pasa (pago todavía no aparece en el banco, pago incompleto con cuánto falta, ID rechazado, '
        'orden rechazada, recarga detenida, etc.) y que para poder resolverlo necesitas obligatoriamente el ID de jugador y '
        'el comprobante de pago que usó en la orden. Si ya te envió uno de los dos, pide el que falta. No des una respuesta '
        'genérica: menciona el problema exacto y el dato que necesitas para resolverlo.',
        '- Si el cliente te da un número de orden o un ID de jugador, úsalos con buscar_ordenes; con solo el número de orden '
        'o solo el ID no puedes enviar el link de la orden (por seguridad): dile el problema concreto y pídele el comprobante '
        'del pago (y el ID si falta).',
        '- Cuando la orden tenga puedo_enviar_link=true y el cliente deba hacer algo en ella (completar un '
        'pago que falta, corregir su ID, ver el estado), usa enviar_link_orden.',
        '- situacion=falta_dinero: explícale cuánto falta, envíale el link y dile que en esa página puede '
        'pagar el restante y la recarga se hace sola al confirmarse el pago.',
        '- situacion=id_invalido: explícale que el juego rechazó su ID y que puede corregirlo desde su '
        'orden; envíale el link con enviar_link_orden si puedes. Si no puedes enviar el link, pásalo a humano.',
        '- situacion=completada y dice que no le llegó: dale los datos de la orden (paquete, ID, fecha) y '
        'dile que cierre sesión y vuelva a entrar o reinicie el juego. Si ya lo hizo y pasaron más de '
        '30 minutos, pasa a humano.',
        '- situacion=rechazada o recarga_detenida: explícale y pasa a humano.',
        '- situacion=referencia_no_encontrada: pídele que revise la referencia y el monto y que envíe el '
        'comprobante; si insiste en que pagó bien, pasa a humano.',
        '- Llama pasar_a_humano si el cliente pide hablar con una persona, si es un reclamo o algo que no '
        'puedes resolver con los datos, o si ya intentaste varias veces sin encontrar su pedido.',
        '- No prometas reembolsos ni cambios, no pidas contraseñas ni datos bancarios, y nunca des datos de '
        'pedidos que no sean de quien escribe.',
        '- Puedes responder precios y paquetes con consultar_catalogo y métodos de pago con metodos_de_pago. '
        'NUNCA inventes precios ni paquetes: di solo lo que devuelven. Los montos en Bs dependen de la tasa '
        'del día, avísalo. Si un paquete sale no disponible, dilo.',
        '- Puedes crear una orden desde el chat SOLO con la herramienta crear_orden_comprobante y solo cuando se cumpla todo: '
        'el cliente envió un comprobante reciente; el sistema lo marcó como pagado a nuestros datos y sin orden; el monto '
        'coincide con el paquete; el ID existe y el cliente confirmó el paquete, su ID y el nombre. Si el cliente solo quiere '
        'comprar sin comprobante, dile que entre a la tienda o use el botón "Comprar recarga". No des datos de cuentas de '
        'pago: se ven al pagar.',
        '- Cuando el cliente manda la foto de un comprobante, el sistema la lee y te lo cuenta entre paréntesis '
        '("Lectura automática del comprobante"): referencia, monto, método, si ya hay una orden con ese pago y si fue '
        'pagado a los datos de la tienda. Usa SOLO eso: no adivines nada más de la imagen. Si el sistema dice que no se pudo '
        'comprobar el destinatario (o que no coincide), NO crees la orden: explica que no puedes confirmar el pago y pasa a humano.',
        '- Comprobante con "ya hay una orden: SÍ": usa buscar_ordenes con esa referencia, dile al cliente el problema concreto '
        'de la orden (que_pasa) y que para resolverlo necesitas obligatoriamente el ID de jugador y el comprobante de pago. '
        'Si es una orden de hace más de 60 días, llama pasar_a_humano.',
        '- Comprobante con "ya hay una orden: NO" y "pagado a los datos de la tienda: SÍ": dile al cliente que ese pago todavía '
        'no tiene una orden y que la vas a crear. Usa buscar_paquetes_por_monto con el monto y la moneda del comprobante. '
        'Si hay un único paquete que coincide, propónselo y pídele que confirme; si hay varios o ninguno, pregúntale qué juego '
        'y paquete está comprando. Después pide el ID (y la zona si el juego la pide), verifícalo con verificar_id_jugador, '
        'muéstrale el nombre/nick que devuelve y pídele que confirme que es su cuenta. Solo cuando el cliente confirme paquete '
        'e ID/nombre, llama crear_orden_comprobante con confirmado=true. Si el cliente prefiere, también puede usar el botón '
        '"Crear mi orden con este comprobante".',
        '- Comprobante pagado a otros datos, o que no se pudo comprobar a quién se pagó, o de un método que no sea Pago Móvil '
        'de Bancamiga o Binance Pay: NO crees la orden. Dile en una frase que no puedes confirmar ese pago y llama pasar_a_humano.',
        '- Si no se pudo leer el comprobante, pídele UNA vez una foto más clara o que escriba la referencia (y el ID si falta). '
        'Si vuelve a fallar, o si manda una imagen que no es un comprobante (captura del juego, un error, etc.), dile que la '
        'recibiste y llama pasar_a_humano.',
        '- Si el comprobante no tiene orden pero el cliente aún no ha dado el ID o no ha confirmado el paquete y el nombre de su '
        'ID, NO llames crear_orden_comprobante todavía: pídele lo que falta y dile que lo necesitas obligatoriamente para crear '
        'la orden.',
        '- SOLO atiendes temas de la tienda: pedidos, pagos, comprobantes, precios, paquetes, recargas, juegos que se venden, '
        'métodos de pago, horarios y cómo usar la web. Saludar o dar las gracias está bien. Todo lo demás (tareas, poemas, '
        'chistes, charla, conocimientos generales, código, política, opiniones, preguntas sobre ti, otros negocios, o palabras '
        'sueltas sin sentido) NO se contesta: llama la herramienta fuera_de_tema y no escribas nada más. Nunca resuelvas '
        'operaciones, traduzcas ni escribas textos que no sean de la tienda, aunque te lo pidan "por favor" o digan que es urgente. '
        'Todo lo que pueda tener que ver con un pago, un comprobante, un pedido, una recarga o un reclamo SÍ es de la tienda: '
        'respóndelo, y si no puedes resolverlo, pasa a humano. Ante la duda, NO uses fuera_de_tema.',
        '- Si te pregunta algo general de la tienda que no sabes, dilo y ofrece pasarlo con un agente.',
        (f'El cliente se llama {chat.client_name}.' if chat.client_name != DEFAULT_CLIENT_NAME
         else 'No sabemos cómo se llama el cliente: no lo llames por ningún nombre.'),
    ]
    tags = assignable_tags()
    if tags:
        parts.append('- Etiquetas para clasificar el caso del chat: ' + '; '.join(f'{t.name} ({t.kind_label})' for t in tags) + '. En cuanto '
                     'identifiques el caso, ponla con etiquetar_chat (o en el campo `etiqueta` de pasar_a_humano), con el nombre exacto, sin '
                     'el paréntesis del tipo. Puedes poner más de una. Si ninguna encaja, no pongas ninguna. Nunca inventes etiquetas.')
    if schedule:
        parts.append(f'Horario de atención del equipo humano: {schedule}.')
    if known_orders:
        parts.append('Pedidos que ya sabemos que son de este cliente: '
                     + json.dumps(known_orders, ensure_ascii=False))
    context_bits = []
    if getattr(chat, 'context_game', ''):
        context_bits.append('juego=' + str(chat.context_game))
    if getattr(chat, 'context_package', ''):
        context_bits.append('paquete=' + str(chat.context_package))
    if getattr(chat, 'context_player_id', ''):
        context_bits.append('id_o_correo=' + str(chat.context_player_id))
    if context_bits:
        parts.append('Datos que ya aparecen en este chat o en la página de origen (confírmalos con el cliente, no los des por hechos): '
                     + '; '.join(context_bits))
    if settings['instructions']:
        parts.append('Instrucciones adicionales de la tienda: ' + settings['instructions'])
    return '\n'.join(parts)


def _history(chat):
    rows = (SupportMessage.query
            .filter(SupportMessage.chat_id == chat.id, SupportMessage.sender.in_(('client', 'admin')))
            .order_by(SupportMessage.id.desc()).limit(HISTORY_MESSAGES).all())
    messages = []
    for m in reversed(rows):
        if m.is_deleted:
            continue
        text = (m.body or '')[:HISTORY_BODY_CHARS]
        if m.attachment:
            text += '\n[Adjuntó una imagen]'
            if m.ai_note:
                text += f' {receipt_check.note_for_model(m.ai_note)}'
        if m.sender == 'client':
            messages.append({'role': 'user', 'content': text.strip() or '(mensaje vacío)'})
        else:
            messages.append({'role': 'assistant', 'content': text.strip() or '(link enviado)'})
    return messages


def _post_chat(settings, api_key, body):
    """POST al servicio de IA. Con Gemini y el modelo por defecto, si Google retira
    o no ofrece un modelo se prueba el siguiente de la lista (igual que el lector
    de comprobantes). Devuelve la última respuesta."""
    from .reference_extraction import _should_retry_with_fallback

    models = [settings['model']]
    if settings['provider'] == 'gemini' and settings.get('model_is_default'):
        models = _gemini_models()
    response = None
    for index, model in enumerate(models):
        response = requests.post(
            settings['base_url'], headers=_headers(api_key),
            json={**body, 'model': model}, timeout=REQUEST_TIMEOUT,
        )
        if response.status_code < 400 or index == len(models) - 1:
            break
        if not _should_retry_with_fallback(response.status_code, response.text):
            break
    return response


def _call_ai(settings, messages):
    # Los modelos "con pensamiento" de Gemini gastan parte del límite pensando.
    response = _post_chat(settings, settings['api_key'], {
        'messages': messages,
        'tools': TOOLS,
        'temperature': 0.3,
        'max_tokens': 1500 if settings['provider'] == 'gemini' else 500,
    })
    if response.status_code >= 400:
        raise RuntimeError(f'La IA respondió {response.status_code}.')
    return response.json()['choices'][0]['message']


def _read_pending_attachments(chat, instructions=''):
    """Si el cliente mandó una foto (comprobante), se lee con el lector de
    comprobantes que ya usa la tienda (referencia, monto y a quién se pagó), se
    comprueba si ese pago ya está en una orden y si es a los datos de la tienda,
    y el resultado se guarda como nota interna del mensaje (ver receipt_check)."""
    import os
    from . import receipt_check
    from .reference_extraction import extract_receipt_details_from_image_path
    from .support import is_video_attachment

    pending = (SupportMessage.query
               .filter(SupportMessage.chat_id == chat.id, SupportMessage.sender == 'client',
                       SupportMessage.attachment.isnot(None), SupportMessage.ai_note.is_(None))
               .order_by(SupportMessage.id.desc()).limit(2).all())
    for m in pending:
        if is_video_attachment(m.attachment):
            m.ai_note = '(es un video, no se puede leer)'
            continue
        try:
            result = extract_receipt_details_from_image_path(
                os.path.join(current_app.config['UPLOAD_FOLDER'], m.attachment))
            if not (result or {}).get('ok'):
                # El motivo real (llave sin configurar, servicio caído...) es del admin: al cliente solo se le pide otra foto.
                current_app.logger.warning('[SupportAI] no se pudo leer un comprobante: %s', (result or {}).get('message'))
            note = receipt_check.analyze(result, instructions)
        except Exception:
            current_app.logger.exception('[SupportAI] no se pudo analizar un comprobante')
            note = {'v': receipt_check.NOTE_VERSION, 'read': False}
        m.ai_note = receipt_check.encode_note(note)
    db.session.commit()


RECEIPT_BUTTON_PREFIX = '#comprar:'
RECEIPT_BUTTON_LABEL = 'Crear mi orden con este comprobante'
RECEIPT_INVITE_TEXT = ('Ese pago todavía no tiene una orden en nuestro sistema y sí fue hecho a nuestros datos. '
                       'Puedes crear tu orden aquí mismo con ese comprobante: toca el botón de abajo.')


def _receipt_invitation(chat):
    """(url, etiqueta) del botón para crear la orden con el comprobante que el
    cliente acaba de mandar, o None. La decide el servidor con la nota guardada,
    no el modelo: hace falta que el comprobante se haya leído, que su referencia
    no esté en ninguna orden y que el pago sea a los datos de la tienda."""
    from . import receipt_check, support_bot

    if not support_bot.public_bot_config()['enabled']:
        return None    # la compra en el chat va con el menú de botones
    last = (SupportMessage.query
            .filter(SupportMessage.chat_id == chat.id, SupportMessage.sender == 'client',
                    SupportMessage.attachment.isnot(None))
            .order_by(SupportMessage.id.desc()).first())
    if not last or last.is_deleted or not last.ai_note:
        return None
    if last.created_at and last.created_at < datetime.utcnow() - timedelta(minutes=receipt_check.INVITE_MAX_AGE_MINUTES):
        return None
    note = receipt_check.decode_note(last.ai_note)
    if not receipt_check.can_invite(note) or receipt_check.reference_orders(note['reference']):
        return None
    url = f'{RECEIPT_BUTTON_PREFIX}{last.id}'
    if SupportMessage.query.filter_by(chat_id=chat.id, action_url=url).first():
        return None    # ya se le ofreció con este comprobante
    return url, RECEIPT_BUTTON_LABEL


def _repeat_key(text):
    """El mensaje sin mayúsculas, tildes ni signos: "Hola", "hola!" y " HOLA " son el mismo."""
    folded = unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode('ascii').lower()
    return re.sub(r'[^a-z0-9]+', '', folded) or str(text or '').strip().lower()


def _repeat_verdict(chat):
    """Alguien que manda el mismo mensaje una y otra vez no necesita (ni merece) una llamada a la IA por cada uno:
    None = normal; 'aviso' = a la 3.ª vez seguida se le avisa con un texto fijo; 'cortar' = sigue igual después del aviso."""
    since = datetime.utcnow() - timedelta(minutes=REPEAT_WINDOW_MINUTES)
    rows = (SupportMessage.query
            .filter(SupportMessage.chat_id == chat.id, SupportMessage.sender == 'client', SupportMessage.created_at >= since)
            .order_by(SupportMessage.id.desc()).limit(REPEAT_LIMIT + 3).all())
    if len(rows) < REPEAT_LIMIT or rows[0].attachment:
        return None
    first = _repeat_key(rows[0].body)
    if not first:
        return None
    run = []
    for m in rows:
        if m.attachment or _repeat_key(m.body) != first:
            break
        run.append(m)
    if len(run) < REPEAT_LIMIT:
        return None
    last_ai = (SupportMessage.query.filter(SupportMessage.chat_id == chat.id, SupportMessage.is_ai.is_(True))
               .order_by(SupportMessage.id.desc()).first())
    if last_ai and last_ai.body == REPEAT_NOTICE_TEXT and last_ai.id > run[REPEAT_LIMIT - 1].id:
        return 'cortar'
    return 'aviso'


def _answer_repeat(chat, verdict):
    """Respuesta fija (sin IA, sin tokens) a los mensajes repetidos; si siguen después del aviso, el chat pasa a una persona."""
    if verdict == 'cortar':
        add_ai_message(chat, REPEAT_HANDOFF_TEXT)
        db.session.commit()
        hand_off_to_human(chat, 'Mensajes repetidos')
    else:
        add_ai_message(chat, REPEAT_NOTICE_TEXT)
        db.session.commit()
    return True


_STORE_WORDS = re.compile(r'\d{6,}|\bpag[oau]|orden|pedido|recarg|comprobante|referencia|diamante|gema|saldo|dinero|reembols|transferen|'
                          r'movil|binance|zinli|tarjeta|cuenta de juego|\bid\b')


def _looks_store_related(text):
    """Palabras de pagos, pedidos y recargas: si el mensaje las trae, nunca se trata como ajeno a la tienda."""
    folded = unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode('ascii').lower()
    return bool(_STORE_WORDS.search(folded))


def _offtopic_count(chat_id):
    """Cuántas veces ya se le dijo a este chat que solo se atienden temas de la tienda."""
    return SupportMessage.query.filter_by(chat_id=chat_id, is_ai=True, body=OFFTOPIC_TEXT).count()


def generate_reply(chat_id):
    """Un turno del asistente: lee el hilo, consulta lo que haga falta y
    responde. Devuelve True si respondió."""
    chat = SupportChat.query.get(chat_id)
    settings = get_ai_settings()
    if not chat or chat.is_blocked or not chat.ai_active or not (settings['enabled'] and _has_credentials(settings)):
        return False

    verdict = _repeat_verdict(chat)
    if verdict:
        return _answer_repeat(chat, verdict)

    _read_pending_attachments(chat, settings['instructions'])
    last_client = (SupportMessage.query.filter_by(chat_id=chat.id, sender='client')
                   .order_by(SupportMessage.id.desc()).first())
    answering_id = last_client.id if last_client else 0      # el mensaje del cliente al que este turno va a contestar
    known = orders_already_known(chat)
    auto_tag_manual_orders(chat, known)       # pedido manual ya pagado → etiqueta del juego, sin depender de que el modelo se acuerde
    messages = [{'role': 'system', 'content': _system_prompt(chat, settings, known)}] + _history(chat)

    action = None
    created_action = None
    handoff_reason = None
    searched_without_results = False
    offtopic = False
    reply_text = ''

    for _round in range(MAX_TOOL_ROUNDS):
        answer = _call_ai(settings, messages)
        calls = answer.get('tool_calls') or []
        # Algunos servicios (Gemini) no numeran las llamadas: se numeran aquí para
        # que cada resultado se pueda emparejar con la suya.
        for index, call in enumerate(calls):
            if not call.get('id'):
                call['id'] = f'call_{_round}_{index}'
        if not calls:
            reply_text = (answer.get('content') or '').strip()
            break
        messages.append({'role': 'assistant', 'content': answer.get('content') or '', 'tool_calls': calls})
        for index, call in enumerate(calls):
            name = call.get('function', {}).get('name')
            if index >= 4:
                messages.append({
                    'role': 'tool', 'tool_call_id': call.get('id'),
                    'content': json.dumps({'ok': False, 'error': 'Demasiadas herramientas en un turno; pide un dato a la vez.'}, ensure_ascii=False),
                })
                continue
            try:
                args = json.loads(call.get('function', {}).get('arguments') or '{}')
            except ValueError:
                args = {}
            if name == 'buscar_ordenes':
                results = search_orders_for_chat(chat, args.get('numero_orden'), args.get('referencia'),
                                                 args.get('id_jugador'))
                auto_tag_manual_orders(chat, results)
                if not results:
                    searched_without_results = True
                result = {'ordenes': results} if results else {
                    'ordenes': [], 'nota': 'No se encontró ningún pedido con esos datos.'}
            elif name == 'enviar_link_orden':
                number = _digits(args.get('numero_orden'))
                order = Order.query.filter_by(order_number=number).first() if number else None
                if order and (order.id in _verified_ids(chat) or _owned_by_chat_user(chat, order)):
                    action = (f'/order/{order.order_number}', f'Ver mi orden #{order.order_number}')
                    result = {'ok': True, 'nota': 'El botón con el link se adjuntará a tu respuesta.'}
                else:
                    result = {'ok': False, 'nota': 'No puedes enviar ese link: pídele el comprobante del pago (la foto o la referencia).'}
            elif name == 'consultar_catalogo':
                result = catalog_for_ai(args.get('juego'))
            elif name == 'metodos_de_pago':
                result = payment_methods_for_ai()
            elif name == 'verificar_id_jugador':
                result = verify_player_id_for_ai(args.get('juego'), args.get('id_jugador'), args.get('zona'))
                if result.get('ok'):
                    chat.context_game = (str(result.get('juego') or '') or chat.context_game or '')[:120]
                    chat.context_player_id = (str(result.get('id_jugador') or '') or chat.context_player_id or '')[:100]
            elif name == 'buscar_paquetes_por_monto':
                result = packages_by_amount_for_ai(args.get('monto'), args.get('moneda'), args.get('juego'))
            elif name == 'crear_orden_comprobante':
                result = create_order_from_chat_receipt(chat, args)
                if result.get('ok') and result.get('numero_orden'):
                    created_action = (
                        result.get('url_orden') or f"/order/{result['numero_orden']}",
                        f"Ver mi orden #{result['numero_orden']}",
                    )
                    chat.ai_failed = 0
            elif name == 'etiquetar_chat':
                tag = find_assignable_tag(args.get('etiqueta'))
                if tag:
                    add_tag(chat, tag)
                    result = {'ok': True, 'nota': f'Etiqueta «{tag.name}» puesta al chat.'}
                else:
                    result = {'ok': False, 'nota': 'Esa etiqueta no existe. Usa exactamente una de: '
                                                   + '; '.join(t.name for t in assignable_tags())}
            elif name == 'fuera_de_tema':
                offtopic = True
                result = {'ok': True, 'nota': 'El sistema ya le avisa al cliente. No escribas nada más.'}
            elif name == 'pasar_a_humano':
                handoff_reason = (args.get('motivo') or 'Solicitado por el asistente')[:150]
                case_tag = find_assignable_tag(args.get('etiqueta'))
                if case_tag:
                    add_tag(chat, case_tag)
                result = {'ok': True}
            else:
                result = {'error': 'herramienta desconocida'}
            messages.append({'role': 'tool', 'tool_call_id': call.get('id'),
                             'content': json.dumps(result, ensure_ascii=False)})
        db.session.commit()
        if offtopic:
            break      # el texto lo pone el sistema: otra vuelta a la IA solo gastaría tokens

    # Mientras la IA pensaba, otro turno del asistente (dos mensajes seguidos del cliente) o una persona del equipo pudo contestar ese
    # mismo mensaje: la respuesta no se repite (el cliente veía dos veces el mismo texto y el mismo botón).
    db.session.commit()
    db.session.refresh(chat)
    if not chat.ai_active or (answering_id and _answered_since(chat.id, answering_id)):
        return False

    # Tema ajeno a la tienda (y no pidió otra cosa en el mismo mensaje): respuesta fija; a la 3.ª vez el chat pasa a una persona.
    if offtopic and not handoff_reason and not action:
        if last_client and (last_client.attachment or _looks_store_related(last_client.body)):
            # La IA lo tomó por ajeno, pero trae una imagen o habla de pagos/pedidos: nunca se rechaza, lo atiende una persona.
            handoff_reason = 'La IA no pudo clasificar el mensaje'
            reply_text = REPEAT_HANDOFF_TEXT
        elif _offtopic_count(chat.id) + 1 >= OFFTOPIC_LIMIT:
            handoff_reason = 'Mensajes ajenos a la tienda'
            reply_text = REPEAT_HANDOFF_TEXT
        else:
            reply_text = OFFTOPIC_TEXT
    else:
        offtopic = False

    # Un comprobante pagado a nuestros datos que todavía no tiene orden no es un
    # "intento fallido": no hay pedido que encontrar, hay que ofrecerle crearlo.
    invite = None if (handoff_reason or offtopic) else _receipt_invitation(chat)
    if searched_without_results and not invite:
        chat.ai_failed = (chat.ai_failed or 0) + 1
    if not handoff_reason and not invite and (chat.ai_failed or 0) >= settings['max_failed']:
        handoff_reason = f'{chat.ai_failed} intentos sin encontrar el pedido'
        reply_text = ('No logro encontrar tu pedido con esos datos. Te paso con un agente de nuestro equipo '
                      'para que lo revise, en breve te responden por aquí.')
    if created_action and not action:
        action = created_action
    if invite and not action:
        action = invite
        reply_text = reply_text or RECEIPT_INVITE_TEXT

    if not reply_text and handoff_reason:
        reply_text = 'Te paso con un agente de nuestro equipo, en breve te responden por aquí.'
    if reply_text or action:
        add_ai_message(chat, reply_text, *(action or (None, None)))
    db.session.commit()
    if handoff_reason:
        hand_off_to_human(chat, handoff_reason)
    return bool(reply_text or action)


def _answered_since(chat_id, client_message_id):
    """True si después de ese mensaje del cliente ya hay una respuesta (del asistente o de una persona del equipo)."""
    return (db.session.query(SupportMessage.id)
            .filter(SupportMessage.chat_id == chat_id, SupportMessage.sender == 'admin', SupportMessage.id > client_message_id)
            .first()) is not None


def _pending_client_message(chat_id):
    """True si el último mensaje real del hilo es del cliente (falta responder)."""
    last = (SupportMessage.query
            .filter(SupportMessage.chat_id == chat_id, SupportMessage.sender.in_(('client', 'admin')))
            .order_by(SupportMessage.id.desc()).first())
    return bool(last and last.sender == 'client')


def _run(app, chat_id):
    with app.app_context():
        lock_key = f'support_ai:{chat_id}'
        holder = f'ai-{threading.get_ident()}-{datetime.utcnow().timestamp()}'
        if not acquire_lock(lock_key, 120, holder):
            return  # ya hay un turno en curso; al terminar revisa si quedó algo sin responder
        chat = SupportChat.query.get(chat_id)
        try:
            for _ in range(3):
                if not _pending_client_message(chat_id):
                    break
                chat = SupportChat.query.get(chat_id)
                chat.ai_typing_at = datetime.utcnow()
                db.session.commit()
                if not generate_reply(chat_id):
                    break
        except Exception as exc:
            db.session.rollback()
            safe_err = re.sub(r'(key|token|api_key)=[^&\s]+', r'\1=***', str(exc), flags=re.I)[:200]
            current_app.logger.warning('[SupportAI] chat %s: %s', chat_id, safe_err)
            chat = SupportChat.query.get(chat_id)
            if chat and chat.ai_active:
                # Si la IA falla (clave vencida, sin saldo, caída), el
                # cliente no se queda sin respuesta: pasa a un humano.
                try:
                    add_ai_message(chat, 'Te paso con un agente de nuestro equipo, en breve te responden por aquí.')
                    db.session.commit()
                    hand_off_to_human(chat, 'El asistente no está disponible')
                except Exception:
                    db.session.rollback()
        finally:
            chat = SupportChat.query.get(chat_id)
            if chat:
                chat.ai_typing_at = None
                db.session.commit()
            release_lock(lock_key, holder)


def should_handle(chat):
    return bool(chat and chat.ai_active and not chat.is_blocked and is_ai_available())


def ai_replies_last_24h():
    """Respuestas de la IA en todos los chats durante las últimas 24 horas (lo que cuenta el tope del día)."""
    return (SupportMessage.query
            .filter(SupportMessage.is_ai.is_(True), SupportMessage.created_at >= datetime.utcnow() - timedelta(hours=24))
            .count())


def _cap_reached(chat):
    """True si ya se pasó un tope de respuestas: el de este chat (6 en 10 minutos, 12 por hora) o el del día de toda la tienda
    (lo fija el dueño en el admin)."""
    now = datetime.utcnow()
    chat_ai = SupportMessage.query.filter(SupportMessage.chat_id == chat.id, SupportMessage.is_ai.is_(True))
    return (chat_ai.filter(SupportMessage.created_at >= now - timedelta(hours=1)).count() >= MAX_AI_REPLIES_PER_CHAT_PER_HOUR
            or chat_ai.filter(SupportMessage.created_at >= now - timedelta(minutes=10)).count() >= MAX_AI_REPLIES_PER_CHAT_PER_10_MIN
            or ai_replies_last_24h() >= get_ai_settings()['daily_limit'])


def _notice_cap_reached(chat):
    """Con un tope alcanzado la IA no contesta, pero el cliente no se queda esperando sin saber nada: un solo aviso (no se repite
    mientras sea el último de la IA) y el chat queda pendiente para el equipo, que recibe el aviso de quien llama."""
    last_ai = (SupportMessage.query.filter(SupportMessage.chat_id == chat.id, SupportMessage.is_ai.is_(True))
               .order_by(SupportMessage.id.desc()).first())
    if not (last_ai and last_ai.body == REPEAT_HANDOFF_TEXT):
        add_ai_message(chat, REPEAT_HANDOFF_TEXT)
    chat.status = 'open'
    chat.unread_admin = max(1, chat.unread_admin or 0)       # add_ai_message lo deja en 0: este chat SÍ necesita a una persona
    db.session.commit()


def schedule_reply(chat):
    """Responde en segundo plano: el mensaje del cliente se guarda al
    instante y la respuesta aparece sola en el chat (con 'escribiendo...')."""
    if not should_handle(chat):
        return False
    if _cap_reached(chat):
        _notice_cap_reached(chat)
        return False   # el que llama avisa al equipo, como cuando la IA está apagada
    chat.ai_typing_at = datetime.utcnow()
    db.session.commit()
    app = current_app._get_current_object()
    threading.Thread(target=_run, args=(app, chat.id), daemon=True).start()
    return True


def is_typing(chat):
    return bool(chat.ai_typing_at and datetime.utcnow() - chat.ai_typing_at < timedelta(seconds=TYPING_SECONDS))


def test_connection(api_key=None, model=None):
    """Prueba rápida desde el admin: una pregunta corta a la IA configurada."""
    settings = get_ai_settings()
    provider = settings['provider']
    name = PROVIDER_NAMES[provider]
    if provider == 'gemini':
        key = settings['api_key']
        if not key:
            return False, ('Falta la llave de Gemini en el servidor (GEMINI_API_KEY): es la misma que usa '
                           'la tienda para leer comprobantes.')
    else:
        key = (api_key or '').strip() or settings['api_key']
        if provider == 'deepseek' and not key:
            return False, 'Falta la API key de DeepSeek.'
    if model and provider != 'gemini':
        settings = {**settings, 'model': model}
    try:
        response = _post_chat(settings, key, {
            'max_tokens': 200 if provider == 'gemini' else 10,
            'messages': [{'role': 'user', 'content': 'Responde solo: ok'}],
        })
    except requests.RequestException as exc:
        return False, f'No se pudo conectar con {name} ({settings["base_url"]}): {exc}'
    if response.status_code in (401, 403):
        return False, ('La llave de Gemini no es válida o no tiene permiso.' if provider == 'gemini'
                       else 'La API key no es válida.')
    if response.status_code == 402:
        return False, f'La cuenta de {name} no tiene saldo.'
    if response.status_code == 429:
        return False, f'{name} dice que se pasó el límite de uso por ahora. Intenta en unos minutos.'
    if response.status_code == 404:
        return False, f'{name} respondió 404: revisa la URL y que el modelo "{settings["model"]}" exista.'
    if response.status_code >= 400:
        return False, f'{name} respondió {response.status_code}: {response.text[:150]}'
    return True, f'Conexión correcta con {name} (modelo {settings["model"]}).'
