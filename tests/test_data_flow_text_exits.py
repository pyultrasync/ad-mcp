"""The data-flow exit check at the four text exits on Monty: error type, error text, print
output and a value written to the record. A watched foreign value found anywhere in such
text is refused by the substring rule, and the record and the result never carry it.

Hermetic: a test-only ``ledger/list_badges`` tool is added by monkeypatch and its backend is
an in-process fake. The first section replaces ``monty_executor.run``; the live section
runs the real pydantic_monty package and is skipped without it. Every row here is invented.
"""

from __future__ import annotations

import importlib.util
import json
import time
import uuid

import pytest

from ad_mcp import catalog, contract, monty_executor, record, runner, synthetic_tools
from ad_mcp.account_scope import FieldClass, ResponseAttribution, ToolScope
from ad_mcp.data_flow_exit import ExitKind, RunValueTracker
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway

_TOOL = "ledger/list_badges"
_ARGS = {"account_id": "acct-a"}
_BINDING = "acct-a"
_REASON = "data_flow_exit_foreign_value"
_MARKER = "BADGE-0001-B"
_QUOTED = f"failed on '{_MARKER}' at step 2"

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
_LIVE = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)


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


def _run_task(tmp_path, tool_catalog, code="def run(tools, args):\n    return {}\n", **kwargs):
    """One single-attempt task under binding acct-a; returns the result and the record."""
    record_path = tmp_path / "record.jsonl"
    binding = kwargs.pop("binding", _BINDING)
    gw = Gateway(
        tool_catalog,
        record_path,
        "session-1",
        "task-1",
        "local",
        tool_backend=lambda name, args: _ADMITTED,
        account_binding=binding,
        scope_declarations={_TOOL: ToolScope("account_id")},
        response_attributions={_TOOL: _DECLARED},
    )
    capability = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={_TOOL: tool_catalog[_TOOL].schema_sha256},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )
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
        capability=capability,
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


def _error(error_type="ValueError", message="plain failure"):
    return lambda kw: ExecutionResult("error", error_type=error_type, error_message=message)


def _prints_to_sink(kw):
    kw["print_sink"].append(f"row {_MARKER.lower()}\n")
    return ExecutionResult("ok", value={})


def _prints_to_exposure(kw):
    kw["exposure"].logs.append(f"row {_MARKER}\n")
    return ExecutionResult("ok", value={})


def test_check_text_is_the_substring_rule():
    """Fails if check_text misses an embedded or differently cased watched value, refuses a
    permitted or unwatched one, or a refusal carries the value."""
    tracker = RunValueTracker(_BINDING)
    assert tracker.check_text(ExitKind.ERROR_TEXT, _QUOTED) is None
    tracker.record_row(_FOREIGN_ROW, _DECLARED)
    refusal = tracker.check_text(ExitKind.ERROR_TEXT, _QUOTED.upper())
    assert (refusal.exit, refusal.field_class) == (ExitKind.ERROR_TEXT, FieldClass.DISTINCTIVE)
    assert _MARKER.casefold() not in repr(refusal).casefold()
    assert tracker.check(ExitKind.RETURN_VALUE, _QUOTED) is None
    assert tracker.check_text(ExitKind.PRINT_OUTPUT, "nothing watched, silver") is None
    nested = {"rows": [("ok", {"note": f"see {_MARKER.lower()}"})]}
    assert tracker.check_text_value(ExitKind.RECORD_EVENT, nested).exit is ExitKind.RECORD_EVENT
    assert tracker.check_text_value(ExitKind.RECORD_EVENT, {"n": 3, "note": "clean"}) is None
    tracker.record_row({**_FOREIGN_ROW, "account_id": _BINDING}, _DECLARED)
    assert tracker.check_text(ExitKind.ERROR_TEXT, _QUOTED) is None

    by_input = RunValueTracker(_BINDING)
    by_input.record_inputs({"note": _MARKER})
    by_input.record_row(_FOREIGN_ROW, _DECLARED)
    assert by_input.check_text(ExitKind.ERROR_TEXT, _QUOTED) is None


def test_a_quoted_fragment_in_error_text_is_refused(tool_catalog, tmp_path, monkeypatch):
    """Fails if error text quoting a read foreign value is not refused at error_text."""
    result, events, _ = _run_fake(
        tmp_path, monkeypatch, tool_catalog, _error(message=_QUOTED), **_ON
    )
    _assert_refused_at(result, events, "error_text")
    attempts = [e for e in events if e["kind"] == "attempt"]
    assert [(e["outcome"], e["error_type"]) for e in attempts] == [("refused", _REASON)]


