"""redeem_refund_quote applies exactly a minted quote's stored terms, once.

Hermetic: no network, no subprocess, no sleep; an in-process gateway over one per-run
BackendState built from the committed invented fixture, on a fake clock. The environment
is touched only via monkeypatch. Every record and argument value is an invented fixture id.
"""

from __future__ import annotations

import time
import uuid

import pytest
from test_customer_service_backend_state import _ACCOUNT

from ad_mcp import catalog, record
from ad_mcp.account_scope import WRITE_OWNERSHIP, RecordOwnership
from ad_mcp.consent_grant import ConsentRefusal
from ad_mcp.customer_service_tools import (
    QUOTE_COLLECTION,
    TOOLS,
    WRITE_TOOLS,
    BackendState,
    CustomerServiceError,
    ErrorCode,
    WriteReason,
)
from ad_mcp.gateway import Capability, Gateway, Refused, ResponseWithheld

KEY = "AD_MCP_WRITES_ENABLED"
REDEEM = "customer_service/redeem_refund_quote"
PREVIEW = "customer_service/preview_refund_quote"
GET_PAYMENT = "customer_service/get_payment"
OWN_PAYMENT = "cs-pay-01-01"
FOREIGN_PAYMENT = "cs-pay-02-01"


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Spy:
    """Wraps state.call and keeps the bare name of every forwarded call."""

    def __init__(self, state: BackendState) -> None:
        self._state = state
        self.names: list[str] = []

    def __call__(self, name: str, args: dict) -> dict:
        self.names.append(name)
        return self._state.call(name, args)


def _state() -> tuple[BackendState, FakeClock]:
    clock = FakeClock()
    return BackendState(clock=clock, quote_ttl_s=300.0), clock


def _gateway(tmp_path, state: BackendState, **kw) -> tuple[Gateway, Capability, _Spy]:
    built = catalog.build_catalog()
    spy = _Spy(state)
    cap = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={k: built[k].schema_sha256 for k in (REDEEM, PREVIEW, GET_PAYMENT)},
        allowed_effects=frozenset({"read_only", "idempotent_write"}),
        deadline=time.monotonic() + 10.0,
    )
    gw = Gateway(
        built,
        tmp_path / "r.jsonl",
        "s",
        "t",
        "local",
        tool_backend=spy,
        record_owner=state.record_owner,
        **kw,
    )
    return gw, cap, spy


def _mint(state: BackendState, account_id: str = _ACCOUNT, payment_id: str = OWN_PAYMENT) -> str:
    args = {"account_id": account_id, "payment_id": payment_id, "amount_cents": 1000}
    return state.call("preview_refund_quote", args)["quote"]["quote_id"]


def _redeem(quote_id: str, key: str = "k1", account_id: str = _ACCOUNT) -> dict:
    return {"quote_id": quote_id, "account_id": account_id, "idempotency_key": key}


def _refunded(state: BackendState, payment_id: str = OWN_PAYMENT) -> int:
    rec = next(r for r in state.fixture("records")["payments"] if r["payment_id"] == payment_id)
    return rec.get("refunded_cents", 0)


def _assert_unchanged(state: BackendState, before: dict, *quote_ids: str) -> None:
    assert state.snapshot() == before
    for quote_id in quote_ids:
        assert state.lookup_quote(quote_id)["redeemed"] is False


def test_redeem_schema_declares_only_quote_account_key():
    """Fails if redeem accepts terms, is not a closed schema, or is not an idempotent write."""
    schema = TOOLS["redeem_refund_quote"]["inputSchema"]
    expected = {"quote_id", "account_id", "idempotency_key"}
    assert set(schema["properties"]) == expected
    assert set(schema["required"]) == expected
    assert schema["additionalProperties"] is False
    for name in ("terms", "amount_cents", "payment_id"):
        assert name not in schema["properties"]
    assert catalog.build_catalog()[REDEEM].effect_class == "idempotent_write"
    assert 4 <= len(WRITE_TOOLS) <= 6


def test_redeem_with_extra_terms_refused(tmp_path, monkeypatch):
    """Fails if caller-supplied terms reach the backend or are accepted by the state."""
    monkeypatch.setenv(KEY, "1")
    state, _clock = _state()
    quote_id = _mint(state)
    before = state.snapshot()
    gw, cap, spy = _gateway(tmp_path, state)
    args = {**_redeem(quote_id), "amount_cents": 5000}
    gw.issue_consent_grant(REDEEM, args, ttl_s=60.0)
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, REDEEM, args)
    assert excinfo.value.reason == "invalid_args"
    assert "redeem_refund_quote" not in spy.names
    _assert_unchanged(state, before, quote_id)
    with pytest.raises(CustomerServiceError) as raised:
        state.call("redeem_refund_quote", {**_redeem(quote_id), "amount_cents": 5000})
    assert raised.value.code is ErrorCode.INVALID_ARGUMENT
    _assert_unchanged(state, before, quote_id)


