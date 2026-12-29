"""A promotion interrupted at any step reads back unchanged or promoted, never in between.

Hermetic: tmp_path only (tests/conftest.py already redirects the promotion ledger), no network,
no settings. The crash is simulated through ``promotion.promote``'s ``_step_hook``.
"""

import json
from pathlib import Path

import pytest

from ad_mcp import catalog, promotion, promotion_events, record, store

EXAMPLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)
STEPS = [
    "before_intent_write",
    "after_intent_write",
    "after_store_write",
    "after_ledger_append",
    "after_record_append",
]
UNCHANGED_STEPS = STEPS[:3]


class _Crash(Exception):
    pass


def _put_example(tmp_path: Path) -> dict:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation["visibility"] = "session:s-1"
    operation["owner"] = "team-before"
    store.put(tmp_path / "store", operation)
    return operation


def _crash_at(target: str):
    def hook(step: str) -> None:
        if step == target:
            raise _Crash(step)

    return hook


def _promote(tmp_path: Path, operation: dict, hook=None) -> dict:
    return promotion.promote(
        tmp_path / "store",
        tmp_path / "record.jsonl",
        operation["name"],
        operation["version"],
        session_id="s-1",
        owner="team-ledger",
        catalog=catalog.build_catalog(),
        _step_hook=hook,
    )


def _kinds(kind: str) -> list[dict]:
    return [e for e in record.read(promotion_events.ledger_path()) if e["kind"] == kind]


def _stored(tmp_path: Path, operation: dict) -> bytes:
    return store.read_stored_bytes(tmp_path / "store", operation["name"], operation["version"])


def _crashed(tmp_path: Path, step: str) -> tuple[dict, bytes]:
    operation = _put_example(tmp_path)
    pre = _stored(tmp_path, operation)
    with pytest.raises(_Crash):
        _promote(tmp_path, operation, _crash_at(step))
    return operation, pre


@pytest.mark.parametrize("step", STEPS)
def test_interrupted_promotion_reads_back_unchanged_or_promoted(tmp_path, step):
    """Fails if an interruption leaves a promoted store with no event, or the reverse."""
    operation, pre = _crashed(tmp_path, step)

    promotion_events.lookup(operation)

    current = _stored(tmp_path, operation)
    promotions = _kinds("promotion")
    unchanged = current == pre and not promotions
    promoted = json.loads(current)["visibility"] == "promoted" and len(promotions) == 1
    assert unchanged != promoted
    assert unchanged is (step in UNCHANGED_STEPS)


def test_store_write_interruption_records_one_repair(tmp_path):
    """Fails if the roll-back is not recorded once, or is recorded again on later lookups."""
    operation, pre = _crashed(tmp_path, "after_store_write")

    for _ in range(3):
        promotion_events.lookup(operation)
        (repaired,) = _kinds("promotion_repaired")
        assert repaired["detail"]["interrupted_event_id"]
        assert repaired["detail"]["direction"] == "rolled_back"
    assert _stored(tmp_path, operation) == pre


@pytest.mark.parametrize("step", [s for s in STEPS if s != "after_store_write"])
def test_other_interruptions_record_no_repair(tmp_path, step):
    """Fails if a repair event is recorded where nothing was rolled back."""
    operation, _ = _crashed(tmp_path, step)

    for _ in range(3):
        promotion_events.lookup(operation)

    assert _kinds("promotion_repaired") == []


def test_promote_again_after_interruption_repairs_then_promotes(tmp_path):
    """Fails if the next promotion does not first roll back the interrupted one."""
    operation, _ = _crashed(tmp_path, "after_store_write")

    _promote(tmp_path, operation)

    assert json.loads(_stored(tmp_path, operation))["visibility"] == "promoted"
    assert len(_kinds("promotion")) == 1
    assert len(_kinds("promotion_repaired")) == 1


def test_normal_promotion_leaves_no_intent_and_no_repair(tmp_path):
    """Fails if a completed promotion leaves its intent file or records a repair."""
    operation = _put_example(tmp_path)

    _promote(tmp_path, operation)

    assert _kinds("promotion_repaired") == []
    pending = promotion_events.ledger_path().parent / "pending"
    assert not pending.exists() or list(pending.iterdir()) == []


def test_crash_inside_repair_is_idempotent(tmp_path, monkeypatch):
    """Fails if a repair interrupted at its restore records a second repair event when rerun."""
    operation, pre = _crashed(tmp_path, "after_store_write")

    def _raise(*args, **kwargs):
        raise _Crash("restore")

    with monkeypatch.context() as patch:
        patch.setattr(store, "restore_stored_bytes", _raise)
        with pytest.raises(_Crash):
            promotion_events.lookup(operation)

    promotion_events.lookup(operation)

    assert len(_kinds("promotion_repaired")) == 1
    assert _stored(tmp_path, operation) == pre
