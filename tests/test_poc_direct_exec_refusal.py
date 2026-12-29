"""Direct-execution conditions B, C and C+v record an execution the gateway refused any tool
call of as a refused attempt, whatever the snippet returned.

Hermetic: no model, no Monty run, no sleeps, no clock patching. The model CLI and the executor
are stubbed; the refusal itself comes from the real Gateway, and its reason is read back from
the record, never hard-coded. scale_harness is imported inside the fixture only, never at
collection time, because importing it sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import importlib
import sys
import time
import types
from pathlib import Path

import pytest

from ad_mcp import catalog, gateway, record, synthetic_tools

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
I0 = "f1_open_total_i0"
CODE_1 = 'def run(tools, args):\n    return {"open_amount_cents": 1}\n'
CODE_2 = 'def run(tools, args):\n    return {"open_amount_cents": 2}\n'
UNKNOWN = "ledger/no_such_tool"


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


def _task(module, task_id=I0):
    return next(t for t in module.scale_tasks.stream() if t["id"] == task_id)


def _ok():
    return types.SimpleNamespace(
        outcome="ok", value={"open_amount_cents": -1}, error_type=None, error_message=None
    )


def _replies():
    codes = iter([CODE_1, CODE_2])

    def fake(*args, **kwargs) -> dict:
        return {"result": "```python\n" + next(codes) + "```", "usage": {}, "_wall_ms": 0.0}

    return fake


def _scripted_execute(script):
    steps = iter(script)

    def fake(code, gw, params, capability):
        step = next(steps)
        if step == "caught":
            try:
                gw.call(capability, UNKNOWN, {})
            except gateway.Refused:
                pass
            return _ok()
        if step == "propagated":
            try:
                gw.call(capability, UNKNOWN, {})
            except gateway.Refused:
                return types.SimpleNamespace(
                    outcome="error",
                    value=None,
                    error_type="PermissionError",
                    error_message="tool_refused: x",
                )
            raise AssertionError("the gateway did not refuse an unknown tool")
        if step == "ok":
            return _ok()
        assert step == "boom"
        return types.SimpleNamespace(
            outcome="error", value=None, error_type="Boom", error_message="m"
        )

    return fake


def _events(rec) -> list:
    return record.read(rec) if rec.exists() else []


def _refusals(rec) -> list:
    return [e for e in _events(rec) if e["kind"] == "refusal"]


def _attempts(rec) -> list:
    return [e for e in _events(rec) if e["kind"] == "attempt"]


def _projection(rec) -> list:
    return [
        (e["kind"], e.get("outcome"), e.get("error_type"), e.get("attempt_no"))
        for e in _events(rec)
    ]


def _run_b(poc, monkeypatch, rec, script):
    harness = poc.harness
    monkeypatch.setattr(harness, "run_cli", _replies())
    monkeypatch.setattr(harness, "execute_b", _scripted_execute(script))
    events = poc.task_events.TaskEvents(rec, "B-t-r0")
    res = harness.condition_b(_task(poc), "stand-in", rec, "B-t-r0", events=events)
    return res, events


def _run_c(poc, monkeypatch, rec, script, cache, verify=False):
    monkeypatch.setattr(poc, "run_cli", _replies())
    monkeypatch.setattr(poc, "execute_b_args", _scripted_execute(script))
    events = poc.task_events.TaskEvents(rec, "C-t-r0")
    res = poc.condition_c(_task(poc), "stand-in", rec, "C-t-r0", cache, verify, events=events)
    return res, events


def test_condition_b_caught_refusal_is_refused_attempt(poc, monkeypatch, tmp_path):
    """Fails if B accepts the answer of an execution whose refused call the snippet caught, or
    records that attempt as anything but refused with the gateway's own reason."""
    rec = tmp_path / "rec.jsonl"
    res, _ = _run_b(poc, monkeypatch, rec, ["caught", "ok"])
    (refusal,) = _refusals(rec)
    reason = refusal["error_type"]
    attempts = _attempts(rec)
    assert [a["outcome"] for a in attempts] == ["refused", "ok"]
    assert attempts[0]["error_type"] == reason
    assert res["errors"] == [f"exec_refused:{reason}"]
    assert res["attempts"] == 2