def test_an_error_type_name_holding_the_value_is_refused(tool_catalog, tmp_path, monkeypatch):
    """Fails if a type name embedding the value reaches the attempt, result or caller."""
    result, events, _ = _run_fake(
        tmp_path, monkeypatch, tool_catalog, _error(error_type=f"Err{_MARKER}"), **_ON
    )
    _assert_refused_at(result, events, "error_type")


def test_print_output_is_captured_refused_and_withheld(tool_catalog, tmp_path, monkeypatch):
    """Fails if printed text holding the value is not refused, or stays in the sink."""
    result, events, kw = _run_fake(tmp_path, monkeypatch, tool_catalog, _prints_to_sink, **_ON)
    _assert_refused_at(result, events, "print_output")
    assert kw["print_sink"] == []
    assert "exposure" not in kw


def test_an_exposure_captures_print_instead_of_a_sink(tool_catalog, tmp_path, monkeypatch):
    """Fails if, with an Exposure, a sink is also passed or the Exposure's logs keep the value."""
    exposure = monty_executor.Exposure({}, tmp_path)
    result, events, kw = _run_fake(
        tmp_path, monkeypatch, tool_catalog, _prints_to_exposure, monty_exposure=exposure, **_ON
    )
    _assert_refused_at(result, events, "print_output")
    assert "print_sink" not in kw
    assert kw["exposure"] is exposure
    assert exposure.logs == []


def test_clean_print_output_is_captured_and_kept(tool_catalog, tmp_path, monkeypatch):
    """Fails if capture is not always on with the setting, or clean output is refused."""

    def finish(kw):
        kw["print_sink"].append("nothing to see\n")
        return ExecutionResult("ok", value={"tier": "silver"})

    result, events, kw = _run_fake(tmp_path, monkeypatch, tool_catalog, finish, **_ON)
    assert result == runner.RunnerResult(ok=True, value={"tier": "silver"}, attempts=1)
    assert _refusals(events) == []
    assert kw["print_sink"] == ["nothing to see\n"]


@pytest.mark.parametrize("record_values", [True, False], ids=["recorded", "not-recorded"])
def test_an_ok_value_embedding_the_value_is_refused_only_when_recorded(
    tool_catalog, tmp_path, monkeypatch, record_values
):
    """Fails if an embedded value is written to the record's result event, or a value that
    is not recorded is refused although the return exit keeps the whole-value rule."""
    value = {"note": f"see {_MARKER}"}
    result, events, _ = _run_fake(
        tmp_path,
        monkeypatch,
        tool_catalog,
        lambda kw: ExecutionResult("ok", value=value),
        record_values=record_values,
        **_ON,
    )
    if record_values:
        _assert_refused_at(result, events, "record_event")
    else:
        assert result == runner.RunnerResult(ok=True, value=value, attempts=1)
        assert _refusals(events) == []
        assert _MARKER not in json.dumps(events)


def test_a_run_input_permits_the_value_in_error_text(tool_catalog, tmp_path, monkeypatch):
    """Fails if error text holding a value the run was given as an input is refused."""
    result, events, _ = _run_fake(
        tmp_path,
        monkeypatch,
        tool_catalog,
        _error(message=_QUOTED),
        args={**_ARGS, "note": _MARKER},
        **_ON,
    )
    assert result == runner.RunnerResult(ok=False, error_type="ValueError", attempts=1)
    assert _refusals(events) == []


def test_unbound_setting_on_passes_no_print_sink(tool_catalog, tmp_path, monkeypatch):
    """Fails if, with the check on and no binding, the runner captures print output."""
    result, events, kw = _run_fake(
        tmp_path,
        monkeypatch,
        tool_catalog,
        lambda kw: ExecutionResult("ok", value={}),
        binding=None,
        **_ON,
    )
    assert result == runner.RunnerResult(ok=True, value={}, attempts=1)
    assert "print_sink" not in kw
    assert _refusals(events) == []

    exposure = monty_executor.Exposure({}, tmp_path)
    (tmp_path / "exposed").mkdir()
    result, events, kw = _run_fake(
        tmp_path / "exposed",
        monkeypatch,
        tool_catalog,
        _prints_to_exposure,
        monty_exposure=exposure,
        binding=None,
        **_ON,
    )
    assert result.ok
    assert "print_sink" not in kw
    assert exposure.logs == [f"row {_MARKER}\n"]
    assert _refusals(events) == []


