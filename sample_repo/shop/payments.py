"""Payment checks for the sample shop. No real money moves here."""
import hashlib
import hmac


def verify_payment_signature(payload, signature, secret):
    """Check an HMAC SHA256 payment signature in constant time."""
    expected = hmac.new(
        secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def refund_amount_paise(order_total_paise, already_refunded_paise):
    """Money still refundable. Never negative, never above the total."""
    remaining = order_total_paise - already_refunded_paise
    return max(0, min(remaining, order_total_paise))


def split_payment(total_paise, parts):
    """Split a total into equal parts. Leftover paise go to part one."""
    if parts <= 0:
        raise ValueError("parts must be positive")
    share = total_paise // parts
    amounts = [share] * parts
    amounts[0] += total_paise - share * parts
    return amounts
