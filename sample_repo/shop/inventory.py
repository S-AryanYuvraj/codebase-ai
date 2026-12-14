"""Stock counts for the sample shop."""


class Inventory:
    """Tracks how many units of each product are in stock."""

    def __init__(self):
        self.stock = {}

    def add_stock(self, product, quantity):
        """Add units of a product. Quantity must be positive."""
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        self.stock[product] = self.stock.get(product, 0) + quantity
        return self.stock[product]

    def reserve(self, product, quantity):
        """Take units out of stock for an order, or refuse if short."""
        available = self.stock.get(product, 0)
        if quantity > available:
            raise ValueError("not enough stock for " + product)
        self.stock[product] = available - quantity
        return self.stock[product]

    def is_low_stock(self, product, threshold=5):
        """True when stock is at or below the low stock threshold."""
        return self.stock.get(product, 0) <= threshold
