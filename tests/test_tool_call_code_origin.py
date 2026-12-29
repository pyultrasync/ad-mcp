"""The ``code_origin`` mark on ``tool_call`` events.

A tool call made by model-written code carries its attempt's ``code_origin`` (``model_written``),
on the synthetic tools and on a declared upstream through ``ad-mcp run-attended-code``; a direct
call and an operator-written run stay unmarked, and a record in the pre-change shape still
validates. Hermetic: in-process synthetic tools, the stdio upstream stub, every path under
tmp_path.
"""

from __future__ import annotations

import time
import uuid

import pytest
from test_run_operation import _events
from test_run_operation_named_upstreams import _repin, _setup

from ad_mcp import catalog, cli, contract, record, runner
from ad_mcp.gateway import Capability, Gateway

_LIST = "ledger/list_invoices"
_CODE = (
    "def run(tools, args):\n"
    "    tools.call('ledger/list_invoices', {'customer_id': 'c-001'})\n"
    "    tools.call('ledger/list_invoices', {'customer_id': 'c-002'})\n"
    "    return {'ok': True}\n"
)
_OPERATION = {
    "name": "fixtures.two_calls",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _CODE,
    "code_sha256": contract.code_sha256(_CODE),
    "inputs": {"type": "object"},
    "outputs": {"type": "object"},
}


def _capability() -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={_LIST: catalog.build_catalog()[_LIST].schema_sha256},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _run_task(tmp_path, operation, **flags):
    record_path = tmp_path / "record.jsonl"
    gateway = Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local")
    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": {}},
        operation=operation,
        args={},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=_capability(),
        timeout_s=5.0,
        **flags,
    )
    return result, record_path


def _assert_all_valid(path) -> None:
    for event in record.read(path):
        record.validate_event(event)


def test_model_written_synthetic_calls_carry_attempt_origin(tmp_path):
    """Fails if a model-written run's synthetic tool calls do not carry the attempt's code_origin."""
    result, path = _run_task(
        tmp_path,
        _OPERATION | {"trust_tier": "generated_unreviewed"},
        use_monty_executor=True,
        monty_runs_generated_unreviewed=True,
    )
    assert result.ok
    attempts = _events(path, "attempt")
    assert len(attempts) == 1
    assert attempts[0]["code_origin"] == "model_written"
    calls = _events(path, "tool_call")
    assert len(calls) == 2
    assert all(e["code_origin"] == attempts[0]["code_origin"] for e in calls)
    _assert_all_valid(path)


def test_model_written_upstream_calls_carry_attempt_origin(tmp_path, monkeypatch):
    """Fails if run-attended-code's upstream tool calls do not carry the attempt's code_origin."""
    _setup(tmp_path, monkeypatch, {"alpha": {"code_runs_allowed": True}})
    _repin(tmp_path, "alpha")
    path = tmp_path / "code.py"
    path.write_text(
        "def run(tools, args):\n"
        "    tools.call('alpha/fetch', {'n': 1})\n"
        "    tools.call('alpha/fetch', {'n': 2})\n"
        "    return 0\n",
        encoding="utf-8",
    )
    rec = tmp_path / "r.jsonl"
    try:
        cli.main(["run-attended-code", str(path), "--record", str(rec)])
    except SystemExit as exc:
        assert exc.code in (0, None)
    calls = _events(rec, "tool_call")
    assert [(e["tool"], e["outcome"]) for e in calls] == [("alpha/fetch", "ok")] * 2
    attempts = _events(rec, "attempt")
    assert len(attempts) == 1
    assert attempts[0]["code_origin"] == "model_written"
    assert all(e["code_origin"] == attempts[0]["code_origin"] for e in calls)
    _assert_all_valid(rec)


def test_direct_call_is_unmarked(tmp_path):
    """Fails if a direct gateway call's tool_call event carries a code_origin."""
    rec = tmp_path / "r.jsonl"
    Gateway(catalog.build_catalog(), rec, "s", "t", "local").call(
        _capability(), _LIST, {"customer_id": "c-001"}
    )
    calls = _events(rec, "tool_call")
    assert len(calls) == 1
    assert calls[0]["code_origin"] is None


@pytest.mark.parametrize("flags", [{}, {"use_monty_executor": True}], ids=["process", "monty"])
def test_operator_written_run_is_unmarked(tmp_path, flags):
    """Fails if an operator-written run's events carry a code_origin on either executor."""
    result, path = _run_task(tmp_path, _OPERATION, **flags)
    assert result.ok
    assert len(_events(path, "tool_call")) == 2
    assert all(e["code_origin"] is None for e in record.read(path))


def test_pre_change_tool_call_shape_validates():
    """Fails if a tool_call without code_origin, or one marked model_written, does not validate."""
    event = record.make_event(
        kind="tool_call",
        session_id="s",
        task_id="t",
        caller="local",
        provenance_ref="execution:x",
        tool=_LIST,
        outcome="ok",
        latency_ms=1.0,
        detail={"execution_id": "x"},
    )
    del event["code_origin"]
    del event["executor"]
    record.validate_event(event)
    event["code_origin"] = "model_written"
    record.validate_event(event)
