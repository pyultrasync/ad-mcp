"""`ad-mcp promote-operation --approval PATH --public-key PATH`: accepted, refused and misused.

Keys are generated per test and written under tmp_path only; no key material is committed,
and no upstream is configured, so none is contacted.
"""

import base64
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ad_mcp import cli, promotion, record, reviewed_approval, store

EXAMPLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)
VERSION = "1.0.0"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    monkeypatch.delenv("AD_MCP_EXTERNAL_SERVER_CONFIG", raising=False)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


def _put_example(tmp_path: Path) -> dict:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation["visibility"] = "session:s1"
    store.put(tmp_path / "store", operation)
    return operation


def _argv(tmp_path: Path, name: str) -> list[str]:
    return [
        "promote-operation",
        "--store",
        str(tmp_path / "store"),
        "--record",
        str(tmp_path / "record.jsonl"),
        "--session",
        "s1",
        "--name",
        name,
        "--version",
        VERSION,
        "--owner",
        "team-ledger",
    ]


def _write_public_key(tmp_path: Path, key: Ed25519PrivateKey) -> Path:
    path = tmp_path / "operator-key" / "approval.pub"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    return path


def _write_approval(tmp_path: Path, content: bytes) -> Path:
    path = tmp_path / "operator-key" / "approval.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _approval(name: str, version: str, code_sha256: str, key: Ed25519PrivateKey) -> bytes:
    signature = key.sign(reviewed_approval.signed_bytes(name, version, code_sha256))
    return json.dumps(
        {
            "name": name,
            "version": version,
            "code_sha256": code_sha256,
            "tier": "promoted_reviewed",
            "signature": base64.b64encode(signature).decode("ascii"),
        }
    ).encode("utf-8")


def _assert_unchanged(tmp_path: Path, name: str) -> None:
    stored = store.get(tmp_path / "store", name, VERSION, "s1")
    assert stored["trust_tier"] == "primitive"
    assert stored["visibility"] == "session:s1"


def _forbid_promote(monkeypatch) -> None:
    def _promote(*args, **kwargs):
        raise AssertionError("promotion.promote called")

    monkeypatch.setattr(promotion, "promote", _promote)


def test_help_lists_approval_and_public_key(capsys):
    """Failure means promote-operation --help does not offer --approval and --public-key."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["promote-operation", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--approval PATH" in out
    assert "--public-key PATH" in out


def test_valid_approval_promotes_to_reviewed(tmp_path, capsys):
    """Failure means a valid signed approval does not raise the tier to promoted_reviewed."""
    operation = _put_example(tmp_path)
    name = operation["name"]
    key = Ed25519PrivateKey.generate()
    pub = _write_public_key(tmp_path, key)
    approval = _write_approval(tmp_path, _approval(name, VERSION, operation["code_sha256"], key))

    cli.main(_argv(tmp_path, name) + ["--approval", str(approval), "--public-key", str(pub)])

    event = json.loads(capsys.readouterr().out)
    assert event["kind"] == "promotion"
    assert event["detail"]["to_trust_tier"] == "promoted_reviewed"
    assert event["detail"]["from_trust_tier"] == "primitive"
    stored = store.get(tmp_path / "store", name, VERSION, "other")
    assert stored["trust_tier"] == "promoted_reviewed"
    assert stored["visibility"] == "promoted"


def test_wrong_key_signature_exits_one_with_reason(tmp_path, capsys):
    """Failure means an approval signed by another key is not refused as signature_invalid."""
    operation = _put_example(tmp_path)
    name = operation["name"]
    trusted = Ed25519PrivateKey.generate()
    other = Ed25519PrivateKey.generate()
    pub = _write_public_key(tmp_path, trusted)
    approval = _write_approval(tmp_path, _approval(name, VERSION, operation["code_sha256"], other))

    with pytest.raises(SystemExit) as exc:
        cli.main(_argv(tmp_path, name) + ["--approval", str(approval), "--public-key", str(pub)])

    assert exc.value.code == 1
    assert "signature_invalid" in capsys.readouterr().err
    _assert_unchanged(tmp_path, name)
    events = record.read(tmp_path / "record.jsonl")
    assert [event["kind"] for event in events] == ["refusal"]


def test_mismatched_hash_exits_one_with_reason(tmp_path, capsys):
    """Failure means an approval for different code is not refused as code_hash_mismatch."""
    operation = _put_example(tmp_path)
    name = operation["name"]
    key = Ed25519PrivateKey.generate()
    pub = _write_public_key(tmp_path, key)
    approval = _write_approval(tmp_path, _approval(name, VERSION, "0" * 64, key))

    with pytest.raises(SystemExit) as exc:
        cli.main(_argv(tmp_path, name) + ["--approval", str(approval), "--public-key", str(pub)])

    assert exc.value.code == 1
    assert "code_hash_mismatch" in capsys.readouterr().err
    _assert_unchanged(tmp_path, name)


def test_non_json_approval_exits_one_malformed(tmp_path, capsys):
    """Failure means an approval file that is not JSON is not refused as malformed_approval."""
    operation = _put_example(tmp_path)
    name = operation["name"]
    pub = _write_public_key(tmp_path, Ed25519PrivateKey.generate())
    approval = _write_approval(tmp_path, b"not json")

    with pytest.raises(SystemExit) as exc:
        cli.main(_argv(tmp_path, name) + ["--approval", str(approval), "--public-key", str(pub)])

    assert exc.value.code == 1
    assert "malformed_approval" in capsys.readouterr().err
    _assert_unchanged(tmp_path, name)


@pytest.mark.parametrize("flag", ["--approval", "--public-key"])
def test_one_flag_alone_is_usage_error(tmp_path, capsys, monkeypatch, flag):
    """Failure means one of --approval and --public-key alone is not a usage error."""
    operation = _put_example(tmp_path)
    pub = _write_public_key(tmp_path, Ed25519PrivateKey.generate())
    _forbid_promote(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main(_argv(tmp_path, operation["name"]) + [flag, str(pub)])

    assert exc.value.code == 2
    assert "--approval and --public-key must be given together" in capsys.readouterr().err
    assert not (tmp_path / "record.jsonl").exists()


def test_unreadable_file_exits_one_without_promoting(tmp_path, capsys, monkeypatch):
    """Failure means an unreadable approval file reaches promotion instead of exiting 1."""
    operation = _put_example(tmp_path)
    name = operation["name"]
    pub = _write_public_key(tmp_path, Ed25519PrivateKey.generate())
    missing = tmp_path / "operator-key" / "missing.json"
    _forbid_promote(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main(_argv(tmp_path, name) + ["--approval", str(missing), "--public-key", str(pub)])

    assert exc.value.code == 1
    assert "cannot read approval or public key" in capsys.readouterr().err
    assert not (tmp_path / "record.jsonl").exists()
    _assert_unchanged(tmp_path, name)
