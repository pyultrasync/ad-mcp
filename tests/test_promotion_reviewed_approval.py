"""Promotion with a signed reviewed approval: accepted, replayed, refused and absent.

Keys are generated per test; the public key is written under tmp_path only. No key
material is committed, and every upstream opener is made to fail if called.
"""

import base64
import json
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ad_mcp import (
    catalog,
    http_transport,
    promotion,
    promotion_events,
    record,
    reviewed_approval,
    store,
    upstream_session,
)

EXAMPLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)


def _upstream_contacted(*args, **kwargs):
    raise AssertionError("upstream contacted")


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.delenv("AD_MCP_EXTERNAL_SERVER_CONFIG", raising=False)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    monkeypatch.setattr(upstream_session, "open_upstream", _upstream_contacted)
    monkeypatch.setattr(upstream_session, "open_stdio_session", _upstream_contacted)
    monkeypatch.setattr(http_transport, "open_session", _upstream_contacted)


def _put_example(tmp_path: Path, trust_tier: str = "generated_unreviewed") -> dict:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation["visibility"] = "session:s1"
    operation["trust_tier"] = trust_tier
    store.put(tmp_path / "store", operation)
    return operation


def _stored_bytes(tmp_path: Path) -> bytes:
    (path,) = sorted((tmp_path / "store").rglob("*.json"))
    return path.read_bytes()


def _stored(tmp_path: Path, operation: dict, session_id: str = "other-session") -> dict:
    return store.get(tmp_path / "store", operation["name"], operation["version"], session_id)


def _public_key(tmp_path: Path, key: Ed25519PrivateKey) -> bytes:
    path = tmp_path / "operator-key" / "approval.pub"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    return path.read_bytes()