def test_condition_b_caught_refusal_never_accepted(poc, monkeypatch, tmp_path):
    """Fails if B accepts an answer when every execution had a refused call."""
    rec = tmp_path / "rec.jsonl"
    res, events = _run_b(poc, monkeypatch, rec, ["caught", "caught"])
    events.result(res["answer"], res["errors"])
    assert res["answer"] is None
    assert [a["outcome"] for a in _attempts(rec)] == ["refused", "refused"]
    (result,) = [e for e in _events(rec) if e["kind"] == "result"]
    assert result["outcome"] == "error"


def test_condition_b_propagated_refusal_is_refused_not_error(poc, monkeypatch, tmp_path):
    """Fails if B records an execution whose refusal propagated as an error attempt rather
    than a refused one, or does not retry it."""
    rec = tmp_path / "rec.jsonl"
    _run_b(poc, monkeypatch, rec, ["propagated", "ok"])
    (refusal,) = _refusals(rec)
    attempts = _attempts(rec)
    assert attempts[0]["outcome"] == "refused"
    assert attempts[0]["error_type"] == refusal["error_type"]
    kinds = [e["kind"] for e in _events(rec)]
    assert kinds.index("refusal") < kinds.index("attempt")
    assert [a["attempt_no"] for a in attempts] == [1, 2]


def test_condition_c_caught_refusal_not_cached(poc, monkeypatch, tmp_path):
    """Fails if C caches the snippet of an execution that had a refused call."""
    rec = tmp_path / "rec.jsonl"
    cache: dict = {}
    _run_c(poc, monkeypatch, rec, ["caught", "ok"], cache)
    assert [a["outcome"] for a in _attempts(rec)] == ["refused", "ok"]
    (entry,) = cache.values()
    assert entry["code"] == CODE_2


def test_condition_c_refused_twice_caches_nothing(poc, monkeypatch, tmp_path):
    """Fails if C accepts an answer or caches a snippet when every execution was refused."""
    rec = tmp_path / "rec.jsonl"
    cache: dict = {}
    res, _ = _run_c(poc, monkeypatch, rec, ["caught", "propagated"], cache)
    assert res["answer"] is None
    assert cache == {}
    assert [a["outcome"] for a in _attempts(rec)] == ["refused", "refused"]


def test_condition_cv_refused_not_admitted(poc, monkeypatch, tmp_path):
    """Fails if C+v builds an admission or caches a snippet for a refused execution."""
    rec = tmp_path / "rec.jsonl"
    cache: dict = {}
    res, _ = _run_c(poc, monkeypatch, rec, ["caught", "caught"], cache, verify=True)
    assert res["admission"] is None
    assert cache == {}


@pytest.mark.parametrize("condition", ["B", "C"])
def test_no_refusal_rows_and_events_unchanged(poc, monkeypatch, tmp_path, condition):
    """Fails if an execution with no refused call changes B's or C's row or events."""
    rec = tmp_path / "rec.jsonl"
    if condition == "B":
        res, _ = _run_b(poc, monkeypatch, rec, ["boom", "ok"])
    else:
        res, _ = _run_c(poc, monkeypatch, rec, ["boom", "ok"], {})
    row = {k: res[k] for k in ("answer", "attempts", "errors")}
    assert row == {
        "answer": {"open_amount_cents": -1},
        "attempts": 2,
        "errors": ["exec_error:Boom"],
    }
    assert _projection(rec) == [
        ("generation", "ok", None, None),
        ("attempt", "error", "Boom", 1),
        ("generation", "ok", None, None),
        ("attempt", "ok", None, 2),
    ]
    assert _refusals(rec) == []


def test_refusal_reason_reads_only_its_execution(poc, tmp_path):
    """Fails if refusal_reason misses its own execution's refusal, reports another
    execution's, or fails on a missing record."""
    rec = tmp_path / "rec.jsonl"
    gw = gateway.Gateway(catalog.build_catalog(), rec, "poc-session", "B-t-r0", "local")
    cap = poc.harness.capability_b(time.monotonic() + poc.harness.RUN_TIMEOUT_S)
    with pytest.raises(gateway.Refused):
        gw.call(cap, UNKNOWN, {})
    (refusal,) = _refusals(rec)
    assert refusal["detail"]["execution_id"] == cap.execution_id
    assert poc.task_events.refusal_reason(rec, cap.execution_id) == refusal["error_type"]
    assert poc.task_events.refusal_reason(rec, "other-id") is None
    assert poc.task_events.refusal_reason(tmp_path / "missing.jsonl", "x") is None
