"""Gateway-level lock of the customer_service write tools' write-gate contract.

Each run feeds one per-run ``BackendState`` to an in-process ``Gateway`` through its
``tool_backend`` seam. The environment is touched only via monkeypatch. Hermetic: no
network, no subprocess, no executor; every record and argument value is invented.
"""

from __future__ import annotations

import copy
import hashlib
import time
import uuid

import pytest
from test_customer_service_backend_state import _ACCOUNT, CASES

from ad_mcp import catalog, customer_service_tools, record
from ad_mcp.customer_service_tools import WRITE_TOOLS, BackendState, WriteReason
from ad_mcp.gateway import Capability, Gateway, Refused, WriteRefusal

KEY = "AD_MCP_WRITES_ENABLED"

# tool -> (read tool, read args, predicate true once the applied write is visible)
_READS = {
    "refund_payment": (
        "customer_service/get_payment",
        {"account_id": _ACCOUNT, "payment_id": "cs-pay-01-01"},
        lambda r: r["payment"].get("refunded_cents") == 1000,
    ),
    "change_account_address": (
        "customer_service/get_account",
        {"account_id": _ACCOUNT},
        lambda r: (
            r["account"]["household_address"]
            == CASES["change_account_address"][0]["household_address"]
        ),
    ),
    "update_ticket_status": (
        "customer_service/get_ticket",
        {"account_id": _ACCOUNT, "ticket_id": "cs-tkt-01-01"},
        lambda r: r["ticket"]["status"] == "resolved",
    ),
}

_TOOLS = pytest.mark.parametrize("tool", sorted(CASES))
_BINDINGS = pytest.mark.parametrize("binding", [None, _ACCOUNT], ids=["unbound", "bound"])


def _capability(built: dict) -> Capability:
    names = (*sorted(WRITE_TOOLS), "get_payment", "get_account", "get_ticket")
    keys = [f"customer_service/{n}" for n in names]
    return Capability(
        str(uuid.uuid4()),
        {k: built[k].schema_sha256 for k in keys},
        frozenset({"read_only", "idempotent_write"}),
        time.monotonic() + 10,
    )


def _run(tmp_path, name: str, binding: str | None):
    state = BackendState()
    spy: list[tuple[str, dict]] = []

    def backend(tool: str, args: dict) -> dict:
        spy.append((tool, copy.deepcopy(args)))
        return state.call(tool, args)

    built = catalog.build_catalog()
    record_path = tmp_path / f"{name}.jsonl"
    gw = Gateway(
        built, record_path, "s", "t", "local", tool_backend=backend, account_binding=binding
    )
    return state, spy, gw, _capability(built), record_path


def _granted(gw, name, args):
    gw.issue_consent_grant(name, args, ttl_s=60.0)
    return args


@_TOOLS
@_BINDINGS
def test_write_refused_while_off(tmp_path, monkeypatch, tool, binding):
    """Fails if a write tool reaches the backend while AD_MCP_WRITES_ENABLED is off."""
    monkeypatch.delenv(KEY, raising=False)
    state, spy, gw, cap, path = _run(tmp_path, "off", binding)
    before = state.snapshot()
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, f"customer_service/{tool}", copy.deepcopy(CASES[tool][0]))
    assert excinfo.value.reason == WriteRefusal.WRITES_DISABLED.value
    assert excinfo.value.reason == "writes_disabled"
    assert spy == []
    assert gw.calls == []
    assert state.snapshot() == before
    events = record.read(path)
    assert len(events) == 1
    assert events[0]["kind"] == "refusal"
    assert events[0]["error_type"] == "writes_disabled"
    assert events[0]["detail"]["tool"] == f"customer_service/{tool}"


@_TOOLS
@_BINDINGS
def test_write_applied_once_when_on(tmp_path, monkeypatch, tool, binding):
    """Fails if an enabled write is not applied once and seen by a later read in the run."""
    monkeypatch.setenv(KEY, "1")
    state, spy, gw, cap, path = _run(tmp_path, "on", binding)
    before = state.snapshot()
    name = f"customer_service/{tool}"
    answer = gw.call(cap, name, _granted(gw, name, copy.deepcopy(CASES[tool][0])))
    result = answer["write_result"]
    assert result["outcome"] == "applied"
    assert result["reason"] is None
    assert result["account_id"] == _ACCOUNT
    assert state.snapshot() == CASES[tool][4](copy.deepcopy(before))
    read_tool, read_args, seen = _READS[tool]
    assert seen(gw.call(cap, read_tool, copy.deepcopy(read_args)))
    assert len(spy) == 2
    events = record.read(path)
    assert [(e["kind"], e["outcome"]) for e in events] == [("tool_call", "ok"), ("tool_call", "ok")]


