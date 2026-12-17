"""Checkout with a short-lived price cache.

    python race_cache.py

The shop quotes a cart, waits for the customer to confirm, then charges the
card. Prices come from a pricing service that re-prices on every request, so
both steps read them through a small TTL cache: within CACHE_TTL seconds the
charge is guaranteed to match the quote... unless the confirmation takes
just a little longer than that. Then the cache entry has expired, the charge
step fetches a fresh price, and the customer is charged a different amount.

Exit status 1 when the charge does not match the quote.
"""

import os
import random
import sys
import time

CACHE_TTL = 0.5  # seconds a quoted price stays valid

CATALOG = {"KB-104": 89.00, "MS-220": 24.50, "HD-900": 149.00}

_price_cache = {}  # sku -> (price, fetched_at)


class PricingService:
    """Stand-in for the upstream pricing API: dynamic pricing nudges a price
    up a little with every request for it."""

    def __init__(self, catalog):
        self.catalog = catalog
        self.requests = {}

    def price(self, sku):
        n = self.requests.get(sku, 0)
        self.requests[sku] = n + 1
        return round(self.catalog[sku] * (1 + 0.03 * n), 2)


def cached_price(service, sku):
    now = time.time()
    hit = _price_cache.get(sku)
    if hit is not None:
        price, fetched_at = hit
        if now - fetched_at < CACHE_TTL:
            return price
    price = service.price(sku)
    _price_cache[sku] = (price, now)
    return price


def cart_total(service, cart):
    total = 0.0
    for sku, qty in cart:
        total += qty * cached_price(service, sku)
    return round(total, 2)


def confirmation_delay():
    """How long the customer takes to click "Pay". Usually a blink; now and
    then the payment page is slow. Under forkpoint every second run is a slow
    one (FORKPOINT_RUN_INDEX), so the demo finds its failing run reliably."""
    run = os.environ.get("FORKPOINT_RUN_INDEX")
    slow = int(run) % 2 == 0 if run else random.random() < 0.3
    return 0.65 if slow else 0.02


def main():
    service = PricingService(CATALOG)
    cart = [("KB-104", 1), ("MS-220", 2), ("HD-900", 1)]

    quoted = cart_total(service, cart)
    print(f"quoted   {quoted:>8.2f}")

    time.sleep(confirmation_delay())

    charged = cart_total(service, cart)
    print(f"charged  {charged:>8.2f}")
    if charged != quoted:
        print(f"ERROR: charged {charged:.2f} but quoted {quoted:.2f}", file=sys.stderr)
        return 1
    print("ok: charge matches the quote")
    return 0


if __name__ == "__main__":
    sys.exit(main())
