"""Under an account binding, another account's record and a missing record reach the caller
and the running code identically; only the refusal event keeps the typed reason.

Hermetic: in-process fakes and the local child-process executor only, no network.
"""

import json
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import catalog, executor, gateway, record
from ad_mcp.account_scope import ResponseRefusal
from ad_mcp.gateway import Capability, Gateway, Refused

BINDING = "c-001"
TOOL = "ledger/get_customer"
ARGS = {"customer_id": "c-001"}
FOREIGN = {
    "customer": {"customer_id": "c-002", "name": "Foreign Co", "email": "foreign@example.invalid"}
}


def _missing_error() -> LookupError:
    """A fresh error of the shape a tool raises for a record that does not exist."""
    return LookupError("unknown customer_id: c-001")


class _Backend:
    """Answers every call with a fixed response, or raises a fixed error."""

    def __init__(self, response=None, raises: Exception | None = None) -> None:
        self._response = response
        self._raises = raises

    def __call__(self, name, args):
        if self._raises is not None:
            raise self._raises
        return self._response


@pytest.fixture
def tool_catalog():
    return catalog.build_catalog()


def _capability(tool_catalog):
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={
            "ledger/list_invoices": tool_catalog["ledger/list_invoices"].schema_sha256,
            "ledger/get_customer": tool_catalog["ledger/get_customer"].schema_sha256,
        },
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _gateway(tool_catalog, record_path: Path, **kwargs) -> Gateway:
    return Gateway(tool_catalog, record_path, "session-1", "task-1", "local", **kwargs)


_CALL_CODE = """
def run(tools, args):
    try:
        return repr(tools.call(args["tool"], args["args"]))
    except Exception as e:
        return type(e).__name__ + str(e)
"""


def _run(gw: Gateway, cap: Capability) -> executor.ExecutionResult:
    return executor.run(
        _CALL_CODE,
        "run",
        {"tool": TOOL, "args": ARGS},
        lambda n, a: gw.call(cap, n, a),
        timeout_s=10.0,
    )


def _observe(gw: Gateway, cap: Capability):
    """Everything the running code and the caller see of one bound call."""
    r = _run(gw, cap)
    executor_seen = (r.outcome, r.value, r.error_type, r.error_message, r.tool_refusal_reason)
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, TOOL, ARGS)
    exc = excinfo.value
    caller_seen = (
        type(exc),
        exc.args,
        str(exc),
        repr(exc),
        vars(exc),
        exc.__context__,
        exc.__cause__,
    )
    return executor_seen, caller_seen


def _bound_pair(tool_catalog, tmp_path):
    foreign_path = tmp_path / "foreign.jsonl"
    missing_path = tmp_path / "missing.jsonl"
    foreign = _gateway(
        tool_catalog, foreign_path, tool_backend=_Backend(FOREIGN), account_binding=BINDING
    )
    missing = _gateway(
        tool_catalog,
        missing_path,
        tool_backend=_Backend(raises=_missing_error()),
        account_binding=BINDING,
    )
    return (foreign, foreign_path), (missing, missing_path)


def test_bound_foreign_and_missing_identical(tmp_path, tool_catalog):
    """Fails if a foreign record and a missing record look different to caller or code."""
    (foreign, _), (missing, _) = _bound_pair(tool_catalog, tmp_path)
    cap = _capability(tool_catalog)
    foreign_seen = _observe(foreign, cap)
    missing_seen = _observe(missing, cap)
    assert foreign_seen == missing_seen
    with pytest.raises(Refused) as excinfo:
        foreign.call(cap, TOOL, ARGS)
    assert excinfo.value.reason == gateway.WITHHELD_REASON


def test_bound_record_keeps_distinct_typed_reasons(tmp_path, tool_catalog):
    """Fails if the refusal events stop telling a foreign record from a missing one."""
    (foreign, foreign_path), (missing, missing_path) = _bound_pair(tool_catalog, tmp_path)
    cap = _capability(tool_catalog)
    reasons = []
    for gw, path, expected in (
        (foreign, foreign_path, ResponseRefusal.FOREIGN_ACCOUNT.value),
        (missing, missing_path, ResponseRefusal.UNATTRIBUTABLE.value),
    ):
        with pytest.raises(Refused):
            gw.call(cap, TOOL, ARGS)
        refusals = [event for event in record.read(path) if event["kind"] == "refusal"]
        assert len(refusals) == 1
        assert refusals[0]["error_type"] == expected
        reasons.append(refusals[0]["error_type"])
    assert reasons[0] != reasons[1]


def test_binding_off_unchanged_regression_lock(tmp_path, tool_catalog, monkeypatch):
    """Fails if an unbound gateway consults the response check or alters either case."""

    def _must_not_run(*args, **kwargs):
        raise AssertionError("pep_response_attribution called while unbound")

    monkeypatch.setattr(gateway, "pep_response_attribution", _must_not_run)
    cap = _capability(tool_catalog)

    foreign_path = tmp_path / "foreign.jsonl"
    foreign = _gateway(tool_catalog, foreign_path, tool_backend=_Backend(FOREIGN))
    assert json.dumps(foreign.call(cap, TOOL, ARGS)) == json.dumps(FOREIGN)
    kinds = [event["kind"] for event in record.read(foreign_path)]
    assert set(kinds) == {"tool_call"}
    assert "refusal" not in kinds

    missing_path = tmp_path / "missing.jsonl"
    error = _missing_error()
    missing = _gateway(tool_catalog, missing_path, tool_backend=_Backend(raises=error))
    with pytest.raises(LookupError) as excinfo:
        missing.call(cap, TOOL, ARGS)
    assert excinfo.value is error
    assert _run(missing, cap).tool_refusal_reason is None
    kinds = [event["kind"] for event in record.read(missing_path)]
    assert "refusal" not in kinds
