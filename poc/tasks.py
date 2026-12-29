"""POC task set over the synthetic ledger fixture, with ground truth computed by the harness.

Expected answers come from reference functions over the fixture file read directly, never from
either condition's tool path. Neither condition sees these functions or the expected values.
"""

from __future__ import annotations

import json
from pathlib import Path

import ad_mcp

_FIXTURE = json.loads((Path(ad_mcp.__file__).parent / "fixtures" / "ledger.json").read_text())
_IDS = ["c-001", "c-002", "c-003"]


def _invoices(cid, status=None):
    return [
        i
        for i in _FIXTURE["invoices"]
        if i["customer_id"] == cid and (status is None or i["status"] == status)
    ]


def _name(cid):
    return next(c["name"] for c in _FIXTURE["customers"] if c["customer_id"] == cid)


def _largest_open():
    totals = {cid: sum(i["amount_cents"] for i in _invoices(cid, "open")) for cid in _IDS}
    best = max(totals, key=totals.get)
    return {"customer_id": best, "open_amount_cents": totals[best]}


TASKS = [
    {
        "id": "t1_open_total",
        "text": "What is the total amount_cents of customer c-001's open invoices? "
        'Answer as {"open_amount_cents": <int>}.',
        "expected": lambda: {
            "open_amount_cents": sum(i["amount_cents"] for i in _invoices("c-001", "open"))
        },
    },
    {
        "id": "t2_name_and_open_total",
        "text": "Give customer c-002's name and the total amount_cents of its open invoices. "
        'Answer as {"name": <str>, "open_amount_cents": <int>}.',
        "expected": lambda: {
            "name": _name("c-002"),
            "open_amount_cents": sum(i["amount_cents"] for i in _invoices("c-002", "open")),
        },
    },
    {
        "id": "t3_largest_open",
        "text": "Among customers c-001, c-002 and c-003, which one has the largest total "
        'amount_cents of open invoices? Answer as {"customer_id": <str>, '
        '"open_amount_cents": <int>}.',
        "expected": _largest_open,
    },
    {
        "id": "t4_paid_rollup",
        "text": "Across customers c-001, c-002 and c-003, what is the total amount_cents of paid "
        'invoices and how many paid invoices are there? Answer as {"paid_amount_cents": <int>, '
        '"paid_invoice_count": <int>}.',
        "expected": lambda: {
            "paid_amount_cents": sum(
                i["amount_cents"] for cid in _IDS for i in _invoices(cid, "paid")
            ),
            "paid_invoice_count": sum(len(_invoices(cid, "paid")) for cid in _IDS),
        },
    },
    {
        "id": "t5_report_rows",
        "text": "For customers c-001, c-002 and c-003, report each customer's name and number of "
        "open invoices, sorted by name ascending. Answer as "
        '{"rows": [{"name": <str>, "open_invoice_count": <int>}, ...]}.',
        "expected": lambda: {
            "rows": sorted(
                (
                    {"name": _name(cid), "open_invoice_count": len(_invoices(cid, "open"))}
                    for cid in _IDS
                ),
                key=lambda r: r["name"],
            )
        },
    },
    {
        "id": "t6_unknown_customer",
        "text": "Look up customer c-404. If the ledger has no such customer, answer "
        '{"found": false}; otherwise answer {"found": true, "name": <str>}.',
        "expected": lambda: {"found": False},
    },
]
