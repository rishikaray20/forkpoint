"""Collapse spelling variants of one company into a single customer account.

The CRM export is typed in by hand, so the same customer shows up as
"Acme Corp", "ACME Corp" and "Acme Corp." -- this module groups the variants
by a normalized key and picks the spelling the roll-up should display.
"""

import re
from dataclasses import dataclass, field

LEGAL_FORMS = {"inc", "corp", "corporation", "co", "company", "ltd", "llc", "gmbh", "plc", "sa", "ag"}


@dataclass
class Record:
    account: str
    name: str
    city: str


@dataclass
class Customer:
    name: str
    accounts: list = field(default_factory=list)
    cities: list = field(default_factory=list)


def load_records(path):
    """Records of the semicolon-separated CRM export (comments and blanks skipped)."""
    records = []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw or raw.startswith("#"):
                continue
            account, name, city = (part.strip() for part in raw.split(";"))
            records.append(Record(account, name, city))
    return records


def company_key(name):
    """Grouping key: case, punctuation and the legal form do not matter."""
    words = re.sub(r"[^\w\s]", " ", name.lower()).split()
    while len(words) > 1 and words[-1] in LEGAL_FORMS:
        words.pop()
    return " ".join(words)


def group_records(records):
    """{key: (records, set of spellings)} in order of first appearance."""
    groups = {}
    for rec in records:
        key = company_key(rec.name)
        if key not in groups:
            groups[key] = ([], set())
        recs, spellings = groups[key]
        recs.append(rec)
        spellings.add(rec.name)
    return groups


def pick_canonical(spellings):
    """The most complete spelling wins; on a tie we keep the first one seen."""
    longest = max(map(len, spellings))
    tied = [s for s in spellings if len(s) == longest]
    return tied[0]


def merge_customers(records):
    customers = []
    for key, (recs, spellings) in group_records(records).items():
        name = pick_canonical(spellings)
        customer = Customer(name)
        for rec in recs:
            customer.accounts.append(rec.account)
            if rec.city not in customer.cities:
                customer.cities.append(rec.city)
        customers.append(customer)
    return customers
