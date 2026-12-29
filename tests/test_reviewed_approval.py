"""Hermetic tests for the pure reviewed-approval verifier (invented operation, keys in tmp_path)."""

import ast
import base64
import os
import socket
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from ad_mcp import contract, promotion_events, reviewed_approval
from ad_mcp.reviewed_approval import Accepted, Refusal, RefusalReason

NAME = "invented.sum_widgets"
VERSION = "1.0.0"
CODE = "result = 1"
CODE_HASH = contract.code_sha256(CODE)
OTHER_HASH = contract.code_sha256("result = 2")
MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "ad_mcp" / "reviewed_approval.py"


@pytest.fixture
def keys(tmp_path):
    operator = Ed25519PrivateKey.generate()
    other = Ed25519PrivateKey.generate()
    (tmp_path / "operator.key").write_bytes(
        operator.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    )
    (tmp_path / "operator.pub").write_bytes(
        operator.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    )
    priv = Ed25519PrivateKey.from_private_bytes((tmp_path / "operator.key").read_bytes())
    pub = (tmp_path / "operator.pub").read_bytes()
    return priv, pub, other


def _approval(priv, name, version, code_hash):
    signature = priv.sign(reviewed_approval.signed_bytes(name, version, code_hash))
    return {
        "name": name,
        "version": version,
        "code_sha256": code_hash,
        "tier": "promoted_reviewed",
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def _verify(approval, pub, *, version=VERSION, current=CODE_HASH):
    return reviewed_approval.verify(
        approval, name=NAME, version=version, current_code_sha256=current, public_key=pub
    )


def test_matching_signed_approval_is_accepted(keys):
    """Fails if a correctly signed approval for the current code is not accepted."""
    priv, pub, _ = keys
    result = _verify(_approval(priv, NAME, VERSION, CODE_HASH), pub)
    assert result == Accepted(NAME, VERSION, CODE_HASH)


def test_approval_for_other_code_is_code_hash_mismatch(keys):
    """Fails if an approval signed for different code is not refused as a hash mismatch."""
    priv, pub, _ = keys
    result = _verify(_approval(priv, NAME, VERSION, OTHER_HASH), pub)
    assert result == Refusal(RefusalReason.CODE_HASH_MISMATCH)


@pytest.mark.parametrize("variant", ["absent", "none", "empty"])
def test_missing_signature_is_signature_missing(keys, variant):
    """Fails if an approval with no signature is not refused as signature_missing."""
    priv, pub, _ = keys
    approval = _approval(priv, NAME, VERSION, CODE_HASH)
    if variant == "absent":
        del approval["signature"]
    elif variant == "none":
        approval["signature"] = None
    else:
        approval["signature"] = ""
    assert _verify(approval, pub) == Refusal(RefusalReason.SIGNATURE_MISSING)


def test_signed_by_other_key_is_signature_invalid(keys):
    """Fails if an approval signed by a key other than the trusted one is accepted."""
    _, pub, other = keys
    result = _verify(_approval(other, NAME, VERSION, CODE_HASH), pub)
    assert result == Refusal(RefusalReason.SIGNATURE_INVALID)


def test_hash_swapped_after_signing_is_signature_invalid(keys):
    """Fails if a signature over hash A is accepted once the hash is replaced by hash B."""
    priv, pub, _ = keys
    approval = _approval(priv, NAME, VERSION, OTHER_HASH)
    approval["code_sha256"] = CODE_HASH
    assert _verify(approval, pub) == Refusal(RefusalReason.SIGNATURE_INVALID)


def test_flipped_signature_byte_is_signature_invalid(keys):
    """Fails if a signature with one flipped byte is accepted."""
    priv, pub, _ = keys
    approval = _approval(priv, NAME, VERSION, CODE_HASH)
    raw = bytearray(base64.b64decode(approval["signature"]))
    raw[0] ^= 0x01
    approval["signature"] = base64.b64encode(bytes(raw)).decode("ascii")
    assert _verify(approval, pub) == Refusal(RefusalReason.SIGNATURE_INVALID)


def _malformed(kind, priv):
    if kind == "none":
        return None
    if kind == "list":
        return []
    if kind == "str":
        return "approval"
    approval = _approval(priv, NAME, VERSION, CODE_HASH)
    if kind == "name_missing":
        del approval["name"]
    elif kind == "extra_key":
        approval["extra"] = "x"
    elif kind == "int_hash":
        approval["code_sha256"] = 1
    elif kind == "upper_hash":
        approval["code_sha256"] = CODE_HASH.upper()
    elif kind == "tier_primitive":
        approval["tier"] = "primitive"
    elif kind == "non_base64_signature":
        approval["signature"] = "not base64!"
    elif kind == "short_signature":
        approval["signature"] = base64.b64encode(b"\x00" * 63).decode("ascii")
    return approval


@pytest.mark.parametrize(
    "kind",
    [
        "none",
        "list",
        "str",
        "name_missing",
        "extra_key",
        "int_hash",
        "upper_hash",
        "tier_primitive",
        "non_base64_signature",
        "short_signature",
    ],
)
def test_malformed_approval_is_refused(keys, kind):
    """Fails if a malformed approval is not refused as malformed_approval."""
    priv, pub, _ = keys
    assert _verify(_malformed(kind, priv), pub) == Refusal(RefusalReason.MALFORMED_APPROVAL)


def test_other_version_is_operation_mismatch(keys):
    """Fails if an approval for another version is not refused as operation_mismatch."""
    priv, pub, _ = keys
    approval = _approval(priv, NAME, VERSION, CODE_HASH)
    result = _verify(approval, pub, version="2.0.0")
    assert result == Refusal(RefusalReason.OPERATION_MISMATCH)


def test_short_public_key_is_trusted_key_invalid(keys):
    """Fails if a 31-byte public key is not refused as trusted_key_invalid."""
    priv, pub, _ = keys
    result = _verify(_approval(priv, NAME, VERSION, CODE_HASH), pub[:31])
    assert result == Refusal(RefusalReason.TRUSTED_KEY_INVALID)


def test_refusal_reasons_are_a_closed_set():
    """Fails if a refusal reason is added, removed or renamed."""
    assert {r.value for r in RefusalReason} == {
        "malformed_approval",
        "signature_missing",
        "operation_mismatch",
        "code_hash_mismatch",
        "signature_invalid",
        "trusted_key_invalid",
    }


def test_signed_bytes_canonical_form():
    """Fails if the canonical signed form changes."""
    expected = (
        b'ad-mcp/reviewed-approval/v1\n{"code_sha256":"'
        + b"a" * 64
        + b'","name":"n","tier":"promoted_reviewed","version":"1.0.0"}'
    )
    assert reviewed_approval.signed_bytes("n", "1.0.0", "a" * 64) == expected


def test_module_is_pure():
    """Fails if the verifier imports beyond its allowlist or touches private keys or I/O."""
    source = MODULE_PATH.read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    assert imported == {
        "__future__",
        "base64",
        "binascii",
        "json",
        "collections.abc",
        "dataclasses",
        "enum",
        "cryptography.exceptions",
        "cryptography.hazmat.primitives.asymmetric.ed25519",
    }
    forbidden = [
        "PrivateKey",
        "private_key",
        "open(",
        "environ",
        "getenv",
        "read_bytes",
        "read_text",
        ".pem",
        ".key",
    ]
    assert [token for token in forbidden if token in source] == []


def test_verify_has_no_side_effects(keys, tmp_path, monkeypatch):
    """Fails if verify opens a socket, writes the promotion ledger or creates any file."""

    def _no_socket(*args, **kwargs):
        raise AssertionError("socket opened")

    monkeypatch.setattr(socket, "socket", _no_socket)
    priv, pub, other = keys
    assert _verify(_approval(priv, NAME, VERSION, CODE_HASH), pub) == Accepted(
        NAME, VERSION, CODE_HASH
    )
    assert _verify(_approval(other, NAME, VERSION, CODE_HASH), pub) == Refusal(
        RefusalReason.SIGNATURE_INVALID
    )
    assert _verify(_approval(priv, NAME, VERSION, OTHER_HASH), pub) == Refusal(
        RefusalReason.CODE_HASH_MISMATCH
    )
    assert _verify(None, pub) == Refusal(RefusalReason.MALFORMED_APPROVAL)
    assert _verify(_approval(priv, NAME, VERSION, CODE_HASH), b"") == Refusal(
        RefusalReason.TRUSTED_KEY_INVALID
    )
    assert not promotion_events.ledger_path().exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["operator.key", "operator.pub"]
    assert os.environ.get("AD_MCP_WRITES_ENABLED") in (None, "", "0")
