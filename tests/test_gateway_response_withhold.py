"""The gateway's per-run response check: a bound run's response is withheld whole unless
it is attributed to the bound account, and no field of it reaches any sink.

Hermetic: in-process fakes and the local child-process executor only, no network.
"""

import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ad_mcp import catalog, data_flow_exit, executor, gateway, record, synthetic_tools
from ad_mcp.account_scope import (
    RESPONSE_ATTRIBUTIONS,
    NoAccountResponse,
    ResponseAttribution,
    ResponseRefusal,
    ToolScope,
)
from ad_mcp.external_admission import ExternalServer, listed_schema_sha256
from ad_mcp.external_config import ErrorDetailLocations, Secret
from ad_mcp.gateway import Capability, Decision, Gateway, Refused, ResponseWithheld

MARKER = "MARKER-acct-7f3a9c"
FOREIGN = {
    "invoices": [
        {
            "invoice_id": "inv-x",
            "customer_id": "c-002",
            "status": "open",
            "amount_cents": 1,
            "memo": MARKER,
        }
    ]
}
_TOOL = "ledger/list_invoices"
_ARGS = {"customer_id": "c-001"}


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


class _FakeBackend:
    """Answers every call with a fixed response, or raises a fixed error."""

    def __init__(self, response=None, raises: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._response = response
        self._raises = raises

    def __call__(self, name, args):
        self.calls.append((name, args))
        if self._raises is not None:
            raise self._raises
        return self._response


def _gateway(tool_catalog, record_path: Path, **kwargs) -> Gateway:
    return Gateway(tool_catalog, record_path, "session-1", "task-1", "local", **kwargs)


_CALL_CODE = """
def run(tools, args):
    try:
        return repr(tools.call(args["tool"], args["args"]))
    except Exception as e:
        return type(e).__name__ + str(e)
"""


def _run_in_executor(gw: Gateway, cap: Capability, tool: str, args: dict) -> str:
    """Run code that calls one tool through the process executor; the running-code sink."""
    result = executor.run(
        _CALL_CODE,
        "run",
        {"tool": tool, "args": args},
        lambda n, a: gw.call(cap, n, a),
        timeout_s=10.0,
    )
    return " ".join(
        str(part)
        for part in (result.outcome, result.value, result.error_type, result.error_message)
    )


def _sinks(gw: Gateway, cap: Capability, record_path: Path, tool: str, args: dict):
    """Collect the three sinks: executor output, the record text and the caller's error."""
    executor_sink = _run_in_executor(gw, cap, tool, args)
    with pytest.raises(Exception) as excinfo:
        gw.call(cap, tool, args)
    exc = excinfo.value
    caller_sink = " ".join(
        [str(exc), repr(exc), repr(exc.args), repr(exc.__context__), repr(exc.__cause__)]
    )
    return executor_sink, record_path.read_text(), caller_sink, exc


def test_refusal_model_is_typed():
    """Fails if ResponseWithheld carries anything beyond the one uniform reason."""
    assert len({r.value for r in ResponseRefusal}) == len(list(ResponseRefusal)) == 2
    exc = ResponseWithheld()
    assert exc.reason == gateway.WITHHELD_REASON == "response_withheld"
    assert isinstance(exc, Refused)
    assert set(vars(exc)) == {"reason", "text"}
    assert exc.text == gateway.WITHHELD_REASON
    assert exc.args == (gateway.WITHHELD_REASON,)
    assert gateway.WITHHELD_REASON not in {r.value for r in ResponseRefusal}


def test_every_catalog_tool_has_a_response_attribution():
    """Fails if a catalog tool declares neither an account field in its record schema nor NoAccountResponse."""
    assert set(RESPONSE_ATTRIBUTIONS) == set(catalog.build_catalog())
    for key, attribution in RESPONSE_ATTRIBUTIONS.items():
        if isinstance(attribution, NoAccountResponse):
            continue
        assert isinstance(attribution, ResponseAttribution)
        properties = catalog.tool_definition(key)["outputSchema"]["properties"]
        assert attribution.container in properties
        held = properties[attribution.container]
        record_schema = held["items"] if attribution.many else held
        assert attribution.account_field in record_schema["properties"]


def test_bound_foreign_success_marker_reaches_no_sink(tmp_path, tool_catalog):
    """Fails if any field of a foreign-account response reaches a sink."""
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(
        tool_catalog, record_path, tool_backend=_FakeBackend(FOREIGN), account_binding="c-001"
    )
    cap = _capability(tool_catalog)
    executor_sink, record_sink, caller_sink, exc = _sinks(gw, cap, record_path, _TOOL, _ARGS)
    assert isinstance(exc, ResponseWithheld)
    assert exc.reason == gateway.WITHHELD_REASON
    assert record.read(record_path)[-1]["error_type"] == ResponseRefusal.FOREIGN_ACCOUNT.value
    assert exc.__context__ is None
    assert exc.__cause__ is None
    for sink in (executor_sink, record_sink, caller_sink):
        assert MARKER not in sink


@pytest.mark.parametrize(
    "backend",
    [
        lambda: _FakeBackend(raises=RuntimeError(f"upstream {MARKER}")),
        lambda: _FakeBackend({"error": {"message": MARKER}}),
    ],
    ids=["raised_error", "error_shaped_return"],
)
def test_bound_error_marker_reaches_no_sink(tmp_path, tool_catalog, backend):
    """Fails if any text of an error, raised or returned, reaches a sink."""
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, record_path, tool_backend=backend(), account_binding="c-001")
    cap = _capability(tool_catalog)
    executor_sink, record_sink, caller_sink, exc = _sinks(gw, cap, record_path, _TOOL, _ARGS)
    assert isinstance(exc, ResponseWithheld)
    assert exc.reason == gateway.WITHHELD_REASON
    assert record.read(record_path)[-1]["error_type"] == ResponseRefusal.UNATTRIBUTABLE.value
    assert exc.__context__ is None
    assert exc.__cause__ is None
    for sink in (executor_sink, record_sink, caller_sink):
        assert MARKER not in sink


