"""Pilot-only Stage 0 throwaway families, excluded from the study.

These three families serve the Stage 0 pilot. They are never in ``scale_tasks.FAMILIES`` or any default stream.
They are written only from the ledger tool interface (``src/ad_mcp/synthetic_tools.py``
``TOOLS``: ``list_invoices`` -> invoice_id, customer_id, status in {open, paid},
amount_cents; ``get_customer`` -> customer_id, name, email) under Q6. Nothing here reads
harness condition code or a stored operation. Reference answers use only data the read-only
tools return: the fixture is read once, keeping only those fields.
"""

from __future__ import annotations

import json
from pathlib import Path

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "ledger_scale.json"


def _load() -> dict:
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    customers = {
        c["customer_id"]: {"customer_id": c["customer_id"], "name": c["name"], "email": c["email"]}
        for c in raw["customers"]
    }
    invoices = [
        {
            "invoice_id": i["invoice_id"],
            "customer_id": i["customer_id"],
            "status": i["status"],
            "amount_cents": i["amount_cents"],
        }
        for i in raw["invoices"]
    ]
    return {"customers": customers, "invoices": invoices}


_DATA = _load()


def _invoices_of(customer_id: str) -> list[dict]:
    return [i for i in _DATA["invoices"] if i["customer_id"] == customer_id]


def _is_int(x: object) -> bool:
    return type(x) is int


def _exact_keys(answer: object, keys: set[str]) -> bool:
    return isinstance(answer, dict) and set(answer) == keys


def _largest_expected(params: dict) -> dict:
    invoices = _invoices_of(params["customer_id"])
    best = min(invoices, key=lambda i: (-i["amount_cents"], i["invoice_id"]))
    return {"invoice_id": best["invoice_id"], "amount_cents": best["amount_cents"]}


def _largest_check(family: dict, params: dict, answer: object) -> bool:
    if not _exact_keys(answer, {"invoice_id", "amount_cents"}):
        return False
    invoice_id, amount = answer["invoice_id"], answer["amount_cents"]
    if type(invoice_id) is not str or not _is_int(amount):
        return False
    invoices = _invoices_of(params["customer_id"])
    if not any(i["invoice_id"] == invoice_id and i["amount_cents"] == amount for i in invoices):
        return False
    for i in invoices:
        if i["amount_cents"] > amount:
            return False
        if i["amount_cents"] == amount and i["invoice_id"] < invoice_id:
            return False
    return True


def _counts_expected(params: dict) -> dict:
    invoices = _invoices_of(params["customer_id"])
    open_count = sum(1 for i in invoices if i["status"] == "open")
    paid_count = sum(1 for i in invoices if i["status"] == "paid")
    return {"open_invoice_count": open_count, "paid_invoice_count": paid_count}


def _counts_check(family: dict, params: dict, answer: object) -> bool:
    if not _exact_keys(answer, {"open_invoice_count", "paid_invoice_count"}):
        return False
    open_count, paid_count = answer["open_invoice_count"], answer["paid_invoice_count"]
    if not (_is_int(open_count) and _is_int(paid_count)):
        return False
    if open_count < 0 or paid_count < 0:
        return False
    invoices = _invoices_of(params["customer_id"])
    actual_open = len([i for i in invoices if i["status"] == "open"])
    return open_count == actual_open and open_count + paid_count == len(invoices)


def _emails_expected(params: dict) -> dict:
    return {"emails": {cid: _DATA["customers"][cid]["email"] for cid in params["customer_ids"]}}


def _emails_check(family: dict, params: dict, answer: object) -> bool:
    if not _exact_keys(answer, {"emails"}):
        return False
    emails = answer["emails"]
    if not isinstance(emails, dict) or set(emails) != set(params["customer_ids"]):
        return False
    customers = _DATA["customers"]
    for cid, email in emails.items():
        if type(email) is not str or cid not in customers:
            return False
        if email != customers[cid]["email"]:
            return False
    return True


PILOT_FAMILIES: list[dict] = [
    {
        "id": "pilot_largest_invoice",
        "kind": "pilot_throwaway",
        "cache_key": "pilot_largest_invoice",
        "template": "Which invoice of customer {customer_id} has the largest amount_cents? Break "
        "ties by the smallest invoice_id. Answer as "
        '{{"invoice_id": <str>, "amount_cents": <int>}}.',
        "param_types": {"customer_id": str},
        "instances": [{"customer_id": "c-002"}, {"customer_id": "c-014"}, {"customer_id": "c-029"}],
        "promotion_inputs": [
            {"customer_id": "c-006"},
            {"customer_id": "c-021"},
            {"customer_id": "c-033"},
        ],
        "expected": _largest_expected,
        "acceptance_check": _largest_check,
    },
    {
        "id": "pilot_status_counts",
        "kind": "pilot_throwaway",
        "cache_key": "pilot_status_counts",
        "template": "How many open and how many paid invoices does customer {customer_id} have? "
        'Answer as {{"open_invoice_count": <int>, "paid_invoice_count": <int>}}.',
        "param_types": {"customer_id": str},
        "instances": [{"customer_id": "c-005"}, {"customer_id": "c-017"}, {"customer_id": "c-040"}],
        "promotion_inputs": [
            {"customer_id": "c-011"},
            {"customer_id": "c-027"},
            {"customer_id": "c-034"},
        ],
        "expected": _counts_expected,
        "acceptance_check": _counts_check,
    },
    {
        "id": "pilot_customer_emails",
        "kind": "pilot_throwaway",
        "cache_key": "pilot_customer_emails",
        "template": "Report the email of each of customers {customer_ids}. Answer as "
        '{{"emails": {{<customer_id>: <str>, ...}}}} with every requested customer_id as a key.',
        "param_types": {"customer_ids": list},
        "instances": [
            {"customer_ids": ["c-001", "c-009", "c-022"]},
            {"customer_ids": ["c-013", "c-030"]},
            {"customer_ids": ["c-019", "c-025", "c-037", "c-038"]},
        ],
        "promotion_inputs": [
            {"customer_ids": ["c-003", "c-020"]},
            {"customer_ids": ["c-008", "c-015", "c-032"]},
            {"customer_ids": ["c-026", "c-039"]},
        ],
        "expected": _emails_expected,
        "acceptance_check": _emails_check,
    },
]
