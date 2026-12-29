"""The ``ad-mcp demo`` command, end to end over a real stdio child server.

Hermetic: no model calls, no network, no sleeps. Child liveness is read only
from ``pgrep -P <pid>`` (as in tests/test_monty_worker_lifecycle.py) and the
server's marker in ``ps`` (as in tests/test_stdio_transport.py).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, contract, demo, record, runner

_OPERATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "customers.summarize_open_invoices.json"
)
OPERATION = json.loads(_OPERATION_PATH.read_text())
IDENTITY = {k: OPERATION[k] for k in ("name", "version", "code_sha256")}

_EXPECTED_VALUES = {
    "demo-run-c-001": {
        "customer_id": "c-001",
        "name": "Blue Harbor Traders",
        "open_amount_cents": 134999,
    },
    "demo-run-c-002": {
        "customer_id": "c-002",
        "name": "Northfield Supply Co",
        "open_amount_cents": 250000,
    },
}


def _children() -> set[str]:
    return set(
        subprocess.run(
            ["pgrep", "-P", str(os.getpid())], check=False, capture_output=True, text=True
        ).stdout.split()
    )


def _server_alive(marker: str) -> bool:
    listing = subprocess.run(
        ["ps", "-A", "-ww", "-o", "args="], capture_output=True, text=True, check=True
    ).stdout
    return any(marker in line for line in listing.splitlines())


def _argv(tmp_path: Path) -> list[str]:
    return [
        "demo",
        "--store",
        str(tmp_path / "store"),
        "--record",
        str(tmp_path / "record.jsonl"),
    ]


def test_demo_end_to_end_over_stdio_from_record_alone(tmp_path, capsys):
    store_root = tmp_path / "store"
    rec = tmp_path / "record.jsonl"
    before = _children()

    assert cli.main(_argv(tmp_path)) is None

    stored = store_root / "customers.summarize_open_invoices@1.0.0.json"
    assert sorted(store_root.glob("*.json")) == [stored]
    contract.validate(json.loads(stored.read_text()), catalog.build_catalog())

    events = record.read(rec)
    assert len(set(_EXPECTED_VALUES)) == 2
    for task_id, expected in _EXPECTED_VALUES.items():
        mine = [e for e in events if e["task_id"] == task_id]
        results = [e for e in mine if e["kind"] == "result"]
        assert len(results) == 1
        assert results[0]["outcome"] == "ok"
        assert results[0]["detail"]["value"] == expected
        for event in mine:
            if event["kind"] in ("demand", "attempt", "result"):
                assert event["operation"] == IDENTITY
        attempts = [e for e in mine if e["kind"] == "attempt"]
        assert attempts
        assert all(e["executor"] == "monty_executor" for e in attempts)
        tools = [e["tool"] for e in mine if e["kind"] == "tool_call"]
        assert tools == ["ledger/get_customer", "ledger/list_invoices"]

    refusals = [e for e in events if e["kind"] == "refusal"]
    assert len(refusals) == 1
    assert refusals[0]["error_type"] == "tool_not_in_capability"
    assert refusals[0]["task_id"] == "demo-refusal"
    assert refusals[0]["detail"]["tool"] == "ledger/get_customer"

    assert sum(e["kind"] == "reuse_hit" for e in events) == 0
    demands = [e for e in events if e["kind"] == "demand"]
    assert demands
    assert all(e["repeat_of"] is None for e in demands)

    assert _children() - before == set()
    assert _server_alive(str(tmp_path / "record.server.jsonl")) is False


def test_demo_stops_children_on_induced_failure(tmp_path, monkeypatch):
    marker = str(tmp_path / "record.server.jsonl")
    before = _children()
    observed: dict[str, object] = {}

    def fake(**_kwargs):
        observed["seen"] = _children()
        observed["alive"] = _server_alive(marker)
        raise RuntimeError("induced")

    monkeypatch.setattr(runner, "run_task", fake)

    with pytest.raises(RuntimeError, match="induced"):
        cli.main(_argv(tmp_path))

    assert observed["seen"] - before
    assert observed["alive"] is True
    assert _children() - before == set()
    assert _server_alive(marker) is False


def test_demo_failed_run_exits_one_and_stops_children(tmp_path, monkeypatch, capsys):
    marker = str(tmp_path / "record.server.jsonl")
    before = _children()
    monkeypatch.setattr(demo, "_RUN_CUSTOMERS", ("c-404",))

    with pytest.raises(SystemExit) as exc_info:
        cli.main(_argv(tmp_path))

    assert exc_info.value.code == 1
    assert "demo-run-c-404" in capsys.readouterr().err
    assert _children() - before == set()
    assert _server_alive(marker) is False
