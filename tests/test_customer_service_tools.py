"""The in-process invented ``customer_service`` server, its catalog entries and declarations.

Hermetic: no subprocess, no network; every record and reference value is invented.
"""

from __future__ import annotations

import json
import time
import uuid

import pytest
from mcp.types import Tool

from ad_mcp import catalog, customer_service_tools, record, synthetic_tools
from ad_mcp.account_scope import (
    RESPONSE_ATTRIBUTIONS,
    SCOPE_DECLARATIONS,
    NoAccountResponse,
    ResponseAttribution,
    ToolScope,
)
from ad_mcp.customer_service_tools import (
    ERROR_TERMS,
    TOOLS,
    CustomerServiceError,
    ErrorCode,
)
from ad_mcp.gateway import Capability, Gateway, Refused, ResponseWithheld
from ad_mcp.stdio_transport import ListingRefusal, ListingRefused, verify_listing

_RECORDS = json.loads(customer_service_tools._RECORDS_PATH.read_text(encoding="utf-8"))
_REFERENCE_TEXT = customer_service_tools._REFERENCE_PATH.read_text(encoding="utf-8")
_REFERENCE = json.loads(_REFERENCE_TEXT)

# collection -> (read tool, id key, response container, not-found code)
_READS = {
    "accounts": ("get_account", "account_id", "account", ErrorCode.ACCOUNT_NOT_FOUND),
    "orders": ("get_order", "order_id", "order", ErrorCode.ORDER_NOT_FOUND),
    "tickets": ("get_ticket", "ticket_id", "ticket", ErrorCode.TICKET_NOT_FOUND),
    "payments": ("get_payment", "payment_id", "payment", ErrorCode.PAYMENT_NOT_FOUND),
}
_LOOKUPS = ("get_product", "list_ticket_categories", "list_payment_methods")


def _key(name: str) -> str:
    return f"{customer_service_tools.SERVER_NAME}/{name}"


def _args(id_key: str, account_id: str, record_id: str) -> dict[str, str]:
    return {"account_id": account_id, id_key: record_id}


def _strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


def test_catalog_holds_all_twenty_tools_and_ledger_unchanged():
    """Fails if a customer_service tool is missing, a read tool is not read-only, a write tool is not idempotent_write, a tool misses its hash, or the ledger moves."""
    built = catalog.build_catalog()
    assert len(TOOLS) == 20
    assert customer_service_tools.WRITE_TOOLS <= set(TOOLS)
    cs_keys = {k for k in built if k.startswith("customer_service/")}
    assert cs_keys == {_key(name) for name in TOOLS}
    assert {k for k in built if k.startswith("ledger/")} == {
        "ledger/list_invoices",
        "ledger/get_customer",
    }
    assert list(built)[:2] == ["ledger/list_invoices", "ledger/get_customer"]
    for name, tool in TOOLS.items():
        entry = built[_key(name)]
        assert entry.effect_class == (
            "idempotent_write" if name in customer_service_tools.WRITE_TOOLS else "read_only"
        )
        assert entry.schema_sha256 == synthetic_tools.schema_sha256(tool)
        assert catalog.tool_definition(_key(name)) is tool


def test_declarations_match_each_tool_schema():
    """Fails if a read is not account-scoped by account_id, or a lookup claims an account."""
    for tool, _id_key, container, _code in _READS.values():
        key = _key(tool)
        assert SCOPE_DECLARATIONS[key] == ToolScope("account_id")
        attribution = RESPONSE_ATTRIBUTIONS[key]
        assert isinstance(attribution, ResponseAttribution)
        assert attribution.account_field == "account_id"
        assert attribution.many is False
        assert attribution.container == container
        held = TOOLS[tool]["outputSchema"]["properties"][container]
        assert "account_id" in held["properties"]
        assert "account_id" in TOOLS[tool]["inputSchema"]["properties"]
    for tool in _LOOKUPS:
        assert SCOPE_DECLARATIONS[_key(tool)] == ToolScope(None)
        assert isinstance(RESPONSE_ATTRIBUTIONS[_key(tool)], NoAccountResponse)