_EXTERNAL_SCHEMA = {"type": "object", "properties": {}}


def test_bound_external_error_detail_not_carried(tmp_path, tool_catalog):
    """Fails if a bound run carries error detail from an error-marked external result."""
    raw = SimpleNamespace(
        content=[],
        structured_content={
            "ERR": MARKER,
            "error": {"code": "RATE_LIMITED", "status": 429, "retryable": True, "m": MARKER},
        },
        is_error=False,
    )
    server = ExternalServer(
        listed={"lookup": SimpleNamespace(input_schema=_EXTERNAL_SCHEMA)},
        read_only=frozenset({"lookup"}),
        call=lambda name, args: raw,
        credential=Secret("synthetic-credential-rw-5d2e"),
        error_marker="ERR",
        error_detail=ErrorDetailLocations(
            code=("error", "code"), status=("error", "status"), retryable=("error", "retryable")
        ),
    )
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(
        tool_catalog,
        record_path,
        external=server,
        account_binding="c-001",
        scope_declarations={"external/lookup": ToolScope(None)},
    )
    cap = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={"external/lookup": listed_schema_sha256(_EXTERNAL_SCHEMA)},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )
    with pytest.raises(ResponseWithheld) as excinfo:
        gw.call(cap, "external/lookup", {})
    assert excinfo.value.reason == gateway.WITHHELD_REASON
    assert record.read(record_path)[-1]["error_type"] == ResponseRefusal.UNATTRIBUTABLE.value
    assert gw.error_details == []
    assert MARKER not in record_path.read_text()


