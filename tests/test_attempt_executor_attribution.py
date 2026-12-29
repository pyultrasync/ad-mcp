"""Attempt events name the executor that ran, or was selected to run, them.

Hermetic: the container and Monty executors are replaced at their ``run``
attribute, so no container runtime, network or Monty is needed.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import catalog, container_executor, contract, executor, monty_executor, record, runner
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway

EVENT_SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[1] / "src" / "ad_mcp" / "schemas" / "event.schema.json"
    ).read_text()
)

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

PAIRS = [
    ({}, "executor"),
    ({"use_container_executor": True}, "container_executor"),
    ({"use_monty_executor": True}, "monty_executor"),
]
_PAIR_IDS = ["default", "container", "monty"]

_MODULES = {
    "executor": executor,
    "container_executor": container_executor,
    "monty_executor": monty_executor,
}


def _capability(*, allowed_tools=None, deadline_offset_s=10.0) -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools=allowed_tools or {},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + deadline_offset_s,
    )


def _gateway(record_path) -> Gateway:
    return Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local")


def _run(record_path, operation, *, deadline_offset_s=10.0, **flags):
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
        gateway=_gateway(record_path),
        capability=_capability(deadline_offset_s=deadline_offset_s),
        timeout_s=5.0,
        **flags,
    )


def _raise(**kw):
    raise AssertionError("this executor must not run")


def _patch_all_raise(monkeypatch) -> None:
    for module in _MODULES.values():
        monkeypatch.setattr(module, "run", _raise)


def _only_attempt(events):
    attempts = [event for event in events if event["kind"] == "attempt"]
    assert len(attempts) == 1
    return attempts[0]


def _assert_non_attempts_unstamped(events) -> None:
    for event in events:
        if event["kind"] != "attempt":
            assert event["executor"] is None


def test_a_pre_change_attempt_event_without_executor_still_validates():
    """Fails if an attempt event written before the executor field existed stops validating."""
    event = {
        "event_id": "e-1",
        "ts": "2026-10-22T00:00:00+00:00",
        "kind": "attempt",
        "session_id": "session-1",
        "task_id": "task-1",
        "caller": "local",
        "intent_key": None,
        "repeat_of": None,
        "operation": {"name": "fixtures.noop", "version": "1.0.0", "code_sha256": "0" * 64},
        "provenance_ref": "ref-test",
        "attempt_no": 1,
        "attempt_kind": "first",
        "tool": None,
        "outcome": "ok",
        "error_type": None,
        "latency_ms": 1.0,
        "detail": {},
    }
    assert len(event) == 17
    record.validate_event(event)


def test_executor_is_an_optional_free_string_in_the_schema():
    """Fails if executor becomes required, loses its string-or-null type, or gains an enum."""
    assert "executor" not in EVENT_SCHEMA["required"]
    executor_property = EVENT_SCHEMA["properties"]["executor"]
    assert executor_property["type"] == ["string", "null"]
    assert "enum" not in executor_property


def test_the_real_default_executor_stamps_executor(tmp_path):
    """Fails if an attempt run by the real default executor is not stamped 'executor'."""
    record_path = tmp_path / "record.jsonl"
    _run(record_path, _NOOP_OPERATION)
    events = record.read(record_path)
    attempt = _only_attempt(events)
    assert attempt["executor"] == "executor"
    assert attempt["outcome"] == "ok"
    _assert_non_attempts_unstamped(events)


def test_the_container_executor_stamps_container_executor(tmp_path, monkeypatch):
    """Fails if an attempt run by the container executor is not stamped 'container_executor'."""
    monkeypatch.setattr(
        container_executor, "run", lambda **kw: ExecutionResult("ok", value={"ok": True})
    )
    record_path = tmp_path / "record.jsonl"
    _run(record_path, _NOOP_OPERATION, use_container_executor=True)
    events = record.read(record_path)
    attempt = _only_attempt(events)
    assert attempt["executor"] == "container_executor"
    assert attempt["outcome"] == "ok"
    _assert_non_attempts_unstamped(events)


def test_the_monty_executor_stamps_monty_executor(tmp_path, monkeypatch):
    """Fails if an attempt run by the Monty executor is not stamped 'monty_executor'."""
    monkeypatch.setattr(
        monty_executor, "run", lambda **kw: ExecutionResult("ok", value={"ok": True})
    )
    record_path = tmp_path / "record.jsonl"
    _run(record_path, _NOOP_OPERATION, use_monty_executor=True)
    events = record.read(record_path)
    attempt = _only_attempt(events)
    assert attempt["executor"] == "monty_executor"
    assert attempt["outcome"] == "ok"
    _assert_non_attempts_unstamped(events)


@pytest.mark.parametrize(("flags", "name"), PAIRS, ids=_PAIR_IDS)
def test_a_generated_unreviewed_refusal_is_stamped(tmp_path, monkeypatch, flags, name):
    """Fails if the generated_unreviewed refusal attempt loses the selected executor's name."""
    _patch_all_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    _run(record_path, {**_NOOP_OPERATION, "trust_tier": "generated_unreviewed"}, **flags)
    events = record.read(record_path)
    attempt = _only_attempt(events)
    assert attempt["outcome"] == "refused"
    assert attempt["error_type"] == "model_written_code"
    assert attempt["executor"] == name
    _assert_non_attempts_unstamped(events)


