"""Notas de la orden con la hora de Venezuela.

Cada nota nueva se guarda con el prefijo `[dd/mm/aaaa hh:mm:ss]` para saber
cuándo ocurrió: verificación del pago, asignación manual, respuesta del
proveedor, etc. La hora es la de Venezuela (UTC-4), la misma que ve el dueño.
"""
from .timezone import now_ve


def stamp_note(note, now=None):
    """Devuelve la nota con su sello de hora, o '' si la nota está vacía."""
    text = str(note or '').strip()
    if not text:
        return ''
    current = now or now_ve()
    return f'[{current.strftime("%d/%m/%Y %H:%M:%S")}] {text}'


def append_order_note(order, note, now=None):
    """Agrega una nota a la orden con la hora de Venezuela."""
    text = stamp_note(note, now)
    if not text:
        return
    existing = (order.notes or '').strip()
    order.notes = (existing + '\n' + text).strip() if existing else text