def test_bound_attributed_response_passes_unchanged(tmp_path, tool_catalog):
    """Fails if a response attributed to the bound account is withheld or altered."""
    record_path = tmp_path / "record.jsonl"
    cap = _capability(tool_catalog)
    real = _gateway(tool_catalog, record_path, account_binding="c-001")
    for tool in ("ledger/list_invoices", "ledger/get_customer"):
        bare = tool.split("/", 1)[1]
        expected = synthetic_tools.call(bare, {"customer_id": "c-001"})
        assert real.call(cap, tool, {"customer_id": "c-001"}) == expected
    empty = _gateway(
        tool_catalog,
        record_path,
        tool_backend=_FakeBackend({"invoices": []}),
        account_binding="c-001",
    )
    assert empty.call(cap, _TOOL, _ARGS) == {"invoices": []}
    assert [event["kind"] for event in record.read(record_path)] == ["tool_call"] * 3


def test_withheld_event_carries_reason_no_payload(tmp_path, tool_catalog):
    """Fails if the refusal for a withheld response carries more than tool and execution."""
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(
        tool_catalog, record_path, tool_backend=_FakeBackend(FOREIGN), account_binding="c-001"
    )
    cap = _capability(tool_catalog)
    with pytest.raises(ResponseWithheld):
        gw.call(cap, _TOOL, _ARGS)
    last = record.read(record_path)[-1]
    assert last["kind"] == "refusal"
    assert last["error_type"] == ResponseRefusal.FOREIGN_ACCOUNT.value
    assert last["detail"] == {"tool": _TOOL, "execution_id": cap.execution_id}


def test_broken_check_lets_markers_leak(tmp_path, tool_catalog, monkeypatch):
    """Fails if the no-sink assertions above would pass without the response check."""
    monkeypatch.setattr(gateway, "pep_response_attribution", lambda *a, **k: Decision(True))
    cap = _capability(tool_catalog)
    foreign = _gateway(
        tool_catalog,
        tmp_path / "foreign.jsonl",
        tool_backend=_FakeBackend(FOREIGN),
        account_binding="c-001",
    )
    assert MARKER in repr(foreign.call(cap, _TOOL, _ARGS))
    assert MARKER in _run_in_executor(foreign, cap, _TOOL, _ARGS)
    raising = _gateway(
        tool_catalog,
        tmp_path / "raising.jsonl",
        tool_backend=_FakeBackend(raises=RuntimeError(f"upstream {MARKER}")),
        account_binding="c-001",
    )
    with pytest.raises(RuntimeError) as excinfo:
        raising.call(cap, _TOOL, _ARGS)
    assert MARKER in str(excinfo.value)
    assert MARKER in _run_in_executor(raising, cap, _TOOL, _ARGS)


_RETURN_CODE = """
def run(tools, args):
    return tools.call(args["tool"], args["args"])
"""


def test_binding_off_regression_lock(tmp_path, tool_catalog, monkeypatch):
    """Fails if an unbound gateway consults the response check or alters any response."""

    def _must_not_run(*args, **kwargs):
        raise AssertionError("pep_response_attribution called while unbound")

    monkeypatch.setattr(gateway, "pep_response_attribution", _must_not_run)
    record_path = tmp_path / "record.jsonl"
    cap = _capability(tool_catalog)
    attributed = synthetic_tools.call("list_invoices", {"customer_id": "c-001"})
    for value in (FOREIGN, {"echo": 1}, attributed, {"error": {"message": MARKER}}):
        gw = _gateway(tool_catalog, record_path, tool_backend=_FakeBackend(value))
        assert json.dumps(gw.call(cap, _TOOL, _ARGS)) == json.dumps(value)
        result = executor.run(
            _RETURN_CODE,
            "run",
            {"tool": _TOOL, "args": _ARGS},
            lambda n, a, gw=gw: gw.call(cap, n, a),
            timeout_s=10.0,
        )
        assert result.outcome == "ok"
        assert json.dumps(result.value) == json.dumps(value)
    error = RuntimeError(f"upstream {MARKER}")
    gw = _gateway(tool_catalog, record_path, tool_backend=_FakeBackend(raises=error))
    with pytest.raises(RuntimeError) as excinfo:
        gw.call(cap, _TOOL, _ARGS)
    assert excinfo.value is error
    kinds = [event["kind"] for event in record.read(record_path)]
    assert set(kinds) == {"tool_call"}
    assert "refusal" not in kinds


