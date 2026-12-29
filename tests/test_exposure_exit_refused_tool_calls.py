"""An Exposure keeps no tool call the gateway refused with a data-flow exit reason, whose name
or args may hold a foreign value; every other refused or forwarded call stays captured, and
with the rule off every entry is kept.

Hermetic: a test-only ``ledger/list_badges`` tool is added by monkeypatch and its backend is
an in-process fake. The live tests run the real pydantic_monty package and are skipped
without it. Every row here is invented.
"""

from __future__ import annotations

import importlib.util
import json
import time
import uuid

import pytest

from ad_mcp import catalog, contract, gateway, monty_executor, record, runner, synthetic_tools
from ad_mcp.account_scope import FieldClass, ResponseAttribution, ToolScope
from ad_mcp.data_flow_exit import ExitRefusalReason
from ad_mcp.gateway import Capability, Gateway, Refused, ResponseWithheld

_TOOL = "ledger/list_badges"
_ARGS = {"account_id": "acct-a"}
_BINDING = "acct-a"
_MARKER = "BADGE-0001-B"
_EXIT_REASONS = {r.value for r in ExitRefusalReason}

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


def _run_task(tmp_path, tool_catalog, code, data_flow_check):
    """One single-attempt Monty task under binding acct-a with an Exposure; returns the
    result, the Exposure and the record's events."""
    record_path = tmp_path / "record.jsonl"
    gw = Gateway(
        tool_catalog,
        record_path,
        "session-1",
        "task-1",
        "local",
        tool_backend=lambda name, args: _ADMITTED,
        account_binding=_BINDING,
        scope_declarations={_TOOL: ToolScope("account_id")},
        response_attributions={_TOOL: _DECLARED},
    )
    capability = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={_TOOL: tool_catalog[_TOOL].schema_sha256},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )
    exposure = monty_executor.Exposure({}, tmp_path)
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
        use_monty_executor=True,
        data_flow_check=data_flow_check,
        monty_exposure=exposure,
    )
    return result, exposure, record.read(record_path)


def _assert_marker_absent(exposure, events) -> None:
    for text in (repr(exposure.tool_calls), "".join(exposure.logs), json.dumps(events)):
        assert _MARKER.casefold() not in text.casefold()


_FOREIGN_ARG = (
    "def run(tools, args):\n"
    "    rows = tools.call('ledger/list_badges', {'account_id': 'acct-a'})\n"
    "    marker = rows['badges'][1]['badge_code']\n"
    "    tools.call('ledger/list_badges', {'account_id': 'acct-a', 'note': marker})\n"
    "    return {}\n"
)
_FOREIGN_NAME = (
    "def run(tools, args):\n"
    "    rows = tools.call('ledger/list_badges', {'account_id': 'acct-a'})\n"
    "    marker = rows['badges'][1]['badge_code']\n"
    "    tools.call([marker], {'account_id': 'acct-a'})\n"
    "    return {}\n"
)


@_LIVE
def test_foreign_value_tool_argument_is_not_captured(tool_catalog, tmp_path):
    """Fails if a call refused for a foreign value in its args stays in tool_calls, or the
    value reaches the Exposure's logs or the record."""
    result, exposure, events = _run_task(tmp_path, tool_catalog, _FOREIGN_ARG, True)
    assert result.ok is False
    assert result.error_type == ExitRefusalReason.FOREIGN_VALUE.value
    assert exposure.tool_calls == [(_TOOL, {"account_id": "acct-a"})]
    _assert_marker_absent(exposure, events)


@_LIVE
def test_non_string_tool_name_is_not_captured(tool_catalog, tmp_path):
    """Fails if a call refused for a non-string tool name stays in tool_calls, or the value
    reaches the Exposure's logs or the record."""
    result, exposure, events = _run_task(tmp_path, tool_catalog, _FOREIGN_NAME, True)
    assert result.ok is False
    assert result.error_type == ExitRefusalReason.TOOL_NAME_NOT_STRING.value
    assert exposure.tool_calls == [(_TOOL, {"account_id": "acct-a"})]
    _assert_marker_absent(exposure, events)


@_LIVE
def test_other_refusal_is_still_captured(tool_catalog, tmp_path):
    """Fails if a call refused for a reason other than a data-flow exit is dropped."""
    code = (
        "def run(tools, args):\n"
        "    tools.call('ledger/get_customer', {'customer_id': 'cust-x'})\n"
        "    return {}\n"
    )
    result, exposure, _ = _run_task(tmp_path, tool_catalog, code, True)
    assert result.error_type not in _EXIT_REASONS
    assert exposure.tool_calls == [("ledger/get_customer", {"customer_id": "cust-x"})]


@_LIVE
def test_forwarded_call_is_still_captured(tool_catalog, tmp_path):
    """Fails if a forwarded call is dropped from tool_calls."""
    code = (
        "def run(tools, args):\n"
        "    tools.call('ledger/list_badges', {'account_id': 'acct-a'})\n"
        "    return {}\n"
    )
    _, exposure, _ = _run_task(tmp_path, tool_catalog, code, True)
    assert exposure.tool_calls == [(_TOOL, {"account_id": "acct-a"})]


@_LIVE
def test_rule_off_keeps_every_entry(tool_catalog, tmp_path):
    """Regression lock: fails if, with the data-flow check off, any entry is dropped."""
    code = (
        "def run(tools, args):\n"
        "    try:\n"
        "        tools.call('ledger/list_badges', {'account_id': 'acct-a', 'note': 'BADGE-0001-B'})\n"
        "    except Exception:\n"
        "        pass\n"
        "    return {}\n"
    )
    _, exposure, _ = _run_task(tmp_path, tool_catalog, code, False)
    assert exposure.tool_calls == [(_TOOL, {"account_id": "acct-a", "note": _MARKER})]


_CATCHES = (
    "def run(tools, args):\n"
    "    try:\n"
    "        tools.call('ledger/x', {'k': 'v'})\n"
    "    except Exception:\n"
    "        pass\n"
    "    return {}\n"
)


@_LIVE
@pytest.mark.parametrize(
    "reason",
    [
        ExitRefusalReason.FOREIGN_VALUE.value,
        ExitRefusalReason.TOOL_NAME_NOT_STRING.value,
        "tool_not_in_capability",
        gateway.WITHHELD_REASON,
    ],
)
def test_only_exit_refusals_are_dropped(tmp_path, reason):
    """Fails if an exit refusal's entry is kept, or any other refusal's entry is dropped."""

    def _refuse(name, args):
        if reason == gateway.WITHHELD_REASON:
            raise ResponseWithheld()
        raise Refused(reason)

    exposure = monty_executor.Exposure({}, tmp_path)
    result = monty_executor.run(_CATCHES, "run", {}, _refuse, 5.0, exposure=exposure)
    if reason in _EXIT_REASONS:
        assert exposure.tool_calls == []
    else:
        assert exposure.tool_calls == [("ledger/x", {"k": "v"})]
    assert result.tool_refusal_reason == reason
