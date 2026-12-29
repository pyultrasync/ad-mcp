"""``ad-mcp run-operation`` passes the one switch ``AD_MCP_DATA_FLOW_CHECK`` to the runner.

Hermetic: the external session is ``tests/test_run_operation.py``'s ASGI stub, a test-only
``ledger/list_badges`` tool is added by monkeypatch, and the Monty executor is replaced at
its ``run`` attribute, so no Monty, container runtime or network is needed. Every row here
is invented.
"""

from __future__ import annotations

import json

import pytest
from test_run_operation import _KEY_SCHEMA, _argv, _configure, _write_op

from ad_mcp import (
    catalog,
    cli,
    container_executor,
    executor,
    external_admission,
    gateway,
    monty_executor,
    record,
    runner,
    synthetic_tools,
)
from ad_mcp.account_scope import FieldClass, ResponseAttribution, ResponseRefusal, ToolScope
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Refused

_TOOL = "ledger/list_badges"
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
_MARKER_ARGS = {"account_id": "acct-a", "note": _MARKER}

_CLI_ARG = 'account_id="acct-a"'
_CODE = "def run(tools, args):\n    return tools.call('ledger/list_badges', args)\n"


def _raise(*args, **kw):
    raise AssertionError("this executor must not run")


@pytest.fixture
def badges(monkeypatch):
    """The catalog with the test-only list_badges tool; every real executor raises."""
    monkeypatch.setitem(synthetic_tools.TOOLS, "list_badges", _BADGES_TOOL)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    monkeypatch.delenv(_KEY, raising=False)
    for module in (executor, container_executor, monty_executor):
        monkeypatch.setattr(module, "run", _raise)
    return catalog.build_catalog()


@pytest.fixture
def built(monkeypatch) -> list:
    """Every Gateway the CLI module builds, with list_badges fully declared and faked."""
    gateways: list = []

    def backend(name, args):
        assert name == "list_badges"
        return _ADMITTED

    class SpyGateway(gateway.Gateway):
        def __init__(self, *args, **kw) -> None:
            kw["tool_backend"] = backend
            kw["scope_declarations"] = {_TOOL: ToolScope("account_id")}
            kw["response_attributions"] = {_TOOL: _DECLARED}
            super().__init__(*args, **kw)
            gateways.append(self)

    monkeypatch.setattr(cli, "Gateway", SpyGateway)
    return gateways


def _op(tmp_path, tool_catalog):
    return _write_op(
        tmp_path,
        code=_CODE,
        name="fixtures.list_badges",
        dependencies=[
            {
                "tool": _TOOL,
                "schema_sha256": tool_catalog[_TOOL].schema_sha256,
                "effect_class": "read_only",
            },
            {
                "tool": "external/lookup",
                "schema_sha256": external_admission.listed_schema_sha256(_KEY_SCHEMA),
                "effect_class": "read_only",
            },
        ],
        inputs={
            "type": "object",
            "required": ["account_id"],
            "properties": {"account_id": {"type": "string"}},
        },
        outputs={"type": "object"},
        errors=[],
        examples=[{"args": {"account_id": "acct-a"}, "expected": {"count": 2}}],
        preconditions=[],
    )


def _fake_monty(monkeypatch, finish):
    """Replace Monty with a fake whose tool calls go through the runner's tool_caller.

    kw carries tool_caller, args, code, entrypoint, timeout_s, cancel_event and, with the
    check on and no Exposure, print_sink."""
    seen: list = []

    def fake(**kw):
        def call(tool, args):
            try:
                return kw["tool_caller"](tool, args)
            except Refused as error:
                seen.append(error.reason)
                return None

        return finish(call, kw)

    monkeypatch.setattr(monty_executor, "run", fake)
    return seen


def _run(tmp_path, monkeypatch, capsys, tool_catalog, binding=_BINDING):
    stub = _configure(monkeypatch, tmp_path, {"lookup": True})
    op_path = _op(tmp_path, tool_catalog)
    record_path = tmp_path / "record.jsonl"
    argv = _argv(op_path, record_path, "--arg", _CLI_ARG)
    if binding is not None:
        argv += ["--account-binding", binding]
    try:
        cli.main(argv)
        code = 0
    except SystemExit as exc:
        code = exc.code
    return code, capsys.readouterr(), record.read(record_path), stub


