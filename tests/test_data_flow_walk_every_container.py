"""The data-flow exit check's one walk, ``string_leaves``, reaches every container: sets,
frozensets, bytes and bytearray (strict UTF-8), and dict keys of any type. A watched foreign
value held in one is refused at the tool-argument, return-value and record exits, and the
same walk permits it when a run input or an own-account row holds it. The walk never
raises on a self-containing or very deep value. With the switch off nothing changes.

Hermetic: a test-only ``ledger/list_badges`` tool is added by monkeypatch, its backend is
an in-process fake, and ``monty_executor.run`` is replaced. Every row here is invented.
"""

from __future__ import annotations

import json
import time
import uuid

import pytest

from ad_mcp import catalog, contract, monty_executor, record, runner, synthetic_tools
from ad_mcp.account_scope import FieldClass, ResponseAttribution, ToolScope
from ad_mcp.data_flow_exit import ExitKind, RunValueTracker, string_leaves
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway, Refused

_TOOL = "ledger/list_badges"
_ARGS = {"account_id": "acct-a"}
_BINDING = "acct-a"
_REASON = "data_flow_exit_foreign_value"
_MARKER = "BADGE-0001-B"

_BADGES_TOOL = {
    "name": "list_badges",
    "description": "Test-only: list invented badges for one account.",
    "inputSchema": {"type": "object"},
    "outputSchema": {"type": "object"},
    "annotations": {"readOnlyHint": True},
}
_DECLARED = ResponseAttribution(
    "badges",
    True,
    "account_id",
    field_classes=(("badge_code", FieldClass.DISTINCTIVE), ("tier", FieldClass.SHARED)),
)
_OWN_ROW = {"account_id": "acct-a", "badge_code": "x1", "tier": "gold"}
_FOREIGN_ROW = {"account_id": "acct-b", "badge_code": _MARKER, "tier": "silver"}
_ADMITTED = {"badges": [_OWN_ROW, _FOREIGN_ROW]}

_ON = {"use_monty_executor": True, "data_flow_check": True}
_OFF = {"use_monty_executor": True, "data_flow_check": False}

_CONTAINERS = [
    {_MARKER},
    frozenset({_MARKER}),
    _MARKER.encode(),
    bytearray(_MARKER.encode()),
    {(_MARKER,): 1},
]
_CONTAINER_IDS = ["set", "frozenset", "bytes", "bytearray", "non-str-key"]


@pytest.fixture
def tool_catalog(monkeypatch):
    monkeypatch.setitem(synthetic_tools.TOOLS, "list_badges", _BADGES_TOOL)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    return catalog.build_catalog()


def _operation(code: str) -> dict:
    return {
        "name": "fixtures.list_badges",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": code,
        "code_sha256": contract.code_sha256(code),
        "inputs": {"type": "object"},
        "outputs": {},
    }


def _capability(tool_catalog) -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={_TOOL: tool_catalog[_TOOL].schema_sha256},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _gateway(tool_catalog, record_path, backend, binding=_BINDING) -> Gateway:
    return Gateway(
        tool_catalog,
        record_path,
        "session-1",
        "task-1",
        "local",
        tool_backend=backend,
        account_binding=binding,
        scope_declarations={_TOOL: ToolScope("account_id")},
        response_attributions={_TOOL: _DECLARED},
    )


def _run_task(tmp_path, tool_catalog, code="def run(tools, args):\n    return {}\n", **kwargs):
    """One single-attempt task under binding acct-a; returns the result and the record."""
    record_path = tmp_path / "record.jsonl"
    binding = kwargs.pop("binding", _BINDING)
    gw = _gateway(tool_catalog, record_path, lambda name, args: _ADMITTED, binding)
    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.list_badges", "parameters": {}},
        operation=_operation(code),
        args=kwargs.pop("args", dict(_ARGS)),
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=_capability(tool_catalog),
        timeout_s=5.0,
        **kwargs,
    )
    return result, record.read(record_path)


