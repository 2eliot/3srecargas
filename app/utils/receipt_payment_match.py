"""Compara el tipo de comprobante que detectó la IA con el método de pago
elegido por el cliente. Si no está claro, no se acusa ni se cambia nada.

Solo se usa cuando la IA devuelve un tipo reconocible ('binance', 'pago_movil',
'transferencia' o 'zelle'). Si devuelve 'unknown' u 'otro', se deja el flujo
normal para no rechazar pagos válidos por una lectura dudosa.
"""
from ..models import PaymentMethod

KIND_LABELS = {
    'binance': 'Binance',
    'pago_movil': 'Pago Móvil',
    'transferencia': 'transferencia bancaria',
    'zelle': 'Zelle',
}


def _active_methods(methods=None):
    if methods is not None:
        return list(methods)
    return PaymentMethod.query.filter_by(is_active=True).order_by(
        PaymentMethod.sort_order.asc(), PaymentMethod.id.asc()
    ).all()


def _method_text(method):
    return ' '.join(
        str(v or '') for v in (
            getattr(method, 'code', ''), getattr(method, 'name', ''), getattr(method, 'bank_name', '')
        )
    ).lower()


def method_is_binance(method):
    if method is None:
        return False
    return bool(getattr(method, 'binance_verify', False) or 'binance' in _method_text(method))


def method_is_zelle(method):
    return method is not None and 'zelle' in _method_text(method)


def method_currency(method):
    return (getattr(method, 'account_currency', '') or 'bs').strip().lower()


def method_is_bs(method):
    return method is not None and method_currency(method) == 'bs'


def method_category(method):
    if method is None:
        return ''
    if method_is_binance(method):
        return 'binance'
    if method_is_zelle(method):
        return 'zelle'
    if method_is_bs(method):
        return 'bs'
    return 'other'


def detected_category(kind):
    if kind == 'binance':
        return 'binance'
    if kind == 'zelle':
        return 'zelle'
    if kind in ('pago_movil', 'transferencia'):
        return 'bs'
    return ''


def pick_matching_method(kind, currency='unknown', bank='', methods=None):
    """Método activo al que corresponde el comprobante, o None si no hay uno
    claro (por ejemplo, si hay varios métodos en Bs y no se puede distinguir)."""
    all_methods = _active_methods(methods)
    if kind == 'binance':
        candidates = [m for m in all_methods if method_is_binance(m)]
    elif kind == 'zelle':
        candidates = [m for m in all_methods if method_is_zelle(m)]
    elif kind in ('pago_movil', 'transferencia') or currency == 'bs':
        candidates = [m for m in all_methods if method_is_bs(m) and not method_is_binance(m)]
        bank_text = str(bank or '').strip().lower()
        if bank_text and len(candidates) > 1:
            filtered = [m for m in candidates if bank_text in _method_text(m)]
            if filtered:
                candidates = filtered
    else:
        candidates = []
    if len(candidates) == 1:
        return candidates[0]
    return None


def evaluate_receipt_method_mismatch(method, extraction, methods=None):
    """Devuelve los datos del choque entre el comprobante y el método elegido,
    o None si coinciden, si no hay método o si la IA no está segura."""
    if method is None or not isinstance(extraction, dict):
        return None
    if extraction.get('is_receipt') is False:
        return None  # la IA dice que no es un comprobante: no se cambia ni se acusa el metodo
    kind = str(extraction.get('kind') or 'unknown').strip().lower()
    if kind not in KIND_LABELS:
        return None  # unknown / otro: como siempre, sin acusar ni cambiar

    selected_cat = method_category(method)
    detected_cat = detected_category(kind)
    if not selected_cat or not detected_cat or selected_cat == detected_cat:
        return None

    all_methods = _active_methods(methods)
    target = pick_matching_method(
        kind, extraction.get('currency') or 'unknown',
        extraction.get('bank') or extraction.get('payee_bank') or '',
        methods=all_methods,
    )
    can_switch = bool(target is not None and str(target.code or '').lower() != str(method.code or '').lower())

    kind_label = KIND_LABELS.get(kind, 'otro método')
    selected_name = (getattr(method, 'name', '') or getattr(method, 'code', '') or 'ese método').strip()

    if selected_cat == 'binance':
        if detected_cat == 'bs':
            base = f'Ese comprobante no es de Binance: parece de {kind_label} en bolívares.'
        else:
            base = f'Ese comprobante no es de Binance: parece de {kind_label}.'
    elif selected_cat == 'bs' and detected_cat == 'binance':
        base = 'Ese comprobante es de Binance, no de Pago Móvil.'
    elif detected_cat == 'binance':
        base = f'Ese comprobante es de Binance, no de {selected_name}.'
    else:
        base = f'Ese comprobante parece de {kind_label}, no de {selected_name}.'

    if can_switch:
        message = f'{base} Cambiamos automáticamente tu método de pago a {target.name}.'
        message_fixed = (
            f'{base} Esta orden se paga con {selected_name}: '
            f'sube el comprobante que corresponde a ese método.'
        )
    else:
        message = f'{base} Cambia el método de pago o sube el comprobante correcto.'
        message_fixed = message

    return {
        'mismatch': True,
        'kind': kind,
        'currency': str(extraction.get('currency') or 'unknown'),
        'kind_label': kind_label,
        'selected_method_code': getattr(method, 'code', '') or '',
        'selected_method_name': selected_name,
        'suggested_method_code': (getattr(target, 'code', '') or '') if can_switch else '',
        'suggested_method_name': (getattr(target, 'name', '') or '') if can_switch else '',
        'can_switch': can_switch,
        'message': message,
        'message_fixed': message_fixed,
    }
