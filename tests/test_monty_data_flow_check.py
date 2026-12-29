"""The data-flow check's admission half, behind the one switch ``AD_MCP_DATA_FLOW_CHECK``:
under the account binding on Monty, a foreign response reaches operation code only from a
fully declared tool with flat, owned rows whose foreign distinctive values are long enough;
everything else stays withheld, and off Monty the switch admits nothing. The same switch
turns on the exit checks, so a run that is admitted a foreign row is also checked on exit.

Hermetic: a test-only ``ledger/list_badges`` tool is added by monkeypatch, its backend is
an in-process fake, and every executor is replaced at its ``run`` attribute, so no Monty,
container runtime or network is needed. Every row here is invented.
"""

from __future__ import annotations

import dataclasses
import inspect
import time
import uuid
from pathlib import Path

import pytest
from dotenv import dotenv_values

from ad_mcp import (
    catalog,
    cli,
    container_executor,
    contract,
    executor,
    gateway,
    monty_executor,
    record,
    runner,
    synthetic_tools,
)
from ad_mcp.account_scope import (
    RESPONSE_ATTRIBUTIONS,
    DataFlowRefusal,
    FieldClass,
    ResponseAttribution,
    ResponseRefusal,
    ToolScope,
)
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import WITHHELD_REASON, Capability, Gateway, Refused, ResponseWithheld
from ad_mcp.settings import Settings, load_settings

ROOT = Path(__file__).resolve().parents[1]

_TOOL = "ledger/list_badges"
_ARGS = {"account_id": "acct-a"}
_BINDING = "acct-a"
_KEY = "AD_MCP_DATA_FLOW_CHECK"
_EXIT_REASON = "data_flow_exit_foreign_value"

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
_FOREIGN_ROW = {"account_id": "acct-b", "badge_code": "BADGE-0001-B", "tier": "silver"}
_ADMITTED = {
    "badges": [
        _OWN_ROW,
        _FOREIGN_ROW,
        {"account_id": "acct-c", "badge_code": "", "tier": "gold"},
        {"account_id": "acct-d", "badge_code": None, "tier": None},
    ]
}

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

_MODULES = (executor, container_executor, monty_executor)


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


class _FakeBackend:
    """Answers every call with one fixed invented response; ledger tools are refused."""

    def __init__(self, response) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._response = response

    def __call__(self, name, args):
        assert name == "list_badges", "the ledger tools are never called here"
        self.calls.append((name, args))
        return self._response


def _gateway(tool_catalog, record_path, response, attribution=_DECLARED, binding=_BINDING):
    return Gateway(
        tool_catalog,
        record_path,
        "session-1",
        "task-1",
        "local",
        tool_backend=_FakeBackend(response),
        account_binding=binding,
        scope_declarations={_TOOL: ToolScope("account_id")},
        response_attributions={_TOOL: attribution},
    )


def _refusal_types(record_path) -> list[str]:
    return [e["error_type"] for e in record.read(record_path) if e["kind"] == "refusal"]


def _assert_withheld(tool_catalog, tmp_path, response, expected, attribution=_DECLARED):
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, record_path, response, attribution)
    with pytest.raises(ResponseWithheld) as exc:
        gw.call(_capability(tool_catalog), _TOOL, _ARGS, data_flow_check=True)
    assert exc.value.args == (WITHHELD_REASON,)
    assert exc.value.reason == WITHHELD_REASON
    assert _refusal_types(record_path) == [expected]


def _run(record_path, gw, cap, **flags):
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": _OPERATION["name"], "parameters": {}},
        operation=_OPERATION,
        args=dict(_ARGS),
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=cap,
        timeout_s=5.0,
        **flags,
    )


def _raise(**kw):
    raise AssertionError("this executor must not run")


def _patch_all_raise(monkeypatch) -> None:
    for module in _MODULES:
        monkeypatch.setattr(module, "run", _raise)


def _fake_monty(**kw):
    """Stands in for Monty: call the tool once, as the operation code would."""
    try:
        value = kw["tool_caller"](_TOOL, dict(kw["args"]))
    except Refused as error:
        return ExecutionResult("ok", value={}, tool_refusal_reason=error.reason)
    return ExecutionResult("ok", value=value)


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, False),
        ({_KEY: "0"}, False),
        ({_KEY: "true"}, False),
        ({_KEY: "1"}, True),
        ({_KEY: ""}, False),
        ({_KEY: "11"}, False),
        ({_KEY: " 1 "}, True),
    ],
    ids=["unset", "zero", "true", "one", "blank", "eleven", "padded-one"],
)
def test_setting_defaults_off(env, expected):
    """Fails if the data-flow check is on by default or for any value other than exactly '1'."""
    assert load_settings(env).data_flow_check is expected


