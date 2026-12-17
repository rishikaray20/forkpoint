"""Monthly freight invoice for one customer, from the warehouse's shipment export.

    python invoice.py data/ok.csv

The export has one row per shipment: order id, destination region, parcel
weight and the net value of the goods. Each shipment is billed its shipping
cost (rates.shipping_cost) plus VAT on goods and shipping (rates.vat_rate).
"""

import csv
import sys

from rates import shipping_cost, vat_rate


def read_shipments(path):
    """Rows of the CSV export as dicts keyed by the header line."""
    shipments = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        for row in reader:
            shipments.append(dict(zip(header, row)))
    return shipments


def bill_shipment(shipment):
    """(order id, shipping, vat, gross) for one shipment."""
    region = shipment["region"]
    goods = float(shipment["net_value"])
    shipping = shipping_cost(region, float(shipment["weight_kg"]))
    vat = round((goods + shipping) * vat_rate(region), 2)
    return shipment["order"], shipping, vat, round(goods + shipping + vat, 2)


def render(customer, lines):
    out = [f"INVOICE  {customer}", "-" * 44,
           f"{'order':<10}{'shipping':>10}{'vat':>10}{'gross':>14}"]
    total = 0.0
    for order, shipping, vat, gross in lines:
        out.append(f"{order:<10}{shipping:>10.2f}{vat:>10.2f}{gross:>14.2f}")
        total += gross
    out.append("-" * 44)
    out.append(f"{'total due':<30}{total:>14.2f}")
    return "\n".join(out)


def main(argv):
    if len(argv) != 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    shipments = read_shipments(argv[1])
    lines = [bill_shipment(s) for s in shipments]
    print(render("Northwind Traders", lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
