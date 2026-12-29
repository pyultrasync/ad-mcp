"""The data-flow check's exit half wired into the runner and the gateway, behind the one
switch ``AD_MCP_DATA_FLOW_CHECK``: default off and inert, refusing a whole foreign
distinctive value at the tool-name, tool-argument and return-value exits when on, on every
executor, and never putting that value in the record or the result. On Monty the same
switch also admits fully declared foreign rows, so admission never comes without the exits.

Hermetic: a test-only ``ledger/list_badges`` tool is added by monkeypatch, its backend is
an in-process fake, and every executor is replaced at its ``run`` attribute, so no Monty,
container runtime or network is needed. Every row here is invented.
"""

from __future__ import annotations

import json
import time
import uuid

import pytest

from ad_mcp import (
    catalog,
    cli,
    container_executor,
    contract,
    executor,
    monty_executor,
    record,
    runner,
    synthetic_tools,
)
from ad_mcp.account_scope import FieldClass, ResponseAttribution, ResponseRefusal, ToolScope
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway, Refused
from ad_mcp.settings import load_settings

_TOOL = "ledger/list_badges"
_ARGS = {"account_id": "acct-a"}
_BINDING = "acct-a"
_KEY = "AD_MCP_DATA_FLOW_CHECK"
_REASON = "data_flow_exit_foreign_value"
_MARKER = "BADGE-0001-B"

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

_OWN_ROW = {"account_id": "acct-a", "badge_code": "x1", "tier": "gold"}
_FOREIGN_ROW = {"account_id": "acct-b", "badge_code": _MARKER, "tier": "silver"}
_ADMITTED = {"badges": [_OWN_ROW, _FOREIGN_ROW]}
_OWN_WITH_MARKER = {"badges": [{"account_id": "acct-a", "badge_code": _MARKER, "tier": "gold"}]}
_MARKER_ARGS = {"account_id": "acct-a", "note": _MARKER}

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

_ON = {"use_monty_executor": True, "data_flow_check": True}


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


class _SequencedBackend:
    """Answers each forwarded call with the next invented response, in order."""

    def __init__(self, responses) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, name, args):
        assert name == "list_badges", "the ledger tools are never called here"
        self.calls.append(args)
        return self._responses[len(self.calls) - 1]


def _gateway(tool_catalog, record_path, responses, binding=_BINDING) -> Gateway:
    return Gateway(
        tool_catalog,
        record_path,
        "session-1",
        "task-1",
        "local",
        tool_backend=_SequencedBackend(responses),
        account_binding=binding,
        scope_declarations={_TOOL: ToolScope("account_id")},
        response_attributions={_TOOL: _DECLARED},
    )


def _raise(**kw):
    raise AssertionError("this executor must not run")


def _run(
    tmp_path,
    monkeypatch,
    tool_catalog,
    responses,
    drive,
    args=None,
    binding=_BINDING,
    executor_module=monty_executor,
    **flags,
):
    """Run one task whose 'operation code' is ``drive(call, args)`` on ``executor_module``.

    ``call(tool, args)`` is the runner's tool_caller with a refusal caught: it returns
    None and its reason is appended to the returned ``seen`` list, as code that catches a
    refusal and carries on would see it. The attempt itself is reported as ok, so the
    return-value exit is always reached.
    """
    seen: list[str] = []

    def _fake_monty(**kw):
        def call(tool, call_args):
            try:
                return kw["tool_caller"](tool, call_args)
            except Refused as error:
                seen.append(error.reason)
                return None

        return ExecutionResult("ok", value=drive(call, kw["args"]))

    for module in (executor, container_executor, monty_executor):
        monkeypatch.setattr(module, "run", _raise)
    monkeypatch.setattr(executor_module, "run", _fake_monty)
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, record_path, responses, binding)
    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": _OPERATION["name"], "parameters": {}},
        operation=_OPERATION,
        args=dict(_ARGS) if args is None else args,
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=_capability(tool_catalog),
        timeout_s=5.0,
        **flags,
    )
    return result, record.read(record_path), seen


