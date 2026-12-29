"""An upstream-joined Monty run's printed text never reaches the host's stdout.

Hermetic: no network, no sleep, no child-process upstream. Every upstream is an in-process
stub; pin files and records live under tmp_path only.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ad_mcp import (
    catalog,
    contract,
    executor,
    external_admission,
    external_config,
    http_transport,
    monty_executor,
    record,
    runner,
    synthetic_tools,
    tool_pins,
)
from ad_mcp.account_scope import FieldClass, ResponseAttribution, ToolScope
from ad_mcp.gateway import Capability, Gateway

PRINT_SENTINEL = "printed-upstream-7e4a"
RESULT_SENTINEL = "sentinel-result-9a7d"
SCHEMA = {"type": "object", "properties": {"key": {"type": "string"}}}
_RAW = http_transport.RawCallResult(
    content=[], structured_content={"found": RESULT_SENTINEL}, is_error=False
)


def _capability(allowed_tools: dict[str, str]) -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools=allowed_tools,
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _gateway(record_path: Path, **kwargs) -> Gateway:
    return Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local", **kwargs)


def _operation(calls: list[tuple[str, str]]) -> dict:
    """An operation that prints PRINT_SENTINEL, then calls each (tool, args-expression)."""
    lines = ["def run(tools, args):", f"    print({PRINT_SENTINEL!r})", "    results = []"]
    for tool, call_args in calls:
        lines.append(f"    results.append(tools.call({tool!r}, {call_args}))")
    lines.append("    return {'results': results}")
    code = "\n".join(lines) + "\n"
    return {
        "name": "fixtures.upstream_lookup",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": code,
        "code_sha256": contract.code_sha256(code),
        "inputs": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
        "outputs": {"type": "object"},
        "trust_tier": "promoted_reviewed",
    }


class _StubSession:
    """An in-process discovered upstream: one read-only tool, one fixed non-error result."""

    def list_tools(self):
        return [
            http_transport.ListedTool(
                name="lookup",
                input_schema=SCHEMA,
                input_schema_sha256=external_admission.listed_schema_sha256(SCHEMA),
            )
        ]

    def call(self, name, args):
        return _RAW


def _stub_call(name, args):
    return _RAW


def _servers(tmp_path: Path, record_path: Path, names: list[str]):
    pin_path = tmp_path / "pins.json"
    sessions = {}
    for name in names:
        session = _StubSession()
        tool_pins.write_pins(pin_path, name, tool_pins.pins_of(session.list_tools()))
        sessions[name] = session
    gw = _gateway(
        record_path,
        discovered_sessions=sessions,
        discovered_overrides={name: {"lookup": True} for name in names},
        tool_pin_path=pin_path,
    )
    tools = {f"{name}/lookup": "" for name in names}
    calls = [(f"{name}/lookup", "{'key': args['key']}") for name in names]
    return gw, tools, calls


def _shape_external(tmp_path, record_path, monkeypatch):
    server = external_admission.ExternalServer(
        listed={"lookup": SimpleNamespace(input_schema=SCHEMA)},
        read_only=frozenset({"lookup"}),
        call=_stub_call,
        credential=external_config.Secret("synthetic-credential-3b8f"),
    )
    gw = _gateway(record_path, external=server)
    tools = {"external/lookup": external_admission.listed_schema_sha256(SCHEMA)}
    return gw, tools, [("external/lookup", "{'key': args['key']}")]


def _shape_servers_one(tmp_path, record_path, monkeypatch):
    return _servers(tmp_path, record_path, ["alpha"])


def _shape_servers_two(tmp_path, record_path, monkeypatch):
    return _servers(tmp_path, record_path, ["alpha", "beta"])


def _shape_upstream_session_backend(tmp_path, record_path, monkeypatch):
    def fake(self, bare_name, args):
        return {"customer": RESULT_SENTINEL}

    monkeypatch.setattr(http_transport.HttpSession, "call", fake)
    session = object.__new__(http_transport.HttpSession)
    gw = _gateway(record_path, tool_backend=session.call)
    tool = "ledger/get_customer"
    tools = {tool: catalog.build_catalog()[tool].schema_sha256}
    return gw, tools, [(tool, "{'customer_id': args['key']}")]


SHAPES = {
    "external": _shape_external,
    "servers_one": _shape_servers_one,
    "servers_two": _shape_servers_two,
    "upstream_session_backend": _shape_upstream_session_backend,
}


def _run(record_path: Path, gw: Gateway, operation: dict, tools: dict, **kwargs):
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": {}},
        operation=operation,
        args={"key": "k-1"},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=_capability(tools),
        timeout_s=5.0,
        use_monty_executor=True,
        **kwargs,
    )


def _refusals(record_path: Path) -> list[dict]:
    return [e for e in record.read(record_path) if e["kind"] == "refusal"]


@pytest.fixture(autouse=True)
def _writes_off(monkeypatch):
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


@pytest.mark.parametrize("shape", list(SHAPES), ids=list(SHAPES))
def test_upstream_joined_print_kept_off_stdout(shape, tmp_path, monkeypatch, capfd):
    """Fails if an upstream-joined live Monty run's printed text reaches the host's stdout."""
    record_path = tmp_path / "record.jsonl"
    gw, tools, calls = SHAPES[shape](tmp_path, record_path, monkeypatch)
    assert gw.upstream_joined is True
    capfd.readouterr()
    result = _run(record_path, gw, _operation(calls), tools)
    assert result.ok, result
    assert PRINT_SENTINEL not in capfd.readouterr().out


def test_synthetic_run_print_still_reaches_stdout(tmp_path, capfd):
    """Positive control: a synthetic-only live Monty run's print is still seen on stdout."""
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(record_path)
    assert gw.upstream_joined is False
    tool = "ledger/get_customer"
    tools = {tool: catalog.build_catalog()[tool].schema_sha256}
    operation = _operation([(tool, "{'customer_id': 'c-001'}")])
    capfd.readouterr()
    result = _run(record_path, gw, operation, tools)
    assert result.ok, result
    assert PRINT_SENTINEL in capfd.readouterr().out


