"""Per-run backend state and the three idempotent customer_service write tools.

Hermetic: no subprocess, no network; every record and argument value is invented.
"""

from __future__ import annotations

import copy
import json
import time
import uuid

import pytest

from ad_mcp import catalog, customer_service_tools, record
from ad_mcp.account_scope import (
    RESPONSE_ATTRIBUTIONS,
    SCOPE_DECLARATIONS,
    ResponseAttribution,
    ToolScope,
)
from ad_mcp.customer_service_tools import (
    TOOLS,
    WRITE_TOOLS,
    BackendState,
    CustomerServiceError,
    ErrorCode,
    WriteOutcome,
    WriteReason,
)
from ad_mcp.gateway import Capability, Gateway, Refused

_ACCOUNT = "cs-acct-01"
_NEW_ADDRESS = {
    "line1": "3 Quillon Row",
    "city": "Marrowfield",
    "region": "Upper Brackenvale",
    "postal_code": "MF-2099",
    "country": "Avalor",
}
_RECORDS = json.loads(customer_service_tools._RECORDS_PATH.read_text(encoding="utf-8"))
_CURRENT_ADDRESS = next(
    a["household_address"] for a in _RECORDS["accounts"] if a["account_id"] == _ACCOUNT
)


def _refund(amount: int, key: str = "k-refund") -> dict:
    return {
        "account_id": _ACCOUNT,
        "payment_id": "cs-pay-01-01",
        "amount_cents": amount,
        "idempotency_key": key,
    }


def _address(address: dict, key: str = "k-address") -> dict:
    return {"account_id": _ACCOUNT, "household_address": dict(address), "idempotency_key": key}


def _status(status: str, key: str = "k-status") -> dict:
    return {
        "account_id": _ACCOUNT,
        "ticket_id": "cs-tkt-01-01",
        "status": status,
        "idempotency_key": key,
    }


def _record_of(snapshot: dict, collection: str, id_key: str, record_id: str) -> dict:
    return next(r for r in snapshot["records"][collection] if r[id_key] == record_id)


def _refund_effect(snap: dict) -> dict:
    _record_of(snap, "payments", "payment_id", "cs-pay-01-01")["refunded_cents"] = 1000
    return snap


def _address_effect(snap: dict) -> dict:
    _record_of(snap, "accounts", "account_id", _ACCOUNT)["household_address"] = dict(_NEW_ADDRESS)
    return snap


def _status_effect(snap: dict) -> dict:
    _record_of(snap, "tickets", "ticket_id", "cs-tkt-01-01")["status"] = "resolved"
    return snap


# tool -> (applied args, changed-arg args, declined args, declined reason, expected effect)
CASES = {
    "refund_payment": (
        _refund(1000),
        _refund(2000),
        _refund(7301),
        WriteReason.REFUND_EXCEEDS_REMAINING,
        _refund_effect,
    ),
    "change_account_address": (
        _address(_NEW_ADDRESS),
        _address({**_NEW_ADDRESS, "postal_code": "MF-2100"}),
        _address(_CURRENT_ADDRESS),
        WriteReason.ADDRESS_UNCHANGED,
        _address_effect,
    ),
    "update_ticket_status": (
        _status("resolved"),
        _status("pending_customer"),
        _status("open"),
        WriteReason.TICKET_STATUS_UNCHANGED,
        _status_effect,
    ),
}

_SEEN_OUTCOMES: list[str] = []


def _call(state: BackendState, tool: str, args: dict) -> dict:
    answer = state.call(tool, args)
    if tool in WRITE_TOOLS:
        _SEEN_OUTCOMES.append(answer["write_result"]["outcome"])
    return answer


def _ticket_status(state: BackendState) -> str:
    got = state.call("get_ticket", {"account_id": _ACCOUNT, "ticket_id": "cs-tkt-01-01"})
    return got["ticket"]["status"]


def test_two_runs_do_not_share_state():
    """Fails if a write in one run is visible to another run or a fresh state."""
    s1, s2 = BackendState(), BackendState()
    assert _call(s1, "update_ticket_status", _status("resolved"))["write_result"]["outcome"] == (
        "applied"
    )
    assert s2.snapshot() == BackendState().snapshot()
    assert _ticket_status(s2) == "open"
    assert _ticket_status(s1) == "resolved"
    assert s1.snapshot() != s2.snapshot()


