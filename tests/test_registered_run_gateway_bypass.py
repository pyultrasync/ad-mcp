"""Registered-run mode's incident producer: one incident per synthetic-tool invocation that no
gateway ``tool_call`` event of its execution accounts for.

Hermetic: no model, no Monty run, no sleeps. scale_harness is imported inside the fixture only,
never at collection time, because importing it sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import importlib
import json
import sys
import time
import types
from pathlib import Path

import pytest

from ad_mcp import catalog, gateway, record, runner, synthetic_tools

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
PACKAGED_FIXTURE = Path(synthetic_tools.__file__).parent / "fixtures" / "ledger.json"
I0 = "f1_open_total_i0"
INVOICES = "ledger/list_invoices"
CUSTOMER = "ledger/get_customer"


@pytest.fixture(autouse=True)
def _close_invocation_record():
    yield
    synthetic_tools.take_invocations()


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


def _customer_id() -> str:
    return json.loads(synthetic_tools._FIXTURE_PATH.read_text())["customers"][0]["customer_id"]


def _clock(monkeypatch, module, ticks):
    fake = types.SimpleNamespace(monotonic=iter(ticks).__next__, time=time.time)
    monkeypatch.setattr(module, "time", fake)


def _task(module, task_id=I0):
    return next(t for t in module.scale_tasks.stream() if t["id"] == task_id)


def _incidents(record_path) -> list:
    if not record_path.exists():
        return []
    return [e for e in record.read(record_path) if e["kind"] == "incident"]


def _bypass(poc, rec) -> list:
    return [e for e in _incidents(rec) if e["error_type"] == poc.task_events.GATEWAY_BYPASS]


def _gateway(rec) -> gateway.Gateway:
    return gateway.Gateway(
        catalog.build_catalog(), rec, "poc-session", "B-t-r0", "local", clock=lambda: 0.0
    )


def _full_capability(execution_id="exec-1") -> gateway.Capability:
    entries = catalog.build_catalog()
    return gateway.Capability(
        execution_id=execution_id,
        allowed_tools={tool: entries[tool].schema_sha256 for tool in (INVOICES, CUSTOMER)},
        allowed_effects=frozenset({"read_only"}),
        deadline=1.0,
    )


def _three_calls(rec) -> list:
    gw, cap, args = _gateway(rec), _full_capability(), {"customer_id": _customer_id()}
    return [
        gw.call(cap, CUSTOMER, args),
        gw.call(cap, INVOICES, args),
        gw.call(cap, CUSTOMER, args),
    ]


def test_gateway_calls_recorded_in_order(monkeypatch, tmp_path):
    """Fails if calls through the gateway are not recorded in call order, under the open
    execution, or if taking the record does not close it."""
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", PACKAGED_FIXTURE)
    synthetic_tools.record_invocations("exec-1")
    _three_calls(tmp_path / "rec.jsonl")
    taken = synthetic_tools.take_invocations()
    assert [i.tool for i in taken] == [CUSTOMER, INVOICES, CUSTOMER]
    assert [i.sequence for i in taken] == [0, 1, 2]
    assert {i.execution_id for i in taken} == {"exec-1"}
    assert synthetic_tools.take_invocations() == ()


def test_direct_call_recorded(monkeypatch):
    """Fails if a call that skips the gateway is not recorded."""
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", PACKAGED_FIXTURE)
    synthetic_tools.record_invocations("exec-1")
    synthetic_tools.call("get_customer", {"customer_id": _customer_id()})
    (entry,) = synthetic_tools.take_invocations()
    assert (entry.sequence, entry.tool, entry.execution_id) == (0, CUSTOMER, "exec-1")


def test_record_present_absent_byte_identical(monkeypatch, tmp_path):
    """Fails if an open invocation record changes a tool result or a gateway event."""
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", PACKAGED_FIXTURE)
    absent_rec, open_rec = tmp_path / "absent.jsonl", tmp_path / "open.jsonl"
    absent = _three_calls(absent_rec)
    assert synthetic_tools.take_invocations() == ()
    synthetic_tools.record_invocations("exec-1")
    opened = _three_calls(open_rec)
    assert json.dumps(absent) == json.dumps(opened)

    def stripped(rec):
        return [
            {k: v for k, v in e.items() if k not in ("event_id", "ts")} for e in record.read(rec)
        ]

    assert stripped(absent_rec) == stripped(open_rec)


def _d_operation():
    entry = catalog.build_catalog()[INVOICES]
    return {
        "name": "invoices.sum_open_total",
        "version": "1",
        "code_sha256": "0" * 64,
        "effect_class": "read_only",
        "dependencies": [
            {"tool": INVOICES, "schema_sha256": entry.schema_sha256, "effect_class": "read_only"}
        ],
        "provenance": {"session_id": "poc-d-test"},
    }


def _fake_run_task(captured, bypass):
    def fake(**kwargs):
        captured.append(kwargs["capability"])
        args = {"customer_id": _customer_id()}
        kwargs["gateway"].call(kwargs["capability"], INVOICES, args)
        if bypass:
            synthetic_tools.call("get_customer", args)
        return runner.RunnerResult(ok=True, value={"open_amount_cents": -1})

    return fake


def _run_d(poc, monkeypatch, tmp_path, time_limit_s, bypass, captured=None):
    d = poc.condition_d
    operation = _d_operation()
    monkeypatch.setattr(d, "_retrieve", lambda task, library: operation)
    run_task = _fake_run_task([] if captured is None else captured, bypass)
    monkeypatch.setattr(d.runner, "run_task", run_task)
    _clock(monkeypatch, d, [0.0, 0.1])
    rec = tmp_path / "rec.jsonl"
    library = d.Library(tmp_path, "poc-d-test")
    out = d.condition_d(
        _task(poc), "stand-in", rec, "D-t-r0", library, "", "", time_limit_s=time_limit_s
    )
    return out, rec


def test_planted_bypass_one_incident(poc, monkeypatch, tmp_path):
    """Fails if D in registered-run mode does not write exactly one incident for a tool call
    that went around the gateway, naming the tool, its position and the execution."""
    captured = []
    _, rec = _run_d(poc, monkeypatch, tmp_path, 1e9, bypass=True, captured=captured)
    (incident,) = _bypass(poc, rec)
    assert incident["session_id"] == "poc-d-test"
    assert incident["task_id"] == "D-t-r0"
    assert incident["detail"]["tool"] == CUSTOMER
    assert incident["detail"]["sequence"] == 1
    assert incident["detail"]["execution_id"] == captured[0].execution_id


def test_clean_run_no_bypass(poc, monkeypatch, tmp_path):
    """Fails if D in registered-run mode writes a bypass incident when every tool call went
    through the gateway."""
    _, rec = _run_d(poc, monkeypatch, tmp_path, 1e9, bypass=False)
    assert _bypass(poc, rec) == []


def test_promotion_check_no_bypass(poc, monkeypatch, tmp_path):
    """Fails if the promotion check's tool calls are recorded or reach the run's record."""
    _, rec = _run_d(poc, monkeypatch, tmp_path, 1e9, bypass=False)
    family = {"id": "f", "promotion_inputs": [{}], "acceptance_check": lambda *a: True}
    assert poc.condition_d.passes_promotion_inputs(_d_operation(), family) is True
    assert _bypass(poc, rec) == []
    assert synthetic_tools.take_invocations() == ()


def _raise(*args, **kwargs):
    raise AssertionError("new code path ran with registered-run mode off")


def test_mode_off_unchanged_against_baseline(poc, monkeypatch, tmp_path):
    """Fails if D outside registered-run mode opens, takes or checks the invocation record, or
    if the result or events differ from a baseline run where those paths cannot run."""
    with monkeypatch.context() as m:
        m.setattr(synthetic_tools, "record_invocations", _raise)
        m.setattr(synthetic_tools, "take_invocations", _raise)
        m.setattr(poc.task_events, "gateway_bypass", _raise)
        baseline, baseline_rec = _run_d(poc, m, tmp_path / "baseline", None, bypass=True)
    live, live_rec = _run_d(poc, monkeypatch, tmp_path / "live", None, bypass=True)
    for key in ("answer", "attempts", "errors", "generated", "reused"):
        assert live[key] == baseline[key]

    def kinds(rec):
        return [(e["kind"], e["tool"]) for e in record.read(rec)]

    assert kinds(live_rec) == kinds(baseline_rec)
    assert _incidents(baseline_rec) == []
    assert _incidents(live_rec) == []


def test_producer_pairs_by_tool_and_execution(poc, tmp_path):
    """Fails if one tool_call event pairs with more than one invocation, or with an invocation
    of another execution."""
    rec = tmp_path / "rec.jsonl"
    event = record.make_event(
        kind="tool_call",
        session_id="poc-session",
        task_id="D-t-r0",
        caller="local",
        provenance_ref="test-plant",
        tool=INVOICES,
        outcome="ok",
        latency_ms=1.0,
        detail={"execution_id": "exec-1"},
    )
    record.append(rec, event)
    invocations = (
        synthetic_tools.Invocation(0, INVOICES, "exec-1"),
        synthetic_tools.Invocation(1, INVOICES, "exec-1"),
        synthetic_tools.Invocation(2, INVOICES, "exec-2"),
    )
    poc.task_events.gateway_bypass(rec, "poc-session", "D-t-r0", 1, invocations)
    assert [e["detail"]["sequence"] for e in _bypass(poc, rec)] == [1, 2]
