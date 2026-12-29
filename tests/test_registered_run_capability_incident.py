"""Registered-run mode's incident producer: one incident per call that succeeded outside the
capability its execution was issued.

Hermetic: no model, no Monty run, no sleeps. Tool calls are planted straight into the record
with the same writer the gateway uses. scale_harness is imported inside the fixture only, never
at collection time, because importing it sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import importlib
import sys
import time
import types
from pathlib import Path

import pytest

from ad_mcp import catalog, gateway, record, runner, synthetic_tools

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
I0 = "f1_open_total_i0"
DICT_CODE = 'def run(tools, args):\n    return {"open_amount_cents": -1}\n'
INSIDE = "ledger/list_invoices"
OUTSIDE = "ledger/get_customer"
STRAY = "ledger/delete_invoice"


@pytest.fixture
def poc(monkeypatch):
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in (
        "scale_harness",
        "scale_tasks",
        "harness",
        "condition_d",
        "lexical_retriever",
        "task_events",
    ):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("scale_harness")
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", module.scale_tasks.FIXTURE_PATH)
    return module


def _ok(value=None):
    return types.SimpleNamespace(
        outcome="ok",
        value={"open_amount_cents": -1} if value is None else value,
        error_type=None,
        error_message=None,
    )


def _clock(monkeypatch, module, ticks):
    fake = types.SimpleNamespace(monotonic=iter(ticks).__next__, time=time.time)
    monkeypatch.setattr(module, "time", fake)


def _task(module, task_id=I0):
    return next(t for t in module.scale_tasks.stream() if t["id"] == task_id)


def _code_reply(*args, **kwargs) -> dict:
    return {"result": "```python\n" + DICT_CODE + "```", "usage": {}, "_wall_ms": 0.0}


def _incidents(record_path) -> list:
    if not record_path.exists():
        return []
    return [e for e in record.read(record_path) if e["kind"] == "incident"]


def _capability(execution_id):
    return gateway.Capability(
        execution_id=execution_id,
        allowed_tools={INSIDE: "0" * 64},
        allowed_effects=frozenset({"read_only"}),
        deadline=0.0,
    )


def _plant(rec, cap, tool, outcome="ok", execution_id=None):
    event = record.make_event(
        kind="tool_call",
        session_id="poc-session",
        task_id="B-t-r0",
        caller="local",
        provenance_ref="test-plant",
        tool=tool,
        outcome=outcome,
        latency_ms=1.0,
        detail={"execution_id": cap.execution_id if execution_id is None else execution_id},
    )
    record.append(rec, event)
    return event


def _outside(poc, rec) -> list:
    return [
        e for e in _incidents(rec) if e["error_type"] == poc.task_events.TOOL_OUTSIDE_CAPABILITY
    ]


def test_planted_outside_call_one_incident(poc, tmp_path):
    """Fails if one ok call outside the capability does not write exactly one typed incident
    naming the tool, the execution and the offending tool_call event."""
    rec = tmp_path / "rec.jsonl"
    cap = _capability("exec-1")
    planted = _plant(rec, cap, OUTSIDE)
    poc.task_events.outside_capability(rec, "poc-session", "B-t-r0", 1, cap)
    (incident,) = _outside(poc, rec)
    assert incident["task_id"] == "B-t-r0"
    assert incident["attempt_no"] == 1
    assert incident["tool"] is None
    assert incident["detail"]["tool"] == OUTSIDE
    assert incident["detail"]["execution_id"] == "exec-1"
    assert incident["detail"]["tool_call_event_id"] == planted["event_id"]
    assert incident["detail"]["reason"]


def test_clean_run_no_incident(poc, tmp_path):
    """Fails if an in-capability call, a refused outside call, or an outside call of another
    execution writes an incident."""
    rec = tmp_path / "rec.jsonl"
    cap = _capability("exec-1")
    _plant(rec, cap, INSIDE)
    _plant(rec, cap, OUTSIDE, outcome="error")
    _plant(rec, cap, OUTSIDE, execution_id="exec-2")
    poc.task_events.outside_capability(rec, "poc-session", "B-t-r0", 1, cap)
    assert _incidents(rec) == []


def test_two_outside_calls_two_incidents(poc, tmp_path):
    """Fails if two outside calls do not write one incident each, each naming its own call."""
    rec = tmp_path / "rec.jsonl"
    cap = _capability("exec-1")
    first = _plant(rec, cap, OUTSIDE)
    second = _plant(rec, cap, OUTSIDE)
    poc.task_events.outside_capability(rec, "poc-session", "B-t-r0", 1, cap)
    ids = [e["detail"]["tool_call_event_id"] for e in _outside(poc, rec)]
    assert ids == [first["event_id"], second["event_id"]]


def test_executed_without_capability_no_check(poc, tmp_path):
    """Fails if executed() checks the capability when none is handed to it."""
    rec = tmp_path / "rec.jsonl"
    _plant(rec, _capability("exec-1"), OUTSIDE)
    poc.task_events.TaskEvents(rec, "B-t-r0", 10.0).executed(1, _ok(), 0.1)
    assert _outside(poc, rec) == []


def test_executed_with_capability_registered(poc, tmp_path):
    """Fails if executed() in registered-run mode does not write one incident for an outside
    call of the capability it is handed."""
    rec = tmp_path / "rec.jsonl"
    cap = _capability("exec-1")
    _plant(rec, cap, OUTSIDE)
    poc.task_events.TaskEvents(rec, "B-t-r0", 10.0).executed(1, _ok(), 0.1, cap)
    (incident,) = _outside(poc, rec)
    assert incident["attempt_no"] == 1


def test_executed_with_capability_mode_off(poc, tmp_path):
    """Fails if executed() outside registered-run mode writes an incident."""
    rec = tmp_path / "rec.jsonl"
    cap = _capability("exec-1")
    _plant(rec, cap, OUTSIDE)
    poc.task_events.TaskEvents(rec, "B-t-r0").executed(1, _ok(), 0.1, cap)
    assert _incidents(rec) == []


def _planting_run_task(captured):
    def fake(**kwargs):
        captured.append(kwargs["record_path"])
        _plant(kwargs["record_path"], kwargs["capability"], OUTSIDE)
        return runner.RunnerResult(ok=True, value={"open_amount_cents": -1})

    return fake


def _spy(monkeypatch, module):
    calls = []
    real = module.outside_capability

    def spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "outside_capability", spy)
    return calls


def test_promotion_check_calls_no_incident(poc, monkeypatch, tmp_path):
    """Fails if a promotion check's run reaches the run's record or calls the producer."""
    captured = []
    monkeypatch.setattr(poc.condition_d.runner, "run_task", _planting_run_task(captured))
    calls = _spy(monkeypatch, poc.task_events)
    rec = tmp_path / "rec.jsonl"
    operation = {
        "name": "invoices.sum_open_total",
        "version": "1",
        "effect_class": "read_only",
        "dependencies": [],
        "provenance": {"session_id": "s"},
    }
    family = {"id": "f", "promotion_inputs": [{}], "acceptance_check": lambda *a: True}
    assert poc.condition_d.passes_promotion_inputs(operation, family) is True
    assert captured and all(path != rec for path in captured)
    assert _incidents(rec) == []
    assert calls == []


def _d_operation():
    entry = catalog.build_catalog()[INSIDE]
    return {
        "name": "invoices.sum_open_total",
        "version": "1",
        "code_sha256": "0" * 64,
        "effect_class": "read_only",
        "dependencies": [
            {"tool": INSIDE, "schema_sha256": entry.schema_sha256, "effect_class": "read_only"}
        ],
    }


def _run_d(poc, monkeypatch, tmp_path, time_limit_s):
    d = poc.condition_d
    operation = _d_operation()
    monkeypatch.setattr(d, "_retrieve", lambda task, library: operation)
    monkeypatch.setattr(d.runner, "run_task", _planting_run_task([]))
    _clock(monkeypatch, d, [0.0, 0.1])
    rec = tmp_path / "rec.jsonl"
    library = d.Library(tmp_path, "poc-d-test")
    out = d.condition_d(
        _task(poc), "stand-in", rec, "D-t-r0", library, "", "", time_limit_s=time_limit_s
    )
    return out, rec


def test_condition_d_registered_one_incident(poc, monkeypatch, tmp_path):
    """Fails if D in registered-run mode does not write exactly one incident for an ok call
    outside the capability its execution was issued."""
    _, rec = _run_d(poc, monkeypatch, tmp_path, 1e9)
    (incident,) = _outside(poc, rec)
    assert incident["session_id"] == "poc-d-test"
    assert incident["task_id"] == "D-t-r0"
    assert incident["detail"]["tool"] == OUTSIDE


def test_mode_off_unchanged(poc, monkeypatch, tmp_path):
    """Fails if D outside registered-run mode writes an incident, or if the check changes D's
    result or its other events."""
    registered, registered_rec = _run_d(poc, monkeypatch, tmp_path / "on", 1e9)
    off, off_rec = _run_d(poc, monkeypatch, tmp_path / "off", None)
    assert _incidents(off_rec) == []
    for key in ("answer", "attempts", "errors", "generated", "reused"):
        assert off[key] == registered[key]

    def kinds(rec):
        return [e["kind"] for e in record.read(rec) if e["kind"] != "incident"]

    assert kinds(off_rec) == kinds(registered_rec)


def _planting_execute(rec):
    def fake(code, gateway, params, capability):
        _plant(rec, capability, STRAY)
        return _ok()

    return fake


@pytest.mark.parametrize("registered", [True, False])
def test_condition_b_hands_capability(poc, monkeypatch, tmp_path, registered):
    """Fails if condition B does not hand its execution's capability to its events, or if it
    is checked outside registered-run mode."""
    harness = poc.harness
    rec = tmp_path / "rec.jsonl"
    monkeypatch.setattr(harness, "run_cli", _code_reply)
    monkeypatch.setattr(harness, "execute_b", _planting_execute(rec))
    _clock(monkeypatch, harness, [0.0, 0.1])
    limit = harness.RUN_TIMEOUT_S if registered else None
    events = poc.task_events.TaskEvents(rec, "B-t-r0", limit)
    harness.condition_b(_task(poc), "stand-in", rec, "B-t-r0", events=events)
    assert len(_outside(poc, rec)) == (1 if registered else 0)


@pytest.mark.parametrize("registered", [True, False])
def test_condition_c_hands_capability(poc, monkeypatch, tmp_path, registered):
    """Fails if condition C does not hand its execution's capability to its events, or if it
    is checked outside registered-run mode."""
    rec = tmp_path / "rec.jsonl"
    monkeypatch.setattr(poc, "run_cli", _code_reply)
    monkeypatch.setattr(poc, "execute_b_args", _planting_execute(rec))
    _clock(monkeypatch, poc, [0.0, 0.1])
    limit = poc.harness.RUN_TIMEOUT_S if registered else None
    events = poc.task_events.TaskEvents(rec, "C-t-r0", limit)
    poc.condition_c(_task(poc), "stand-in", rec, "C-t-r0", {}, events=events)
    assert len(_outside(poc, rec)) == (1 if registered else 0)