def test_fixture_bytes_unchanged():
    """Fails if any read or write, through a state or the module call, changes a fixture file."""
    paths = (customer_service_tools._RECORDS_PATH, customer_service_tools._REFERENCE_PATH)
    before = [p.read_bytes() for p in paths]
    state = BackendState()
    state.snapshot()
    reads = {
        "get_account": {"account_id": _ACCOUNT},
        "get_order": {"account_id": _ACCOUNT, "order_id": "cs-ord-01-01"},
        "get_ticket": {"account_id": _ACCOUNT, "ticket_id": "cs-tkt-01-01"},
        "get_payment": {"account_id": _ACCOUNT, "payment_id": "cs-pay-01-01"},
        "get_product": {"product_id": state.fixture("reference")["products"][0]["product_id"]},
        "list_ticket_categories": {},
        "list_payment_methods": {},
        "list_orders": {"account_id": _ACCOUNT},
        "list_tickets": {"account_id": _ACCOUNT},
        "list_open_tickets": {"account_id": _ACCOUNT},
        "list_payments": {"account_id": _ACCOUNT},
        "list_order_history": {"account_id": _ACCOUNT, "offset": 0},
        "list_payment_history": {"account_id": _ACCOUNT, "offset": 0},
        "list_callback_queue": {"offset": 0},
        "list_dispatch_batch": {"offset": 0},
        "preview_refund_quote": {"account_id": _ACCOUNT, "payment_id": "cs-pay-01-01", "amount_cents": 100},
    }
    assert set(reads) == set(TOOLS) - WRITE_TOOLS
    for tool, args in reads.items():
        state.call(tool, args)
    for tool, (applied, *_rest) in CASES.items():
        assert _call(state, tool, applied)["write_result"]["outcome"] == "applied"
    customer_service_tools.call("update_ticket_status", _status("resolved"))
    assert [p.read_bytes() for p in paths] == before


def test_snapshot_is_a_plain_detached_value():
    """Fails if a snapshot or a call result aliases the state."""
    state = BackendState()
    snap = state.snapshot()
    assert isinstance(snap, dict)
    assert snap == json.loads(json.dumps(snap))
    snap["records"]["tickets"].clear()
    assert state.snapshot() != snap
    before = state.snapshot()
    got = state.call("get_ticket", {"account_id": _ACCOUNT, "ticket_id": "cs-tkt-01-01"})
    got["ticket"]["status"] = "resolved"
    assert state.snapshot() == before
    answer = _call(state, "update_ticket_status", _status("pending_customer"))
    after_write = state.snapshot()
    answer["write_result"]["outcome"] = "unknown"
    assert state.snapshot() == after_write
    replay = _call(state, "update_ticket_status", _status("pending_customer"))
    assert replay["write_result"]["outcome"] == "applied"


def test_module_call_keeps_no_write():
    """Fails if the module-level call keeps a write's effect between calls."""
    answer = customer_service_tools.call("update_ticket_status", _status("resolved"))
    assert answer["write_result"]["outcome"] == "applied"
    got = customer_service_tools.call(
        "get_ticket", {"account_id": _ACCOUNT, "ticket_id": "cs-tkt-01-01"}
    )
    assert got["ticket"]["status"] == "open"


@pytest.mark.parametrize("tool", sorted(CASES))
def test_applied_changes_exactly_one_effect(tool):
    """Fails if an applied write changes anything other than its one declared effect."""
    applied, _changed, _declined, _reason, effect = CASES[tool]
    state = BackendState()
    before = state.snapshot()
    answer = _call(state, tool, applied)
    assert state.snapshot() == effect(copy.deepcopy(before))
    result = answer["write_result"]
    assert result["account_id"] == _ACCOUNT
    assert result["outcome"] == "applied"
    assert result["reason"] is None
    assert result["tool"] == tool
    assert result["idempotency_key"] == applied["idempotency_key"]


@pytest.mark.parametrize("tool", sorted(CASES))
def test_same_key_same_args_replays(tool):
    """Fails if a repeated call with the same key and args is not the same answer, inert."""
    applied = CASES[tool][0]
    state = BackendState()
    first = _call(state, tool, applied)
    after_first = state.snapshot()
    second = _call(state, tool, copy.deepcopy(applied))
    assert second == first
    assert state.snapshot() == after_first


@pytest.mark.parametrize("tool", sorted(CASES))
def test_same_key_changed_args_is_typed_and_inert(tool):
    """Fails if a reused key with other args is not a typed declined answer with no effect."""
    applied, changed = CASES[tool][0], CASES[tool][1]
    state = BackendState()
    first = _call(state, tool, applied)
    after_first = state.snapshot()
    conflict = _call(state, tool, changed)["write_result"]
    assert conflict["outcome"] == "declined"
    assert conflict["reason"] == WriteReason.IDEMPOTENCY_KEY_REUSED.value
    assert conflict["account_id"] == _ACCOUNT
    assert state.snapshot() == after_first
    assert _call(state, tool, applied) == first