def test_preview_then_redeem_applies_terms_once(tmp_path, monkeypatch):
    """Fails if a redeem applies other than the quoted amount, or applies it twice."""
    monkeypatch.setenv(KEY, "1")
    state, _clock = _state()
    gw, cap, _spy = _gateway(tmp_path, state)
    quote = gw.call(
        cap, PREVIEW, {"account_id": _ACCOUNT, "payment_id": OWN_PAYMENT, "amount_cents": 1000}
    )["quote"]
    pay_args = {"account_id": _ACCOUNT, "payment_id": OWN_PAYMENT}
    start = gw.call(cap, GET_PAYMENT, pay_args)["payment"].get("refunded_cents", 0)
    args = _redeem(quote["quote_id"], "k-first")
    gw.issue_consent_grant(REDEEM, args, ttl_s=60.0)
    first = gw.call(cap, REDEEM, dict(args))
    assert first["write_result"]["outcome"] == "applied"
    assert first["write_result"]["reason"] is None
    after = gw.call(cap, GET_PAYMENT, pay_args)["payment"].get("refunded_cents", 0)
    assert after == start + 1000
    assert state.lookup_quote(quote["quote_id"])["redeemed"] is True

    gw.issue_consent_grant(REDEEM, args, ttl_s=60.0)
    assert gw.call(cap, REDEEM, dict(args)) == first
    assert gw.call(cap, GET_PAYMENT, pay_args)["payment"].get("refunded_cents", 0) == after

    fresh = _redeem(quote["quote_id"], "k-second")
    gw.issue_consent_grant(REDEEM, fresh, ttl_s=60.0)
    second = gw.call(cap, REDEEM, dict(fresh))["write_result"]
    assert second["outcome"] == "declined"
    assert second["reason"] == WriteReason.QUOTE_ALREADY_REDEEMED.value
    assert gw.call(cap, GET_PAYMENT, pay_args)["payment"].get("refunded_cents", 0) == after


def test_redeem_after_expiry_declined():
    """Fails if a quote past its expiry on the state's clock is applied."""
    state, clock = _state()
    quote_id = _mint(state)
    before = state.snapshot()
    clock.now += 301
    result = state.call("redeem_refund_quote", _redeem(quote_id))["write_result"]
    assert result["outcome"] == "declined"
    assert result["reason"] == WriteReason.QUOTE_EXPIRED.value
    _assert_unchanged(state, before, quote_id)


def test_redeem_unknown_quote_declined():
    """Fails if an unknown quote, or one minted for another account, is applied."""
    state, _clock = _state()
    before = state.snapshot()
    result = state.call("redeem_refund_quote", _redeem("cs-quote-9999"))["write_result"]
    assert result["outcome"] == "declined"
    assert result["reason"] == WriteReason.QUOTE_NOT_FOUND.value
    assert state.snapshot() == before
    foreign_account = state.record_owner("payments", "payment_id", FOREIGN_PAYMENT)
    assert foreign_account is not None and foreign_account != _ACCOUNT
    foreign = _mint(state, foreign_account, FOREIGN_PAYMENT)
    result = state.call("redeem_refund_quote", _redeem(foreign, "k2"))["write_result"]
    assert result["outcome"] == "declined"
    assert result["reason"] == WriteReason.QUOTE_NOT_FOUND.value
    _assert_unchanged(state, before, foreign)


def test_redeem_already_redeemed_declined():
    """Fails if a redeemed quote is applied again under a new idempotency key."""
    state, _clock = _state()
    quote_id = _mint(state)
    first = state.call("redeem_refund_quote", _redeem(quote_id, "k1"))["write_result"]
    assert first["outcome"] == "applied"
    after_first = state.snapshot()
    result = state.call("redeem_refund_quote", _redeem(quote_id, "k2"))["write_result"]
    assert result["outcome"] == "declined"
    assert result["reason"] == WriteReason.QUOTE_ALREADY_REDEEMED.value
    assert state.snapshot() == after_first