def _run_fake(tmp_path, monkeypatch, tool_catalog, finish, **kwargs):
    """Replace Monty with a fake that reads the foreign row, then returns ``finish(kw)``."""
    seen: list[dict] = []

    def _fake(**kw):
        seen.append(kw)
        assert kw["tool_caller"](_TOOL, dict(_ARGS)) == _ADMITTED
        return finish(kw)

    monkeypatch.setattr(monty_executor, "run", _fake)
    result, events = _run_task(tmp_path, tool_catalog, **kwargs)
    return result, events, seen[0]


def _refusals(events) -> list[dict]:
    return [e for e in events if e["kind"] == "refusal"]


def _assert_refused_at(result, events, exit_name: str) -> None:
    """One value-free refusal at ``exit_name``; the marker is nowhere in record or result."""
    assert result == runner.RunnerResult(ok=False, error_type=_REASON, attempts=1)
    assert [(e["error_type"], e["detail"]) for e in _refusals(events)] == [
        (_REASON, {"exit": exit_name, "field_class": "distinctive", "pep": "data_flow_exit"})
    ]
    for text in (json.dumps(events), repr(result)):
        assert _MARKER.casefold() not in text.casefold()
    for event in events:
        record.validate_event(event)


def _watching() -> RunValueTracker:
    tracker = RunValueTracker(_BINDING)
    tracker.record_response(_ADMITTED, _DECLARED)
    return tracker


@pytest.mark.parametrize("value", _CONTAINERS, ids=_CONTAINER_IDS)
def test_a_marker_in_any_container_is_refused(value):
    """Fails if a watched value held in a set, frozenset, bytes, bytearray or non-str dict
    key passes the return-value or tool-argument exit."""
    tracker = _watching()
    refusal = tracker.check_value(ExitKind.RETURN_VALUE, value)
    assert (refusal.exit, refusal.field_class) == (ExitKind.RETURN_VALUE, FieldClass.DISTINCTIVE)
    refusal = tracker.check_call("ledger/x", {"q": value})
    assert refusal.exit is ExitKind.TOOL_ARGUMENT


@pytest.mark.parametrize(
    "value",
    [b"\xff\xfe" + _MARKER.encode(), _MARKER[:6].encode()],
    ids=["invalid-utf8", "partial"],
)
def test_undecodable_or_partial_bytes_pass(value):
    """Fails if bytes that are not valid UTF-8, or hold only part of the value, are refused."""
    tracker = _watching()
    assert tracker.check_value(ExitKind.RETURN_VALUE, value) is None
    assert tracker.check_call("ledger/x", {"q": value}) is None


def test_bytes_embedding_the_marker_are_refused_at_record_event():
    """Fails if decoded bytes are not given to the substring rule at the record exit."""
    refusal = _watching().check_text_value(ExitKind.RECORD_EVENT, {"n": f"see {_MARKER}".encode()})
    assert refusal.exit is ExitKind.RECORD_EVENT


def test_the_walk_never_raises_and_is_deterministic():
    """Fails if a self-containing or very deep value raises, a cycle is re-entered, or a
    set's leaves come out in hash order."""
    looped = [_MARKER]
    looped.append(looped)
    assert list(string_leaves(looped)) == [_MARKER]
    selfish = {"k": _MARKER}
    selfish["self"] = selfish
    assert list(string_leaves(selfish)) == ["k", _MARKER, "self"]
    deep: list = []
    inner = deep
    for _ in range(10_000):
        inner.append([])
        inner = inner[0]
    inner.append(_MARKER)
    assert isinstance(list(string_leaves(deep)), list)
    assert list(string_leaves({"b", "a"})) == ["a", "b"]


