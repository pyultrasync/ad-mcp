"""``cli.run_submitted_operation``'s ``data_flow_check`` keyword and the ``run-submitted-code``
command's ``AD_MCP_DATA_FLOW_CHECK`` setting.

Hermetic: a test-only ``ledger/list_badges`` tool is added by monkeypatch, the CLI module's
``Gateway`` is substituted by a subclass with an in-process backend and declarations, and
Monty is replaced by a fake (the one live test runs the real pydantic_monty package and is
skipped without it). Every row here is invented.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
from pathlib import Path

import pytest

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
from ad_mcp.account_scope import FieldClass, ResponseAttribution, ToolScope
from ad_mcp.executor import ExecutionResult

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"

_TOOL = "ledger/list_badges"
_ARGS = {"account_id": "acct-a"}
_BINDING = "acct-a"
_REASON = "data_flow_exit_foreign_value"
_MARKER = "BADGE-0001-B"
_QUOTED = f"failed on '{_MARKER}' at step 2"
_MARKER_ARGS = {"account_id": "acct-a", "note": _MARKER}
_KEY = "AD_MCP_DATA_FLOW_CHECK"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"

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


@pytest.fixture
def spied(monkeypatch) -> list:
    """Every Gateway the CLI module builds, in construction order, each with the test-only
    backend and the list_badges declarations."""
    built: list = []

    class SpyGateway(gateway.Gateway):
        def __init__(self, *args, **kw) -> None:
            kw.pop("tool_backend", None)  # the entry passes its own (None); this spy replaces it
            super().__init__(
                *args,
                tool_backend=lambda name, a: _ADMITTED,
                scope_declarations={_TOOL: ToolScope("account_id")},
                response_attributions={_TOOL: _DECLARED},
                **kw,
            )
            built.append(self)

    monkeypatch.setattr(cli, "Gateway", SpyGateway)
    return built


def _operation(tool_catalog) -> dict:
    """The example operation reshaped into a session-private list_badges primitive."""
    operation = json.loads(EXAMPLE.read_text())
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    operation["code"] = "def run(tools, args):\n    return {}\n"
    operation["code_sha256"] = contract.code_sha256(operation["code"])
    operation["dependencies"] = [
        {
            "tool": _TOOL,
            "schema_sha256": tool_catalog[_TOOL].schema_sha256,
            "effect_class": "read_only",
        }
    ]
    operation["inputs"] = {"type": "object"}
    operation["outputs"] = {}
    return operation


def _raise(*args, **kw):
    raise AssertionError("this executor must not run")


def _fake(monkeypatch, finish, first=_ADMITTED) -> tuple[list, list, list]:
    """Replace Monty with a fake that reads ``_TOOL`` first, then returns ``finish(kw, call)``.

    ``call(tool, args)`` is the runner's tool_caller with a refusal caught: its reason is
    appended to the returned ``seen`` list and None is returned. The first call's result is
    appended to the returned ``firsts`` list."""
    for module in (executor, container_executor):
        monkeypatch.setattr(module, "run", _raise)
    calls: list = []
    seen: list = []
    firsts: list = []

    def _fake_monty(**kw):
        calls.append(kw)

        def call(tool, a):
            try:
                return kw["tool_caller"](tool, a)
            except gateway.Refused as error:
                seen.append(error.reason)
                return None

        firsts.append(call(_TOOL, dict(_ARGS)))
        assert firsts[-1] == first
        return finish(kw, call)

    monkeypatch.setattr(monty_executor, "run", _fake_monty)
    return calls, seen, firsts


def _submit(tmp_path, tool_catalog, **kw):
    return cli.run_submitted_operation(
        _operation(tool_catalog),
        dict(_ARGS),
        record_path=tmp_path / "record.jsonl",
        monty_runs_generated_unreviewed=True,
        account_binding=_BINDING,
        **kw,
    )


def _ok(value):
    return ExecutionResult("ok", value=value)


def _call_then_ok(*call_args):
    def finish(kw, call):
        call(*call_args)
        return _ok({})

    return finish


def _print_then_ok(kw, call):
    kw["print_sink"].append(f"row {_MARKER}\n")
    return _ok({})


_EXITS = [
    ("tool_name", _call_then_ok(_MARKER, {})),
    ("tool_argument", _call_then_ok(_TOOL, dict(_MARKER_ARGS))),
    ("return_value", lambda kw, call: _ok({"code": _MARKER})),
    (
        "error_type",
        lambda kw, call: ExecutionResult(
            "error", error_type=f"Err{_MARKER}", error_message="plain failure"
        ),
    ),
    (
        "error_text",
        lambda kw, call: ExecutionResult("error", error_type="ValueError", error_message=_QUOTED),
    ),
    ("print_output", _print_then_ok),
    ("record_event", lambda kw, call: _ok({"note": f"see {_MARKER}"})),
]
_FAILING_EXITS = {"return_value", "error_type", "error_text", "print_output", "record_event"}


def test_entry_parameter_keyword_only_default_off():
    """Fails if data_flow_check is positional or defaults to anything but False."""
    parameter = inspect.signature(cli.run_submitted_operation).parameters["data_flow_check"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is False


@pytest.mark.parametrize(("exit_name", "finish"), _EXITS, ids=[name for name, _ in _EXITS])
def test_entry_refuses_foreign_value_at_every_exit(
    exit_name, finish, tmp_path, monkeypatch, tool_catalog, spied
):
    """Fails if the entry stops handing data_flow_check to the runner (the setting is set
    off, so only the parameter counts), the fully declared multi-account result is not
    admitted, or a foreign value leaves through any of the seven exits."""
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setenv(_KEY, "0")
    _calls, seen, firsts = _fake(monkeypatch, finish)
    outcome = _submit(tmp_path, tool_catalog, data_flow_check=True)
    assert [g.account_binding for g in spied] == [_BINDING]
    assert firsts == [_ADMITTED]
    events = record.read(tmp_path / "record.jsonl")
    refusals = [e for e in events if e["kind"] == "refusal" and e["error_type"] == _REASON]
    assert len(refusals) == 1
    assert refusals[0]["detail"]["exit"] == exit_name
    assert refusals[0]["detail"]["field_class"] == "distinctive"
    if exit_name in _FAILING_EXITS:
        assert outcome.kind == "failed"
        assert outcome.reason == _REASON
    else:
        assert seen == [_REASON]
    for text in (json.dumps(events), repr(outcome)):
        assert _MARKER.casefold() not in text.casefold()
    for event in events:
        record.validate_event(event)


def test_entry_off_with_binding_unchanged(tmp_path, monkeypatch, tool_catalog, spied):
    """Fails if the entry reads the setting itself, hands Monty a print sink with the check
    off, or admits a multi-account result without the check."""
    monkeypatch.setenv(_KEY, "1")
    passed: list = []
    original = runner.run_task

    def _spy(**kw):
        passed.append(kw)
        return original(**kw)

    monkeypatch.setattr(cli.runner, "run_task", _spy)
    calls, seen, firsts = _fake(monkeypatch, lambda kw, call: _ok({}), first=None)
    _submit(tmp_path, tool_catalog)
    assert firsts == [None]
    assert passed[0]["data_flow_check"] is False
    assert "print_sink" not in calls[0]
    assert seen == [gateway.WITHHELD_REASON]
    events = record.read(tmp_path / "record.jsonl")
    assert [e for e in events if e["kind"] == "refusal" and e["error_type"] == _REASON] == []


@_LIVE
def test_entry_on_without_binding_unchanged(tmp_path, monkeypatch):
    """Fails if, unbound, data_flow_check on changes the shipped example's value or adds a
    refusal."""
    for module in (executor, container_executor):
        monkeypatch.setattr(module, "run", _raise)
    passed: list = []
    original = runner.run_task

    def _spy(**kw):
        passed.append(kw)
        return original(**kw)

    monkeypatch.setattr(runner, "run_task", _spy)
    operation = json.loads(EXAMPLE.read_text())
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    operation["code_sha256"] = contract.code_sha256(operation["code"])
    record_path = tmp_path / "record.jsonl"
    outcome = cli.run_submitted_operation(
        operation,
        {"customer_id": "c-001"},
        record_path=record_path,
        monty_runs_generated_unreviewed=True,
        data_flow_check=True,
    )
    assert outcome == cli.SubmittedOutcome(
        "completed", value={"customer_id": "c-001", "open_amount_cents": 134999}
    )
    assert passed[0]["data_flow_check"] is True
    assert [e for e in record.read(record_path) if e["kind"] == "refusal"] == []


@pytest.mark.parametrize(
    ("env", "expected"), [("1", True), ("true", False), ("0", False), ("", False), (None, False)]
)
def test_command_passes_setting_only_for_exactly_1(env, expected, tmp_path, monkeypatch, capsys):
    """Fails if the command passes data_flow_check on for anything but exactly '1'."""
    captured: list = []

    def _entry(operation, args, **kw):
        captured.append(kw)
        return cli.SubmittedOutcome("completed", value=1)

    monkeypatch.setattr(cli, "run_submitted_operation", _entry)
    if env is None:
        monkeypatch.delenv(_KEY, raising=False)
    else:
        monkeypatch.setenv(_KEY, env)
    operation = json.loads(EXAMPLE.read_text())
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    operation["code_sha256"] = contract.code_sha256(operation["code"])
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(operation))
    cli.main(["run-submitted-code", str(path), "--record", str(tmp_path / "record.jsonl")])
    assert captured[0]["data_flow_check"] is expected
    capsys.readouterr()
