"""Customer roll-up table and the reconciliation against billing."""


def render_rollup(customers):
    width = max(len(c.name) for c in customers) + 2
    lines = [f"{'customer':<{width}}{'accounts':>9}  cities", "-" * (width + 30)]
    for c in sorted(customers, key=lambda c: (-len(c.accounts), c.name.lower())):
        lines.append(f"{c.name:<{width}}{len(c.accounts):>9}  {', '.join(c.cities)}")
    lines.append("-" * (width + 30))
    lines.append(f"{len(customers)} customers from {sum(len(c.accounts) for c in customers)} CRM accounts")
    return "\n".join(lines)


def load_billing_names(path):
    """Customer names exactly as the billing system knows them."""
    with open(path, encoding="utf-8") as fh:
        return {line.strip() for line in fh if line.strip()}


def unbilled(customers, billing_names):
    """Customers whose display name has no billing account."""
    return [c.name for c in customers if c.name not in billing_names]
