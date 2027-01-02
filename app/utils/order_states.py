"""Estados de una orden y qué reservan.

Un pago (su referencia bancaria y su id de pago de Pabilo) queda RESERVADO por las órdenes que lo tienen contado: no se puede
usar en otra orden. Antes la lista de estados que reservan estaba repetida suelta en varios archivos; vive aquí para que un
estado nuevo no se quede fuera de ninguno.

'refunded' (devuelta) SIGUE reservando: el dinero ya se le regresó al cliente y ese pago queda quemado para siempre. 'rejected'
(rechazada) en cambio libera el pago.
"""

# Estados en los que el pago de una orden cuenta como YA USADO.
LIVE_PAYMENT_STATUSES = ('pending', 'approved', 'completed', 'refunded')

# Estados desde los que el admin puede hacer una devolución. Nunca una orden aprobada o completada: esas ya recibieron la recarga
# (y los puntos y la comisión se dan al completarse), así que no hay nada que devolver sin quitarle lo entregado.
REFUNDABLE_STATUSES = ('pending', 'rejected')


def order_blocked_cause(order):
    """Causa por la que la entrega automática quedó bloqueada, o ''.

    Se lee de `automation_response` (el nivel de arriba o, en estados
    viejos, del primer paso que la tenga). Entre otras: 'player' (el
    proveedor rechazó el ID/zona del jugador), 'mapping', 'balance'...
    """
    if order is None:
        return ''
    try:
        import json
        state = json.loads(getattr(order, 'automation_response', None) or '{}')
    except (TypeError, ValueError):
        return ''
    if not isinstance(state, dict):
        return ''
    cause = str(state.get('blocked_cause') or '').strip().lower()
    if cause:
        return cause
    for step in state.get('steps') or []:
        if isinstance(step, dict):
            cause = str(step.get('blocked_cause') or '').strip().lower()
            if cause:
                return cause
    return ''


def order_needs_player_fix(order):
    """True si la orden está pendiente y el cliente debe corregir su ID/zona
    para que la recarga se reintente (el proveedor rechazó el ID)."""
    return bool(
        order is not None
        and getattr(order, 'status', None) == 'pending'
        and order_blocked_cause(order) == 'player'
    )
