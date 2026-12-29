"""Mensajes predefinidos para rechazar o aprobar órdenes desde el admin.

Los motivos de rechazo son el texto EXACTO que ve el cliente en la página de
su orden, en el correo y en la campanita de notificaciones. En las notas
internas se guardan como `Motivo de rechazo: ...` para que se distingan del
resto de notas del sistema.
"""

REJECT_NOTE_PREFIX = 'Motivo de rechazo:'


def rejection_note_text(reason):
    """Texto que se guarda en las notas internas de la orden al rechazarla."""
    reason = str(reason or '').strip()
    return f'{REJECT_NOTE_PREFIX} {reason}' if reason else ''


REJECT_REASONS = [
    {
        'key': 'falto_dinero', 'group': 'Pago', 'icon': '💳', 'label': 'Faltó dinero',
        'text': 'Faltó dinero para completar el pago de tu orden. El monto recibido no cubre el total.',
    },
    {
        'key': 'pago_incompleto', 'group': 'Pago', 'icon': '🧾', 'label': 'Pago incompleto',
        'text': 'El pago de tu orden está incompleto. Debes completar el monto restante para procesar la recarga.',
    },
    {
        'key': 'comprobante_invalido', 'group': 'Pago', 'icon': '📷', 'label': 'Comprobante inválido',
        'text': 'El comprobante enviado no es válido o no se pudo leer. No se pudo verificar el pago.',
    },
    {
        'key': 'referencia_no_encontrada', 'group': 'Pago', 'icon': '🔎', 'label': 'Referencia no encontrada',
        'text': 'No encontramos tu referencia de pago en el banco. Revisa los datos o escríbenos por soporte.',
    },
    {
        'key': 'pago_no_verificado', 'group': 'Pago', 'icon': '⏳', 'label': 'Pago no verificado',
        'text': 'No pudimos verificar tu pago antes de que venciera el plazo. Escríbenos por soporte si ya pagaste.',
    },
    {
        'key': 'pago_ya_usado', 'group': 'Pago', 'icon': '🚫', 'label': 'Pago ya usado',
        'text': 'Esa referencia de pago ya fue usada en otra orden. Una misma referencia no se puede usar dos veces.',
    },
    {
        'key': 'sin_id', 'group': 'Jugador / ID', 'icon': '🆔', 'label': 'Nunca reportó el ID',
        'text': 'Nunca recibimos tu ID de jugador. Sin el ID no se pudo procesar la recarga.',
    },
    {
        'key': 'id_invalido', 'group': 'Jugador / ID', 'icon': '❌', 'label': 'ID inválido',
        'text': 'El ID de jugador no es válido o no existe. Revísalo y escríbenos para corregirlo.',
    },
    {
        'key': 'id_invalido_dias', 'group': 'Jugador / ID', 'icon': '🕒', 'label': 'ID inválido tras varios días',
        'text': 'El ID de jugador no es válido o no existe (verificado después de varios días). No se pudo completar la recarga.',
    },
    {
        'key': 'datos_incorrectos', 'group': 'Jugador / ID', 'icon': '📝', 'label': 'Datos incorrectos',
        'text': 'Los datos de la orden son incorrectos (ID, zona o paquete). Escríbenos por soporte para corregirlos.',
    },
    {
        'key': 'duplicada', 'group': 'Otros', 'icon': '🔁', 'label': 'Orden duplicada',
        'text': 'Esta orden está duplicada: ya existe otra orden igual en proceso o completada.',
    },
    {
        'key': 'no_procesada', 'group': 'Otros', 'icon': '⚠️', 'label': 'No se pudo procesar',
        'text': 'No se pudo procesar la recarga después de varios intentos. Escríbenos por soporte para revisarlo.',
    },
    {
        'key': 'no_disponible', 'group': 'Otros', 'icon': '🚧', 'label': 'Paquete no disponible',
        'text': 'El paquete o juego no está disponible en este momento. Escríbenos por soporte para ayudarte.',
    },
]

APPROVE_NOTES = [
    {
        'key': 'pago_verificado', 'group': '', 'icon': '✅', 'label': 'Pago verificado',
        'text': 'Pago verificado manualmente por el admin.',
    },
    {
        'key': 'id_confirmado', 'group': '', 'icon': '🆔', 'label': 'ID confirmado',
        'text': 'ID del jugador confirmado antes de aprobar.',
    },
    {
        'key': 'aprobada_soporte', 'group': '', 'icon': '🛠️', 'label': 'Aprobada por soporte',
        'text': 'Orden aprobada manualmente por soporte.',
    },
    {
        'key': 'recarga_manual', 'group': '', 'icon': '🎮', 'label': 'Recarga manual',
        'text': 'Recarga realizada manualmente por el admin.',
    },
]