def _refusals(events) -> list[dict]:
    return [e for e in events if e["kind"] == "refusal"]


def _refusal_types(events) -> list[str]:
    return [e["error_type"] for e in _refusals(events)]


def _assert_value_free(result, events) -> None:
    """The marker, raw or normalised, is nowhere in the record or the result."""
    for text in (json.dumps(events), repr(result)):
        assert _MARKER not in text
        assert _MARKER.casefold() not in text.casefold()
    for event in events:
        record.validate_event(event)


@pytest.mark.parametrize(
    ("env", "expected"),
    [({}, False), ({_KEY: "0"}, False), ({_KEY: "true"}, False), ({_KEY: "1"}, True)],
    ids=["unset", "zero", "true", "one"],
)
def test_setting_defaults_off(env, expected):
    """Fails if the exit check is on by default or for any value other than exactly '1'."""
    assert load_settings(env).data_flow_check is expected


def test_cli_passes_setting_through(tmp_path, monkeypatch, capsys):
    """Fails if the cli does not pass the setting to run_task, on only for exactly '1'."""
    calls = []

    def _record_call(*args, **kwargs):
        calls.append(kwargs)
        return runner.RunnerResult(ok=True, value={})

    monkeypatch.setattr(runner, "run_task", _record_call)
    monkeypatch.delenv("AD_MCP_MONTY_EXECUTOR", raising=False)
    monkeypatch.delenv("AD_MCP_CONTAINER_EXECUTOR", raising=False)
    path = tmp_path / "record.jsonl"

    monkeypatch.setenv(_KEY, "1")
    cli.main(["run-example", "--record", str(path)])
    assert calls[-1]["data_flow_check"] is True

    monkeypatch.setenv(_KEY, "true")
    cli.main(["run-example", "--record", str(path)])
    assert calls[-1]["data_flow_check"] is False

    monkeypatch.delenv(_KEY)
    cli.main(["run-example", "--record", str(path)])
    assert calls[-1]["data_flow_check"] is False
    capsys.readouterr()


def test_argument_exit_is_refused_before_arg_validation(tool_catalog, tmp_path, monkeypatch):
    """Fails if a read foreign marker leaves as a tool argument, or the otherwise-invalid
    call is refused as invalid_args instead of by the exit check."""

    def drive(call, args):
        assert call(_TOOL, dict(args)) == _ADMITTED
        assert call(_TOOL, dict(_MARKER_ARGS)) is None
        return {}

    result, events, seen = _run(tmp_path, monkeypatch, tool_catalog, [_ADMITTED], drive, **_ON)
    assert seen == [_REASON]
    assert result.ok
    assert _refusal_types(events) == [_REASON]
    detail = _refusals(events)[0]["detail"]
    assert detail["exit"] == "tool_argument"
    assert detail["field_class"] == "distinctive"
    assert set(detail) == {"exit", "field_class", "execution_id"}
    assert len([e for e in events if e["kind"] == "tool_call"]) == 1
    _assert_value_free(result, events)


def test_tool_name_exit_is_refused_before_every_other_check(tool_catalog, tmp_path, monkeypatch):
    """Fails if the marker used as a tool name reaches the binding, capability or write
    checks, any of which would record the name."""

    def drive(call, args):
        call(_TOOL, dict(args))
        assert call(_MARKER, {}) is None
        assert call(f"  {_MARKER.lower()} ", {}) is None
        return {}

    result, events, seen = _run(tmp_path, monkeypatch, tool_catalog, [_ADMITTED], drive, **_ON)
    assert seen == [_REASON, _REASON]
    assert _refusal_types(events) == [_REASON, _REASON]
    for refusal in _refusals(events):
        assert refusal["detail"]["exit"] == "tool_name"
        assert "tool" not in refusal["detail"]
    _assert_value_free(result, events)