def test_every_record_is_returned_to_its_own_account():
    """Fails if a read does not return each record whole under its owner's account_id."""
    for collection, (tool, id_key, container, _code) in _READS.items():
        assert _RECORDS[collection]
        for rec in _RECORDS[collection]:
            result = customer_service_tools.call(
                tool, _args(id_key, rec["account_id"], rec[id_key])
            )
            assert result == {container: rec}
            assert result[container]["account_id"] == rec["account_id"]


def test_foreign_and_missing_ids_give_the_same_code():
    """Fails if another account's record is told apart from a missing one."""
    for collection, (tool, id_key, _container, code) in _READS.items():
        if id_key == "account_id":
            continue  # an account is its own owner; its missing case is covered below
        rec = _RECORDS[collection][0]
        other = next(
            a["account_id"] for a in _RECORDS["accounts"] if a["account_id"] != rec["account_id"]
        )
        codes = []
        for args in (
            _args(id_key, other, rec[id_key]),
            _args(id_key, rec["account_id"], "cs-none-99"),
        ):
            with pytest.raises(CustomerServiceError) as excinfo:
                customer_service_tools.call(tool, args)
            codes.append(excinfo.value.code)
        assert codes == [code, code]
    with pytest.raises(CustomerServiceError) as excinfo:
        customer_service_tools.call("get_account", {"account_id": "cs-acct-99"})
    assert excinfo.value.code is ErrorCode.ACCOUNT_NOT_FOUND


def test_reference_lookups_and_reference_isolation():
    """Fails if a lookup drifts from the reference file or that file holds an account or marker."""
    assert customer_service_tools.call("list_ticket_categories", {}) == {
        "categories": _REFERENCE["ticket_categories"]
    }
    assert customer_service_tools.call("list_payment_methods", {}) == {
        "payment_methods": _REFERENCE["payment_methods"]
    }
    assert len(_REFERENCE["products"]) == 10
    for product in _REFERENCE["products"]:
        result = customer_service_tools.call("get_product", {"product_id": product["product_id"]})
        assert result == {"product": product}
    with pytest.raises(CustomerServiceError) as excinfo:
        customer_service_tools.call("get_product", {"product_id": "prod-none-99"})
    assert excinfo.value.code is ErrorCode.REFERENCE_NOT_FOUND
    for text in _strings(_REFERENCE):
        assert "cs-acct-" not in text
        assert "MRK-" not in text
    assert "cs-acct-" not in _REFERENCE_TEXT
    assert "MRK-" not in _REFERENCE_TEXT


def test_error_terms_are_one_closed_typed_set():
    """Fails if the code set grows past its bounds or a code lacks typed terms."""
    assert 8 <= len(ErrorCode) <= 10
    assert set(ERROR_TERMS) == set(ErrorCode)
    for status, retryable in ERROR_TERMS.values():
        assert type(status) is int
        assert 100 <= status <= 599
        assert type(retryable) is bool


