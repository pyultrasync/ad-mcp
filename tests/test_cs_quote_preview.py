"""The read-only ``preview_refund_quote`` tool and the BackendState quote store.

Hermetic: no subprocess, no network, no sleep; the quote clock is always a FakeClock.
Every record and argument value is invented.
"""

from __future__ import annotations

import inspect
import time
import uuid

import pytest
from test_customer_service_backend_state import _ACCOUNT

from ad_mcp import catalog, record
from ad_mcp.customer_service_tools import (
    QUOTE_TTL_S,
    TOOLS,
    WRITE_TOOLS,
    BackendState,
    CustomerServiceError,
    ErrorCode,
    QuoteLookup,
)
from ad_mcp.gateway import Capability, Gateway, Refused

KEY = "AD_MCP_WRITES_ENABLED"
_TOOL = "preview_refund_quote"
_CATALOG_KEY = f"customer_service/{_TOOL}"


class FakeClock:
    """A clock that returns ``now`` until a test changes it."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _args(amount: object = 500, payment_id: str = "cs-pay-01-01") -> dict:
    return {"account_id": _ACCOUNT, "payment_id": payment_id, "amount_cents": amount}


def _gateway(tmp_path, state: BackendState, **kw) -> tuple[Gateway, Capability]:
    built = catalog.build_catalog()
    cap = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={_CATALOG_KEY: built[_CATALOG_KEY].schema_sha256},
        allowed_effects=frozenset({"read_only"}),
        deadline=float("inf"),
    )
    gw = Gateway(built, tmp_path / "r.jsonl", "s", "t", "local", tool_backend=state.call, **kw)
    return gw, cap


def test_preview_registered_read_only():
    """Fails if the preview is missing, counted as a write tool, or not classed read_only."""
    assert _TOOL in TOOLS
    assert _TOOL not in WRITE_TOOLS
    assert catalog.build_catalog()[_CATALOG_KEY].effect_class == "read_only"


def test_preview_mints_quote_on_fake_clock():
    """Fails if the quote's id, terms or expiry differ from the injected clock and lifetime."""
    state = BackendState(clock=FakeClock(1000.0), quote_ttl_s=300.0)
    assert state.call(_TOOL, _args()) == {
        "quote": {
            "quote_id": "cs-quote-0001",
            "account_id": _ACCOUNT,
            "terms": {"payment_id": "cs-pay-01-01", "amount_cents": 500},
            "expires_at": 1300.0,
            "redeemed": False,
        }
    }
    assert state.call(_TOOL, _args())["quote"]["quote_id"] == "cs-quote-0002"
    default = BackendState(clock=FakeClock(1000.0))
    assert default.call(_TOOL, _args())["quote"]["expires_at"] == 1000.0 + QUOTE_TTL_S


def test_preview_leaves_records_unchanged():
    """Fails if a preview changes any record or reference data in the snapshot."""
    state = BackendState(clock=FakeClock(1000.0))
    before = state.snapshot()
    state.call(_TOOL, _args())
    assert state.snapshot() == before


def test_quote_store_lookup():
    """Fails if lookup does not return a detached copy, or raises for an unknown id."""
    state = BackendState(clock=FakeClock(1000.0))
    minted = state.call(_TOOL, _args())["quote"]
    found = state.lookup_quote(minted["quote_id"])
    assert found == minted
    assert found["redeemed"] is False
    found["redeemed"] = True
    found["terms"]["amount_cents"] = 1
    assert state.lookup_quote(minted["quote_id"]) == minted
    assert state.lookup_quote("cs-quote-9999") is QuoteLookup.NOT_FOUND


def test_preview_invalid_terms_store_nothing():
    """Fails if an invalid amount or a foreign payment raises the wrong code or stores a quote."""
    state = BackendState(clock=FakeClock(1000.0))
    for bad in (0, "5"):
        with pytest.raises(CustomerServiceError) as excinfo:
            state.call(_TOOL, _args(amount=bad))
        assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(CustomerServiceError) as excinfo:
        state.call(_TOOL, _args(payment_id="cs-pay-02-01"))
    assert excinfo.value.code is ErrorCode.PAYMENT_NOT_FOUND
    assert state.lookup_quote("cs-quote-0001") is QuoteLookup.NOT_FOUND


@pytest.mark.parametrize("env", [None, "0"])
def test_preview_served_with_writes_off(tmp_path, monkeypatch, env):
    """Fails if the gateway refuses the read-only preview while AD_MCP_WRITES_ENABLED is off."""
    if env is None:
        monkeypatch.delenv(KEY, raising=False)
    else:
        monkeypatch.setenv(KEY, env)
    state = BackendState(clock=FakeClock(1000.0))
    gw, cap = _gateway(tmp_path, state)
    result = gw.call(cap, _CATALOG_KEY, _args())
    assert result["quote"]["quote_id"] == "cs-quote-0001"
    assert state.lookup_quote("cs-quote-0001") == result["quote"]
    events = record.read(tmp_path / "r.jsonl")
    assert "refusal" not in {e["kind"] for e in events}


def test_preview_under_binding(tmp_path, monkeypatch):
    """Fails if a bound run is refused its own preview or served another account's."""
    monkeypatch.delenv(KEY, raising=False)
    own = BackendState(clock=FakeClock(1000.0))
    gw, cap = _gateway(tmp_path, own, account_binding=_ACCOUNT)
    assert gw.call(cap, _CATALOG_KEY, _args())["quote"]["account_id"] == _ACCOUNT

    other = BackendState(clock=FakeClock(1000.0))
    gw, cap = _gateway(tmp_path, other, account_binding="cs-acct-02")
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, _CATALOG_KEY, _args())
    assert excinfo.value.reason == "account_mismatch"
    assert other.lookup_quote("cs-quote-0001") is QuoteLookup.NOT_FOUND


def test_clock_is_keyword_only_real_default():
    """Fails if the quote clock is positional or does not default to the real wall clock."""
    param = inspect.signature(BackendState).parameters["clock"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is time.time
