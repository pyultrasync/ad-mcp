"""In-process synthetic MCP-shaped server named ``ledger``.

Two read-only tools, defined in MCP tool shape (``name``, ``description``,
``inputSchema``, ``outputSchema``, ``annotations``) and backed by the fixed
fixture in ``fixtures/ledger.json``. Both tools are deterministic: the same
arguments against the same fixture always return the same result.

The ``annotations`` on a tool (for example ``readOnlyHint``) are an
untrusted hint, as MCP annotations are in general; ``catalog.py`` restates
the effect class as the gateway's own declaration rather than trusting
these at call time.

The tools keep a tool-side invocation record, apart from the gateway. It is absent by
default. ``record_invocations`` opens it for one execution and ``take_invocations`` closes it
and returns its entries.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "ledger.json"

SERVER_NAME = "ledger"


def _load_fixture() -> dict[str, Any]:
    return json.loads(_FIXTURE_PATH.read_text())


def _list_invoices(args: dict[str, Any]) -> dict[str, Any]:
    data = _load_fixture()
    customer_id = args["customer_id"]
    status = args.get("status")
    invoices = [
        invoice
        for invoice in data["invoices"]
        if invoice["customer_id"] == customer_id and (status is None or invoice["status"] == status)
    ]
    return {"invoices": invoices}


def _get_customer(args: dict[str, Any]) -> dict[str, Any]:
    data = _load_fixture()
    customer_id = args["customer_id"]
    for customer in data["customers"]:
        if customer["customer_id"] == customer_id:
            return {"customer": customer}
    raise LookupError(f"unknown customer_id: {customer_id}")


_LIST_INVOICES_TOOL: dict[str, Any] = {
    "name": "list_invoices",
    "description": "List a customer's invoices, optionally filtered by status.",
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["customer_id"],
        "properties": {
            "customer_id": {"type": "string"},
            "status": {"type": "string", "enum": ["open", "paid"]},
        },
    },
    "outputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["invoices"],
        "properties": {
            "invoices": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["invoice_id", "customer_id", "status", "amount_cents"],
                    "properties": {
                        "invoice_id": {"type": "string"},
                        "customer_id": {"type": "string"},
                        "status": {"type": "string"},
                        "amount_cents": {"type": "integer"},
                    },
                },
            }
        },
    },
    "annotations": {"readOnlyHint": True},
}

_GET_CUSTOMER_TOOL: dict[str, Any] = {
    "name": "get_customer",
    "description": "Look up one customer by id.",
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["customer_id"],
        "properties": {"customer_id": {"type": "string"}},
    },
    "outputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["customer"],
        "properties": {
            "customer": {
                "type": "object",
                "required": ["customer_id", "name", "email"],
                "properties": {
                    "customer_id": {"type": "string"},
                    "name": {"type": "string"},
                    "email": {"type": "string"},
                },
            }
        },
    },
    "annotations": {"readOnlyHint": True},
}

TOOLS: dict[str, dict[str, Any]] = {
    "list_invoices": _LIST_INVOICES_TOOL,
    "get_customer": _GET_CUSTOMER_TOOL,
}

_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "list_invoices": _list_invoices,
    "get_customer": _get_customer,
}


@dataclass(frozen=True)
class Invocation:
    """One call the ``ledger`` tools received while the invocation record was open."""

    sequence: int  # 0-based position in the open record, in call order
    tool: str  # "ledger/<name>", as the gateway's tool_call events name it
    execution_id: str  # the execution the record was opened for


# The tool-side invocation record: None (absent, the default) or the execution it was opened
# for and the calls received since. Kept apart from the gateway and its execution record.
_record: tuple[str, list[Invocation]] | None = None


def record_invocations(execution_id: str) -> None:
    """Open an empty invocation record for ``execution_id``, replacing any open one."""
    global _record
    _record = (execution_id, [])


def take_invocations() -> tuple[Invocation, ...]:
    """Close the invocation record and return its entries in call order; () when absent."""
    global _record
    taken, _record = _record, None
    return () if taken is None else tuple(taken[1])


def call(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Call one tool of the ``ledger`` server by its bare name."""
    if _record is not None:
        execution_id, entries = _record
        entries.append(Invocation(len(entries), f"{SERVER_NAME}/{tool_name}", execution_id))
    if tool_name not in _HANDLERS:
        raise LookupError(f"unknown ledger tool: {tool_name}")
    return _HANDLERS[tool_name](args)


def schema_sha256(tool: dict[str, Any]) -> str:
    """SHA-256 over an RFC 8785 style canonical JSON of a tool's schema.

    CONTRACT.md pins ``schema_sha256`` to "the JSON Canonicalization
    Scheme (RFC 8785) serialisation of {inputSchema, outputSchema}". This
    helper approximates that with ``json.dumps(sort_keys=True,
    separators=(",", ":"), ensure_ascii=False)``: sorted keys and no
    insignificant whitespace make the hash stable across equivalent dict
    orderings, and ``ensure_ascii=False`` keeps any non-ASCII character
    literal rather than ``\\uXXXX``-escaped, which RFC 8785 also requires.
    A full RFC 8785 implementation additionally fixes number formatting
    and Unicode normalisation, which do not arise for the synthetic,
    all-ASCII, string-and-integer schemas in this milestone; this is
    documented rather than claimed to hold for schemas in general.
    """
    pinned = {"inputSchema": tool["inputSchema"], "outputSchema": tool["outputSchema"]}
    canonical = json.dumps(pinned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
