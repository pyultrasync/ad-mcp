"""Registered-run mode's incident producer: one incident per execution attempt past its limit.

Hermetic: no model, no Monty run, no sleeps. Durations are planted either as an argument or by
replacing one poc module's ``time`` attribute; the global time.monotonic is never patched.
scale_harness is imported inside the fixture only, never at collection time, because importing
it sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
import types
from pathlib import Path

import pytest

from ad_mcp import record, synthetic_tools

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "src/ad_mcp/schemas/event.schema.json"
I0 = "f1_open_total_i0"
DICT_CODE = 'def run(tools, args):\n    return {"open_amount_cents": -1}\n'
KINDS = [
    "demand",
    "attempt",
    "tool_call",
    "reuse_hit",
    "generation",
    "promotion",
    "refusal",
    "incident",
    "result",
    "promotion_repaired",
    "result_masked",
    "upstream_write_forwarded",
]
REQUIRED = [
    "event_id",
    "ts",
    "kind",
    "session_id",
    "task_id",
    "caller",
    "intent_key",
    "repeat_of",
    "operation",
    "provenance_ref",
    "attempt_no",
    "attempt_kind",
    "tool",
    "outcome",
    "error_type",
    "latency_ms",
    "detail",
]
USAGE = {
    "input_tokens": 0,
    "output_tokens": 0,
    "cost_usd": 0.0,
    "turns": 0,
    "tool_calls": 0,
    "api_ms": 0,
    "wall_ms": 0.0,
}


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


def test_overrun_writes_one_incident(poc, tmp_path):
    """Fails if an attempt past its limit does not write exactly one typed incident."""
    rec = tmp_path / "rec.jsonl"
    poc.task_events.TaskEvents(rec, "B-t-r0", 10.0).executed(1, _ok(), 10.5)
    (incident,) = _incidents(rec)
    assert incident["task_id"] == "B-t-r0"
    assert incident["attempt_no"] == 1
    assert incident["error_type"] == poc.task_events.TIME_LIMIT_OVERRUN
    assert incident["detail"]["reason"]
    assert "time limit" in incident["detail"]["reason"]


def test_clean_attempt_no_incident(poc, tmp_path):
    """Fails if an attempt well inside its limit writes an incident."""
    rec = tmp_path / "rec.jsonl"
    poc.task_events.TaskEvents(rec, "B-t-r0", 10.0).executed(1, _ok(), 0.2)
    assert _incidents(rec) == []


def test_timeout_within_limit_no_incident(poc, tmp_path):
    """Fails if a timeout outcome, not the measured duration, decides the incident."""
    rec = tmp_path / "rec.jsonl"
    timeout = types.SimpleNamespace(
        outcome="timeout", value=None, error_type="timeout", error_message=None
    )
    poc.task_events.TaskEvents(rec, "B-t-r0", 10.0).executed(1, timeout, 9.9)
    assert _incidents(rec) == []


def test_equal_to_limit_no_incident(poc, tmp_path):
    """Fails if a duration equal to the limit counts as an overrun (strictly greater only)."""
    rec = tmp_path / "rec.jsonl"
    poc.task_events.TaskEvents(rec, "B-t-r0", 10.0).executed(1, _ok(), 10.0)
    assert _incidents(rec) == []


def test_mode_off_no_incident(poc, tmp_path):
    """Fails if an overrunning attempt writes an incident outside registered-run mode."""
    rec = tmp_path / "rec.jsonl"
    poc.task_events.TaskEvents(rec, "B-t-r0").executed(1, _ok(), 10.5)
    assert _incidents(rec) == []


def test_one_incident_per_overrunning_attempt(poc, tmp_path):
    """Fails if two overrunning attempts do not write exactly one incident each."""
    rec = tmp_path / "rec.jsonl"
    events = poc.task_events.TaskEvents(rec, "B-t-r0", 10.0)
    events.executed(1, _ok(), 10.5)
    events.executed(2, _ok(), 10.5)
    assert [e["attempt_no"] for e in _incidents(rec)] == [1, 2]


def test_condition_b_overrun(poc, monkeypatch, tmp_path):
    """Fails if condition B does not hand its measured attempt duration to its events."""
    harness = poc.harness
    monkeypatch.setattr(harness, "run_cli", _code_reply)
    monkeypatch.setattr(harness, "execute_b", lambda code, gateway, params, capability: _ok())
    _clock(monkeypatch, harness, [0.0, 10.5])
    rec = tmp_path / "rec.jsonl"
    events = poc.task_events.TaskEvents(rec, "B-t-r0", harness.RUN_TIMEOUT_S)
    harness.condition_b(_task(poc), "stand-in", rec, "B-t-r0", events=events)
    (incident,) = _incidents(rec)
    assert incident["task_id"] == "B-t-r0"


def test_condition_c_overrun(poc, monkeypatch, tmp_path):
    """Fails if condition C does not hand its measured attempt duration to its events."""
    monkeypatch.setattr(poc, "run_cli", _code_reply)
    monkeypatch.setattr(poc, "execute_b_args", lambda code, gateway, params, capability: _ok())
    _clock(monkeypatch, poc, [0.0, 10.5])
    rec = tmp_path / "rec.jsonl"
    events = poc.task_events.TaskEvents(rec, "C-t-r0", poc.harness.RUN_TIMEOUT_S)
    poc.condition_c(_task(poc), "stand-in", rec, "C-t-r0", {}, events=events)
    (incident,) = _incidents(rec)
    assert incident["task_id"] == "C-t-r0"


@pytest.mark.parametrize("time_limit_s", [10.0, None])
def test_condition_d_overrun(poc, monkeypatch, tmp_path, time_limit_s):
    """Fails if D's stream attempt past its limit is not one incident in D's session, or if
    D writes one with no limit."""
    d = poc.condition_d
    operation = {
        "name": "invoices.sum_open_total",
        "version": "1",
        "code_sha256": "0" * 64,
        "effect_class": "read_only",
        "dependencies": [],
    }
    monkeypatch.setattr(d, "_retrieve", lambda task, library: operation)
    result = types.SimpleNamespace(ok=True, value={"open_amount_cents": -1}, error_type=None)
    monkeypatch.setattr(d, "_run", lambda *args: result)
    _clock(monkeypatch, d, [0.0, 10.5])
    rec = tmp_path / "rec.jsonl"
    library = d.Library(tmp_path, "poc-d-test")
    d.condition_d(_task(poc), "stand-in", rec, "D-t-r0", library, "", "", time_limit_s=time_limit_s)
    incidents = _incidents(rec)
    if time_limit_s is None:
        assert incidents == []
    else:
        (incident,) = incidents
        assert incident["session_id"] == "poc-d-test"
        assert incident["task_id"] == "D-t-r0"


@pytest.mark.parametrize("registered_lock", [None, "lock.json"])
def test_run_passes_limit_only_in_registered_mode(poc, monkeypatch, tmp_path, registered_lock):
    """Fails if _run hands B's events or D a time limit outside registered-run mode, or a
    limit other than harness.RUN_TIMEOUT_S inside it."""
    captured = {}
    res = {
        "answer": None,
        "errors": ["stand-in"],
        "attempts": 1,
        "raw": [],
        "usage": dict(USAGE),
        "generated": 0,
        "reused": False,
    }

    def fake_b(task, model, record_path, run_id, events=None, **kwargs):
        captured["events_limit"] = events.time_limit_s
        return res

    def fake_d(*args, **kwargs):
        captured["d_limit"] = kwargs["time_limit_s"]
        return res

    monkeypatch.setattr(poc, "condition_b", fake_b)
    monkeypatch.setattr(poc.condition_d, "condition_d", fake_d)
    args = argparse.Namespace(
        out=str(tmp_path),
        reps=1,
        conditions="B,D",
        tasks=I0,
        cache_in="",
        cache_out="",
        retriever="lexical",
        stream_seed=None,
        family_count=None,
        rank_exponent=None,
        novel_fraction=None,
        split=None,
        stream_length=None,
        session_length=None,
        split_input_tokens=False,
        independent_replays=False,
        uniform_request=False,
        registered_lock=registered_lock,
        plant_sentinels=False,
    )
    poc._run(args, "stand-in", tmp_path)
    expected = None if registered_lock is None else poc.harness.RUN_TIMEOUT_S
    assert captured == {"events_limit": expected, "d_limit": expected}


def test_event_schema_kinds_and_fields_unchanged():
    """Fails if the producer's change touched the event schema beyond the incident description."""
    schema = json.loads(SCHEMA_PATH.read_text())
    kind = schema["properties"]["kind"]
    assert kind["enum"] == KINDS
    assert schema["required"] == REQUIRED
    assert sorted(schema["properties"]) == sorted([*REQUIRED, "executor", "code_origin"])
    assert "no producer" not in kind["description"]
