"""Shopping cart with discount rules."""


class Cart:
    def __init__(self):
        self.items = []  # list of (name, price_paise, quantity)

    def add_item(self, name, price_paise, quantity=1):
        if price_paise < 0:
            raise ValueError("price cannot be negative")
        self.items.append((name, price_paise, quantity))

    def subtotal_paise(self):
        return sum(price * qty for _, price, qty in self.items)


def apply_discount(subtotal_paise, coupon_code):
    """Return discounted total. SAVE10 = 10% off, capped at Rs 500 off.
    Orders below Rs 499 get no discount even with a coupon."""
    if subtotal_paise < 49900:
        return subtotal_paise
    if coupon_code == "SAVE10":
        discount = min(subtotal_paise // 10, 50000)
        return subtotal_paise - discount
    return subtotal_paise
