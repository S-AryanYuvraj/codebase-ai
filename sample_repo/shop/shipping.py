"""Delivery fees and estimates for the sample shop."""

FREE_DELIVERY_ABOVE_PAISE = 99900
STANDARD_FEE_PAISE = 4900
EXPRESS_FEE_PAISE = 12900


def delivery_fee_paise(subtotal_paise, express=False):
    """Free standard delivery at Rs 999 and above, else Rs 49.
    Express is always Rs 129, even on large orders."""
    if express:
        return EXPRESS_FEE_PAISE
    if subtotal_paise >= FREE_DELIVERY_ABOVE_PAISE:
        return 0
    return STANDARD_FEE_PAISE


def estimated_days(express=False, remote_pin=False):
    """Delivery estimate in days. Remote pin codes add two days."""
    days = 1 if express else 4
    if remote_pin:
        days += 2
    return days