_REFERENCE = {"currencies": [{"code": "EUR"}]}


def _no_account_declarations():
    return {**RESPONSE_ATTRIBUTIONS, _TOOL: NoAccountResponse()}


def test_pep_no_account_passes_dict():
    """Fails if a no-account declaration passes anything but a dict response."""
    declared = {_TOOL: NoAccountResponse()}
    assert gateway.pep_response_attribution("c-001", _TOOL, _REFERENCE, declared) == Decision(
        True
    )
    unattributable = Decision(False, ResponseRefusal.UNATTRIBUTABLE.value)
    for response in (RuntimeError("x"), [_REFERENCE], "EUR"):
        assert (
            gateway.pep_response_attribution("c-001", _TOOL, response, declared)
            == unattributable
        )


def test_pep_undeclared_still_unattributable():
    """Fails if a tool declaring neither form is no longer unattributable."""
    assert gateway.pep_response_attribution("c-001", _TOOL, _REFERENCE, {}) == Decision(
        False, ResponseRefusal.UNATTRIBUTABLE.value
    )


def test_bound_no_account_response_passes_unchanged(tmp_path, tool_catalog):
    """Fails if a bound run alters or refuses a declared no-account dict response."""
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(
        tool_catalog,
        record_path,
        tool_backend=_FakeBackend(_REFERENCE),
        account_binding="c-001",
        response_attributions=_no_account_declarations(),
    )
    cap = _capability(tool_catalog)
    assert gw.call(cap, _TOOL, _ARGS) == _REFERENCE
    assert [event["kind"] for event in record.read(record_path)] == ["tool_call"]


def test_bound_undeclared_tool_still_withheld(tmp_path, tool_catalog):
    """Fails if a bound run passes a response of a tool declaring neither form."""
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(
        tool_catalog,
        record_path,
        tool_backend=_FakeBackend(_REFERENCE),
        account_binding="c-001",
        response_attributions={k: v for k, v in RESPONSE_ATTRIBUTIONS.items() if k != _TOOL},
    )
    cap = _capability(tool_catalog)
    with pytest.raises(ResponseWithheld):
        gw.call(cap, _TOOL, _ARGS)
    assert record.read(record_path)[-1]["error_type"] == ResponseRefusal.UNATTRIBUTABLE.value


def test_bound_no_account_error_withheld(tmp_path, tool_catalog):
    """Fails if a no-account tool's raised error, or its text, reaches any sink."""
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(
        tool_catalog,
        record_path,
        tool_backend=_FakeBackend(raises=RuntimeError(f"upstream {MARKER}")),
        account_binding="c-001",
        response_attributions=_no_account_declarations(),
    )
    cap = _capability(tool_catalog)
    executor_sink, record_sink, caller_sink, exc = _sinks(gw, cap, record_path, _TOOL, _ARGS)
    assert isinstance(exc, ResponseWithheld)
    assert exc.reason == gateway.WITHHELD_REASON
    assert record.read(record_path)[-1]["error_type"] == ResponseRefusal.UNATTRIBUTABLE.value
    assert exc.__context__ is None
    assert exc.__cause__ is None
    for sink in (executor_sink, record_sink, caller_sink):
        assert MARKER not in sink


def test_bound_no_account_with_exit_tracker_passes(tmp_path, tool_catalog):
    """Fails if the data-flow check or exit tracker breaks a no-account response."""
    gw = _gateway(
        tool_catalog,
        tmp_path / "record.jsonl",
        tool_backend=_FakeBackend(_REFERENCE),
        account_binding="c-001",
        response_attributions=_no_account_declarations(),
    )
    cap = _capability(tool_catalog)
    tracker = data_flow_exit.RunValueTracker("c-001")
    result = gw.call(cap, _TOOL, _ARGS, data_flow_check=True, exit_tracker=tracker)
    assert result == _REFERENCE