def _read(call, kw):
    return call(_TOOL, dict(kw["args"]))


def _refusals(events) -> list:
    return [event for event in events if event["kind"] == "refusal"]


def test_fully_declared_multi_account_result_is_admitted(
    tmp_path, monkeypatch, capsys, badges, built
):
    """Fails if run-operation, with the check on and a binding, withholds a fully declared
    multi-account result instead of admitting it, or reaches the external server."""
    monkeypatch.setenv(_KEY, "1")

    def finish(call, kw):
        rows = _read(call, kw)
        return ExecutionResult("ok", value={"count": len(rows["badges"])})

    _fake_monty(monkeypatch, finish)
    code, out, events, stub = _run(tmp_path, monkeypatch, capsys, badges)
    assert code == 0
    assert json.loads(out.out) == {"count": 2}
    assert _refusals(events) == []
    assert stub.calls == []


def _then_tool_name(call, kw):
    _read(call, kw)
    call(_MARKER, {})
    return ExecutionResult("ok", value={})


def _then_tool_argument(call, kw):
    _read(call, kw)
    call(_TOOL, dict(_MARKER_ARGS))
    return ExecutionResult("ok", value={})


def _then_return_value(call, kw):
    _read(call, kw)
    return ExecutionResult("ok", value={"code": _MARKER})


def _then_error_type(call, kw):
    _read(call, kw)
    return ExecutionResult("error", error_type=f"Err{_MARKER}", error_message="plain failure")


def _then_error_text(call, kw):
    _read(call, kw)
    return ExecutionResult(
        "error", error_type="RuntimeError", error_message=f"failed on '{_MARKER}' at step 2"
    )


def _then_print_output(call, kw):
    _read(call, kw)
    kw["print_sink"].append(f"row {_MARKER.lower()}\n")
    return ExecutionResult("ok", value={})


_EXITS = [
    pytest.param(_then_tool_name, id="tool_name"),
    pytest.param(_then_tool_argument, id="tool_argument"),
    pytest.param(_then_return_value, id="return_value"),
    pytest.param(_then_error_type, id="error_type"),
    pytest.param(_then_error_text, id="error_text"),
    pytest.param(_then_print_output, id="print_output"),
]
_CALL_EXITS = ("tool_name", "tool_argument")


@pytest.mark.parametrize("finish", _EXITS)
def test_each_exit_refuses_a_foreign_value(
    request, tmp_path, monkeypatch, capsys, badges, built, finish
):
    """Fails if run-operation with the check on lets a foreign distinctive value out at any
    of the six exits, names the exit wrongly, or puts the value in the record or output."""
    exit_name = request.node.callspec.id
    monkeypatch.setenv(_KEY, "1")
    seen = _fake_monty(monkeypatch, finish)
    code, out, events, _stub = _run(tmp_path, monkeypatch, capsys, badges)

    refusals = _refusals(events)
    assert [event["error_type"] for event in refusals] == [_REASON]
    assert refusals[0]["detail"]["exit"] == exit_name
    assert refusals[0]["detail"]["field_class"] == "distinctive"
    if exit_name in _CALL_EXITS:
        assert seen == [_REASON]
        assert code == 0
    else:
        assert code == 1
        assert f"ad-mcp: run-operation failed: {_REASON}" in out.err.splitlines()
    record_text = json.dumps(events).casefold()
    for text in (record_text, out.out, out.err):
        assert _MARKER not in text
        assert _MARKER.casefold() not in text
    for event in events:
        record.validate_event(event)


def test_external_tool_still_tool_undeclared_under_binding(
    tmp_path, monkeypatch, capsys, badges, built
):
    """Fails if the check on run-operation changes how an external tool is refused under a
    binding, or lets the call reach the external server."""
    monkeypatch.setenv(_KEY, "1")

    def finish(call, kw):
        call("external/lookup", {"key": "k-1"})
        return ExecutionResult("ok", value={})

    seen = _fake_monty(monkeypatch, finish)
    _code, _out, events, stub = _run(tmp_path, monkeypatch, capsys, badges)
    assert seen == ["tool_undeclared"]
    assert [event["error_type"] for event in _refusals(events)] == ["tool_undeclared"]
    assert stub.calls == []


