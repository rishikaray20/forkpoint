"""Tax and shipping rules per destination region.

Rates are looked up by the region code exactly as it appears in the order
export (``EU``, ``UK``, ``US``, ``CH``). Anything unknown is billed as
international freight, which is quoted by hand -- a 100.00 placeholder makes
such invoices stand out in review.
"""

VAT = {
    "EU": 0.21,
    "UK": 0.20,
    "CH": 0.081,
    "US": 0.0,
}

SHIPPING_FLAT = {
    "EU": 9.50,
    "UK": 12.00,
    "CH": 14.00,
    "US": 18.00,
}

PER_KG = 0.85
INTERNATIONAL_FREIGHT = 100.0


def vat_rate(region):
    """VAT rate for a destination; 0 for regions we do not collect VAT in."""
    return VAT.get(region, 0.0)


def shipping_cost(region, weight_kg):
    """Flat fee for the region plus a per-kilogram surcharge."""
    if region in SHIPPING_FLAT:
        flat = SHIPPING_FLAT[region]
    else:
        flat = INTERNATIONAL_FREIGHT
    return round(flat + PER_KG * weight_kg, 2)
