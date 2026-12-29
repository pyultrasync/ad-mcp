"""Promoting a session-private operation: success, every refusal, and nothing written on refusal."""

import json
from pathlib import Path

import pytest

from ad_mcp import catalog, contract, promotion, record, store

EXAMPLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)


def _put_example(tmp_path: Path, **overrides) -> dict:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation["visibility"] = "session:s1"
    operation.update(overrides)
    store.put(tmp_path / "store", operation)
    return operation


def _stored_bytes(tmp_path: Path) -> bytes:
    (path,) = sorted((tmp_path / "store").rglob("*.json"))
    return path.read_bytes()


def _promote(tmp_path: Path, operation: dict, **kwargs) -> dict:
    arguments = {
        "name": operation["name"],
        "version": operation["version"],
        "session_id": "s1",
        "owner": "team-ledger",
        "catalog": catalog.build_catalog(),
    }
    arguments.update(kwargs)
    name = arguments.pop("name")
    version = arguments.pop("version")
    return promotion.promote(
        tmp_path / "store", tmp_path / "record.jsonl", name, version, **arguments
    )


def test_promote_moves_session_private_to_promoted_and_writes_one_event(tmp_path):
    """Fails if promotion stops changing only visibility and owner or stops recording one event."""
    original = _put_example(tmp_path)

    _promote(tmp_path, original)

    promoted = store.get(tmp_path / "store", original["name"], original["version"], "other-session")
    assert promoted["visibility"] == "promoted"
    assert promoted["owner"] == "team-ledger"
    unchanged = {k: v for k, v in promoted.items() if k not in ("visibility", "owner")}
    assert unchanged == {k: v for k, v in original.items() if k not in ("visibility", "owner")}

    events = record.read(tmp_path / "record.jsonl")
    assert len(events) == 1
    (event,) = events
    assert event["kind"] == "promotion"
    assert event["operation"] == {
        "name": original["name"],
        "version": original["version"],
        "code_sha256": original["code_sha256"],
    }
    assert event["detail"] == {
        "from_visibility": "session:s1",
        "to_visibility": "promoted",
        "owner": "team-ledger",
        "previous_owner": "project",
    }
    record.validate_event(event)


def test_contract_failure_refuses_and_writes_nothing(tmp_path):
    """Fails if a contract failure stops refusing promotion or lets anything be written."""
    operation = _put_example(tmp_path, code_sha256="0" * 64)
    before = _stored_bytes(tmp_path)

    with pytest.raises(promotion.PromotionRefused) as excinfo:
        _promote(tmp_path, operation)

    assert excinfo.value.code == "CONTRACT_FAILED"
    assert isinstance(excinfo.value.__cause__, contract.ContractError)
    assert excinfo.value.__cause__.code == "CODE_HASH_MISMATCH"
    assert _stored_bytes(tmp_path) == before
    assert not (tmp_path / "record.jsonl").exists()


def test_generated_unreviewed_is_refused_and_tier_unchanged(tmp_path):
    """Fails if promotion lets a generated_unreviewed operation through or changes its tier."""
    operation = _put_example(tmp_path, trust_tier="generated_unreviewed")
    before = _stored_bytes(tmp_path)

    with pytest.raises(promotion.PromotionRefused) as excinfo:
        _promote(tmp_path, operation)

    assert excinfo.value.code == "CONTRACT_FAILED"
    assert excinfo.value.__cause__.code == "PROMOTED_VISIBILITY_REQUIRES_TRUST_TIER"
    assert _stored_bytes(tmp_path) == before
    assert not (tmp_path / "record.jsonl").exists()


def test_already_promoted_is_refused(tmp_path):
    """Fails if an already promoted operation can be promoted again."""
    operation = _put_example(tmp_path, visibility="promoted")
    before = _stored_bytes(tmp_path)

    with pytest.raises(promotion.PromotionRefused) as excinfo:
        _promote(tmp_path, operation)

    assert excinfo.value.code == "ALREADY_PROMOTED"
    assert _stored_bytes(tmp_path) == before
    assert not (tmp_path / "record.jsonl").exists()


def test_missing_or_other_session_operation_is_refused(tmp_path):
    """Fails if a missing operation, or another session's, can be promoted."""
    operation = _put_example(tmp_path, visibility="session:other")
    before = _stored_bytes(tmp_path)

    with pytest.raises(promotion.PromotionRefused) as missing:
        _promote(tmp_path, operation, version="9.9.9")
    assert missing.value.code == "OPERATION_NOT_FOUND"

    with pytest.raises(promotion.PromotionRefused) as other_session:
        _promote(tmp_path, operation, session_id="s1")
    assert other_session.value.code == "OPERATION_NOT_FOUND"

    assert _stored_bytes(tmp_path) == before
    assert not (tmp_path / "record.jsonl").exists()


def test_name_with_slash_is_refused(tmp_path):
    """Fails if an unsafe operation name stops being refused with INVALID_OPERATION_KEY."""
    operation = _put_example(tmp_path)

    with pytest.raises(promotion.PromotionRefused) as excinfo:
        _promote(tmp_path, operation, name="../x")

    assert excinfo.value.code == "INVALID_OPERATION_KEY"
    assert not (tmp_path / "record.jsonl").exists()


def test_blank_owner_is_refused(tmp_path):
    """Fails if a blank owner stops being refused before anything is written."""
    operation = _put_example(tmp_path)
    before = _stored_bytes(tmp_path)

    with pytest.raises(promotion.PromotionRefused) as excinfo:
        _promote(tmp_path, operation, owner="  ")

    assert excinfo.value.code == "OWNER_INVALID"
    assert _stored_bytes(tmp_path) == before
    assert not (tmp_path / "record.jsonl").exists()


def test_invalid_event_writes_nothing(tmp_path):
    """Fails if an invalid promotion event is detected only after the store is written."""
    operation = _put_example(tmp_path)
    before = _stored_bytes(tmp_path)

    with pytest.raises(record.EventValidationError):
        _promote(tmp_path, operation, caller="")

    assert _stored_bytes(tmp_path) == before
    assert not (tmp_path / "record.jsonl").exists()


def test_validate_event_rejects_unknown_kind(tmp_path):
    """Fails if validate_event accepts an unknown kind or append writes an invalid event."""
    event = record.make_event(
        kind="bogus", session_id="s", task_id="t", caller="local", provenance_ref="r"
    )
    log = tmp_path / "record.jsonl"

    with pytest.raises(record.EventValidationError):
        record.validate_event(event)
    with pytest.raises(record.EventValidationError):
        record.append(log, event)

    assert not log.exists()
