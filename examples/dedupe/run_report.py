"""Nightly CRM roll-up: merge duplicate customers and reconcile with billing.

    python run_report.py

Exit status 1 when a merged customer has no billing account. The job passes
most nights and fails on others with the same input files.
"""

import sys
from pathlib import Path

from dedupe import load_records, merge_customers
from report import load_billing_names, render_rollup, unbilled

HERE = Path(__file__).resolve().parent


def main():
    records = load_records(HERE / "companies.txt")
    customers = merge_customers(records)
    print(render_rollup(customers))

    missing = unbilled(customers, load_billing_names(HERE / "billing_customers.txt"))
    if missing:
        for name in missing:
            print(f"ERROR: no billing account for customer {name!r}", file=sys.stderr)
        return 1
    print("reconciled: every customer has a billing account")
    return 0


if __name__ == "__main__":
    sys.exit(main())
