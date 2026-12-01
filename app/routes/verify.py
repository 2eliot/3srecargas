"""
Player ID verification routes.
Replicated from Inefablestore – identical endpoint paths, parameters, and error responses.
"""
import os
from functools import wraps

from flask import Blueprint, request, jsonify, current_app
from flask_login import current_user, login_required
from ..models import db, Game, Setting
from ..player_verify import (
    VERIFY_NAME_TIMEOUT_S,
    player_lookup_singleflight,
    revendedores_verify_name_nick,
    scrape_ffmania_nick,
    scrape_smileone_bloodstrike_nick,
    _player_cache_get,
    _player_cache_set,
)

verify_bp = Blueprint('verify_bp', __name__)

# Verificaciones de ID por IP y por minuto. La caché solo evita reconsultar el
# MISMO ID; variando el ID se forzaría una consulta externa nueva cada vez, así
# que se limita por IP para que nadie dispare el costo ni haga que baneen
# nuestra clave en el proveedor. Un cliente real verifica unos pocos IDs.
VERIFY_LOOKUPS_PER_MINUTE = 20


def _verify_rate_limited():
    from ..utils.locks import check_rate_limit, client_ip
    if not check_rate_limit(f'id_verify_ip:{client_ip()}', VERIFY_LOOKUPS_PER_MINUTE, 60):
        return jsonify({"ok": False, "error": "Demasiadas verificaciones seguidas. Espera un momento."}), 429
    return None


# ── Helpers to read/write Setting table (mirrors Inefable's get_config_value) ─

def _get_setting(key, default=""):
    row = Setting.query.filter_by(key=key).first()
    return row.value if row else default


def _set_setting(key, value, description=""):
    row = Setting.query.filter_by(key=key).first()
    if row:
        row.value = str(value)
    else:
        row = Setting(key=key, value=str(value), description=description)
        db.session.add(row)
    db.session.commit()


# Interruptor del dueño (Admin → Configuración → Verificación de ID): apaga la verificación de Free Fire (Revendedores, con FFMania de respaldo) sin borrar
# el ID del juego. Sin valor guardado = encendido, así que nada cambia mientras no lo apague.
FF_VERIFY_ENABLED_KEY = "ff_verify_enabled"


def free_fire_verify_enabled():
    return (_get_setting(FF_VERIFY_ENABLED_KEY, "1") or "1").strip() != "0"


# ── Verificación compartida ──────────────────────────────────────────────────

def _verify_free_fire(uid, gid_raw):
    """Free Fire contra la API verify-name de Revendedores. (payload, status)."""
    game = Game.query.get(int(gid_raw))
    if not game or not game.is_active:
        return {"ok": False, "error": "Juego no encontrado"}, 404

    cache_key = f"ffid_verify:{uid}"
    cached = _player_cache_get(cache_key)
    if cached is not None:
        if not cached:
            return {"ok": False, "error": "ID no encontrado"}, 404
        return {"ok": True, "uid": uid, "nick": cached, "cached": True}, 200

    # Fuente principal: API verify-name de Revendedores (verificación real
    # contra Hype, mismo sistema que Inefablestore). FFMania quedó solo como
    # red de seguridad si Revendedores/el bot están caídos.
    base_url = current_app.config.get('REVENDEDORES_BASE_URL', '')
    api_key = current_app.config.get('REVENDEDORES_API_KEY', '')
    try:
        # wait_timeout alto: el primer lookup de un ID puede tardar ~40s
        # (Playwright en el bot); los seguidores concurrentes deben esperar
        # el resultado real en vez de recibir None y cachear un 404 falso.
        nick = player_lookup_singleflight(
            cache_key,
            lambda: revendedores_verify_name_nick(uid, base_url, api_key),
            wait_timeout=VERIFY_NAME_TIMEOUT_S + 10,
        )
    except Exception:
        try:
            nick = scrape_ffmania_nick(uid)
        except Exception:
            nick = ""
        if not nick:
            # Con Revendedores caído, el "no encontrado" de FFMania no es
            # confiable (captcha/índice incompleto): no cachear negativo.
            return {"ok": False, "error": "No se pudo verificar el ID"}, 502
        _player_cache_set(cache_key, nick, ttl_seconds=600)
        return {"ok": True, "uid": uid, "nick": nick, "cached": False}, 200

    if nick is None:
        # El singleflight se cansó de esperar al bot: es una caída/lentitud,
        # no un ID inexistente. No se cachea como negativo.
        return {"ok": False, "error": "No se pudo verificar el ID"}, 502
    if not nick:
        # El 404 de Hype es autoritativo (a diferencia de FFMania), pero se
        # cachea corto por si fue una rareza transitoria del bot.
        _player_cache_set(cache_key, nick, ttl_seconds=45)
        return {"ok": False, "error": "ID no encontrado"}, 404
    _player_cache_set(cache_key, nick, ttl_seconds=600)
    return {"ok": True, "uid": uid, "nick": nick, "cached": False}, 200


