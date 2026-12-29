"""The container form at the text exits: a watched value printed inside a list, tuple, set
or dict, or raised in text built from one, is shown escaped as ``repr`` escapes it, and the
substring rule finds it in that form too.

Hermetic: a test-only ``ledger/list_badges`` tool is added by monkeypatch and its backend is
an in-process fake. Every row here is invented. The live tests run the real pydantic_monty
package and are skipped without it.
"""

from __future__ import annotations

import base64
import json
import time
import uuid

import pytest
from test_data_flow_text_exits import (
    _ARGS,
    _BADGES_TOOL,
    _BINDING,
    _DECLARED,
    _LIVE,
    _OFF,
    _ON,
    _REASON,
    _TOOL,
    _operation,
    _refusals,
)

from ad_mcp import catalog, monty_executor, record, runner, synthetic_tools
from ad_mcp.account_scope import FieldClass, ToolScope
from ad_mcp.data_flow_exit import ExitKind, RunValueTracker, container_form, normalise
from ad_mcp.gateway import Capability, Gateway

_VALUE = "Line\nIt's \"q\" \\b-77"
_FOREIGN = {"account_id": "acct-b", "badge_code": _VALUE, "tier": "silver"}
_OWN = {"account_id": "acct-a", "badge_code": "x1", "tier": "gold"}
_OWN_SAME = {**_OWN, "badge_code": _VALUE}
_READ = "    code = tools.call('ledger/list_badges', args)['badges'][1]['badge_code']\n"


@pytest.fixture
def tool_catalog(monkeypatch):
    monkeypatch.setitem(synthetic_tools.TOOLS, "list_badges", _BADGES_TOOL)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    return catalog.build_catalog()


def _source(stmt: str) -> str:
    return "def run(tools, args):\n" + _READ + "    " + stmt + "\n    return {}\n"


def _run(tmp_path, tool_catalog, code, rows, binding=_BINDING, **flags):
    """One single-attempt task whose backend returns ``rows``; the result and the record."""
    record_path = tmp_path / "record.jsonl"
    gw = Gateway(
        tool_catalog,
        record_path,
        "session-1",
        "task-1",
        "local",
        tool_backend=lambda name, args: {"badges": rows},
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
        args=dict(_ARGS),
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=capability,
        timeout_s=5.0,
        **flags,
    )
    return result, record.read(record_path)


def _assert_refused(result, events, exit_name: str) -> None:
    """One value-free refusal at ``exit_name``; neither form is in the record or result."""
    assert result == runner.RunnerResult(ok=False, error_type=_REASON, attempts=1)
    assert [(e["error_type"], e["detail"]) for e in _refusals(events)] == [
        (_REASON, {"exit": exit_name, "field_class": "distinctive", "pep": "data_flow_exit"})
    ]
    for text in (json.dumps(events).casefold(), repr(result).casefold()):
        assert normalise(_VALUE) not in text
        assert container_form(_VALUE) not in text
    for event in events:
        record.validate_event(event)


@_LIVE
def test_container_form_is_what_live_monty_prints():
    """Fails if live Monty prints a str inside a container other than as container_form."""
    for v in (_VALUE, "only'apos-1", 'only"dq-22', "tab\there-3"):
        for tmpl in ("print([v])", "print({'k': v})", "print({v: 1})", "print((v,))"):
            sink: list[str] = []
            code = "def run(tools, args):\n    v = args['v']\n    " + tmpl + "\n    return 1\n"
            res = monty_executor.run(code, "run", {"v": v}, lambda n, a: {}, 5.0, print_sink=sink)
            assert res.outcome == "ok"
            printed = "".join(sink).casefold()
            assert container_form(v) in printed, printed
            if v == _VALUE and tmpl == "print([v])":
                assert normalise(_VALUE) not in printed


def test_check_text_finds_the_container_form():
    """Fails if check_text misses the container form or refuses another encoding."""
    tracker = RunValueTracker(_BINDING)
    tracker.record_row(_OWN, _DECLARED)
    tracker.record_row(_FOREIGN, _DECLARED)
    for text in (str([_VALUE]) + "\n", str({"k": _VALUE})):
        refusal = tracker.check_text(ExitKind.PRINT_OUTPUT, text)
        assert refusal is not None
        assert refusal.exit is ExitKind.PRINT_OUTPUT
        assert refusal.field_class is FieldClass.DISTINCTIVE
    assert tracker.check_text(ExitKind.ERROR_TEXT, "ValueError: " + str({"k": _VALUE}))
    encoded = base64.b64encode(_VALUE.encode()).decode() + "\n"
    assert tracker.check_text(ExitKind.PRINT_OUTPUT, encoded) is None
    assert tracker.check_text(ExitKind.PRINT_OUTPUT, "['nothing', 'here']\n") is None

    permitted = RunValueTracker(_BINDING)
    permitted.record_row(_OWN, _DECLARED)
    permitted.record_row(_FOREIGN, _DECLARED)
    permitted.record_row(_OWN_SAME, _DECLARED)
    assert permitted.check_text(ExitKind.PRINT_OUTPUT, str([_VALUE]) + "\n") is None


@_LIVE
@pytest.mark.parametrize(
    ("stmt", "exit_name"),
    [
        ("print([code])", "print_output"),
        ("print({'k': code})", "print_output"),
        ("raise ValueError(str({'k': code}))", "error_text"),
    ],
)
def test_live_container_print_and_raise_are_refused(tmp_path, tool_catalog, capfd, stmt, exit_name):
    """Fails if a foreign value printed or raised in a container passes the text exits."""
    result, events = _run(tmp_path, tool_catalog, _source(stmt), [_OWN, _FOREIGN], **_ON)
    _assert_refused(result, events, exit_name)
    assert container_form(_VALUE) not in capfd.readouterr().out.casefold()


@_LIVE
def test_live_own_row_permits_the_container_print(tmp_path, tool_catalog):
    """Fails if a value the bound account's own row holds is refused in container form."""
    for i, stmt in enumerate(("print([code])", "print({'k': code})")):
        path = tmp_path / str(i)
        path.mkdir()
        result, events = _run(path, tool_catalog, _source(stmt), [_OWN_SAME, _FOREIGN], **_ON)
        assert result.ok
        assert _refusals(events) == []


@_LIVE
def test_live_setting_off_container_print_is_inert(tmp_path, tool_catalog):
    """Fails if the container-form match acts with the setting off and no binding."""
    code = _source("print([code])")
    result, events = _run(tmp_path, tool_catalog, code, [_OWN, _FOREIGN], binding=None, **_OFF)
    assert result.ok
    assert _refusals(events) == []