def test_env_example_opt_in_is_commented_out():
    """Fails if the switch is missing from .env.example or becomes a live key there."""
    path = ROOT / ".env.example"
    assert f"# {_KEY}=" in path.read_text().splitlines()
    assert _KEY not in dotenv_values(path)


@pytest.mark.parametrize(
    ("module", "flags"),
    [(executor, {}), (container_executor, {"use_container_executor": True})],
    ids=["default", "container"],
)
def test_setting_on_off_monty_withholds_as_when_off(
    tool_catalog, tmp_path, monkeypatch, module, flags
):
    """Fails if, off the Monty executor, the switch stops the attempt, admits foreign rows,
    or changes the refusal a foreign result is withheld with."""
    _patch_all_raise(monkeypatch)
    monkeypatch.setattr(module, "run", _fake_monty)
    received: list[dict] = []
    original = Gateway.call

    def spy(self, capability, name, call_args, **kwargs):
        received.append(kwargs)
        return original(self, capability, name, call_args, **kwargs)

    monkeypatch.setattr(Gateway, "call", spy)
    expected = runner.RunnerResult(ok=False, error_type=WITHHELD_REASON, attempts=1)
    seen: dict[str, list[dict]] = {}
    for label, switch in (("on", {"data_flow_check": True}), ("off", {})):
        (tmp_path / label).mkdir()
        record_path = tmp_path / label / "record.jsonl"
        gw = _gateway(tool_catalog, record_path, _ADMITTED)
        received.clear()
        result = _run(record_path, gw, _capability(tool_catalog), **switch, **flags)
        seen[label] = list(received)
        assert result == expected
        assert _refusal_types(record_path) == [ResponseRefusal.FOREIGN_ACCOUNT.value]
        attempts = [e for e in record.read(record_path) if e["kind"] == "attempt"]
        assert [e["outcome"] for e in attempts] == ["refused"]
    assert [set(kwargs) for kwargs in seen["on"]] == [{"exit_tracker"}]
    assert seen["off"] == [{}]


def test_fully_declared_foreign_rows_reach_operation_code(tool_catalog, tmp_path, monkeypatch):
    """Fails if, with the one switch on under Monty, fully declared foreign rows are not
    admitted to the code, or the same run is not refused when it returns them."""
    captured = []

    def _capturing_monty(**kw):
        exec_result = _fake_monty(**kw)
        captured.append(exec_result.value)
        return exec_result

    _patch_all_raise(monkeypatch)
    monkeypatch.setattr(monty_executor, "run", _capturing_monty)
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, record_path, _ADMITTED)
    result = _run(
        record_path,
        gw,
        _capability(tool_catalog),
        use_monty_executor=True,
        data_flow_check=True,
    )
    assert captured == [_ADMITTED]
    assert _FOREIGN_ROW in captured[0]["badges"]
    assert result == runner.RunnerResult(ok=False, error_type=_EXIT_REASON, attempts=1)
    refusals = [e for e in record.read(record_path) if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == [_EXIT_REASON]
    assert refusals[0]["detail"]["exit"] == "return_value"


def test_not_fully_declared_is_withheld(tool_catalog, tmp_path):
    """Fails if a tool with no field_classes lets foreign rows through."""
    bare = ResponseAttribution("badges", True, "account_id")
    _assert_withheld(
        tool_catalog,
        tmp_path,
        {"badges": [_OWN_ROW, _FOREIGN_ROW]},
        DataFlowRefusal.TOOL_NOT_FULLY_DECLARED.value,
        attribution=bare,
    )


def test_undeclared_extra_field_is_withheld(tool_catalog, tmp_path):
    """Fails if a row field outside field_classes lets foreign rows through."""
    extra = {**_FOREIGN_ROW, "note": "an undeclared field"}
    _assert_withheld(
        tool_catalog,
        tmp_path,
        {"badges": [_OWN_ROW, extra]},
        DataFlowRefusal.TOOL_NOT_FULLY_DECLARED.value,
    )


def test_row_not_flat_is_withheld(tool_catalog, tmp_path):
    """Fails if a nested row value lets foreign rows through."""
    nested = {**_FOREIGN_ROW, "tier": {"level": "silver"}}
    _assert_withheld(
        tool_catalog, tmp_path, {"badges": [nested]}, DataFlowRefusal.ROW_NOT_FLAT.value
    )


def test_row_without_owner_is_withheld(tool_catalog, tmp_path):
    """Fails if a row with no owner beside a foreign row lets the response through."""
    ownerless = {"badge_code": "BADGE-0002-X", "tier": "gold"}
    _assert_withheld(
        tool_catalog,
        tmp_path,
        {"badges": [_FOREIGN_ROW, ownerless]},
        DataFlowRefusal.ROW_WITHOUT_OWNER.value,
    )


def test_short_distinctive_is_withheld(tool_catalog, tmp_path):
    """Fails if a foreign distinctive value shorter than 8 characters reaches the code."""
    short = {**_FOREIGN_ROW, "badge_code": "abc1234"}
    _assert_withheld(
        tool_catalog,
        tmp_path,
        {"badges": [_OWN_ROW, short]},
        DataFlowRefusal.SHORT_DISTINCTIVE_VALUE.value,
    )


def test_direct_call_without_keyword_stays_foreign(tool_catalog, tmp_path):
    """Fails if a direct gateway call with no keyword admits foreign rows."""
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, record_path, _ADMITTED)
    with pytest.raises(ResponseWithheld) as exc:
        gw.call(_capability(tool_catalog), _TOOL, _ARGS)
    assert exc.value.args == (WITHHELD_REASON,)
    assert _refusal_types(record_path) == [ResponseRefusal.FOREIGN_ACCOUNT.value]