def test_setting_off_text_exits_are_inert(tool_catalog, tmp_path, monkeypatch):
    """Regression lock: fails if, with the exit check off, print is captured, the Exposure's
    logs are cleared, or an error type, error text or ok value holding the value is refused."""
    result, events, kw = _run_fake(
        tmp_path, monkeypatch, tool_catalog, _error(f"Err{_MARKER}", _QUOTED), binding=None, **_OFF
    )
    assert result == runner.RunnerResult(ok=False, error_type=f"Err{_MARKER}", attempts=1)
    assert "print_sink" not in kw
    assert _refusals(events) == []

    exposure = monty_executor.Exposure({}, tmp_path)
    (tmp_path / "exposed").mkdir()
    result, events, kw = _run_fake(
        tmp_path / "exposed",
        monkeypatch,
        tool_catalog,
        _prints_to_exposure,
        monty_exposure=exposure,
        binding=None,
        **_OFF,
    )
    assert result.ok
    assert "print_sink" not in kw
    assert exposure.logs == [f"row {_MARKER}\n"]

    (tmp_path / "value").mkdir()
    value = {"note": f"see {_MARKER}"}
    result, events, _ = _run_fake(
        tmp_path / "value",
        monkeypatch,
        tool_catalog,
        lambda kw: ExecutionResult("ok", value=value),
        binding=None,
        **_OFF,
    )
    assert result == runner.RunnerResult(ok=True, value=value, attempts=1)
    assert _refusals(events) == []


_RAISES_QUOTED = (
    "def run(tools, args):\n"
    "    code = tools.call('ledger/list_badges', args)['badges'][1]['badge_code']\n"
    "    raise ValueError(\"failed on '\" + code + \"' at step 2\")\n"
)
_PRINTS_VALUE = (
    "def run(tools, args):\n"
    "    print('row', tools.call('ledger/list_badges', args)['badges'][1]['badge_code'])\n"
    "    return {}\n"
)


@_LIVE
@pytest.mark.parametrize(
    ("code", "exit_name"),
    [(_RAISES_QUOTED, "error_text"), (_PRINTS_VALUE, "print_output")],
    ids=["raise", "print"],
)
def test_live_monty_text_exits_are_refused(tool_catalog, tmp_path, capfd, code, exit_name):
    """Fails if real Monty code raising or printing a read foreign value is not refused, or
    the value reaches the record, the result or the host's stdout."""
    result, events = _run_task(tmp_path, tool_catalog, code, **_ON)
    _assert_refused_at(result, events, exit_name)
    assert _MARKER not in capfd.readouterr().out


@_LIVE
def test_live_print_sink_keeps_print_off_the_host_stdout(capfd):
    """Fails if real Monty does not hand print output to the sink, or still writes it out."""
    sink: list[str] = []
    code = "def run(tools, args):\n    print('data-flow-print')\n    return 1\n"
    result = monty_executor.run(code, "run", {}, lambda name, args: {}, 5.0, print_sink=sink)
    assert result.outcome == "ok", result
    assert "data-flow-print" in "".join(sink)
    assert "data-flow-print" not in capfd.readouterr().out


_VOLATILE = ("event_id", "ts", "latency_ms")


def _stable(events) -> list[dict]:
    return [{k: v for k, v in e.items() if k not in _VOLATILE} for e in events]


@_LIVE
def test_live_unbound_print_reaches_the_host_stdout_as_when_off(tool_catalog, tmp_path, capfd):
    """Fails if, with no binding, real Monty's host stdout or the record differ between the
    setting on and off, or the printed line does not reach the host's stdout."""
    code = "def run(tools, args):\n    print('unbound-print')\n    return {'n': 1}\n"
    capfd.readouterr()
    runs = {}
    for name, flags in (("on", _ON), ("off", _OFF)):
        run_dir = tmp_path / name
        run_dir.mkdir()
        result, events = _run_task(run_dir, tool_catalog, code, binding=None, **flags)
        runs[name] = (result, capfd.readouterr().out, _stable(events))
    assert runs["on"] == runs["off"]
    assert runs["on"][0] == runner.RunnerResult(ok=True, value={"n": 1}, attempts=1)
    assert "unbound-print" in runs["on"][1]


@_LIVE
def test_live_sandbox_boundary_holds_with_every_flag_on(tool_catalog, tmp_path):
    """Fails if, with the data-flow settings on, sandboxed code reaches the network module
    or writes a host file, or the stop is reported as anything but its own typed error."""
    target = tmp_path / "written.txt"
    cases = {
        "ModuleNotFoundError": "def run(tools, args):\n    import socket\n"
        "    return socket.create_connection(('192.0.2.1', 9), 1)\n",
        "PermissionError": f"def run(tools, args):\n    return open({str(target)!r}, 'w').write('x')\n",
    }
    for error_type, code in cases.items():
        run_dir = tmp_path / error_type
        run_dir.mkdir()
        result, events = _run_task(run_dir, tool_catalog, code, **_ON)
        assert result == runner.RunnerResult(
            ok=False, error_type=error_type, attempts=1, error_line=2
        )
        assert _refusals(events) == []
    assert not target.exists()
