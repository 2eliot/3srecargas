"""Programación del mantenimiento de la tienda (hora de Venezuela).

El interruptor manual vive en `maintenance_mode`. La programación puede ser:

* **Una sola vez:** dos settings (`maintenance_schedule_start` /
  `maintenance_schedule_end`) con fecha y hora local de Venezuela en formato
  `YYYY-MM-DDTHH:MM` (el mismo de un input `datetime-local`).
* **Repetida:** `maintenance_repeat_mode` (`daily` o `weekly`),
  `maintenance_repeat_weekday` (0 = lunes ... 6 = domingo, solo para semanal)
  y las horas `maintenance_time_start` / `maintenance_time_end` (`HH:MM`).

La tienda queda en mantenimiento cuando el interruptor manual está prendido O
cuando la hora actual cae dentro de la ventana programada (única o repetida).
"""
from datetime import datetime, timedelta
from math import ceil

from ..models import Setting, db
from .timezone import VENEZUELA_TIMEZONE, now_ve

MANUAL_KEY = 'maintenance_mode'
START_KEY = 'maintenance_schedule_start'
END_KEY = 'maintenance_schedule_end'
REPEAT_MODE_KEY = 'maintenance_repeat_mode'
REPEAT_WEEKDAY_KEY = 'maintenance_repeat_weekday'
TIME_START_KEY = 'maintenance_time_start'
TIME_END_KEY = 'maintenance_time_end'
DESCRIPTION_START = 'Inicio del mantenimiento programado (hora Venezuela).'
DESCRIPTION_END = 'Fin del mantenimiento programado (hora Venezuela).'
WEEKDAY_LABELS = ['lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo']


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


def get_recurrence():
    """Datos de la ventana repetida, o None si la programación es única/no hay."""
    mode = _setting_value(REPEAT_MODE_KEY).lower()
    if mode not in ('daily', 'weekly'):
        return None
    start_clock = _setting_value(TIME_START_KEY)[:5]
    end_clock = _setting_value(TIME_END_KEY)[:5]
    try:
        start_time = datetime.strptime(start_clock, '%H:%M').time()
        end_time = datetime.strptime(end_clock, '%H:%M').time()
    except (TypeError, ValueError):
        return None
    weekday = None
    if mode == 'weekly':
        raw = _setting_value(REPEAT_WEEKDAY_KEY)
        if not raw.isdigit() or not 0 <= int(raw) <= 6:
            return None
        weekday = int(raw)
    return {
        'mode': mode,
        'weekday': weekday,
        'start_time': start_time,
        'end_time': end_time,
        'start_clock': start_clock,
        'end_clock': end_clock,
    }


def _recurring_window(recurrence, current):
    """Devuelve (inicio, fin, activa) de la ventana repetida que está activa
    ahora o la próxima que va a empezar. Prueba desde ayer (por si cruza
    medianoche) hasta 7 días adelante (para la ventana semanal)."""
    start_time = recurrence['start_time']
    end_time = recurrence['end_time']
    weekday = recurrence['weekday']
    for offset in range(-1, 8):
        day = current.date() + timedelta(days=offset)
        if weekday is not None and day.weekday() != weekday:
            continue
        start = datetime.combine(day, start_time)
        end = datetime.combine(day, end_time)
        if end <= start:
            end += timedelta(days=1)
        if start <= current < end:
            return start, end, True
        if start > current:
            return start, end, False
    return None, None, False


def _schedule_label(recurrence=None):
    if not recurrence:
        return ''
    prefix = 'Todos los días' if recurrence['mode'] == 'daily' else (
        f'Todos los {WEEKDAY_LABELS[recurrence["weekday"]]}'
    )
    return f'{prefix} de {recurrence["start_clock"]} a {recurrence["end_clock"]}'