def test_runner_with_check_off_stays_foreign(tool_catalog, tmp_path, monkeypatch):
    """Fails if a Monty run with the check off admits foreign rows to the code."""
    _patch_all_raise(monkeypatch)
    monkeypatch.setattr(monty_executor, "run", _fake_monty)
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, record_path, _ADMITTED)
    result = _run(
        record_path,
        gw,
        _capability(tool_catalog),
        use_monty_executor=True,
        data_flow_check=False,
    )
    assert not result.ok
    assert result.error_type == WITHHELD_REASON
    events = record.read(record_path)
    attempts = [e for e in events if e["kind"] == "attempt"]
    assert [e["outcome"] for e in attempts] == ["refused"]
    assert _refusal_types(record_path) == [ResponseRefusal.FOREIGN_ACCOUNT.value]


def test_own_account_response_unchanged_with_check_on(tool_catalog, tmp_path):
    """Fails if the check alters an own-account-only response."""
    record_path = tmp_path / "record.jsonl"
    response = {"badges": [_OWN_ROW]}
    gw = _gateway(tool_catalog, record_path, response)
    assert gw.call(_capability(tool_catalog), _TOOL, _ARGS, data_flow_check=True) == response
    assert _refusal_types(record_path) == []


def test_unbound_gateway_unchanged_with_check_on(tool_catalog, tmp_path):
    """Fails if the check alters a response on a gateway with no account binding."""
    record_path = tmp_path / "record.jsonl"
    response = {"badges": [{**_FOREIGN_ROW, "badge_code": "abc"}]}
    gw = _gateway(tool_catalog, record_path, response, binding=None)
    assert gw.call(_capability(tool_catalog), _TOOL, _ARGS, data_flow_check=True) == response
    assert _refusal_types(record_path) == []


def test_check_is_load_bearing(tool_catalog, tmp_path, monkeypatch):
    """Fails if the short-distinctive withhold does not come from data_flow_refusal."""
    monkeypatch.setattr(gateway, "data_flow_refusal", lambda *a: None)
    record_path = tmp_path / "record.jsonl"
    response = {"badges": [_OWN_ROW, {**_FOREIGN_ROW, "badge_code": "abc1234"}]}
    gw = _gateway(tool_catalog, record_path, response)
    assert gw.call(_capability(tool_catalog), _TOOL, _ARGS, data_flow_check=True) == response


def test_refusal_types_stay_separate():
    """Fails if ResponseRefusal grows, the kinds overlap, or a ledger tool gets field_classes."""
    assert len(ResponseRefusal) == 2
    flow = {member.value for member in DataFlowRefusal}
    assert flow.isdisjoint({member.value for member in ResponseRefusal})
    assert WITHHELD_REASON not in flow
    ledger = [a for key, a in RESPONSE_ATTRIBUTIONS.items() if key.startswith("ledger/")]
    assert ledger
    for attribution in ledger:
        assert isinstance(attribution, ResponseAttribution)
        assert attribution.field_classes == ()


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

    monkeypatch.delenv(_KEY)
    cli.main(["run-example", "--record", str(path)])
    assert calls[-1]["data_flow_check"] is False
    capsys.readouterr()


def test_runner_has_no_admit_only_knob():
    """Fails if the runner or Settings regains a way to switch admission without the exits."""
    params = inspect.signature(runner.run_task).parameters
    assert "data_flow_check" in params
    assert "monty_data_flow_check" not in params
    assert "data_flow_exit_check" not in params
    fields = {f.name for f in dataclasses.fields(Settings)}
    assert not [name for name in fields if "value" in name]
    assert "data_flow_check" in fields
    assert "monty_data_flow_check" not in fields
    assert "data_flow_exit_check" not in fields