def _verify_bloodstrike(uid, gid_raw):
    """Blood Strike contra Smile.One. (payload, status)."""
    cache_key = f"bs_smileone:{uid}"
    cached = _player_cache_get(cache_key)
    if cached is not None:
        if not cached:
            return {"ok": False, "error": "ID no encontrado"}, 404
        return {"ok": True, "uid": uid, "nick": cached, "cached": True}, 200

    bs_server_id = (_get_setting("bs_server_id", "-1") or "-1").strip()
    try:
        nick = scrape_smileone_bloodstrike_nick(uid, gid_raw, bs_server_id)
    except Exception:
        # Smile.One caído o con una respuesta rara: NO es "ID no encontrado".
        # Se devuelve error para que la compra no se bloquee y el admin revise.
        current_app.logger.warning("Blood Strike: verificador no disponible", exc_info=True)
        return {"ok": False, "error": "No se pudo verificar el ID"}, 502

    if not nick:
        # El servicio respondió que ese ID no existe (confirmado).
        return {"ok": False, "error": "ID no encontrado"}, 404
    _player_cache_set(cache_key, nick, ttl_seconds=600)
    return {"ok": True, "uid": uid, "nick": nick, "cached": False}, 200


def verify_player_nick(uid, gid_raw, mode='auto'):
    """Verifica un ID de jugador y devuelve (payload, status) listo para JSON.

    Es el mismo camino que usa la tienda; se comparte para que el panel pueda
    verificar el ID de un canje sin duplicar la lógica ni la caché. `mode`
    acota a quién le responde: las rutas públicas atienden solo a su juego
    ('ff' o 'bs') y 'auto' deja que lo decida la configuración, que es lo que
    necesita el admin cuando solo sabe de qué juego era el premio.
    """
    if not current_app.config.get('SCRAPE_ENABLED', True):
        return {"ok": False, "error": "Verificación deshabilitada"}, 403

    uid = (uid or "").strip()
    gid_raw = (gid_raw or "").strip()
    if not uid or not uid.isdigit():
        return {"ok": False, "error": "ID inválido"}, 400
    if not gid_raw or not gid_raw.isdigit():
        return {"ok": False, "error": "Juego inválido"}, 400

    ff_game_id = (_get_setting("active_login_game_id", "") or "").strip()
    bs_game_id = (_get_setting("bs_package_id", "") or "").strip()
    is_ff = mode in ('ff', 'auto') and bool(ff_game_id) and ff_game_id == gid_raw and free_fire_verify_enabled()
    is_bs = mode in ('bs', 'auto') and bool(bs_game_id) and bs_game_id == gid_raw

    if is_ff:
        return _verify_free_fire(uid, gid_raw)
    if is_bs:
        return _verify_bloodstrike(uid, gid_raw)
    return {"ok": False, "error": "Verificación no disponible para este juego"}, 403


def verifiable_game_ids():
    """Juegos con verificación de ID configurada (Free Fire / Blood Strike).

    El panel la usa para pintar el botón "Verificar ID" solo donde hay a
    quién preguntarle el nombre.
    """
    if not current_app.config.get('SCRAPE_ENABLED', True):
        return set()
    ids = set()
    ff_on = free_fire_verify_enabled()
    for key in ("active_login_game_id", "bs_package_id"):
        if key == "active_login_game_id" and not ff_on:
            continue
        val = (_get_setting(key, "") or "").strip()
        if val.isdigit():
            ids.add(int(val))
    return ids


def require_verified_player(game_id, player_id):
    """Verificación obligatoria en el servidor antes de crear una recarga.

    Devuelve (estado, nick). estado: "skip" (el juego no tiene verificador), "ok",
    "not_found" (el ID no existe) o "error" (no se pudo consultar ahora). Usa el mismo
    camino y caché que la pantalla: si el cliente ya vio su nombre, no se reconsulta.
    """
    try:
        gid = int(game_id)
    except (TypeError, ValueError):
        return "skip", ""
    if gid not in verifiable_game_ids():
        return "skip", ""
    payload, status = verify_player_nick(str(player_id or ""), str(gid), mode='auto')
    if status == 200 and payload.get("ok"):
        return "ok", payload.get("nick") or ""
    if status in (400, 404):
        return "not_found", ""
    if status == 403:
        # Verificación deshabilitada o sin verificador para este juego.
        return "skip", ""
    return "error", ""


VERIFIED_PLAYER_ERRORS = {
    "not_found": "No encontramos ese ID de jugador. Revísalo: solo se puede recargar a un ID verificado.",
    "error": "No pudimos verificar tu ID en este momento. Intenta de nuevo en unos segundos.",
}