def schedule_status(now=None):
    """Estado de la programación para el admin y para el chequeo de la tienda.

    Devuelve un dict con los valores del formulario, si está configurada, si está
    activa ahora, si es futura o si ya venció, y los textos para mostrar.
    Si es repetida nunca "vence": se calcula la ventana activa o la próxima.
    """
    start_text = _setting_value(START_KEY)
    end_text = _setting_value(END_KEY)
    recurrence = get_recurrence()
    current = (now or now_ve()).replace(tzinfo=None)

    if recurrence:
        start, end, active = _recurring_window(recurrence, current)
        configured = bool(start and end)
        future = bool(configured and not active and start > current)
        expired = False
        start_value = ''
        end_value = ''
        repeat_label = _schedule_label(recurrence)
    else:
        start, end = get_schedule()
        configured = bool(start and end)
        active = bool(configured and start <= current < end)
        future = bool(configured and current < start)
        expired = bool(configured and current >= end)
        start_value = start_text[:16] if start_text else ''
        end_value = end_text[:16] if end_text else ''
        repeat_label = ''

    end_ts = None
    minutes_left = None
    seconds_left = None
    countdown_text = ''
    if end:
        end_ts = int(end.replace(tzinfo=VENEZUELA_TIMEZONE).timestamp() * 1000)
        if active:
            seconds_left = max(0, int((end - current).total_seconds()))
            minutes_left = max(0, int(ceil(seconds_left / 60)))
            hours, remainder = divmod(seconds_left, 3600)
            minutes, seconds = divmod(remainder, 60)
            countdown_text = f'{hours:02d}:{minutes:02d}:{seconds:02d}'

    if recurrence:
        if active and end:
            label = f'{repeat_label} · activo hasta el {end.strftime("%d/%m/%Y %H:%M")}'
        elif configured and start and end:
            label = f'{repeat_label} · próximo: {start.strftime("%d/%m/%Y %H:%M")} al {end.strftime("%d/%m/%Y %H:%M")}'
        else:
            label = repeat_label or 'Sin programar'
    else:
        label = (
            f'Activo hasta el {end.strftime("%d/%m/%Y %H:%M")}' if active and end else
            f'Programado del {start.strftime("%d/%m/%Y %H:%M")} al {end.strftime("%d/%m/%Y %H:%M")}'
            if configured and start and end else
            'Sin programar'
        )

    return {
        'configured': configured,
        'active': active,
        'future': future,
        'expired': expired,
        'start_value': start_value,
        'end_value': end_value,
        'start': start,
        'end': end,
        'end_ts': end_ts,
        'minutes_left': minutes_left,
        'seconds_left': seconds_left,
        'countdown_text': countdown_text,
        'start_text': start.strftime('%d/%m/%Y %H:%M') if start else '',
        'end_text': end.strftime('%d/%m/%Y %H:%M') if end else '',
        'label': label,
        'repeat_mode': recurrence['mode'] if recurrence else '',
        'repeat_weekday': recurrence['weekday'] if recurrence else '',
        'repeat_label': repeat_label,
        'start_time': recurrence['start_clock'] if recurrence else '',
        'end_time': recurrence['end_clock'] if recurrence else '',
    }


def scheduled_maintenance_active(now=None):
    status = schedule_status(now=now)
    return bool(status.get('active'))


def _clear_keys(keys):
    for key in keys:
        row = Setting.query.filter_by(key=key).first()
        if row:
            row.value = ''


def _clear_unique_schedule_settings():
    _clear_keys((START_KEY, END_KEY))


def _clear_recurrence_settings():
    _clear_keys((REPEAT_MODE_KEY, REPEAT_WEEKDAY_KEY, TIME_START_KEY, TIME_END_KEY))


def save_schedule(start_value, end_value):
    """Guarda una ventana única (con fecha). Devuelve (ok, mensaje). Las dos fechas son obligatorias."""
    start = parse_schedule_datetime(start_value)
    end = parse_schedule_datetime(end_value)
    if not start or not end:
        return False, 'Escribe la fecha y la hora de inicio y de fin.'
    if end <= start:
        return False, 'La hora de fin tiene que ser después de la hora de inicio.'
    _clear_recurrence_settings()
    _save_setting(START_KEY, start.isoformat(timespec='minutes'), DESCRIPTION_START)
    _save_setting(END_KEY, end.isoformat(timespec='minutes'), DESCRIPTION_END)
    db.session.commit()
    return True, f'Mantenimiento programado del {start.strftime("%d/%m/%Y %H:%M")} al {end.strftime("%d/%m/%Y %H:%M")} (hora Venezuela).'


