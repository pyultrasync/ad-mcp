"""The Monty executor alone may run generated_unreviewed operations, and only when opted in.

Hermetic: every executor is replaced at its ``run`` attribute, so no Monty, container
runtime or network is needed. There is no stand-in for the Monty module here; that one
fake lives in ``test_monty_executor.py``.
"""

from __future__ import annotations

import json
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
    monty_executor,
    record,
    runner,
)
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway
from ad_mcp.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]

EVENT_SCHEMA = json.loads((ROOT / "src" / "ad_mcp" / "schemas" / "event.schema.json").read_text())

_NOOP_CODE = "def run(tools, args):\n    return {'ok': True}\n"

_NOOP_OPERATION = {
    "name": "fixtures.noop",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _NOOP_CODE,
    "code_sha256": contract.code_sha256(_NOOP_CODE),
    "inputs": {"type": "object"},
    "outputs": {"type": "object"},
}

_GENERATED = {**_NOOP_OPERATION, "trust_tier": "generated_unreviewed"}

_MODULES = (executor, container_executor, monty_executor)

_REFUSING_FLAGS = [{}, {"use_container_executor": True}]
_REFUSING_IDS = ["default", "container"]


def _capability() -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _run(record_path, operation, **flags):
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": {}},
        operation=operation,
        args={},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local"),
        capability=_capability(),
        timeout_s=5.0,
        **flags,
    )


def _raise(**kw):
    raise AssertionError("this executor must not run")


def _patch_all_raise(monkeypatch) -> None:
    for module in _MODULES:
        monkeypatch.setattr(module, "run", _raise)


def _assert_refused(result, events) -> None:
    assert result == runner.RunnerResult(ok=False, error_type="model_written_code", attempts=1)
    refusals = [event for event in events if event["kind"] == "refusal"]
    assert [event["error_type"] for event in refusals] == ["model_written_code"]
    assert refusals[0]["detail"]["pep"] == "executor_select"
    attempts = [event for event in events if event["kind"] == "attempt"]
    assert [event["outcome"] for event in attempts] == ["refused"]
    for event in events:
        assert event["code_origin"] is None


def test_setting_defaults_off():
    """Fails if the opt-in is on by default or for any value other than exactly '1'."""
    key = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
    assert load_settings({}).monty_runs_generated_unreviewed is False
    assert load_settings({key: "1"}).monty_runs_generated_unreviewed is True
    for value in ("true", "0", "", "yes"):
        assert load_settings({key: value}).monty_runs_generated_unreviewed is False


@pytest.mark.parametrize(
    "setting", [{}, {"monty_runs_generated_unreviewed": False}], ids=["omitted", "false"]
)
@pytest.mark.parametrize(
    "flags",
    [{}, {"use_container_executor": True}, {"use_monty_executor": True}],
    ids=["default", "container", "monty"],
)
def test_setting_off_refuses_under_every_executor(tmp_path, monkeypatch, flags, setting):
    """Fails if a generated_unreviewed operation runs under any executor with the setting off."""
    _patch_all_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    result = _run(record_path, _GENERATED, **flags, **setting)
    _assert_refused(result, record.read(record_path))


@pytest.mark.parametrize("flags", _REFUSING_FLAGS, ids=_REFUSING_IDS)
def test_setting_on_still_refuses_under_process_and_container(tmp_path, monkeypatch, flags):
    """Fails if the setting lets the process or container executor run generated code."""
    _patch_all_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    result = _run(record_path, _GENERATED, monty_runs_generated_unreviewed=True, **flags)
    _assert_refused(result, record.read(record_path))


def test_setting_on_runs_generated_under_monty(tmp_path, monkeypatch):
    """Fails if Monty with the setting on refuses generated code or leaves it unmarked."""
    _patch_all_raise(monkeypatch)
    calls = []

    def _record_call(**kw):
        calls.append(kw)
        return ExecutionResult("ok", value={"ok": True})

    monkeypatch.setattr(monty_executor, "run", _record_call)
    record_path = tmp_path / "record.jsonl"
    result = _run(
        record_path, _GENERATED, use_monty_executor=True, monty_runs_generated_unreviewed=True
    )
    assert result == runner.RunnerResult(ok=True, value={"ok": True}, attempts=1)
    assert [call["code"] for call in calls] == [_GENERATED["code"]]
    events = record.read(record_path)
    assert [event for event in events if event["kind"] == "refusal"] == []
    attempts = [event for event in events if event["kind"] == "attempt"]
    assert len(attempts) == 1
    assert attempts[0]["executor"] == "monty_executor"
    assert attempts[0]["code_origin"] == "model_written"
    for event in events:
        if event["kind"] != "attempt":
            assert event["code_origin"] is None
        record.validate_event(event)


@pytest.mark.parametrize("setting", [True, False], ids=["on", "off"])
def test_developer_written_under_monty_has_no_marker(tmp_path, monkeypatch, setting):
    """Fails if a developer-written operation under Monty is marked model_written."""
    _patch_all_raise(monkeypatch)
    monkeypatch.setattr(
        monty_executor, "run", lambda **kw: ExecutionResult("ok", value={"ok": True})
    )
    record_path = tmp_path / "record.jsonl"
    result = _run(
        record_path,
        _NOOP_OPERATION,
        use_monty_executor=True,
        monty_runs_generated_unreviewed=setting,
    )
    assert result.ok
    for event in record.read(record_path):
        assert event["code_origin"] is None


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

    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    cli.main(["run-example", "--record", str(path)])
    assert calls[-1]["monty_runs_generated_unreviewed"] is True

    monkeypatch.delenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED")
    cli.main(["run-example", "--record", str(path)])
    assert calls[-1]["monty_runs_generated_unreviewed"] is False
    capsys.readouterr()


def test_code_origin_schema_is_optional_and_closed():
    """Fails if code_origin becomes required or admits a value other than model_written or null."""
    assert "code_origin" not in EVENT_SCHEMA["required"]
    assert EVENT_SCHEMA["properties"]["code_origin"]["enum"] == ["model_written", None]
    event = record.make_event(
        kind="attempt",
        session_id="session-1",
        task_id="task-1",
        caller="local",
        provenance_ref="ref-test",
        operation={"name": "fixtures.noop", "version": "1.0.0", "code_sha256": "0" * 64},
        attempt_no=1,
        attempt_kind="first",
        outcome="ok",
        executor="monty_executor",
        code_origin="developer_written",
    )
    with pytest.raises(record.EventValidationError):
        record.validate_event(event)


def test_env_example_opt_in_is_commented_out():
    """Fails if the opt-in is missing from .env.example or becomes a live key there."""
    path = ROOT / ".env.example"
    assert "# AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED=" in path.read_text().splitlines()
    assert "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED" not in dotenv_values(path)