def _approval(name: str, version: str, code_sha256: str, key: Ed25519PrivateKey) -> dict:
    signature = key.sign(reviewed_approval.signed_bytes(name, version, code_sha256))
    return {
        "name": name,
        "version": version,
        "code_sha256": code_sha256,
        "tier": "promoted_reviewed",
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def _promote(tmp_path: Path, operation: dict, **kwargs) -> dict:
    return promotion.promote(
        tmp_path / "store",
        tmp_path / "record.jsonl",
        operation["name"],
        operation["version"],
        session_id="s1",
        owner="team-ledger",
        catalog=catalog.build_catalog(),
        **kwargs,
    )


def _record_events(tmp_path: Path) -> list[dict]:
    path = tmp_path / "record.jsonl"
    return record.read(path) if path.exists() else []


def _ledger_events() -> list[dict]:
    path = promotion_events.ledger_path()
    return record.read(path) if path.exists() else []


def _count(events: list[dict], kind: str) -> int:
    return sum(1 for event in events if event["kind"] == kind)


def test_accepted_approval_raises_tier_once_with_one_promotion_event(tmp_path):
    """Fails if an accepted approval stops raising the tier or records other than one event."""
    assert os.environ.get("AD_MCP_WRITES_ENABLED") is None
    key = Ed25519PrivateKey.generate()
    public_key = _public_key(tmp_path, key)
    operation = _put_example(tmp_path)
    approval = _approval(operation["name"], operation["version"], operation["code_sha256"], key)

    _promote(tmp_path, operation, approval=approval, public_key=public_key)

    stored = _stored(tmp_path, operation)
    assert stored["trust_tier"] == "promoted_reviewed"
    assert stored["visibility"] == "promoted"
    events = _record_events(tmp_path)
    assert len(events) == 1
    (event,) = events
    assert event["kind"] == "promotion"
    assert event["detail"]["to_trust_tier"] == "promoted_reviewed"
    assert event["detail"]["from_trust_tier"] == "generated_unreviewed"
    assert _count(_ledger_events(), "promotion") == 1
    assert promotion_events.lookup(stored) == (None, 0)


def test_replayed_approval_changes_nothing(tmp_path):
    """Fails if replaying an accepted approval writes anything or stops being refused."""
    assert os.environ.get("AD_MCP_WRITES_ENABLED") is None
    key = Ed25519PrivateKey.generate()
    public_key = _public_key(tmp_path, key)
    operation = _put_example(tmp_path)
    approval = _approval(operation["name"], operation["version"], operation["code_sha256"], key)
    _promote(tmp_path, operation, approval=approval, public_key=public_key)
    before = _stored_bytes(tmp_path)

    with pytest.raises(promotion.PromotionRefused) as excinfo:
        _promote(tmp_path, operation, approval=approval, public_key=public_key)

    assert excinfo.value.code == "ALREADY_PROMOTED"
    assert _stored_bytes(tmp_path) == before
    events = _record_events(tmp_path)
    assert _count(events, "promotion") == 1
    assert _count(events, "refusal") == 0
    assert _count(_ledger_events(), "promotion") == 1


@pytest.mark.parametrize("reason", ["code_hash_mismatch", "signature_missing", "signature_invalid"])
def test_refused_approval_records_one_refusal_and_keeps_tier(tmp_path, reason):
    """Fails if a refused approval changes the store, the ledger, or records other than one
    refusal event with the verifier's reason."""
    assert os.environ.get("AD_MCP_WRITES_ENABLED") is None
    key = Ed25519PrivateKey.generate()
    public_key = _public_key(tmp_path, key)
    operation = _put_example(tmp_path)
    name, version, digest = operation["name"], operation["version"], operation["code_sha256"]
    if reason == "code_hash_mismatch":
        approval = _approval(name, version, "1" * 64, key)
    elif reason == "signature_missing":
        approval = _approval(name, version, digest, key)
        del approval["signature"]
    else:
        approval = _approval(name, version, digest, Ed25519PrivateKey.generate())
    before = _stored_bytes(tmp_path)

    with pytest.raises(promotion.PromotionRefused) as excinfo:
        _promote(tmp_path, operation, approval=approval, public_key=public_key)

    assert excinfo.value.code == reason
    assert _stored_bytes(tmp_path) == before
    events = _record_events(tmp_path)
    assert len(events) == 1
    (event,) = events
    assert event["kind"] == "refusal"
    assert event["outcome"] == "refused"
    assert event["error_type"] == reason
    assert event["detail"]["reason"] == reason
    assert _count(_ledger_events(), "promotion") == 0


def test_no_approval_never_reaches_reviewed_tier(tmp_path):
    """Fails if promotion without an approval changes the tier or lets model-written code in."""
    assert os.environ.get("AD_MCP_WRITES_ENABLED") is None
    primitive_root = tmp_path / "primitive"
    operation = _put_example(primitive_root, trust_tier="primitive")

    _promote(primitive_root, operation, approval=None)

    assert _stored(primitive_root, operation)["trust_tier"] == "primitive"
    (event,) = _record_events(primitive_root)
    assert "to_trust_tier" not in event["detail"]

    generated_root = tmp_path / "generated"
    generated = _put_example(generated_root)
    before = _stored_bytes(generated_root)

    with pytest.raises(promotion.PromotionRefused) as excinfo:
        _promote(generated_root, generated, approval=None)

    assert excinfo.value.code == "CONTRACT_FAILED"
    assert _stored_bytes(generated_root) == before
    assert _record_events(generated_root) == []


def test_invalid_trusted_key_is_refused(tmp_path):
    """Fails if an unusable trusted key stops refusing an otherwise valid approval."""
    assert os.environ.get("AD_MCP_WRITES_ENABLED") is None
    key = Ed25519PrivateKey.generate()
    operation = _put_example(tmp_path)
    approval = _approval(operation["name"], operation["version"], operation["code_sha256"], key)
    before = _stored_bytes(tmp_path)

    with pytest.raises(promotion.PromotionRefused) as excinfo:
        _promote(tmp_path, operation, approval=approval, public_key=b"")

    assert excinfo.value.code == "trusted_key_invalid"
    events = _record_events(tmp_path)
    assert len(events) == 1
    assert events[0]["kind"] == "refusal"
    assert _stored_bytes(tmp_path) == before
    assert _stored(tmp_path, operation, "s1")["trust_tier"] == "generated_unreviewed"