def test_bound_redeem_of_foreign_quote_withheld(tmp_path, monkeypatch):
    """Fails if a bound run reaches the backend with another account's quote."""
    monkeypatch.setenv(KEY, "1")
    state, _clock = _state()
    foreign_account = state.record_owner("payments", "payment_id", FOREIGN_PAYMENT)
    foreign = _mint(state, foreign_account, FOREIGN_PAYMENT)
    before = state.snapshot()
    gw, cap, spy = _gateway(tmp_path, state, account_binding=_ACCOUNT)
    args = {"quote_id": foreign, "account_id": _ACCOUNT, "idempotency_key": "k"}
    gw.issue_consent_grant(REDEEM, args, ttl_s=60.0)
    with pytest.raises(ResponseWithheld):
        gw.call(cap, REDEEM, dict(args))
    refusals = [e for e in record.read(tmp_path / "r.jsonl") if e["kind"] == "refusal"]
    assert refusals[-1]["error_type"] == "response_foreign_account"
    assert "redeem_refund_quote" not in spy.names
    _assert_unchanged(state, before, foreign)

    own = _mint(state)
    own_args = _redeem(own, "k-own")
    gw.issue_consent_grant(REDEEM, own_args, ttl_s=60.0)
    applied = gw.call(cap, REDEEM, dict(own_args))["write_result"]
    assert applied["outcome"] == "applied"
    assert applied["account_id"] == _ACCOUNT


def test_writes_off_refuses_redeem_preview_still_quotes(tmp_path, monkeypatch):
    """Dark-landing lock: fails if redeem is forwarded while AD_MCP_WRITES_ENABLED is off."""
    monkeypatch.delenv(KEY, raising=False)
    state, _clock = _state()
    gw, cap, spy = _gateway(tmp_path, state)
    preview = gw.call(
        cap, PREVIEW, {"account_id": _ACCOUNT, "payment_id": OWN_PAYMENT, "amount_cents": 1000}
    )
    assert isinstance(preview, dict) and "quote" in preview
    quote_id = preview["quote"]["quote_id"]
    before = state.snapshot()
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, REDEEM, _redeem(quote_id))
    assert excinfo.value.reason == "writes_disabled"
    assert "redeem_refund_quote" not in spy.names
    _assert_unchanged(state, before, quote_id)


def test_grant_needs_minted_quote(tmp_path):
    """Fails if a redeem grant is issued for a quote the gateway's state never minted."""
    state, _clock = _state()
    gw, _cap, _spy = _gateway(tmp_path, state)
    unknown = _redeem("cs-quote-9999")
    no_quote = {"account_id": _ACCOUNT, "idempotency_key": "k1"}
    for args in (unknown, no_quote):
        with pytest.raises(ValueError):
            gw.issue_consent_grant(REDEEM, args, ttl_s=60.0)
        decided = gw._consent_grants.decide(REDEEM, args, time.monotonic())
        assert decided.refusal is ConsentRefusal.GRANT_MISSING

    other_state, _other_clock = _state()
    minted_elsewhere = _mint(other_state)
    default_gw = Gateway(catalog.build_catalog(), tmp_path / "d.jsonl", "s", "t", "local")
    args = _redeem(minted_elsewhere)
    with pytest.raises(ValueError):
        default_gw.issue_consent_grant(REDEEM, args, ttl_s=60.0)
    decided = default_gw._consent_grants.decide(REDEEM, args, time.monotonic())
    assert decided.refusal is ConsentRefusal.GRANT_MISSING


def test_redeem_without_bound_grant_refused(tmp_path, monkeypatch):
    """Fails if a redeem is forwarded with no grant, or with a grant for another quote."""
    monkeypatch.setenv(KEY, "1")
    state, _clock = _state()
    quote_a = _mint(state)
    quote_b = _mint(state)
    before = state.snapshot()
    gw, cap, spy = _gateway(tmp_path, state)
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, REDEEM, _redeem(quote_a))
    assert excinfo.value.reason == ConsentRefusal.GRANT_MISSING.value
    gw.issue_consent_grant(REDEEM, _redeem(quote_a), ttl_s=60.0)
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, REDEEM, _redeem(quote_b))
    assert excinfo.value.reason == ConsentRefusal.GRANT_MISMATCH.value
    _assert_unchanged(state, before, quote_a, quote_b)
    assert "redeem_refund_quote" not in spy.names


def test_record_owner_reads_quote_store():
    """Fails if record_owner does not name a quote's minting account, or the declaration drifts."""
    state, _clock = _state()
    quote_id = _mint(state)
    assert state.record_owner(QUOTE_COLLECTION, "quote_id", quote_id) == _ACCOUNT
    assert state.record_owner(QUOTE_COLLECTION, "quote_id", "cs-quote-9999") is None
    assert WRITE_OWNERSHIP[REDEEM] == RecordOwnership("quote_id", QUOTE_COLLECTION, "quote_id")
