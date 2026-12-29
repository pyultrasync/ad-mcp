"""The worked example through store, contract, executor, gateway and runner."""

import json
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import catalog, contract, record, runner, store
from ad_mcp.gateway import Capability, Gateway

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
FIXTURE_PATH = ROOT / "src" / "ad_mcp" / "fixtures" / "ledger.json"


def _independent_expected_sum(customer_id: str) -> int:
    """Sum computed straight from the fixture, with no code shared with runner.py."""
    fixture = json.loads(FIXTURE_PATH.read_text())
    return sum(
        invoice["amount_cents"]
        for invoice in fixture["invoices"]
        if invoice["customer_id"] == customer_id and invoice["status"] == "open"
    )


def _capability_for(operation: dict, tool_catalog) -> Capability:
    allowed_tools = {
        d["tool"]: tool_catalog[d["tool"]].schema_sha256 for d in operation["dependencies"]
    }
    allowed_effects = frozenset(
        tool_catalog[d["tool"]].effect_class for d in operation["dependencies"]
    )
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools=allowed_tools,
        allowed_effects=allowed_effects,
        deadline=time.monotonic() + 10.0,
    )


def test_the_worked_example_runs_end_to_end_through_every_component(tmp_path):
    """Fails if store, contract, executor, gateway or runner stop agreeing with each other."""
    operation = json.loads(EXAMPLE_PATH.read_text())
    session_id = operation["provenance"]["session_id"]

    store_root = tmp_path / "store"
    store.put(store_root, operation)
    loaded = store.get(store_root, operation["name"], operation["version"], session_id)

    tool_catalog = catalog.build_catalog()
    contract.validate(loaded, tool_catalog)
    contract.validate_behaviour(loaded, tool_catalog)  # CONTRACT.md step 7

    record_path = tmp_path / "record.jsonl"
    gateway = Gateway(tool_catalog, record_path, session_id, "task-1", "local")
    capability = _capability_for(loaded, tool_catalog)

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": loaded["name"], "parameters": {"customer_id": "c-001"}},
        operation=loaded,
        args={"customer_id": "c-001"},
        session_id=session_id,
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref=loaded["provenance"]["author_ref"],
        gateway=gateway,
        capability=capability,
        timeout_s=10.0,
    )

    assert result.ok
    expected_total = _independent_expected_sum("c-001")
    assert result.value == {"customer_id": "c-001", "open_amount_cents": expected_total}

    events = record.read(record_path)
    kinds = [event["kind"] for event in events]
    assert kinds == ["demand", "tool_call", "attempt", "result"]
    assert events[1]["tool"] == "ledger/list_invoices"
    assert events[1]["outcome"] == "ok"
    assert events[2]["operation"]["code_sha256"] == loaded["code_sha256"]
    assert events[2]["attempt_kind"] == "first"
    assert events[-1]["detail"]["value"]["open_amount_cents"] == expected_total
    for index in (0, 2, 3):  # demand, attempt and result carry the runner's provenance_ref
        assert events[index]["provenance_ref"] == loaded["provenance"]["author_ref"]
    assert isinstance(events[2]["latency_ms"], (int, float))
    assert events[2]["latency_ms"] >= 0


def test_store_rejects_a_name_that_would_escape_the_store_directory(tmp_path):
    """Fails if store._path_for stops rejecting path separators or '..'."""
    with pytest.raises(store.InvalidOperationKey):
        store.get(tmp_path, "../escape", "1.0.0", "session-1")
    with pytest.raises(store.InvalidOperationKey):
        store.get(tmp_path, "ledger", "../../1.0.0", "session-1")


def test_store_refuses_a_second_code_sha256_for_the_same_name_version(tmp_path):
    """Fails if store.put stops refusing a changed code_sha256 under one name@version."""
    operation = json.loads(EXAMPLE_PATH.read_text())
    store.put(tmp_path, operation)
    tampered = dict(operation, code_sha256="1" * 64)
    with pytest.raises(store.DuplicateOperationHash):
        store.put(tmp_path, tampered)


def test_store_put_is_idempotent_for_the_same_code_sha256(tmp_path):
    """Fails if a second write with the same code_sha256 stops being allowed through."""
    operation = json.loads(EXAMPLE_PATH.read_text())
    store.put(tmp_path, operation)
    store.put(tmp_path, operation)  # must not raise