def _fake_monty(monkeypatch, value=None, before=None):
    seen: list[dict] = []

    def fake(**kw):
        seen.append(kw)
        if before is not None:
            before(kw)
        return executor.ExecutionResult("ok", value={} if value is None else value)

    monkeypatch.setattr(monty_executor, "run", fake)
    return seen


def test_upstream_joined_unbound_passes_a_discarding_sink(tmp_path, monkeypatch):
    """Fails if an unbound upstream-joined Monty run is not given a print_sink list."""
    record_path = tmp_path / "record.jsonl"
    gw, tools, calls = _shape_upstream_session_backend(tmp_path, record_path, monkeypatch)
    seen = _fake_monty(monkeypatch)
    result = _run(record_path, gw, _operation(calls), tools)
    assert result.ok, result
    kw = seen[0]
    assert type(kw["print_sink"]) is list
    assert "exposure" not in kw
    assert _refusals(record_path) == []


def test_upstream_joined_exposure_is_refused(tmp_path, monkeypatch):
    """Fails if an upstream-joined run handed an Exposure starts its sandbox."""
    record_path = tmp_path / "record.jsonl"
    gw, tools, calls = _shape_upstream_session_backend(tmp_path, record_path, monkeypatch)
    (tmp_path / "x").mkdir()
    exposure = monty_executor.Exposure({}, tmp_path / "x")
    seen = _fake_monty(monkeypatch)
    result = _run(record_path, gw, _operation(calls), tools, monty_exposure=exposure)
    assert result == runner.RunnerResult(
        ok=False, error_type="exposure_upstream_joined", attempts=0
    )
    assert seen == []
    assert [e["error_type"] for e in _refusals(record_path)] == ["exposure_upstream_joined"]


_TOOL = "ledger/list_badges"
_BINDING = "acct-a"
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


def _run_bound(tmp_path, monkeypatch, finish):
    """A bound upstream-joined run with the data-flow check on and a fake Monty."""
    monkeypatch.setitem(synthetic_tools.TOOLS, "list_badges", _BADGES_TOOL)
    tool_catalog = catalog.build_catalog()

    def fake_call(self, name, args):
        return _ADMITTED

    monkeypatch.setattr(http_transport.HttpSession, "call", fake_call)
    session = object.__new__(http_transport.HttpSession)
    record_path = tmp_path / "record.jsonl"
    gw = Gateway(
        tool_catalog,
        record_path,
        "session-1",
        "task-1",
        "local",
        tool_backend=session.call,
        account_binding=_BINDING,
        scope_declarations={_TOOL: ToolScope("account_id")},
        response_attributions={_TOOL: _DECLARED},
    )
    assert gw.upstream_joined is True
    seen: list[dict] = []

    def fake(**kw):
        seen.append(kw)
        assert kw["tool_caller"](_TOOL, {"account_id": "acct-a"}) == _ADMITTED
        return finish(kw)

    monkeypatch.setattr(monty_executor, "run", fake)
    code = "def run(tools, args):\n    return {}\n"
    operation = {
        "name": "fixtures.list_badges",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": code,
        "code_sha256": contract.code_sha256(code),
        "inputs": {"type": "object"},
        "outputs": {},
    }
    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.list_badges", "parameters": {}},
        operation=operation,
        args={"account_id": "acct-a"},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=_capability({_TOOL: tool_catalog[_TOOL].schema_sha256}),
        timeout_s=5.0,
        use_monty_executor=True,
        data_flow_check=True,
    )
    return result, _refusals(record_path), seen[0]


def test_bound_upstream_joined_print_with_foreign_value_is_refused(tmp_path, monkeypatch):
    """Fails if a bound upstream-joined print holding a foreign value is not refused."""

    def finish(kw):
        kw["print_sink"].append(f"row {_MARKER}\n")
        return executor.ExecutionResult("ok", value={})

    result, refusals, kw = _run_bound(tmp_path, monkeypatch, finish)
    assert result == runner.RunnerResult(
        ok=False, error_type="data_flow_exit_foreign_value", attempts=1
    )
    assert len(refusals) == 1
    assert refusals[0]["detail"]["exit"] == "print_output"
    assert kw["print_sink"] == []


def test_bound_upstream_joined_clean_print_is_kept_in_sink(tmp_path, monkeypatch):
    """Fails if a clean bound upstream-joined print is refused or dropped from the sink."""

    def finish(kw):
        kw["print_sink"].append("nothing to see\n")
        return executor.ExecutionResult("ok", value={"tier": "silver"})

    result, refusals, kw = _run_bound(tmp_path, monkeypatch, finish)
    assert result.ok, result
    assert refusals == []
    assert kw["print_sink"] == ["nothing to see\n"]