@pytest.mark.parametrize(("flags", "name"), PAIRS, ids=_PAIR_IDS)
def test_a_deadline_refusal_is_stamped(tmp_path, monkeypatch, flags, name):
    """Fails if the pep_execute deadline refusal attempt loses the selected executor's name."""
    _patch_all_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    _run(record_path, _NOOP_OPERATION, deadline_offset_s=-1.0, **flags)
    events = record.read(record_path)
    attempt = _only_attempt(events)
    assert attempt["outcome"] == "refused"
    assert attempt["error_type"] == "deadline_passed"
    assert attempt["executor"] == name
    _assert_non_attempts_unstamped(events)


@pytest.mark.parametrize("outcome", ["timeout", "cancelled"])
@pytest.mark.parametrize(("flags", "name"), PAIRS, ids=_PAIR_IDS)
def test_a_timeout_or_cancelled_attempt_is_stamped(tmp_path, monkeypatch, flags, name, outcome):
    """Fails if a timeout or cancelled attempt loses the executor's name."""
    _patch_all_raise(monkeypatch)
    monkeypatch.setattr(
        _MODULES[name], "run", lambda **kw: ExecutionResult(outcome, error_type=outcome)
    )
    record_path = tmp_path / "record.jsonl"
    _run(record_path, _NOOP_OPERATION, **flags)
    events = record.read(record_path)
    attempt = _only_attempt(events)
    assert attempt["outcome"] == outcome
    assert attempt["executor"] == name
    _assert_non_attempts_unstamped(events)


@pytest.mark.parametrize(("flags", "name"), PAIRS, ids=_PAIR_IDS)
def test_an_executor_exception_attempt_is_stamped(tmp_path, monkeypatch, flags, name):
    """Fails if an attempt whose executor raised loses the executor's name."""
    _patch_all_raise(monkeypatch)

    def _boom(**kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(_MODULES[name], "run", _boom)
    record_path = tmp_path / "record.jsonl"
    _run(record_path, _NOOP_OPERATION, **flags)
    events = record.read(record_path)
    attempt = _only_attempt(events)
    assert attempt["outcome"] == "error"
    assert attempt["error_type"] == "RuntimeError"
    assert attempt["executor"] == name
    _assert_non_attempts_unstamped(events)


def test_executor_conflict_emits_no_attempt_and_stamps_nothing(tmp_path, monkeypatch):
    """Fails if the executor_conflict path emits an attempt or stamps any event."""
    _patch_all_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    _run(record_path, _NOOP_OPERATION, use_container_executor=True, use_monty_executor=True)
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["demand", "refusal", "result"]
    for event in events:
        assert event["executor"] is None