def _shape(events) -> list:
    return [
        (event["kind"], event.get("outcome"), event.get("error_type"), event.get("tool"))
        for event in events
    ]


def _subdir(tmp_path, name):
    path = tmp_path / name
    path.mkdir()
    return path


def test_setting_off_or_unbound_is_unchanged(tmp_path, monkeypatch, capsys, badges, built):
    """Fails if run-operation with the setting off stops withholding a foreign row, or the
    setting changes anything for a run with no binding."""

    def read_only(call, kw):
        _read(call, kw)
        return ExecutionResult("ok", value={})

    def marker_only(call, kw):
        return ExecutionResult("ok", value={"code": _MARKER})

    # (i) setting off, binding given: the foreign row is withheld as before.
    seen = _fake_monty(monkeypatch, read_only)
    _code, _out, events, _stub = _run(_subdir(tmp_path, "off"), monkeypatch, capsys, badges)
    types = [event["error_type"] for event in _refusals(events)]
    assert seen == ["response_withheld"]
    assert types == [ResponseRefusal.FOREIGN_ACCOUNT.value]
    assert _REASON not in types

    # (ii) setting on, no binding: nothing is foreign, so nothing is refused.
    monkeypatch.setenv(_KEY, "1")
    _fake_monty(monkeypatch, marker_only)
    code, out, events, _stub = _run(
        _subdir(tmp_path, "unbound"), monkeypatch, capsys, badges, binding=None
    )
    assert code == 0
    assert json.loads(out.out) == {"code": _MARKER}
    assert _refusals(events) == []

    # (iii) setting on and off give the same run with no binding.
    runs = {}
    for name, value in (("on", "1"), ("unset", None)):
        if value is None:
            monkeypatch.delenv(_KEY, raising=False)
        else:
            monkeypatch.setenv(_KEY, value)
        _fake_monty(monkeypatch, marker_only)
        _code, out, events, _stub = _run(
            _subdir(tmp_path, f"compare-{name}"), monkeypatch, capsys, badges, binding=None
        )
        runs[name] = (out.out, _shape(events))
    assert runs["on"] == runs["unset"]


def test_run_operation_passes_setting_through(tmp_path, monkeypatch, capsys, badges):
    """Fails if run-operation stops passing AD_MCP_DATA_FLOW_CHECK to the runner, reads it
    as on for anything but exactly '1', or starts recording values."""
    _configure(monkeypatch, tmp_path, {"lookup": True})
    op_path = _op(tmp_path, badges)
    calls: list = []

    def recorder(*args, **kw):
        calls.append(kw)
        return runner.RunnerResult(ok=True, value={})

    monkeypatch.setattr(runner, "run_task", recorder)
    for index, (value, expected) in enumerate((("1", True), ("true", False), (None, False))):
        if value is None:
            monkeypatch.delenv(_KEY, raising=False)
        else:
            monkeypatch.setenv(_KEY, value)
        record_path = tmp_path / f"record-{index}.jsonl"
        cli.main(_argv(op_path, record_path, "--arg", _CLI_ARG))
        assert len(calls) == index + 1
        assert calls[-1]["data_flow_check"] is expected
        assert calls[-1]["record_values"] is False
    capsys.readouterr()


def test_record_keeps_no_value_with_check_on(tmp_path, monkeypatch, capsys, badges, built):
    """Fails if run-operation with the check on and a binding writes a row value, its input
    or its output to the record."""
    monkeypatch.setenv(_KEY, "1")

    def finish(call, kw):
        _read(call, kw)
        return ExecutionResult("ok", value={"count": 2})

    _fake_monty(monkeypatch, finish)
    code, out, events, _stub = _run(tmp_path, monkeypatch, capsys, badges)
    assert code == 0
    assert json.loads(out.out) == {"count": 2}
    demands = [event for event in events if event["kind"] == "demand"]
    assert [event["intent_key"] for event in demands] == [
        {"family": "fixtures.list_badges", "parameters": {}}
    ]
    results = [event for event in events if event["kind"] == "result"]
    assert [(event["outcome"], event["detail"]) for event in results] == [("ok", {})]
    raw = (tmp_path / "record.jsonl").read_bytes()
    assert _MARKER.encode() not in raw
    assert b"x1" not in raw
