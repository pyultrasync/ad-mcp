"""With the data-flow check on, a tool name that is not a ``str`` is refused by the gateway
first, with its own typed reason ``data_flow_exit_tool_name_not_string``, is never
forwarded, and leaves a value-free record; with the check off, the gateway behaves as on
main.

Hermetic: every row here is invented, a test-only ``ledger/list_badges`` tool is added by
monkeypatch with an in-process fake backend, and every executor is replaced at its ``run``
attribute, so no Monty, container runtime or network is needed.
"""

from __future__ import annotations

import json
import time
import uuid

import pytest

from ad_mcp import (
    catalog,
    container_executor,
    contract,
    executor,
    monty_executor,
    record,
    runner,
    synthetic_tools,
)
from ad_mcp.account_scope import FieldClass, ResponseAttribution, ResponseRefusal, ToolScope
from ad_mcp.data_flow_exit import ExitKind, ExitRefusalReason, RunValueTracker
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway, Refused

_TOOL = "ledger/list_badges"
_MARKER = "BADGE-0001-B"
_NEW = ExitRefusalReason.TOOL_NAME_NOT_STRING.value

_BADGES_TOOL = {
    "name": "list_badges",
    "description": "Test-only: list invented badges for one account.",
    "inputSchema": {
        "type": "object",
        "properties": {"account_id": {"type": "string"}},
        "required": ["account_id"],
        "additionalProperties": False,
    },
    "outputSchema": {"type": "object"},
    "annotations": {"readOnlyHint": True},
}

_DECLARED = ResponseAttribution(
    "badges",
    True,
    "account_id",
    field_classes=(("badge_code", FieldClass.DISTINCTIVE), ("tier", FieldClass.SHARED)),
)

_FOREIGN_ROW = {"account_id": "acct-b", "badge_code": _MARKER, "tier": "silver"}

_CODE = "def run(tools, args):\n    return tools.call('ledger/list_badges', args)\n"
_OPERATION = {
    "name": "fixtures.list_badges",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _CODE,
    "code_sha256": contract.code_sha256(_CODE),
    "inputs": {"type": "object"},
    "outputs": {"type": "object"},
}

_NAMES = [[_MARKER], {_MARKER: _MARKER}, (_MARKER,)]
_NAME_IDS = ["list", "dict", "tuple"]


@pytest.fixture
def tool_catalog(monkeypatch):
    monkeypatch.setitem(synthetic_tools.TOOLS, "list_badges", _BADGES_TOOL)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    return catalog.build_catalog()


def _capability(tool_catalog) -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={_TOOL: tool_catalog[_TOOL].schema_sha256},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


