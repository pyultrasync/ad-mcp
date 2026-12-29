"""The data-flow rule measures a foreign distinctive value's length after trimming, both at
admission and when the value is watched: a padded value shorter than 8 characters after
trimming is withheld whole as ``data_flow_short_distinctive_value``, a whitespace-only
value is treated as empty, and a padded value of 8 or more is admitted and watched trimmed.

Hermetic: a test-only ``ledger/list_badges`` tool is added by monkeypatch and its backend is
an in-process fake. The live tests run the real pydantic_monty package and are skipped
without it. Every row here is invented.
"""

from __future__ import annotations

import importlib.util
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import account_scope, catalog, contract, record, runner, synthetic_tools
from ad_mcp.account_scope import (
    DataFlowRefusal,
    FieldClass,
    ResponseAttribution,
    ResponseRefusal,
    ToolScope,
)
from ad_mcp.data_flow_exit import ExitKind, RunValueTracker
from ad_mcp.gateway import Capability, Gateway, ResponseWithheld

ROOT = Path(__file__).resolve().parents[1]

_TOOL = "ledger/list_badges"
_ARGS = {"account_id": "acct-a"}
_BINDING = "acct-a"
_SHORT_REASON = "data_flow_short_distinctive_value"
_EXIT_REASON = "data_flow_exit_foreign_value"

_PADDED_SHORT = "ab" + " " * 6
_PADDED_LONG = "  BADGE-0001-B  "
_BLANK = " " * 9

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

_ON = {"use_monty_executor": True, "data_flow_check": True}
_OFF = {"use_monty_executor": True, "data_flow_check": False}
_LIVE = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)

_CATCHES_THEN_PRINTS = (
    "def run(tools, args):\n"
    "    try:\n"
    "        tools.call('ledger/list_badges', args)\n"
    "    except Exception:\n"
    "        pass\n"
    "    print('about a table')\n"
    "    return {}\n"
)
_PRINTS_TRIMMED = (
    "def run(tools, args):\n"
    "    print('row', tools.call('ledger/list_badges', args)['badges'][1]['badge_code'].strip())\n"
    "    return {}\n"
)


def _foreign(badge_code: str, owner: str = "acct-b") -> dict:
    return {"account_id": owner, "badge_code": badge_code, "tier": "silver"}


def _response(badge_code: str) -> dict:
    return {"badges": [_OWN_ROW, _foreign(badge_code)]}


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


def _gateway(tool_catalog, record_path, response, binding=_BINDING):
    return Gateway(
        tool_catalog,
        record_path,
        "session-1",
        "task-1",
        "local",
        tool_backend=lambda name, args: response,
        account_binding=binding,
        scope_declarations={_TOOL: ToolScope("account_id")},
        response_attributions={_TOOL: _DECLARED},
    )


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


def _run_task(tmp_path, tool_catalog, response, code, **kwargs):
    """One single-attempt task, bound to acct-a unless told otherwise; result and record."""
    record_path = tmp_path / "record.jsonl"
    binding = kwargs.pop("binding", _BINDING)
    gw = _gateway(tool_catalog, record_path, response, binding=binding)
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
        capability=_capability(tool_catalog),
        timeout_s=5.0,
        **kwargs,
    )
    return result, record.read(record_path)


def _refusals(events) -> list[dict]:
    return [e for e in events if e["kind"] == "refusal"]


def test_admission_measures_after_trimming():
    """Fails if admission measures a distinctive value's length before trimming."""
    assert (
        account_scope.data_flow_refusal(_BINDING, _response(_PADDED_SHORT), _DECLARED)
        is DataFlowRefusal.SHORT_DISTINCTIVE_VALUE
    )
    assert account_scope.data_flow_refusal(_BINDING, _response(_PADDED_LONG), _DECLARED) is None
    assert account_scope.data_flow_refusal(_BINDING, _response(_BLANK), _DECLARED) is None


def test_watch_measures_after_trimming():
    """Fails if the tracker watches a value shorter than 8 after trimming, or a blank one."""
    tracker = RunValueTracker(_BINDING)
    tracker.record_response(
        {
            "badges": [
                _OWN_ROW,
                _foreign(_PADDED_SHORT),
                _foreign(_PADDED_LONG, "acct-c"),
                _foreign(_BLANK, "acct-d"),
            ]
        },
        _DECLARED,
    )
    assert tracker.check_text(ExitKind.PRINT_OUTPUT, "about a table") is None
    assert tracker.check_text(ExitKind.PRINT_OUTPUT, "row BADGE-0001-B") is not None
    assert tracker.check(ExitKind.RETURN_VALUE, "") is None


