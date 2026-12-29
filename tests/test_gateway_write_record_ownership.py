"""Bound writes are checked against the addressed record's owner before forwarding.

Hermetic: an in-process gateway over a per-run BackendState built from the committed
invented fixture; only test 5 starts an executor child process. The environment is touched
only via monkeypatch. Every record and argument value is an invented fixture id.
"""

from __future__ import annotations

import copy
import time
import uuid

import pytest
from test_customer_service_backend_state import _ACCOUNT, CASES

from ad_mcp import catalog, executor, gateway, record
from ad_mcp.account_scope import (
    SCOPE_DECLARATIONS,
    WRITE_OWNERSHIP,
    AddressedByAccount,
    RecordOwnership,
    ResponseRefusal,
)
from ad_mcp.customer_service_tools import QUOTE_COLLECTION, BackendState
from ad_mcp.gateway import WITHHELD_REASON, Capability, Gateway, Refused, ResponseWithheld

KEY = "AD_MCP_WRITES_ENABLED"
TOOL = "customer_service/refund_payment"
OWN = "cs-pay-01-01"
FOREIGN = "cs-pay-02-01"
MISSING = "cs-pay-99-99"
_WRITE_KEYS = (
    "customer_service/refund_payment",
    "customer_service/change_account_address",
    "customer_service/update_ticket_status",
)


def _args(payment_id: str, key: str) -> dict:
    return {
        "account_id": _ACCOUNT,
        "payment_id": payment_id,
        "amount_cents": 1000,
        "idempotency_key": key,
    }


def _capability(built: dict) -> Capability:
    return Capability(
        str(uuid.uuid4()),
        {k: built[k].schema_sha256 for k in _WRITE_KEYS},
        frozenset({"read_only", "idempotent_write"}),
        time.monotonic() + 10,
    )


class _NaiveBackend:
    """Finds a payment by payment_id only, ignoring account_id, as a careless backend might."""

    def __init__(self, state: BackendState) -> None:
        self.state = state
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, name: str, args: dict) -> dict:
        self.calls.append((name, copy.deepcopy(args)))
        rec = next(
            r
            for r in self.state.fixture("records")["payments"]
            if r["payment_id"] == args["payment_id"]
        )
        rec["refunded_cents"] = rec.get("refunded_cents", 0) + args["amount_cents"]
        return {
            "write_result": {
                "account_id": rec["account_id"],
                "tool": name,
                "idempotency_key": args["idempotency_key"],
                "outcome": "applied",
                "reason": None,
            }
        }


def _bound(tmp_path, name: str, **kw):
    state = BackendState()
    naive = _NaiveBackend(state)
    built = catalog.build_catalog()
    path = tmp_path / f"{name}.jsonl"
    gw = Gateway(
        built,
        path,
        "s",
        "t",
        "local",
        tool_backend=naive,
        account_binding=_ACCOUNT,
        record_owner=state.record_owner,
        **kw,
    )
    return state, naive, gw, _capability(built), path


def _assert_unspent(gw: Gateway, args: dict, issued: str) -> None:
    assert gw._consent_grants.decide(TOOL, args, time.monotonic()).grant_id == issued


def test_every_write_tool_has_an_ownership_declaration():
    """Fails if a write tool lacks a declaration or a declaration names a wrong field."""
    built = catalog.build_catalog()
    assert set(WRITE_OWNERSHIP) == {k for k, e in built.items() if e.effect_class != "read_only"}
    records = BackendState().fixture("records")
    for key, declared in WRITE_OWNERSHIP.items():
        assert isinstance(declared, (RecordOwnership, AddressedByAccount))
        if isinstance(declared, RecordOwnership):
            schema = catalog.tool_definition(key)["inputSchema"]
            assert declared.record_argument in schema["properties"]
            assert declared.record_argument in schema["required"]
            if declared.collection == QUOTE_COLLECTION:
                continue
            for rec in records[declared.collection]:
                assert declared.id_field in rec
                assert isinstance(rec["account_id"], str)
        else:
            assert SCOPE_DECLARATIONS[key].account_argument is not None


def test_bound_undeclared_write_refused_before_forwarding(tmp_path, monkeypatch):
    """Fails if a bound write tool with no ownership declaration is forwarded."""
    monkeypatch.setenv(KEY, "1")
    _state, naive, gw, cap, path = _bound(tmp_path, "undeclared", write_ownerships={})
    args = _args(OWN, "k1")
    issued = gw.issue_consent_grant(TOOL, args, ttl_s=60.0)
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, TOOL, copy.deepcopy(args))
    assert not isinstance(excinfo.value, ResponseWithheld)
    assert excinfo.value.reason == "tool_undeclared"
    assert naive.calls == []
    events = record.read(path)
    assert [(e["kind"], e["error_type"]) for e in events] == [("refusal", "tool_undeclared")]
    _assert_unspent(gw, args, issued)


def test_bound_write_on_foreign_record_refused_before_forwarding(tmp_path, monkeypatch):
    """Fails if a bound write on another account's record reaches the backend."""
    monkeypatch.setenv(KEY, "1")
    state, naive, gw, cap, path = _bound(tmp_path, "foreign")
    assert state.record_owner("payments", "payment_id", FOREIGN) == "cs-acct-02"
    before = state.snapshot()
    args = _args(FOREIGN, "k-f")
    issued = gw.issue_consent_grant(TOOL, args, ttl_s=60.0)
    with pytest.raises(ResponseWithheld) as excinfo:
        gw.call(cap, TOOL, copy.deepcopy(args))
    assert excinfo.value.reason == WITHHELD_REASON
    events = record.read(path)
    assert len(events) == 1
    assert events[0]["kind"] == "refusal"
    assert events[0]["error_type"] == "response_foreign_account"
    assert not any(e["kind"] == "tool_call" for e in events)
    assert naive.calls == []
    assert gw.calls == []
    assert state.snapshot() == before
    _assert_unspent(gw, args, issued)