class _RecordingBackend:
    """Records every forwarded call and answers with no rows."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def __call__(self, name, args):
        self.calls.append((name, args))
        return {"badges": []}


def _gateway(tool_catalog, record_path, binding, backend) -> Gateway:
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


def _assert_marker_absent(*texts: str) -> None:
    for text in texts:
        assert _MARKER not in text
        assert _MARKER.casefold() not in text.casefold()


@pytest.mark.parametrize("name", _NAMES, ids=_NAME_IDS)
@pytest.mark.parametrize("binding", [None, "acct-a"], ids=["unbound", "bound"])
def test_non_string_tool_name_is_refused_first(tool_catalog, tmp_path, binding, name):
    """Fails if a non-str tool name is not refused first with its own reason, is
    forwarded, or leaves the watched marker in the record or the exception."""
    path = tmp_path / "record.jsonl"
    backend = _RecordingBackend()
    gw = _gateway(tool_catalog, path, binding, backend)
    cap = _capability(tool_catalog)
    tracker = RunValueTracker(binding)
    tracker.record_response({"badges": [_FOREIGN_ROW]}, _DECLARED)

    with pytest.raises(Refused) as caught:
        gw.call(cap, name, {"q": _MARKER}, exit_tracker=tracker)

    exc = caught.value
    assert exc.reason == _NEW
    assert backend.calls == []
    assert gw.calls == []
    events = record.read(path)
    assert len(events) == 1
    (event,) = events
    assert event["kind"] == "refusal"
    assert event["error_type"] == _NEW
    assert event["detail"] == {"exit": "tool_name", "execution_id": cap.execution_id}
    assert not [e for e in events if e["kind"] == "tool_call"]
    for e in events:
        record.validate_event(e)
    _assert_marker_absent(json.dumps(events), str(exc), repr(exc))


def test_new_reason_is_its_own_type():
    """Fails if the new reason is not distinct from every other refusal and exit name."""
    assert _NEW == "data_flow_exit_tool_name_not_string"
    assert _NEW != ExitRefusalReason.FOREIGN_VALUE.value
    assert _NEW not in {r.value for r in ResponseRefusal}
    assert len(ResponseRefusal) == 2
    assert _NEW not in {k.value for k in ExitKind}


def _raise(**kw):
    raise AssertionError("this executor must not run")


@pytest.mark.parametrize(
    ("executor_module", "flags"),
    [
        (monty_executor, {"use_monty_executor": True}),
        (executor, {}),
        (container_executor, {"use_container_executor": True}),
    ],
    ids=["monty", "process", "container"],
)
def test_run_ends_with_the_new_reason(
    tool_catalog, tmp_path, monkeypatch, executor_module, flags
):
    """Fails if a run whose code calls a non-str tool name does not end with the new
    typed reason, on every executor, or the record carries the marker."""

    def _fake_run(**kw):
        try:
            kw["tool_caller"]([_TOOL], {"account_id": "acct-a"})
        except Refused as r:
            return ExecutionResult(
                "error",
                error_type="PermissionError",
                error_message="tool_refused",
                tool_refusal_reason=r.reason,
            )
        raise AssertionError("the non-str tool name was not refused")

    for module in (executor, container_executor, monty_executor):
        monkeypatch.setattr(module, "run", _raise)
    monkeypatch.setattr(executor_module, "run", _fake_run)
    path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, path, "acct-a", _RecordingBackend())
    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": _OPERATION["name"], "parameters": {}},
        operation=_OPERATION,
        args={"account_id": "acct-a"},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=_capability(tool_catalog),
        timeout_s=5.0,
        data_flow_check=True,
        **flags,
    )
    assert result == runner.RunnerResult(ok=False, error_type=_NEW, attempts=1)
    events = record.read(path)
    assert [e["error_type"] for e in events if e["kind"] == "refusal"] == [_NEW]
    results = [e for e in events if e["kind"] == "result"]
    assert [e["error_type"] for e in results] == [_NEW]
    _assert_marker_absent(json.dumps(events))


@pytest.mark.parametrize("binding", [None, "acct-a"], ids=["unbound", "bound"])
def test_switch_off_behaves_as_on_main(tool_catalog, tmp_path, binding):
    """Fails if, without an exit tracker, a non-str tool name is handled differently
    from main: list and dict raise TypeError, a tuple is refused as before."""
    path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, path, binding, _RecordingBackend())
    cap = _capability(tool_catalog)

    for name in ([_TOOL], {_TOOL: 1}):
        with pytest.raises(TypeError):
            gw.call(cap, name, {"account_id": "acct-a"})
    with pytest.raises(Refused) as caught:
        gw.call(cap, (_TOOL,), {"account_id": "acct-a"})
    expected = "tool_not_in_capability" if binding is None else "tool_undeclared"
    assert caught.value.reason == expected
    text = path.read_text() if path.exists() else ""
    assert _NEW not in text


def test_refusal_depends_on_the_tracker(tool_catalog, tmp_path):
    """Fails if the new refusal is produced without an exit tracker, so the switch is not
    what turns it on."""
    path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, path, "acct-a", _RecordingBackend())
    cap = _capability(tool_catalog)
    name = (_MARKER,)

    with pytest.raises(Refused) as without:
        gw.call(cap, name, {"q": _MARKER}, exit_tracker=None)
    assert without.value.reason != _NEW
    assert _NEW not in (path.read_text() if path.exists() else "")

    with pytest.raises(Refused) as with_tracker:
        gw.call(cap, name, {"q": _MARKER}, exit_tracker=RunValueTracker("acct-a"))
    assert with_tracker.value.reason == _NEW
