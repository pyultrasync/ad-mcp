"""A model-written operation, run through runner.run_task on the real pydantic_monty
package, executes only while AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED is on.

Establishes:
- With the opt-in off, the Monty executor selected and a generated_unreviewed operation,
  the runner refuses with typed error_type model_written_code, no tool_call event is
  recorded and no value is returned.
- With the opt-in on, the same operation runs in real Monty, reaches the ledger tool
  through the gateway, returns its value, and its attempt carries code_origin
  model_written.

Does not establish:
- That every entry point is gated, because only the runner path is covered (not cli
  run-example, not mcp_server, not the poc harnesses).
- That Monty contains code written to defeat it.
- Anything about the process or container executors, which
  test_monty_generated_unreviewed.py covers with stand-ins.

It runs whenever pydantic_monty is installed, with no Docker and no network.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from ad_mcp import catalog, record, runner
from ad_mcp.gateway import Gateway, capability_for
from ad_mcp.settings import Settings, load_settings

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
_ARGS = {"customer_id": "c-001"}
_EXPECTED = {"customer_id": "c-001", "open_amount_cents": 134999}


def _model_written_operation() -> dict:
    return {
        **json.loads(EXAMPLE.read_text()),
        "trust_tier": "generated_unreviewed",
        "visibility": "session",
    }


def _settings(opt_in: bool) -> Settings:
    env = {"AD_MCP_MONTY_EXECUTOR": "1"}
    if opt_in:
        env["AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"] = "1"
    return load_settings(env)


def _run(record_path: Path, settings: Settings) -> runner.RunnerResult:
    operation = _model_written_operation()
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": _ARGS},
        operation=operation,
        args=_ARGS,
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local"),
        capability=capability_for(operation, 10.0),
        timeout_s=10.0,
        use_container_executor=settings.container_executor,
        use_monty_executor=settings.monty_executor,
        monty_runs_generated_unreviewed=settings.monty_runs_generated_unreviewed,
    )


def _kinds(events, kind):
    return [e for e in events if e["kind"] == kind]


def test_opt_in_off_refuses_without_executing(tmp_path):
    """Fails if real Monty runs a model-written operation while the opt-in is off."""
    path = tmp_path / "record.jsonl"
    settings = _settings(False)
    assert settings.monty_executor is True
    assert settings.monty_runs_generated_unreviewed is False
    result = _run(path, settings)
    assert result == runner.RunnerResult(ok=False, error_type="model_written_code", attempts=1)
    events = record.read(path)
    assert _kinds(events, "tool_call") == []
    assert [e["error_type"] for e in _kinds(events, "refusal")] == ["model_written_code"]
    attempts = _kinds(events, "attempt")
    assert [(a["outcome"], a["executor"], a["code_origin"]) for a in attempts] == [
        ("refused", "monty_executor", None)
    ]
    assert [e["outcome"] for e in _kinds(events, "result")] == ["error"]


def test_opt_in_on_executes_and_returns(tmp_path):
    """Fails if real Monty with the opt-in on refuses a model-written operation, returns a
    wrong value or leaves it unmarked."""
    path = tmp_path / "record.jsonl"
    settings = _settings(True)
    assert settings.monty_runs_generated_unreviewed is True
    result = _run(path, settings)
    assert result == runner.RunnerResult(ok=True, value=_EXPECTED, attempts=1)
    events = record.read(path)
    assert _kinds(events, "refusal") == []
    assert len(_kinds(events, "tool_call")) == 1
    attempts = _kinds(events, "attempt")
    assert [(a["outcome"], a["executor"], a["code_origin"]) for a in attempts] == [
        ("ok", "monty_executor", "model_written")
    ]
    for e in events:
        record.validate_event(e)
