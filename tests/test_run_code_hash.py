"""run_task refuses an operation whose code does not match its stored code_sha256.

Hermetic: every executor is replaced at its ``run`` attribute, so no container
runtime, network or Monty is needed.
"""

from __future__ import annotations

import time
import uuid

import pytest

from ad_mcp import catalog, container_executor, contract, executor, monty_executor, record, runner
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway

_CODE = "def run(tools, args):\n    return {'ok': True}\n"

_OPERATION = {
    "name": "fixtures.noop",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _CODE,
    "code_sha256": contract.code_sha256(_CODE),
    "inputs": {"type": "object"},
    "outputs": {"type": "object"},
}

SETTINGS = [
    {},
    {"use_container_executor": True},
    {"use_monty_executor": True},
    {"use_monty_executor": True, "monty_runs_generated_unreviewed": True},
]
_SETTING_IDS = ["default", "container", "monty", "monty_generated"]

_MODULES = (executor, container_executor, monty_executor)


def _spy(monkeypatch):
    calls = []

    def _fake_run(**kwargs):
        calls.append(kwargs)
        return ExecutionResult("ok", value={"ok": True})

    for module in _MODULES:
        monkeypatch.setattr(module, "run", _fake_run)
    return calls


def _run(record_path, operation, **flags):
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": {}},
        operation=operation,
        args={},
        session_id="session-1",
        max_attempts=2,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local"),
        capability=Capability(
            execution_id=str(uuid.uuid4()),
            allowed_tools={},
            allowed_effects=frozenset({"read_only"}),
            deadline=time.monotonic() + 10.0,
        ),
        timeout_s=5.0,
        **flags,
    )


@pytest.mark.parametrize("flags", SETTINGS, ids=_SETTING_IDS)
def test_edited_code_is_refused_before_any_executor(tmp_path, monkeypatch, flags):
    """Fails if run_task stops refusing code that no longer matches its stored
    code_sha256 before any attempt, on any executor path, including the Monty
    generated-unreviewed opt-in. The check must come before executor selection."""
    calls = _spy(monkeypatch)
    operation = {**_OPERATION, "code": _CODE.replace("True", "False")}
    if flags.get("monty_runs_generated_unreviewed"):
        operation["trust_tier"] = "generated_unreviewed"
    record_path = tmp_path / "record.jsonl"

    result = _run(record_path, operation, **flags)

    assert result.ok is False
    assert result.error_type == "code_hash_mismatch"
    assert result.attempts == 0
    assert calls == []
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["demand", "refusal", "result"]
    [refusal] = [event for event in events if event["kind"] == "refusal"]
    assert refusal["error_type"] == "code_hash_mismatch"
    assert not any(event["kind"] == "tool_call" for event in events)
    for event in events:
        record.validate_event(event)


@pytest.mark.parametrize("flags", SETTINGS[:3], ids=_SETTING_IDS[:3])
def test_matching_hash_still_runs(tmp_path, monkeypatch, flags):
    """Fails if an operation whose code matches its code_sha256 stops reaching its
    executor, or is refused."""
    calls = _spy(monkeypatch)
    record_path = tmp_path / "record.jsonl"

    result = _run(record_path, _OPERATION, **flags)

    assert result.ok
    assert len(calls) == 1
    assert not any(event["kind"] == "refusal" for event in record.read(record_path))