def test_response_check_alone_comes_too_late(tmp_path, monkeypatch):
    """Fails if the foreign-record test above would pass without the ownership check."""
    monkeypatch.setenv(KEY, "1")
    monkeypatch.setattr(gateway, "pep_record_ownership", lambda *a, **k: gateway.Decision(True))
    state, naive, gw, cap, path = _bound(tmp_path, "too-late")
    before = state.snapshot()
    args = _args(FOREIGN, "k-f")
    gw.issue_consent_grant(TOOL, args, ttl_s=60.0)
    with pytest.raises(ResponseWithheld):
        gw.call(cap, TOOL, copy.deepcopy(args))
    assert len(naive.calls) == 1
    after = state.snapshot()
    assert after != before

    def refunded(snap: dict) -> int:
        rec = next(r for r in snap["records"]["payments"] if r["payment_id"] == FOREIGN)
        return rec.get("refunded_cents", 0)

    assert refunded(after) == refunded(before) + 1000
    events = record.read(path)
    assert [e["kind"] for e in events] == ["tool_call", "refusal"]
    assert events[1]["error_type"] == "response_foreign_account"
    assert events[0]["detail"].get("consent_grant_id")


_CATCH_CODE = """
def run(tools, args):
    try:
        tools.call(args["tool"], args["call_args"])
        return {"outcome": "forwarded", "text": ""}
    except Exception as e:
        return {"outcome": type(e).__name__, "text": str(e)}
"""


def test_bound_missing_record_same_caller_reason_distinct_event(tmp_path, monkeypatch):
    """Fails if a foreign and a missing record differ to the caller or share one event type."""
    monkeypatch.setenv(KEY, "1")
    seen = {}
    for payment_id in (FOREIGN, MISSING):
        state, naive, gw, cap, path = _bound(tmp_path, payment_id)
        if payment_id == MISSING:
            assert state.record_owner("payments", "payment_id", MISSING) is None
        args = _args(payment_id, f"k-{payment_id}")
        gw.issue_consent_grant(TOOL, args, ttl_s=60.0)
        with pytest.raises(ResponseWithheld) as excinfo:
            gw.call(cap, TOOL, copy.deepcopy(args))
        assert excinfo.value.reason == WITHHELD_REASON
        result = executor.run(
            _CATCH_CODE,
            "run",
            {"tool": TOOL, "call_args": args},
            lambda n, a, gw=gw, cap=cap: gw.call(cap, n, a),
            timeout_s=10.0,
        )
        assert result.outcome == "ok"
        types = [e["error_type"] for e in record.read(path) if e["kind"] == "refusal"]
        assert len(set(types)) == 1
        seen[payment_id] = (result.value, result.tool_refusal_reason, types[0])
        assert naive.calls == []
    assert seen[FOREIGN][:2] == seen[MISSING][:2]
    assert seen[FOREIGN][1] == WITHHELD_REASON
    assert seen[FOREIGN][2] == "response_foreign_account"
    assert seen[MISSING][2] == "response_unattributable"


@pytest.mark.parametrize("tool", sorted(CASES))
def test_bound_write_on_own_record_forwarded_once_without_prior_read(
    tmp_path, monkeypatch, tool
):
    """Fails if an own-record bound write is refused, or the ownership lookup is counted."""
    monkeypatch.setenv(KEY, "1")
    state = BackendState()
    spy: list[tuple[str, dict]] = []

    def backend(name: str, args: dict) -> dict:
        spy.append((name, copy.deepcopy(args)))
        return state.call(name, args)

    built = catalog.build_catalog()
    path = tmp_path / "own.jsonl"
    gw = Gateway(
        built,
        path,
        "s",
        "t",
        "local",
        max_calls_per_execution=1,
        tool_backend=backend,
        account_binding=_ACCOUNT,
    )
    name = f"customer_service/{tool}"
    args = copy.deepcopy(CASES[tool][0])
    gw.issue_consent_grant(name, args, ttl_s=60.0)
    answer = gw.call(_capability(built), name, args)
    assert answer["write_result"]["outcome"] == "applied"
    assert answer["write_result"]["account_id"] == _ACCOUNT
    assert len(spy) == 1
    events = record.read(path)
    assert [(e["kind"], e["outcome"]) for e in events] == [("tool_call", "ok")]
    assert events[0]["detail"].get("consent_grant_id")


def test_unbound_write_unchanged_regression_lock(tmp_path, monkeypatch):
    """Fails if an unbound write reaches the ownership check or its lookup."""
    monkeypatch.setenv(KEY, "1")

    def boom(*_a, **_k):
        raise AssertionError("ownership check reached on an unbound run")

    monkeypatch.setattr(gateway, "pep_record_ownership", boom)
    state = BackendState()
    naive = _NaiveBackend(state)
    built = catalog.build_catalog()
    path = tmp_path / "unbound.jsonl"
    gw = Gateway(built, path, "s", "t", "local", tool_backend=naive, record_owner=boom)
    args = _args(FOREIGN, "k-u")
    gw.issue_consent_grant(TOOL, args, ttl_s=60.0)
    answer = gw.call(_capability(built), TOOL, copy.deepcopy(args))
    assert answer["write_result"]["account_id"] == "cs-acct-02"
    assert len(naive.calls) == 1
    assert [e["kind"] for e in record.read(path)] == ["tool_call"]


def test_response_refusal_members_unchanged():
    """Fails if the ownership check widened the response refusal vocabulary."""
    assert len(ResponseRefusal) == 2