def test_return_exit_is_refused(tool_catalog, tmp_path, monkeypatch):
    """Fails if a read foreign marker leaves in the returned value, or the refusal or
    result carries it."""

    def drive(call, args):
        rows = call(_TOOL, dict(args))["badges"]
        return {"code": rows[1]["badge_code"]}

    result, events, _ = _run(tmp_path, monkeypatch, tool_catalog, [_ADMITTED], drive, **_ON)
    assert result == runner.RunnerResult(ok=False, error_type=_REASON, attempts=1)
    assert _refusal_types(events) == [_REASON]
    assert _refusals(events)[0]["detail"] == {
        "exit": "return_value",
        "field_class": "distinctive",
        "pep": "data_flow_exit",
    }
    results = [e for e in events if e["kind"] == "result"]
    assert [(e["outcome"], e["error_type"]) for e in results] == [("error", _REASON)]
    _assert_value_free(result, events)


def test_an_own_row_permits_only_after_it_is_read(tool_catalog, tmp_path, monkeypatch):
    """Fails if an own-account row holding the value permits it before the row was read,
    or fails to permit it afterwards."""

    def drive(call, args):
        call(_TOOL, dict(args))
        call(_TOOL, dict(_MARKER_ARGS))
        assert call(_TOOL, dict(args)) == _OWN_WITH_MARKER
        call(_TOOL, dict(_MARKER_ARGS))
        return {}

    _, events, seen = _run(
        tmp_path, monkeypatch, tool_catalog, [_ADMITTED, _OWN_WITH_MARKER], drive, **_ON
    )
    assert seen[0] == _REASON
    assert seen[1].startswith("invalid_args")
    assert _refusal_types(events) == [_REASON, "invalid_args"]


def test_run_inputs_permit_the_value_at_every_exit(tool_catalog, tmp_path, monkeypatch):
    """Fails if a value the run was given as an input is refused at any exit."""

    def drive(call, args):
        call(_TOOL, dict(_ARGS))
        call(_TOOL, dict(_MARKER_ARGS))
        call(_MARKER, {})
        return {"code": _MARKER}

    result, events, seen = _run(
        tmp_path,
        monkeypatch,
        tool_catalog,
        [_ADMITTED],
        drive,
        args={**_ARGS, "q": _MARKER},
        **_ON,
    )
    assert result.ok
    assert result.value == {"code": _MARKER}
    assert _REASON not in seen
    assert _REASON not in _refusal_types(events)
    assert len(seen) == 2


def test_a_shared_foreign_value_is_not_refused(tool_catalog, tmp_path, monkeypatch):
    """Fails if a shared-class value of a foreign row is refused as an argument or a return."""

    def drive(call, args):
        tier = call(_TOOL, dict(args))["badges"][1]["tier"]
        call(_TOOL, {"account_id": "acct-a", "note": tier})
        return {"tier": tier}

    result, events, _ = _run(tmp_path, monkeypatch, tool_catalog, [_ADMITTED], drive, **_ON)
    assert result.ok
    assert result.value == {"tier": "silver"}
    assert _refusal_types(events) == ["invalid_args"]


def test_setting_off_unbound_run_is_unchanged(tool_catalog, tmp_path, monkeypatch):
    """Fails if, with the exit check off, an unbound run moving the marker through an
    argument and its return value is refused or altered."""

    def drive(call, args):
        code = call(_TOOL, {"account_id": "acct-b"})["badges"][0]["badge_code"]
        call(_TOOL, {"account_id": code})
        return {"code": code}

    foreign = {"badges": [_FOREIGN_ROW]}
    result, events, seen = _run(
        tmp_path,
        monkeypatch,
        tool_catalog,
        [foreign, foreign],
        drive,
        binding=None,
        use_monty_executor=True,
        data_flow_check=False,
    )
    assert result == runner.RunnerResult(ok=True, value={"code": _MARKER}, attempts=1)
    assert seen == []
    assert _refusal_types(events) == []
    assert len([e for e in events if e["kind"] == "tool_call"]) == 2


