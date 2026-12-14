"""Order placement and status rules for the sample shop."""

ORDER_STATUSES = ("placed", "packed", "shipped", "delivered", "cancelled")


def place_order(cart_items, address):
    """Create an order dict from cart items. Empty carts are refused."""
    if not cart_items:
        raise ValueError("cannot place an order with an empty cart")
    if not address or not address.strip():
        raise ValueError("delivery address is required")
    total_paise = sum(price * qty for _name, price, qty in cart_items)
    return {
        "items": list(cart_items),
        "address": address.strip(),
        "total_paise": total_paise,
        "status": "placed",
    }


def cancel_order(order):
    """Cancel an order unless it has already shipped or been delivered."""
    if order["status"] in ("shipped", "delivered"):
        raise ValueError("a shipped order cannot be cancelled")
    order["status"] = "cancelled"
    return order


def next_status(order):
    """Move an order one step forward: placed, packed, shipped, delivered."""
    current = order["status"]
    if current in ("delivered", "cancelled"):
        return order
    order["status"] = ORDER_STATUSES[ORDER_STATUSES.index(current) + 1]
    return order
