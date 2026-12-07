"""Interruptor manual para usar el proveedor de respaldo en órdenes nuevas.

No cambia las órdenes que ya empezaron con un proveedor: `process_order_delivery`
respeta el proveedor guardado en el estado de la orden. Solo decide qué proveedor
se prueba primero cuando una orden nueva todavía no tiene estado.
"""
from ..models import Setting, db

BACKUP_SWITCH_KEY = 'provider_use_backup'
BACKUP_SWITCH_DESCRIPTION = (
    'Usar el proveedor de respaldo en órdenes nuevas (solo paquetes con respaldo configurado).'
)


def backup_enabled():
    """True si el admin activó el interruptor. Si algo falla, se queda en el modo normal."""
    try:
        row = Setting.query.filter_by(key=BACKUP_SWITCH_KEY).first()
        return bool(row and (row.value or '').strip() == '1')
    except Exception:
        return False


def set_backup_enabled(enabled):
    row = Setting.query.filter_by(key=BACKUP_SWITCH_KEY).first()
    if row:
        row.value = '1' if enabled else '0'
    else:
        db.session.add(Setting(
            key=BACKUP_SWITCH_KEY,
            value='1' if enabled else '0',
            description=BACKUP_SWITCH_DESCRIPTION,
        ))
    db.session.commit()
