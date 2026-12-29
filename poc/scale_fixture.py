"""Generate the POC's larger synthetic ledger fixture, deterministically from a fixed seed.

Synthetic only: invented names on reserved example domains, no real or company data. The
committed fixtures/ledger_scale.json is this script's output; re-running it must reproduce the
file byte for byte (checked by --check).

Usage: python poc/scale_fixture.py [--check]
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parent / "fixtures" / "ledger_scale.json"
SEED = 20261025
CUSTOMERS = 40

_FIRST = [
    "Amber",
    "Birch",
    "Cobalt",
    "Delta",
    "Ember",
    "Falcon",
    "Granite",
    "Harbor",
    "Iris",
    "Juniper",
    "Kestrel",
    "Lumen",
    "Maple",
    "Nimbus",
    "Onyx",
    "Pine",
    "Quarry",
    "Raven",
    "Sable",
    "Tidal",
]
_SECOND = [
    "Analytics",
    "Bakery",
    "Cartage",
    "Dynamics",
    "Foundry",
    "Logistics",
    "Medical",
    "Outfitters",
    "Robotics",
    "Supply",
    "Textiles",
    "Works",
]
_MEMO = [
    "consulting",
    "hardware",
    "renewal",
    "license",
    "freight",
    "support",
    "onboarding",
    "maintenance",
    "parts",
    "training",
    "hosting",
    "audit",
    "retainer",
    "materials",
]


def build() -> dict:
    rng = random.Random(SEED)
    names = rng.sample([f"{a} {b}" for a in _FIRST for b in _SECOND], CUSTOMERS)
    customers, invoices = [], []
    start = date(2026, 1, 1)
    n = 0
    for index, name in enumerate(names, start=1):
        cid = f"c-{index:03d}"
        slug = name.lower().replace(" ", "")
        customers.append({"customer_id": cid, "name": name, "email": f"ap@{slug}.example"})
        for _ in range(rng.randint(18, 42)):
            n += 1
            issued = start + timedelta(days=rng.randint(0, 270))
            words = " ".join(rng.choice(_MEMO) for _ in range(rng.randint(4, 9)))
            invoices.append(
                {
                    "invoice_id": f"inv-{n:05d}",
                    "customer_id": cid,
                    "status": rng.choice(["open", "paid", "paid"]),
                    "amount_cents": rng.randint(500, 900_000),
                    "issued_on": issued.isoformat(),
                    "currency": "USD",
                    "memo": f"Q{(issued.month - 1) // 3 + 1} {words}",
                }
            )
    return {"customers": customers, "invoices": invoices}


def render() -> str:
    return json.dumps(build(), indent=1) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    text = render()
    if args.check:
        sys.exit(0 if OUT.read_text() == text else "fixture differs from the generator output")
    OUT.write_text(text)


if __name__ == "__main__":
    main()
