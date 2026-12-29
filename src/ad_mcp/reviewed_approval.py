"""The one check that decides whether a signed approval may raise a stored operation.

An approval that passes this check may raise an operation to ``promoted_reviewed``.
The check takes the operator's trusted Ed25519 public key as raw bytes from its
caller. It never reads a file, process settings, the network, the store or the
record, and it emits no event. Where the trusted key is found is the caller's
choice, not this module's.

The signed form is fixed by ``signed_bytes``: a version prefix followed by
sorted-key compact ASCII JSON of the operation name, version, code hash and the
reviewed tier. Every comparison is exact string equality.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

REVIEWED_TIER = "promoted_reviewed"
PAYLOAD_PREFIX = b"ad-mcp/reviewed-approval/v1\n"
_KEYS = frozenset({"name", "version", "code_sha256", "tier", "signature"})
_HEX = frozenset("0123456789abcdef")


class RefusalReason(StrEnum):
    MALFORMED_APPROVAL = "malformed_approval"
    SIGNATURE_MISSING = "signature_missing"
    OPERATION_MISMATCH = "operation_mismatch"
    CODE_HASH_MISMATCH = "code_hash_mismatch"
    SIGNATURE_INVALID = "signature_invalid"
    TRUSTED_KEY_INVALID = "trusted_key_invalid"


@dataclass(frozen=True)
class Accepted:
    name: str
    version: str
    code_sha256: str


@dataclass(frozen=True)
class Refusal:
    reason: RefusalReason


def signed_bytes(name: str, version: str, code_sha256: str) -> bytes:
    body = json.dumps(
        {
            "code_sha256": code_sha256,
            "name": name,
            "tier": REVIEWED_TIER,
            "version": version,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return PAYLOAD_PREFIX + body.encode("ascii")


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and value != ""


def _well_formed(approval: object) -> bool:
    if not isinstance(approval, Mapping):
        return False
    if set(approval) - _KEYS:
        return False
    for field in ("name", "version", "code_sha256", "tier"):
        if field not in approval:
            return False
    if not _non_empty_str(approval["name"]) or not _non_empty_str(approval["version"]):
        return False
    digest = approval["code_sha256"]
    if not isinstance(digest, str) or len(digest) != 64 or not set(digest) <= _HEX:
        return False
    return approval["tier"] == REVIEWED_TIER


def verify(
    approval: object,
    *,
    name: str,
    version: str,
    current_code_sha256: str,
    public_key: bytes,
) -> Accepted | Refusal:
    try:
        key = Ed25519PublicKey.from_public_bytes(public_key)
    except (ValueError, TypeError):
        return Refusal(RefusalReason.TRUSTED_KEY_INVALID)
    if not _well_formed(approval):
        return Refusal(RefusalReason.MALFORMED_APPROVAL)
    assert isinstance(approval, Mapping)
    signature = approval.get("signature")
    if signature is None or signature == "":
        return Refusal(RefusalReason.SIGNATURE_MISSING)
    if not isinstance(signature, str):
        return Refusal(RefusalReason.MALFORMED_APPROVAL)
    try:
        decoded = base64.b64decode(signature, validate=True)
    except (binascii.Error, ValueError):
        return Refusal(RefusalReason.MALFORMED_APPROVAL)
    if len(decoded) != 64:
        return Refusal(RefusalReason.MALFORMED_APPROVAL)
    if approval["name"] != name or approval["version"] != version:
        return Refusal(RefusalReason.OPERATION_MISMATCH)
    approved_hash = approval["code_sha256"]
    if approved_hash != current_code_sha256:
        return Refusal(RefusalReason.CODE_HASH_MISMATCH)
    try:
        key.verify(decoded, signed_bytes(name, version, approved_hash))
    except InvalidSignature:
        return Refusal(RefusalReason.SIGNATURE_INVALID)
    return Accepted(name, version, approved_hash)
