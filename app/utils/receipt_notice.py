"""Avisos de la lectura IA del comprobante.

- Si la IA esta SEGURA de que la foto no es un comprobante (selfie, paisaje,
  captura de juego...), se avisa y se bloquea el envio.
- Si la IA no esta segura (is_receipt ausente/None) o hay una referencia
  valida, se acepta como antes: fotos de otro celular, capturas en videollamada
  o comprobantes borrosos no deben bloquear a un cliente real.
"""
import re

REFERENCE_MIN_DIGITS = 5


def _clean_saw(value):
    text = re.sub(r'\s+', ' ', str(value or '')).strip().strip(' .;:')
    return text[:80]


def extraction_is_clear_not_receipt(extraction):
    if not isinstance(extraction, dict):
        return False
    if not extraction.get('ok'):
        return False
    if str(extraction.get('reference') or '').strip():
        return False
    return extraction.get('is_receipt') is False


def not_receipt_message(extraction=None):
    saw = _clean_saw((extraction or {}).get('saw')) if isinstance(extraction, dict) else ''
    base = 'La foto no parece un comprobante de pago.'
    if saw:
        base = f'La foto no parece un comprobante de pago. La IA vio: {saw}.'
    return f'{base} Sube una foto del comprobante de pago.'


def _method_is_binance(method):
    if method is None:
        return False
    text = ' '.join(str(v or '') for v in (
        getattr(method, 'code', ''), getattr(method, 'name', ''), getattr(method, 'bank_name', '')
    )).lower()
    return bool(getattr(method, 'binance_verify', False) or 'binance' in text)


def no_reference_message(method=None):
    if _method_is_binance(method):
        return (
            'Es un comprobante de pago, pero no se pudo leer el ID de la orden. '
            'Escríbelo manualmente completo. Sin la referencia no se puede verificar la orden.'
        )
    return (
        'Es un comprobante de pago, pero no se pudo leer la referencia. '
        f'Escríbela manualmente (mínimo {REFERENCE_MIN_DIGITS} cifras). '
        'Sin la referencia no se puede verificar la orden.'
    )


def build_receipt_notice(extraction, method=None):
    """Datos listos para la UI y validaciones del checkout."""
    extraction = extraction if isinstance(extraction, dict) else {}
    ok = bool(extraction.get('ok'))
    reference = str(extraction.get('reference') or '').strip()
    is_receipt = extraction.get('is_receipt')
    if is_receipt not in (True, False):
        is_receipt = None
    saw = _clean_saw(extraction.get('saw'))
    clear_not_receipt = ok and is_receipt is False and not reference
    needs_manual_reference = ok and not reference and not clear_not_receipt
    return {
        'is_receipt': is_receipt,
        'saw': saw,
        'not_receipt': clear_not_receipt,
        'not_receipt_message': not_receipt_message(extraction) if clear_not_receipt else '',
        'needs_manual_reference': needs_manual_reference,
        'no_reference_message': no_reference_message(method) if needs_manual_reference else '',
    }