@pytest.mark.parametrize(
    "permit",
    [
        lambda t: t.record_inputs({"q": {_MARKER}}),
        lambda t: t.record_inputs({"q": _MARKER.encode()}),
        lambda t: t.record_row(
            {"account_id": "acct-a", "badge_code": _MARKER, "extra": frozenset({_MARKER})},
            _DECLARED,
        ),
        lambda t: t.record_row(
            {"account_id": "acct-a", "badge_code": "x1", "extra": _MARKER.encode()}, _DECLARED
        ),
    ],
    ids=["input-set", "input-bytes", "own-row-frozenset", "own-row-bytes"],
)
def test_the_same_walk_permits(permit):
    """Fails if a value permitted through a set or bytes input, or an own row holding a
    frozenset or bytes, is still refused."""
    tracker = RunValueTracker(_BINDING)
    permit(tracker)
    tracker.record_response(_ADMITTED, _DECLARED)
    assert tracker.check_value(ExitKind.RETURN_VALUE, {_MARKER}) is None


def test_gateway_refuses_a_set_argument_holding_the_marker(tool_catalog, tmp_path):
    """Fails if a read foreign value inside a set argument reaches the backend."""
    calls: list[dict] = []

    def backend(name, args):
        calls.append(args)
        return _ADMITTED

    record_path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, record_path, backend)
    capability = _capability(tool_catalog)
    tracker = RunValueTracker(_BINDING)
    kw = {"data_flow_check": True, "exit_tracker": tracker}
    assert gw.call(capability, _TOOL, dict(_ARGS), **kw) == _ADMITTED
    with pytest.raises(Refused) as caught:
        gw.call(capability, _TOOL, {"account_id": "acct-a", "tags": {_MARKER}}, **kw)
    assert caught.value.reason == _REASON
    assert len(calls) == 1
    refusals = _refusals(record.read(record_path))
    assert [e["detail"]["exit"] for e in refusals] == ["tool_argument"]


@pytest.mark.parametrize(
    "value",
    [{_MARKER}, frozenset({_MARKER}), _MARKER.encode()],
    ids=["set", "frozenset", "bytes"],
)
def test_a_container_return_is_refused_before_it_is_recorded(
    tool_catalog, tmp_path, monkeypatch, value
):
    """Fails if a returned container holding the value raises while being recorded instead
    of being refused at the return exit first."""
    result, events, _ = _run_fake(
        tmp_path,
        monkeypatch,
        tool_catalog,
        lambda kw: ExecutionResult("ok", value=value),
        record_values=True,
        **_ON,
    )
    _assert_refused_at(result, events, "return_value")


def test_bytes_embedding_the_marker_are_refused_at_the_record(tool_catalog, tmp_path, monkeypatch):
    """Fails if a recorded value holding the marker inside bytes is not refused."""
    value = {"n": f"see {_MARKER}".encode()}
    result, events, _ = _run_fake(
        tmp_path,
        monkeypatch,
        tool_catalog,
        lambda kw: ExecutionResult("ok", value=value),
        record_values=True,
        **_ON,
    )
    _assert_refused_at(result, events, "record_event")


def test_setting_off_a_set_return_still_raises_type_error(tool_catalog, tmp_path, monkeypatch):
    """Regression lock: fails if, with the switch off, a recorded set return stops raising
    TypeError as on main."""
    with pytest.raises(TypeError):
        _run_fake(
            tmp_path,
            monkeypatch,
            tool_catalog,
            lambda kw: ExecutionResult("ok", value={_MARKER}),
            record_values=True,
            binding=None,
            **_OFF,
        )


def test_setting_off_gateway_forwards_set_arguments(tool_catalog, tmp_path):
    """Regression lock: fails if, without an exit tracker, set arguments are not forwarded."""
    calls: list[dict] = []

    def backend(name, args):
        calls.append(args)
        return _ADMITTED

    gw = _gateway(tool_catalog, tmp_path / "record.jsonl", backend, binding=None)
    args = {"account_id": "acct-a", "tags": {_MARKER}}
    assert gw.call(_capability(tool_catalog), _TOOL, args) == _ADMITTED
    assert calls == [args]
