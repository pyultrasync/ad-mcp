"""A bound demo names only the bound account in every phase: validation, runs and refusal.

Hermetic: every value here is invented, no network is used and nothing sleeps. The demo
tests run the real synthetic stdio server as a child process; the spies only record the
calls and delegate to the originals.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, contract, record, stdio_transport, synthetic_tools

_OPERATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "customers.summarize_open_invoices.json"
)


def _spies(monkeypatch: pytest.MonkeyPatch) -> tuple[list, list]:
    ledger_calls: list[tuple[str, dict]] = []
    stdio_calls: list[tuple[str, dict]] = []
    original_ledger = synthetic_tools.call
    original_stdio = stdio_transport.StdioSession.call

    def ledger_spy(tool_name, args):
        ledger_calls.append((tool_name, dict(args)))
        return original_ledger(tool_name, args)

    def stdio_spy(self, tool_name, args):
        stdio_calls.append((tool_name, dict(args)))
        return original_stdio(self, tool_name, args)

    monkeypatch.setattr(synthetic_tools, "call", ledger_spy)
    monkeypatch.setattr(stdio_transport.StdioSession, "call", stdio_spy)
    return ledger_calls, stdio_calls


def _argv(tmp_path, binding):
    argv = ["demo", "--store", str(tmp_path / "store"), "--record", str(tmp_path / "record.jsonl")]
    if binding is not None:
        argv += ["--account-binding", binding]
    return argv


def _refusal_types(tmp_path) -> list:
    events = record.read(tmp_path / "record.jsonl")
    return [e["error_type"] for e in events if e["kind"] == "refusal"]


def test_demo_bound_to_c001_calls_only_c001_and_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AD_MCP_DATA_FLOW_CHECK", raising=False)
    ledger_calls, stdio_calls = _spies(monkeypatch)

    assert cli.main(_argv(tmp_path, "c-001")) is None

    assert ledger_calls
    assert stdio_calls
    assert all(args["customer_id"] == "c-001" for _, args in ledger_calls)
    assert all(args["customer_id"] == "c-001" for _, args in stdio_calls)
    assert [name for name, _ in stdio_calls] == ["get_customer", "list_invoices"]
    refusals = _refusal_types(tmp_path)
    assert refusals == ["tool_not_in_capability"]
    assert "account_mismatch" not in refusals
    out = json.loads(capsys.readouterr().out)
    assert out["runs"] == [
        {
            "task_id": "demo-run-c-001",
            "value": {
                "customer_id": "c-001",
                "name": "Blue Harbor Traders",
                "open_amount_cents": 134999,
            },
        }
    ]
    assert out["refusal"] == {"task_id": "demo-refusal", "reason": "tool_not_in_capability"}


def test_demo_bound_to_c003_without_example_calls_only_c003(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AD_MCP_DATA_FLOW_CHECK", raising=False)
    ledger_calls, stdio_calls = _spies(monkeypatch)

    assert cli.main(_argv(tmp_path, "c-003")) is None

    assert ledger_calls == []
    assert stdio_calls
    assert all(args["customer_id"] == "c-003" for _, args in stdio_calls)
    assert "account_mismatch" not in _refusal_types(tmp_path)
    out = json.loads(capsys.readouterr().out)
    assert out["runs"] == [
        {
            "task_id": "demo-run-c-003",
            "value": {
                "customer_id": "c-003",
                "name": "Red Cedar Robotics",
                "open_amount_cents": 15575,
            },
        }
    ]


def test_validate_behaviour_bound_runs_only_the_bound_examples(monkeypatch):
    monkeypatch.delenv("AD_MCP_DATA_FLOW_CHECK", raising=False)
    operation = json.loads(_OPERATION_PATH.read_text())
    cat = catalog.build_catalog()
    ledger_calls, _ = _spies(monkeypatch)

    assert contract.validate_behaviour(operation, cat, account_binding="c-002") is None
    assert ledger_calls
    assert all(args["customer_id"] == "c-002" for _, args in ledger_calls)

    ledger_calls.clear()
    assert contract.validate_behaviour(operation, cat, account_binding="c-003") is None
    assert ledger_calls == []
