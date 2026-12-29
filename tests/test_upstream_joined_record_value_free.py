"""An upstream-joined run records no argument or result value, whatever record_values says.

Hermetic: no network, no sleep, no child-process upstream. Every upstream is an in-process
stub; pin files and records live under tmp_path. Leak checks search the whole record text.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ad_mcp import (
    catalog,
    contract,
    external_admission,
    external_config,
    http_transport,
    record,
    runner,
    tool_pins,
)
from ad_mcp.gateway import Capability, Gateway

ARG_SENTINEL = "sentinel-arg-5c1e"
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
    """An operation calling each (tool, args-expression) and returning arg and results."""
    lines = ["def run(tools, args):", "    results = []"]
    for tool, call_args in calls:
        lines.append(f"    results.append(tools.call({tool!r}, {call_args}))")
    lines.append("    return {'arg': args['key'], 'results': results}")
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


def _run(record_path: Path, gw: Gateway, operation: dict, tools: dict, args: dict):
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": {"key": ARG_SENTINEL}},
        operation=operation,
        args=args,
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=_capability(tools),
        timeout_s=5.0,
        record_values=True,
        use_monty_executor=True,
    )


@pytest.fixture(autouse=True)
def _writes_off(monkeypatch):
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


@pytest.mark.parametrize("shape", list(SHAPES), ids=list(SHAPES))
def test_success_record_holds_no_sentinel(shape, tmp_path, monkeypatch):
    record_path = tmp_path / "record.jsonl"
    gw, tools, calls = SHAPES[shape](tmp_path, record_path, monkeypatch)
    assert gw.upstream_joined is True
    result = _run(record_path, gw, _operation(calls), tools, {"key": ARG_SENTINEL})
    assert result.ok, result
    value_text = json.dumps(result.value)
    assert ARG_SENTINEL in value_text
    assert RESULT_SENTINEL in value_text
    text = record_path.read_text(encoding="utf-8")
    assert ARG_SENTINEL not in text
    assert RESULT_SENTINEL not in text
    assert any(e["kind"] == "tool_call" for e in record.read(record_path))


@pytest.mark.parametrize("shape", list(SHAPES), ids=list(SHAPES))
def test_invalid_args_record_holds_no_sentinel(shape, tmp_path, monkeypatch):
    record_path = tmp_path / "record.jsonl"
    gw, tools, calls = SHAPES[shape](tmp_path, record_path, monkeypatch)
    assert gw.upstream_joined is True
    args = {"key": {"nested": ARG_SENTINEL}}
    result = _run(record_path, gw, _operation(calls), tools, args)
    assert result.error_type == "invalid_args"
    assert result.attempts == 0
    assert ARG_SENTINEL not in record_path.read_text(encoding="utf-8")
    refusals = [
        e
        for e in record.read(record_path)
        if e["kind"] == "refusal" and e["error_type"] == "invalid_args"
    ]
    assert len(refusals) == 1
    assert "invalid" in refusals[0]["detail"]
    assert "error" not in refusals[0]["detail"]


def test_synthetic_only_still_records_values(tmp_path, monkeypatch):
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(record_path)
    assert gw.upstream_joined is False
    tool = "ledger/get_customer"
    tools = {tool: catalog.build_catalog()[tool].schema_sha256}
    operation = _operation([(tool, "{'customer_id': 'c-001'}")])
    result = _run(record_path, gw, operation, tools, {"key": ARG_SENTINEL})
    assert result.ok, result
    assert ARG_SENTINEL in record_path.read_text(encoding="utf-8")