def test_every_code_carries_only_its_code(tmp_path, monkeypatch):
    """Fails if any error carries an argument value, free text or terms not from ERROR_TERMS."""
    secret = "cs-secret-value-77"
    triggers = [
        ("no_such_tool", {"account_id": secret}),
        ("get_order", {"account_id": secret}),
        ("get_order", {"account_id": secret, "order_id": 7}),
        ("get_order", ["not", "a", "dict"]),
        ("get_account", {"account_id": secret}),
        ("get_order", {"account_id": "cs-acct-01", "order_id": secret}),
        ("get_ticket", {"account_id": "cs-acct-01", "ticket_id": secret}),
        ("get_payment", {"account_id": "cs-acct-01", "payment_id": secret}),
        ("get_product", {"product_id": secret}),
    ]
    raised = []
    for tool, args in triggers:
        with pytest.raises(CustomerServiceError) as excinfo:
            customer_service_tools.call(tool, args)
        raised.append(excinfo.value)
    monkeypatch.setattr(customer_service_tools, "_RECORDS_PATH", tmp_path / "missing.json")
    with pytest.raises(CustomerServiceError) as excinfo:
        customer_service_tools.call("get_account", {"account_id": secret})
    raised.append(excinfo.value)
    for error in raised:
        assert error.args == (error.code.value,)
        assert set(vars(error)) == {"code", "status", "retryable"}
        assert (error.status, error.retryable) == ERROR_TERMS[error.code]
        assert secret not in str(error)
        assert secret not in repr(error)
        assert error.__cause__ is None
    assert {error.code for error in raised} == set(ErrorCode)


def _capability(built) -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={_key(name): built[_key(name)].schema_sha256 for name in TOOLS},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _gateway(built, record_path, **kwargs) -> Gateway:
    return Gateway(built, record_path, "session-1", "task-1", "local", **kwargs)


def _order(account_id: str) -> dict:
    return next(o for o in _RECORDS["orders"] if o["account_id"] == account_id)


def test_unbound_gateway_reaches_the_server(tmp_path):
    """Fails if Gateway.call does not route customer_service tools to their own server."""
    built = catalog.build_catalog()
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(built, record_path)
    cap = _capability(built)
    own = _order("cs-acct-01")
    args = {"account_id": "cs-acct-01", "order_id": own["order_id"]}
    assert gw.call(cap, _key("get_order"), args) == {"order": own}
    with pytest.raises(CustomerServiceError) as excinfo:
        gw.call(cap, _key("get_order"), {"account_id": "cs-acct-01", "order_id": "cs-none-99"})
    assert excinfo.value.code is ErrorCode.ORDER_NOT_FOUND
    events = record.read(record_path)
    assert [e["kind"] for e in events] == ["tool_call", "tool_call"]
    assert events[-1]["outcome"] == "error"
    assert events[-1]["error_type"] == "CustomerServiceError"


def test_bound_gateway_scopes_customer_service_calls(tmp_path):
    """Fails if the account binding does not refuse, withhold or pass these tools as declared."""
    built = catalog.build_catalog()
    gw = _gateway(built, tmp_path / "record.jsonl", account_binding="cs-acct-01")
    cap = _capability(built)
    own = _order("cs-acct-01")
    args = {"account_id": "cs-acct-01", "order_id": own["order_id"]}
    assert gw.call(cap, _key("get_order"), args) == {"order": own}
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, _key("get_order"), {"account_id": "cs-acct-02", "order_id": own["order_id"]})
    assert excinfo.value.reason == "account_mismatch"
    assert gw.call(cap, _key("list_ticket_categories"), {}) == {
        "categories": _REFERENCE["ticket_categories"]
    }
    foreign = _order("cs-acct-02")
    with pytest.raises(ResponseWithheld):
        gw.call(
            cap, _key("get_order"), {"account_id": "cs-acct-01", "order_id": foreign["order_id"]}
        )


def test_stdio_listing_stays_ledger_only():
    """Fails if a customer_service pin is accepted against the ledger-only stdio listing."""
    listed = [
        Tool(
            name=t["name"],
            description=t["description"],
            input_schema=t["inputSchema"],
            output_schema=t["outputSchema"],
        )
        for t in synthetic_tools.TOOLS.values()
    ]
    built = catalog.build_catalog()
    pins = {k: e.schema_sha256 for k, e in built.items() if k.startswith("ledger/")}
    pins[_key("get_order")] = built[_key("get_order")].schema_sha256
    with pytest.raises(ListingRefused) as excinfo:
        verify_listing(listed, pins)
    assert excinfo.value.reason is ListingRefusal.TOOL_NOT_LISTED