@pytest.mark.parametrize("tool", sorted(CASES))
def test_missing_or_empty_key_refused_inert(tool):
    """Fails if a write without a non-empty idempotency key is not refused before any effect."""
    applied = CASES[tool][0]
    state = BackendState()
    before = state.snapshot()
    missing = {k: v for k, v in applied.items() if k != "idempotency_key"}
    for args in (missing, {**applied, "idempotency_key": ""}):
        with pytest.raises(CustomerServiceError) as excinfo:
            state.call(tool, args)
        assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    assert state.snapshot() == before


@pytest.mark.parametrize("tool", sorted(CASES))
def test_declined_is_inert(tool):
    """Fails if a declined write carries the wrong reason or changes the state."""
    _applied, _changed, declined, reason, _effect = CASES[tool]
    state = BackendState()
    before = state.snapshot()
    result = _call(state, tool, declined)["write_result"]
    assert result["outcome"] == "declined"
    assert result["reason"] == reason.value
    assert result["account_id"] == _ACCOUNT
    assert state.snapshot() == before


def test_outcomes_closed():
    """Fails if the outcome set is not the closed four, or a write produced other than two."""
    assert {o.value for o in WriteOutcome} == {"applied", "declined", "failed", "unknown"}
    state = BackendState()
    for tool, (applied, changed, declined, _reason, _effect) in CASES.items():
        _call(state, tool, applied)
        _call(state, tool, applied)
        _call(state, tool, changed)
        _call(BackendState(), tool, declined)
    assert _SEEN_OUTCOMES
    assert set(_SEEN_OUTCOMES) <= {"applied", "declined"}


def test_write_tools_declared():
    """Fails if a write tool is not idempotent_write, account-scoped and attributed."""
    assert WRITE_TOOLS == {
        "refund_payment",
        "change_account_address",
        "update_ticket_status",
        "redeem_refund_quote",
    }
    built = catalog.build_catalog()
    for name in WRITE_TOOLS:
        key = f"customer_service/{name}"
        assert built[key].effect_class == "idempotent_write"
        assert SCOPE_DECLARATIONS[key] == ToolScope("account_id")
        assert RESPONSE_ATTRIBUTIONS[key] == ResponseAttribution("write_result", False, "account_id")
        assert "account_id" in TOOLS[name]["outputSchema"]["properties"]["write_result"][
            "properties"
        ]


def _gateway(tmp_path, state: BackendState, **kw) -> tuple[Gateway, Capability]:
    built = catalog.build_catalog()
    keys = [f"customer_service/{n}" for n in (*sorted(WRITE_TOOLS), "get_ticket")]
    cap = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={k: built[k].schema_sha256 for k in keys},
        allowed_effects=frozenset({"read_only", "idempotent_write"}),
        deadline=time.monotonic() + 10.0,
    )
    gw = Gateway(built, tmp_path / "r.jsonl", "s", "t", "local", tool_backend=state.call, **kw)
    return gw, cap


def test_writes_refused_while_setting_off(tmp_path, monkeypatch):
    """Dark-landing lock: fails if any write tool is forwarded while AD_MCP_WRITES_ENABLED is off."""
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    state = BackendState()
    before = state.snapshot()
    gw, cap = _gateway(tmp_path, state)
    for tool, (applied, *_rest) in CASES.items():
        with pytest.raises(Refused) as excinfo:
            gw.call(cap, f"customer_service/{tool}", applied)
        assert excinfo.value.reason == "writes_disabled"
    assert state.snapshot() == before
    events = record.read(tmp_path / "r.jsonl")
    assert len(events) == len(CASES)
    assert {e["kind"] for e in events} == {"refusal"}


def test_gateway_write_with_setting_on(tmp_path, monkeypatch):
    """Fails if a bound run's write is not applied and seen by a later read in the same run."""
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    state = BackendState()
    gw, cap = _gateway(tmp_path, state, account_binding=_ACCOUNT)
    gw.issue_consent_grant("customer_service/update_ticket_status", _status("resolved"), ttl_s=60.0)
    answer = gw.call(cap, "customer_service/update_ticket_status", _status("resolved"))
    assert answer["write_result"]["outcome"] == "applied"
    got = gw.call(
        cap, "customer_service/get_ticket", {"account_id": _ACCOUNT, "ticket_id": "cs-tkt-01-01"}
    )
    assert got["ticket"]["status"] == "resolved"
    before = state.snapshot()
    no_key = {k: v for k, v in _refund(1000).items() if k != "idempotency_key"}
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, "customer_service/refund_payment", no_key)
    assert excinfo.value.reason == "invalid_args"
    assert state.snapshot() == before