def next_time_window(start_clock, end_clock, now=None):
    """Calcula la próxima ventana de 'HH:MM' a 'HH:MM' en hora de Venezuela.

    Si la hora de inicio ya pasó hoy, empieza mañana. Si la hora de fin es
    menor o igual que la de inicio, termina al día siguiente (cruza medianoche).
    Devuelve (inicio, fin, error).
    """
    current = (now or now_ve()).replace(tzinfo=None)
    try:
        start_time = datetime.strptime(str(start_clock or '').strip(), '%H:%M').time()
        end_time = datetime.strptime(str(end_clock or '').strip(), '%H:%M').time()
    except (TypeError, ValueError):
        return None, None, 'Escribe una hora válida (HH:MM).'
    start = datetime.combine(current.date(), start_time)
    if start <= current:
        start += timedelta(days=1)
    end = datetime.combine(start.date(), end_time)
    if end <= start:
        end += timedelta(days=1)
    return start, end, ''


def save_time_window(start_clock, end_clock, now=None):
    """Guarda una ventana solo por hora, UNA vez. Devuelve (ok, mensaje)."""
    start, end, error = next_time_window(start_clock, end_clock, now=now)
    if error:
        return False, error
    ok, message = save_schedule(
        start.strftime('%Y-%m-%dT%H:%M'),
        end.strftime('%Y-%m-%dT%H:%M'),
    )
    if not ok:
        return False, message
    return True, message + ' Se programó por hora.'


def save_recurring_window(start_clock, end_clock, repeat_mode, weekday=None):
    """Guarda una ventana que se repite todos los días o un día de la semana.

    `weekday`: 0 = lunes ... 6 = domingo (solo para `weekly`). Devuelve (ok, mensaje).
    """
    start_clock = str(start_clock or '').strip()[:5]
    end_clock = str(end_clock or '').strip()[:5]
    try:
        datetime.strptime(start_clock, '%H:%M')
        datetime.strptime(end_clock, '%H:%M')
    except (TypeError, ValueError):
        return False, 'Escribe una hora válida (HH:MM).'
    mode = str(repeat_mode or '').strip().lower()
    if mode not in ('daily', 'weekly'):
        return False, 'Elige si se repite todos los días o cada semana.'
    if mode == 'weekly':
        try:
            weekday = int(weekday)
        except (TypeError, ValueError):
            weekday = None
        if weekday is None or not 0 <= weekday <= 6:
            return False, 'Elige el día de la semana.'
    else:
        weekday = None

    _clear_unique_schedule_settings()
    _save_setting(REPEAT_MODE_KEY, mode, 'Repetición del mantenimiento programado (daily o weekly).')
    _save_setting(REPEAT_WEEKDAY_KEY, '' if weekday is None else str(weekday), 'Día de la semana (0=lunes ... 6=domingo).')
    _save_setting(TIME_START_KEY, start_clock, 'Hora de inicio del mantenimiento que se repite (hora Venezuela).')
    _save_setting(TIME_END_KEY, end_clock, 'Hora de fin del mantenimiento que se repite (hora Venezuela).')
    db.session.commit()
    if mode == 'daily':
        return True, f'Mantenimiento programado todos los días de {start_clock} a {end_clock} (hora Venezuela).'
    return True, f'Mantenimiento programado todos los {WEEKDAY_LABELS[weekday]} de {start_clock} a {end_clock} (hora Venezuela).'


def clear_schedule():
    _clear_unique_schedule_settings()
    _clear_recurrence_settings()
    db.session.commit()


def _save_setting(key, value, description):
    row = Setting.query.filter_by(key=key).first()
    if row:
        row.value = value
        row.description = description
    else:
        db.session.add(Setting(key=key, value=value, description=description))