# ── Free Fire verification (same path as Inefable: /store/player/verify) ─────

@verify_bp.route('/store/player/verify')
def store_player_verify():
    limited = _verify_rate_limited()
    if limited:
        return limited
    payload, status = verify_player_nick(
        request.args.get("uid"), request.args.get("gid"), mode='ff'
    )
    return jsonify(payload), status


# ── Blood Strike verification (same path: /store/player/verify/bloodstrike) ──

@verify_bp.route('/store/player/verify/bloodstrike')
def store_player_verify_bloodstrike():
    limited = _verify_rate_limited()
    if limited:
        return limited
    payload, status = verify_player_nick(
        request.args.get("uid"), request.args.get("gid"), mode='bs'
    )
    return jsonify(payload), status


# ── Verificación genérica (deja que el propio gid decida FF o BS) ────────────
# La usa la página de login/historial de órdenes: ahí solo se sabe el ID del
# juego seleccionado, no si es "el juego FF" o "el juego BS" de la config.

@verify_bp.route('/store/player/verify/auto')
def store_player_verify_auto():
    limited = _verify_rate_limited()
    if limited:
        return limited
    payload, status = verify_player_nick(
        request.args.get("uid"), request.args.get("gid"), mode='auto'
    )
    return jsonify(payload), status


# ── Admin config endpoints (mirror Inefable's admin config routes) ───────────

def _admin_only(view):
    """Estas rutas viven en /admin/config/... pero NO son del blueprint del
    admin, así que su guardia no las cubre; y @login_required deja pasar a
    cualquier sesión: los clientes quedan logueados solos al comprar. Sin
    esto, cualquiera podía apagar la verificación de IDs de la tienda."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user.__class__.__name__ != 'AdminUser':
            return jsonify({"ok": False, "error": "Solo administradores."}), 403
        return view(*args, **kwargs)
    return wrapper


@verify_bp.route('/admin/config/active_login_game', methods=['GET'])
@login_required
@_admin_only
def admin_config_active_login_game_get():
    return jsonify({"ok": True, "active_login_game_id": _get_setting("active_login_game_id", "")})


@verify_bp.route('/admin/config/active_login_game', methods=['POST'])
@login_required
@_admin_only
def admin_config_active_login_game_set():
    data = request.get_json(silent=True) or {}
    val = (data.get("active_login_game_id") or "").strip()
    _set_setting("active_login_game_id", val, "ID del juego activo para verificación de ID (Free Fire)")
    return jsonify({"ok": True, "active_login_game_id": val})


@verify_bp.route('/admin/config/ff_verify_enabled', methods=['GET'])
@login_required
@_admin_only
def admin_config_ff_verify_enabled_get():
    return jsonify({"ok": True, "enabled": free_fire_verify_enabled()})


@verify_bp.route('/admin/config/ff_verify_enabled', methods=['POST'])
@login_required
@_admin_only
def admin_config_ff_verify_enabled_set():
    data = request.get_json(silent=True) or {}
    if "enabled" not in data:
        return jsonify({"ok": False, "error": "Falta indicar si se enciende o se apaga."}), 400
    enabled = data["enabled"] is True or str(data["enabled"]).strip().lower() in ("1", "true", "yes", "on")
    _set_setting(FF_VERIFY_ENABLED_KEY, "1" if enabled else "0", "Verificación de ID de Free Fire (Revendedores): 1 encendida, 0 apagada")
    return jsonify({"ok": True, "enabled": enabled})


@verify_bp.route('/admin/config/bs_package_id', methods=['GET'])
@login_required
@_admin_only
def admin_config_bs_package_id_get():
    return jsonify({"ok": True, "bs_package_id": _get_setting("bs_package_id", "")})


@verify_bp.route('/admin/config/bs_package_id', methods=['POST'])
@login_required
@_admin_only
def admin_config_bs_package_id_set():
    data = request.get_json(silent=True) or {}
    val = (data.get("bs_package_id") or "").strip()
    _set_setting("bs_package_id", val, "ID del paquete Blood Strike para verificación Smile.One")
    return jsonify({"ok": True, "bs_package_id": val})


@verify_bp.route('/admin/config/bs_server_id', methods=['GET'])
@login_required
@_admin_only
def admin_config_bs_server_id_get():
    return jsonify({"ok": True, "bs_server_id": _get_setting("bs_server_id", "-1")})


@verify_bp.route('/admin/config/bs_server_id', methods=['POST'])
@login_required
@_admin_only
def admin_config_bs_server_id_set():
    data = request.get_json(silent=True) or {}
    val = (data.get("bs_server_id") or "").strip()
    _set_setting("bs_server_id", val, "ID del servidor Blood Strike (-1 si no requiere)")
    return jsonify({"ok": True, "bs_server_id": val})
