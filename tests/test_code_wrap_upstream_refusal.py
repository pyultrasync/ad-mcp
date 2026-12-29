"""A wrapped operation on a run joined to a configured upstream is still refused
``model_code_upstream_joined`` with every boolean setting on, and sends no upstream request.

Hermetic: no socket, no subprocess, no live Monty. The settings switched on are enumerated
from ``settings.Settings``'s own boolean fields, so a new boolean setting is covered here
without editing this file."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from ad_mcp import catalog, code_wrap, gateway, monty_executor, record, runner, settings
from ad_mcp.catalog import CatalogEntry
from ad_mcp.gateway import Gateway

BOOL = [f.name for f in dataclasses.fields(settings.Settings) if f.type in (bool, "bool")]
CODE = 'def run(tools, args):\n    return tools.call("alpha/synthetic_lookup", {})\n'


class CountingUpstream:
    """An upstream stand-in that counts every request and refuses to answer any."""

    def __init__(self) -> None:
        self.requests: list[tuple] = []

    def call(self, bare_name, args):
        self.requests.append(("call", bare_name, args))
        raise AssertionError("no upstream call may be made")

    def list_tools(self):
        self.requests.append(("list_tools",))
        raise AssertionError("no upstream listing may be made")


def _no_monty(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("Monty must not run")


def _all_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, container: bool
) -> settings.Settings:
    monkeypatch.setattr(monty_executor, "run", _no_monty)
    for name in BOOL:
        if name != "container_executor":
            monkeypatch.setenv("AD_MCP_" + name.upper(), "1")
    monkeypatch.setenv("AD_MCP_CONTAINER_EXECUTOR", "1" if container else "")
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    s = settings.load_settings()
    for name in BOOL:
        if name != "container_executor":
            assert getattr(s, name) is True, name
    assert s.writes_enabled is True
    assert s.container_executor is container
    return s


def _run(s: settings.Settings, rec: Path) -> tuple[runner.RunnerResult, CountingUpstream]:
    op = code_wrap.wrap(
        CODE,
        {"alpha/synthetic_lookup": CatalogEntry("alpha/synthetic_lookup", "a" * 64, "read_only")},
        created_at="2026-12-04T00:00:00+00:00",
    )
    stub = CountingUpstream()
    gw = Gateway(
        catalog.build_catalog(),
        rec,
        "session-1",
        "task-1",
        "local",
        discovered_sessions={"alpha": stub},
        tool_pin_path=Path(s.tool_pin_path),
    )
    assert gw.upstream_joined is True
    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": op["name"], "parameters": {}},
        operation=op,
        args={},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=rec,
        provenance_ref="ref-test",
        gateway=gw,
        capability=gateway.capability_for(op, 5.0),
        timeout_s=5.0,
        use_container_executor=s.container_executor,
        use_monty_executor=s.monty_executor,
        monty_runs_generated_unreviewed=s.monty_runs_generated_unreviewed,
        data_flow_check=s.data_flow_check,
    )
    return result, stub


def test_wrapped_operation_on_joined_run_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails if a wrapped operation on a joined run is not refused model_code_upstream_joined."""
    s = _all_on(monkeypatch, tmp_path, container=False)
    rec = tmp_path / "events.jsonl"
    result, stub = _run(s, rec)
    joined = gateway.ModelCodeRefusal.UPSTREAM_JOINED.value
    assert result.ok is False
    assert result.error_type == joined
    assert result.attempts == 0
    events = record.read(rec)
    assert [e["error_type"] for e in events if e["kind"] == "refusal"] == [joined]
    assert not [e for e in events if e["kind"] in ("tool_call", "attempt")]
    assert stub.requests == []


def test_all_on_including_container_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails if switching on every boolean setting, container too, sends any upstream request."""
    s = _all_on(monkeypatch, tmp_path, container=True)
    rec = tmp_path / "events.jsonl"
    result, stub = _run(s, rec)
    assert result.ok is False
    assert result.attempts == 0
    assert stub.requests == []
    assert not [e for e in record.read(rec) if e["kind"] == "tool_call"]