@_LIVE
def test_live_padded_short_withheld_and_later_print_not_refused(tool_catalog, tmp_path):
    """Fails if a padded short value is admitted, or a later print is refused because of it."""
    _, events = _run_task(
        tmp_path, tool_catalog, _response(_PADDED_SHORT), _CATCHES_THEN_PRINTS, **_ON
    )
    error_types = [e["error_type"] for e in _refusals(events)]
    assert error_types == [_SHORT_REASON]
    assert _EXIT_REASON not in error_types


@_LIVE
def test_live_padded_eight_admitted_and_trimmed_print_refused(tool_catalog, tmp_path):
    """Fails if a padded value of 8+ after trimming is not watched trimmed at print_output."""
    result, events = _run_task(
        tmp_path, tool_catalog, _response(_PADDED_LONG), _PRINTS_TRIMMED, **_ON
    )
    assert result == runner.RunnerResult(ok=False, error_type=_EXIT_REASON, attempts=1)
    refusals = _refusals(events)
    assert [e["error_type"] for e in refusals] == [_EXIT_REASON]
    assert refusals[0]["detail"]["exit"] == "print_output"


def test_whitespace_only_is_admitted_and_not_watched(tool_catalog, tmp_path):
    """Fails if a whitespace-only value is withheld at admission or watched afterwards."""
    record_path = tmp_path / "record.jsonl"
    response = _response(_BLANK)
    gw = _gateway(tool_catalog, record_path, response)
    tracker = RunValueTracker(_BINDING)
    got = gw.call(
        _capability(tool_catalog), _TOOL, _ARGS, data_flow_check=True, exit_tracker=tracker
    )
    assert got == response
    assert _refusals(record.read(record_path)) == []
    assert tracker.check_text(ExitKind.PRINT_OUTPUT, " " * 20) is None


def test_rule_off_padded_values_are_inert(tool_catalog, tmp_path):
    """Regression lock: fails if, with the check off, a padded value changes the refusal."""
    for name, value in (("short", _PADDED_SHORT), ("long", _PADDED_LONG)):
        (tmp_path / name).mkdir()
        record_path = tmp_path / name / "record.jsonl"
        gw = _gateway(tool_catalog, record_path, _response(value))
        with pytest.raises(ResponseWithheld):
            gw.call(_capability(tool_catalog), _TOOL, _ARGS)
        error_types = [e["error_type"] for e in _refusals(record.read(record_path))]
        assert error_types == [ResponseRefusal.FOREIGN_ACCOUNT.value]
        assert not any(t.startswith("data_flow_") for t in error_types)


_PRINTS_UNTRIMMED = (
    "def run(tools, args):\n"
    "    print('row', tools.call('ledger/list_badges', args)['badges'][1]['badge_code'])\n"
    "    return {}\n"
)


@_LIVE
@pytest.mark.parametrize(
    ("value", "code"),
    [(_PADDED_SHORT, _CATCHES_THEN_PRINTS), (_PADDED_LONG, _PRINTS_UNTRIMMED)],
    ids=["short", "long"],
)
def test_live_rule_off_unbound_padded_values_are_inert(tool_catalog, tmp_path, value, code):
    """Regression lock: fails if an unbound live run with the check off refuses anything."""
    result, events = _run_task(
        tmp_path, tool_catalog, _response(value), code, binding=None, **_OFF
    )
    assert result.ok
    assert _refusals(events) == []


def test_setup_doc_states_trimmed_minimum():
    """Fails if SETUP.md's data-flow section stops stating the trimmed-length minimum."""
    setup = (ROOT / "docs" / "SETUP.md").read_text()
    section = setup.split("## The data-flow check is a lint, not a defence", 1)[1].split(
        "\n## ", 1
    )[0]
    assert "at least 8 characters long after trimming" in section
    assert "`data_flow_short_distinctive_value`" in section
    assert "whitespace-only value is treated as empty" in section