@_TOOLS
@_BINDINGS
def test_replay_same_key_same_args(tmp_path, monkeypatch, tool, binding):
    """Fails if replaying the same key and arguments changes state or the answer."""
    monkeypatch.setenv(KEY, "1")
    state, _spy, gw, cap, _path = _run(tmp_path, "replay", binding)
    before = state.snapshot()
    name = f"customer_service/{tool}"
    first = gw.call(cap, name, _granted(gw, name, copy.deepcopy(CASES[tool][0])))
    after = state.snapshot()
    second = gw.call(cap, name, _granted(gw, name, copy.deepcopy(CASES[tool][0])))
    assert second == first
    assert state.snapshot() == after
    assert after == CASES[tool][4](copy.deepcopy(before))


@_TOOLS
@_BINDINGS
def test_same_key_changed_args_declined_typed(tmp_path, monkeypatch, tool, binding):
    """Fails if a reused key with changed arguments is not a typed declined write."""
    monkeypatch.setenv(KEY, "1")
    state, _spy, gw, cap, _path = _run(tmp_path, "reuse", binding)
    name = f"customer_service/{tool}"
    gw.call(cap, name, _granted(gw, name, copy.deepcopy(CASES[tool][0])))
    after = state.snapshot()
    result = gw.call(cap, name, _granted(gw, name, copy.deepcopy(CASES[tool][1])))["write_result"]
    assert result["outcome"] == "declined"
    assert result["reason"] == WriteReason.IDEMPOTENCY_KEY_REUSED.value
    assert result["account_id"] == _ACCOUNT
    assert state.snapshot() == after


@_TOOLS
@_BINDINGS
def test_missing_key_refused(tmp_path, monkeypatch, tool, binding):
    """Fails if a write without an idempotency key reaches the backend."""
    monkeypatch.setenv(KEY, "1")
    state, spy, gw, cap, path = _run(tmp_path, "nokey", binding)
    before = state.snapshot()
    args = copy.deepcopy(CASES[tool][0])
    del args["idempotency_key"]
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, f"customer_service/{tool}", args)
    assert excinfo.value.reason == "invalid_args"
    assert spy == []
    assert state.snapshot() == before
    events = record.read(path)
    assert len(events) == 1
    assert events[0]["kind"] == "refusal"
    assert events[0]["error_type"] == "invalid_args"


@_TOOLS
@_BINDINGS
def test_declined_write_inert(tmp_path, monkeypatch, tool, binding):
    """Fails if a declined write changes state or carries the wrong typed reason."""
    monkeypatch.setenv(KEY, "1")
    state, _spy, gw, cap, _path = _run(tmp_path, "declined", binding)
    before = state.snapshot()
    name = f"customer_service/{tool}"
    result = gw.call(cap, name, _granted(gw, name, copy.deepcopy(CASES[tool][2])))
    assert result["write_result"]["outcome"] == "declined"
    assert result["write_result"]["reason"] == CASES[tool][3].value
    assert state.snapshot() == before


def test_two_gateway_runs_isolated_and_fixture_unchanged(tmp_path, monkeypatch):
    """Fails if one run's writes leak into another run or into the fixture files."""
    monkeypatch.setenv(KEY, "1")
    paths = (customer_service_tools._RECORDS_PATH, customer_service_tools._REFERENCE_PATH)
    hashes = [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths]
    _s1, _spy1, gw1, cap1, _p1 = _run(tmp_path, "run1", None)
    state2, _spy2, gw2, cap2, _p2 = _run(tmp_path, "run2", None)
    for tool in sorted(CASES):
        name = f"customer_service/{tool}"
        answer = gw1.call(cap1, name, _granted(gw1, name, copy.deepcopy(CASES[tool][0])))
        assert answer["write_result"]["outcome"] == "applied"
    assert state2.snapshot() == BackendState().snapshot()
    for read_tool, read_args, seen in _READS.values():
        assert not seen(gw2.call(cap2, read_tool, copy.deepcopy(read_args)))
        assert seen(gw1.call(cap1, read_tool, copy.deepcopy(read_args)))
    assert [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths] == hashes
