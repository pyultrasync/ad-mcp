"""Promote a test operation to promoted_reviewed the legitimate way.

The promotion goes through ``promotion.promote`` with an approval signed by an Ed25519 key
pair generated at test time. The private key stays in memory, and the raw public key is
written only to ``key_dir / "operator-key" / "approval.pub"`` under the test's tmp_path and,
when a test trusts it, to the trusted key location ``tests/conftest.py`` pins under tmp_path. No
key material is committed.
"""

import base64
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ad_mcp import catalog, kept_approval, promotion, reviewed_approval, store


def signed_approval(operation: Mapping[str, Any], key_dir: Path) -> tuple[dict[str, str], bytes]:
    """Return an approval for ``operation`` signed by a fresh key, and that key's public bytes."""
    key = Ed25519PrivateKey.generate()
    path = key_dir / "operator-key" / "approval.pub"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    signature = key.sign(
        reviewed_approval.signed_bytes(
            operation["name"], operation["version"], operation["code_sha256"]
        )
    )
    approval = {
        "name": operation["name"],
        "version": operation["version"],
        "code_sha256": operation["code_sha256"],
        "tier": reviewed_approval.REVIEWED_TIER,
        "signature": base64.b64encode(signature).decode("ascii"),
    }
    return approval, path.read_bytes()


def promote_reviewed(
    store_root: Path,
    record_path: Path,
    operation: Mapping[str, Any],
    *,
    key_dir: Path,
    session_id: str = "s1",
    owner: str = "team-ledger",
    upstreams=None,
) -> dict[str, Any]:
    """Store ``operation`` as a session primitive and promote it with a signed approval."""
    stored = {**operation, "trust_tier": "primitive", "visibility": f"session:{session_id}"}
    store.put(store_root, stored)
    approval, public_key = signed_approval(stored, key_dir)
    return promotion.promote(
        store_root,
        record_path,
        stored["name"],
        stored["version"],
        session_id=session_id,
        owner=owner,
        catalog=catalog.build_catalog(),
        upstreams=upstreams,
        approval=approval,
        public_key=public_key,
    )


def trust_public_key(public_key: bytes) -> Path:
    """Write ``public_key`` at the one trusted key location and return that path."""
    path = kept_approval.trusted_key_path()
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(public_key)
    return path


def reviewed_entry(entry: Mapping[str, Any], key_dir: Path) -> dict[str, Any]:
    """Return the kept ``entry`` as a promotion leaves it, signed by a fresh trusted key."""
    approval, public_key = signed_approval(entry, key_dir)
    trust_public_key(public_key)
    return {**entry, "trust_tier": reviewed_approval.REVIEWED_TIER, "approval": approval}
