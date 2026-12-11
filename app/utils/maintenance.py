"""Programación del mantenimiento de la tienda (hora de Venezuela).

El interruptor manual vive en `maintenance_mode`. La programación vive en dos
settings (`maintenance_schedule_start` / `maintenance_schedule_end`) con fecha y
hora local de Venezuela en formato `YYYY-MM-DDTHH:MM` (el mismo de un input
`datetime-local`). La tienda queda en mantenimiento cuando el interruptor manual
está prendido O cuando la hora actual cae dentro de la ventana programada.
"""
from datetime import datetime

from ..models import Setting, db
from .timezone import now_ve

MANUAL_KEY = 'maintenance_mode'
START_KEY = 'maintenance_schedule_start'
END_KEY = 'maintenance_schedule_end'
DESCRIPTION_START = 'Inicio del mantenimiento programado (hora Venezuela).'
DESCRIPTION_END = 'Fin del mantenimiento programado (hora Venezuela).'


def parse_schedule_datetime(value):
    """Convierte 'YYYY-MM-DDTHH:MM' (o con segundos) a datetime local, o None."""
    text = str(value or '').strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    # La programación se guarda y compara en hora local de Venezuela, sin tzinfo.
    return parsed.replace(tzinfo=None)


def _setting_value(key):
    row = Setting.query.filter_by(key=key).first()
    return (row.value or '').strip() if row else ''


def get_schedule():
    """(inicio, fin) como datetimes locales, o (None, None) si no hay una ventana válida."""
    start = parse_schedule_datetime(_setting_value(START_KEY))
    end = parse_schedule_datetime(_setting_value(END_KEY))
    if not start or not end or end <= start:
        return None, None
    return start, end


def schedule_status(now=None):
    """Estado de la programación para el admin y para el chequeo de la tienda.

    Devuelve un dict con los valores del formulario, si está configurada, si está
    activa ahora, si es futura o si ya venció, y los textos para mostrar.
    """
    start_text = _setting_value(START_KEY)
    end_text = _setting_value(END_KEY)
    start, end = get_schedule()
    current = (now or now_ve()).replace(tzinfo=None)
    configured = bool(start and end)
    active = bool(configured and start <= current < end)
    future = bool(configured and current < start)
    expired = bool(configured and current >= end)
    return {
        'configured': configured,
        'active': active,
        'future': future,
        'expired': expired,
        'start_value': start_text[:16] if start_text else '',
        'end_value': end_text[:16] if end_text else '',
        'start': start,
        'end': end,
        'start_text': start.strftime('%d/%m/%Y %H:%M') if start else '',
        'end_text': end.strftime('%d/%m/%Y %H:%M') if end else '',
        'label': (
            f'Activo hasta el {end.strftime("%d/%m/%Y %H:%M")}' if active and end else
            f'Programado del {start.strftime("%d/%m/%Y %H:%M")} al {end.strftime("%d/%m/%Y %H:%M")}'
            if configured and start and end else
            'Sin programar'
        ),
    }


def scheduled_maintenance_active(now=None):
    status = schedule_status(now=now)
    return bool(status.get('active'))


def save_schedule(start_value, end_value):
    """Guarda la ventana. Devuelve (ok, mensaje). Las dos fechas son obligatorias."""
    start = parse_schedule_datetime(start_value)
    end = parse_schedule_datetime(end_value)
    if not start or not end:
        return False, 'Escribe la fecha y la hora de inicio y de fin.'
    if end <= start:
        return False, 'La hora de fin tiene que ser después de la hora de inicio.'
    _save_setting(START_KEY, start.isoformat(timespec='minutes'), DESCRIPTION_START)
    _save_setting(END_KEY, end.isoformat(timespec='minutes'), DESCRIPTION_END)
    db.session.commit()
    return True, f'Mantenimiento programado del {start.strftime("%d/%m/%Y %H:%M")} al {end.strftime("%d/%m/%Y %H:%M")} (hora Venezuela).'


def clear_schedule():
    for key in (START_KEY, END_KEY):
        row = Setting.query.filter_by(key=key).first()
        if row:
            row.value = ''
    db.session.commit()


def _save_setting(key, value, description):
    row = Setting.query.filter_by(key=key).first()
    if row:
        row.value = value
        row.description = description
    else:
        db.session.add(Setting(key=key, value=value, description=description))