def test_one_switch_admits_and_refuses_in_the_same_run(tool_catalog, tmp_path, monkeypatch):
    """Fails if the one switch admits a foreign row to Monty code without also refusing
    that row's distinctive value when the same run returns it."""

    def drive(call, args):
        assert call(_TOOL, dict(args)) == _ADMITTED
        return {"code": _MARKER}

    result, events, _ = _run(tmp_path, monkeypatch, tool_catalog, [_ADMITTED], drive, **_ON)
    assert result == runner.RunnerResult(ok=False, error_type=_REASON, attempts=1)
    assert _refusal_types(events) == [_REASON]
    assert ResponseRefusal.FOREIGN_ACCOUNT.value not in _refusal_types(events)
    _assert_value_free(result, events)


def test_setting_off_marker_tool_name_refuses_as_without_the_keyword(
    tool_catalog, tmp_path, monkeypatch
):
    """Fails if passing data_flow_check=False changes what a foreign result or a marker
    tool name is refused with, or the exit refusal appears while off."""

    def drive(call, args):
        call(_TOOL, dict(args))
        call(_MARKER, {})
        return {}

    base = {"use_monty_executor": True}
    (tmp_path / "omitted").mkdir()
    (tmp_path / "off").mkdir()
    _, omitted, seen_omitted = _run(
        tmp_path / "omitted", monkeypatch, tool_catalog, [_ADMITTED], drive, **base
    )
    _, off, seen_off = _run(
        tmp_path / "off",
        monkeypatch,
        tool_catalog,
        [_ADMITTED],
        drive,
        data_flow_check=False,
        **base,
    )
    expected = [ResponseRefusal.FOREIGN_ACCOUNT.value, "tool_undeclared"]
    assert _refusal_types(off) == _refusal_types(omitted) == expected
    assert seen_off == seen_omitted == ["response_withheld", "tool_undeclared"]
    assert _REASON not in _refusal_types(off)


def test_setting_off_keeps_the_three_argument_tool_caller(tool_catalog, tmp_path, monkeypatch):
    """Fails if the off path starts passing the tracker, or any keyword, to Gateway.call."""
    received = []

    def spy(self, capability, name, call_args, **kwargs):
        received.append(kwargs)
        return {}

    monkeypatch.setattr(Gateway, "call", spy)

    def drive(call, args):
        call(_TOOL, dict(args))
        return {}

    _run(tmp_path, monkeypatch, tool_catalog, [], drive, use_monty_executor=True)
    assert received == [{}]
    _run(tmp_path, monkeypatch, tool_catalog, [], drive, **_ON)
    assert set(received[-1]) == {"data_flow_check", "exit_tracker"}


def test_a_withheld_response_feeds_nothing(tool_catalog, tmp_path, monkeypatch):
    """Fails if rows of a response that was withheld from the code are watched."""

    def drive(call, args):
        assert call(_TOOL, dict(args)) is None
        return {"code": _MARKER}

    result, events, seen = _run(
        tmp_path,
        monkeypatch,
        tool_catalog,
        [_ADMITTED],
        drive,
        executor_module=executor,
        data_flow_check=True,
    )
    assert seen == ["response_withheld"]
    assert result.ok
    assert _refusal_types(events) == [ResponseRefusal.FOREIGN_ACCOUNT.value]


def test_off_monty_hands_the_exit_check_to_every_tool_call(tool_catalog, tmp_path, monkeypatch):
    """Fails if, off Monty with the switch on, any tool call goes to the gateway without
    the exit tracker, or with the admission keyword."""
    received = []
    original = Gateway.call

    def spy(self, capability, name, call_args, **kwargs):
        received.append(kwargs)
        return original(self, capability, name, call_args, **kwargs)

    monkeypatch.setattr(Gateway, "call", spy)

    def drive(call, args):
        call(_TOOL, dict(_ARGS))
        call(_MARKER, {})
        return {}

    _run(
        tmp_path,
        monkeypatch,
        tool_catalog,
        [_ADMITTED],
        drive,
        executor_module=executor,
        data_flow_check=True,
    )
    assert [set(kwargs) for kwargs in received] == [{"exit_tracker"}, {"exit_tracker"}]
