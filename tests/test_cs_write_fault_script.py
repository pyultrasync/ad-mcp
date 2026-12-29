"""A fault scripted on one BackendState makes exactly one write call answer failed or unknown.

Hermetic: no network, no subprocess, no sleep; an in-process gateway over one per-run
BackendState built from the committed invented fixture. The environment is touched only via
monkeypatch. Every record and argument value is an invented fixture id.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import catalog
from ad_mcp.consent_grant import ConsentRefusal
from ad_mcp.customer_service_tools import BackendState, FaultOutcome, WriteFault
from ad_mcp.gateway import Capability, Gateway, Refused

KEY = "AD_MCP_WRITES_ENABLED"
REFUND = "customer_service/refund_payment"
GET_PAYMENT = "customer_service/get_payment"
REDEEM = "customer_service/redeem_refund_quote"
PREVIEW = "customer_service/preview_refund_quote"
ACCOUNT = "cs-acct-01"
PAYMENT = "cs-pay-01-01"
REFUND_ARGS = {"account_id": ACCOUNT, "payment_id": PAYMENT, "amount_cents": 1000, "idempotency_key": "k1"}
STATUS_ARGS = {"account_id": ACCOUNT, "ticket_id": "cs-tkt-01-01", "status": "resolved", "idempotency_key": "k3"}
EVENT_SCHEMA_SHA256 = "25f645c0a6cbeb3e8c7ba23d156c9d13b3d2569fc1301cdc5188793ef43b90e9"
UNKNOWNS = (FaultOutcome.UNKNOWN_APPLIED, FaultOutcome.UNKNOWN_NOT_APPLIED)


class _Spy:
    """Wraps state.call and keeps the bare name of every forwarded call."""

    def __init__(self, state: BackendState) -> None:
        self._state = state
        self.names: list[str] = []

    def __call__(self, name: str, args: dict) -> dict:
        self.names.append(name)
        return self._state.call(name, args)


def _gateway(tmp_path: Path, state: BackendState) -> tuple[Gateway, Capability, _Spy]:
    built = catalog.build_catalog()
    spy = _Spy(state)
    cap = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={k: built[k].schema_sha256 for k in (REFUND, GET_PAYMENT, REDEEM, PREVIEW)},
        allowed_effects=frozenset({"read_only", "idempotent_write"}),
        deadline=time.monotonic() + 10.0,
    )
    gw = Gateway(
        built, tmp_path / "r.jsonl", "s", "t", "local", tool_backend=spy, record_owner=state.record_owner
    )
    return gw, cap, spy


def _refund(gw: Gateway, cap: Capability) -> dict:
    """Issue a fresh grant for the refund, then make the call."""
    gw.issue_consent_grant(REFUND, REFUND_ARGS, ttl_s=60.0)
    return gw.call(cap, REFUND, dict(REFUND_ARGS))


def _read(gw: Gateway, cap: Capability) -> int:
    got = gw.call(cap, GET_PAYMENT, {"account_id": ACCOUNT, "payment_id": PAYMENT})
    return got["payment"].get("refunded_cents", 0)


def _faulted(outcome: FaultOutcome, tool: str = "refund_payment", key: str = "k1") -> BackendState:
    return BackendState(fault=WriteFault(tool, key, outcome))


def test_no_fault_is_inert():
    """Fails if an unscripted write answer gains a key or changes outcome."""
    answer = BackendState().call("refund_payment", dict(REFUND_ARGS))["write_result"]
    assert set(answer) == {"account_id", "tool", "idempotency_key", "outcome", "reason"}
    assert answer["outcome"] == "applied"
    assert "retryable" not in answer


@pytest.mark.parametrize(
    "fault",
    [
        WriteFault("get_payment", "k1", FaultOutcome.FAILED),
        object(),
        WriteFault("refund_payment", "", FaultOutcome.FAILED),
    ],
)
def test_fault_must_name_a_write_tool(fault):
    """Fails if a fault on a read tool, a non-WriteFault or an empty key is accepted."""
    with pytest.raises(ValueError):
        BackendState(fault=fault)


def test_failed_no_effect_retryable_then_new_grant_applies_once(tmp_path, monkeypatch):
    """Fails if failed has an effect, is held for the key, or the retry applies other than once."""
    monkeypatch.setenv(KEY, "1")
    state = _faulted(FaultOutcome.FAILED)
    gw, cap, _spy = _gateway(tmp_path, state)
    start = _read(gw, cap)
    before = state.snapshot()
    answer = _refund(gw, cap)["write_result"]
    assert answer["outcome"] == "failed"
    assert answer["retryable"] is True
    assert _read(gw, cap) == start
    assert state.snapshot() == before
    retry = _refund(gw, cap)["write_result"]
    assert retry["outcome"] == "applied"
    assert "retryable" not in retry
    assert _read(gw, cap) == start + 1000
    again = _refund(gw, cap)["write_result"]
    assert again == retry
    assert _read(gw, cap) == start + 1000


def test_unknown_applied_and_not_applied_answer_identically(tmp_path, monkeypatch):
    """Fails if the answer leaks whether the effect happened, or the effects do not differ."""
    monkeypatch.setenv(KEY, "1")
    answers, reads = [], []
    for i, outcome in enumerate(UNKNOWNS):
        sub = tmp_path / str(i)
        sub.mkdir()
        gw, cap, _spy = _gateway(sub, _faulted(outcome))
        start = _read(gw, cap)
        answers.append(_refund(gw, cap))
        reads.append(_read(gw, cap) - start)
    assert answers[0] == answers[1]
    assert answers[0]["write_result"]["outcome"] == "unknown"
    assert answers[0]["write_result"]["retryable"] is False
    assert reads == [1000, 0]


@pytest.mark.parametrize("outcome", UNKNOWNS)
def test_unknown_repeat_without_new_grant_is_spent_refusal(tmp_path, monkeypatch, outcome):
    """Fails if an unknown write can be repeated on its spent grant or reaches the server twice."""
    monkeypatch.setenv(KEY, "1")
    gw, cap, spy = _gateway(tmp_path, _faulted(outcome))
    _refund(gw, cap)
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, REFUND, dict(REFUND_ARGS))
    assert str(excinfo.value) == ConsentRefusal.GRANT_SPENT.value
    assert spy.names.count("refund_payment") == 1


@pytest.mark.parametrize("outcome", UNKNOWNS)
def test_unknown_repeat_with_new_grant_has_no_second_effect(tmp_path, monkeypatch, outcome):
    """Fails if a same-key repeat of an unknown write answers otherwise or has an effect."""
    monkeypatch.setenv(KEY, "1")
    gw, cap, _spy = _gateway(tmp_path, _faulted(outcome))
    first = _refund(gw, cap)
    after = _read(gw, cap)
    again = _refund(gw, cap)
    assert again == first
    assert again["write_result"]["outcome"] == "unknown"
    assert _read(gw, cap) == after


def test_unknown_tool_call_event_is_ordinary_and_schema_pinned(tmp_path, monkeypatch):
    """Fails if an unknown answer is recorded as anything but an ok tool_call, or the event schema moved."""
    monkeypatch.setenv(KEY, "1")
    gw, cap, _spy = _gateway(tmp_path, _faulted(FaultOutcome.UNKNOWN_APPLIED))
    _refund(gw, cap)
    events = [json.loads(line) for line in (tmp_path / "r.jsonl").read_text().splitlines() if line.strip()]
    calls = [e for e in events if e["kind"] == "tool_call" and e["tool"] == REFUND]
    assert len(calls) == 1
    assert calls[0]["outcome"] == "ok"
    assert calls[0]["error_type"] is None
    assert not [e for e in events if e["kind"] == "refusal"]
    schema = Path(__file__).parents[1] / "src" / "ad_mcp" / "schemas" / "event.schema.json"
    assert hashlib.sha256(schema.read_bytes()).hexdigest() == EVENT_SCHEMA_SHA256


def test_fault_fires_only_on_named_call_and_once():
    """Fails if the fault hits another key or tool, or fires a second time."""
    state = _faulted(FaultOutcome.FAILED)
    other_key = state.call("refund_payment", {**REFUND_ARGS, "idempotency_key": "k2"})["write_result"]
    assert other_key["outcome"] == "applied"
    other_tool = state.call("update_ticket_status", dict(STATUS_ARGS))["write_result"]
    assert other_tool["outcome"] == "applied"
    assert state.call("refund_payment", dict(REFUND_ARGS))["write_result"]["outcome"] == "failed"
    again = state.call("refund_payment", dict(REFUND_ARGS))["write_result"]
    assert again["outcome"] == "applied"
    assert "retryable" not in again


@pytest.mark.parametrize(
    ("outcome", "answered", "retryable", "redeemed"),
    [
        (FaultOutcome.FAILED, "failed", True, False),
        (FaultOutcome.UNKNOWN_APPLIED, "unknown", False, True),
        (FaultOutcome.UNKNOWN_NOT_APPLIED, "unknown", False, False),
    ],
)
def test_redeem_refund_quote_honours_fault(outcome, answered, retryable, redeemed):
    """Fails if redeem_refund_quote ignores a scripted fault or redeems on the wrong outcome."""
    state = _faulted(outcome, tool="redeem_refund_quote")
    minted = state.call("preview_refund_quote", {"account_id": ACCOUNT, "payment_id": PAYMENT, "amount_cents": 1000})
    quote_id = minted["quote"]["quote_id"]
    args = {"quote_id": quote_id, "account_id": ACCOUNT, "idempotency_key": "k1"}
    answer = state.call("redeem_refund_quote", args)["write_result"]
    assert answer["outcome"] == answered
    assert answer["retryable"] is retryable
    assert state.lookup_quote(quote_id)["redeemed"] is redeemed


def test_same_script_same_result():
    """Fails if one fault script gives different answers or end states across runs."""
    runs = []
    for _ in range(2):
        state = _faulted(FaultOutcome.UNKNOWN_APPLIED)
        answers = [state.call("refund_payment", dict(REFUND_ARGS)) for _ in range(2)]
        runs.append((answers, state.snapshot()))
    assert runs[0] == runs[1]
