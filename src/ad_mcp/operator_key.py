"""The operator key pair and the signing of one kept program, used only by the commands
``ad-mcp create-operator-key``, ``ad-mcp sign-kept-program`` and ``ad-mcp review-kept-program``.

The public half goes where ``kept_approval.trusted_key_path()`` already reads it, as raw 32-byte
Ed25519. The private half goes to ``ad-mcp-operator-private/approval.key`` under the same home
folder: PKCS8 PEM encrypted with a passphrase, mode 0600. No argument, setting or environment
variable moves either file or supplies the passphrase, which is read only from an interactive
terminal. A terminal check cannot prove a person is there: another process can open a
pseudo-terminal. No file is ever overwritten, and no message holds a passphrase or key material.
"""

from __future__ import annotations

import base64
import getpass
import os
import sys
import warnings
from enum import StrEnum
from pathlib import Path
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
)

from ad_mcp import contract, cs_task_replay, kept_approval, reviewed_approval


class KeyRefusal(StrEnum):
    NOT_A_TERMINAL = "not_a_terminal"
    PASSPHRASE_EMPTY = "passphrase_empty"
    PASSPHRASE_MISMATCH = "passphrase_mismatch"
    PASSPHRASE_UNUSABLE = "passphrase_unusable"
    PASSPHRASE_WRONG = "passphrase_wrong"
    CANCELLED = "cancelled"
    LOCATION_UNAVAILABLE = "location_unavailable"
    INSIDE_REPOSITORY = "inside_repository"
    KEY_EXISTS = "key_exists"
    KEY_MISSING = "key_missing"
    KEY_UNREADABLE = "key_unreadable"
    APPROVAL_EXISTS = "approval_exists"
    WRITE_FAILED = "write_failed"
    AGENT_KEY_NOT_TRUSTED = "agent_key_not_trusted"
    HASH_TAIL_WRONG = "hash_tail_wrong"


class KeyCommandRefused(Exception):
    """A refused key command; ``reason`` is a value-free enum member: a KeyRefusal, or the
    kept_approval.ApprovalRefusal or reviewed_approval.RefusalReason of the approval check."""

    def __init__(
        self,
        reason: KeyRefusal | kept_approval.ApprovalRefusal | reviewed_approval.RefusalReason,
    ) -> None:
        super().__init__(reason.value)
        self.reason = reason


def require_terminal() -> None:
    """Refuse unless standard input and standard output are both terminals."""
    for stream in (sys.stdin, sys.stdout):
        if stream is None or stream.closed or not stream.isatty():
            raise KeyCommandRefused(KeyRefusal.NOT_A_TERMINAL)


def _require_outside_repository(path: Path) -> None:
    try:
        inside = cs_task_replay.inside_repository(path)
    except (OSError, RuntimeError):
        raise KeyCommandRefused(KeyRefusal.LOCATION_UNAVAILABLE) from None
    if inside:
        raise KeyCommandRefused(KeyRefusal.INSIDE_REPOSITORY)


def key_paths() -> tuple[Path, Path]:
    """The fixed (private, public) locations, refused when either is inside the repository."""
    public = kept_approval.trusted_key_path()
    if public is None:
        raise KeyCommandRefused(KeyRefusal.LOCATION_UNAVAILABLE)
    private = public.parent.with_name("ad-mcp-operator-private") / "approval.key"
    _require_outside_repository(private)
    _require_outside_repository(public)
    return private, public


def require_no_key() -> None:
    """Refuse when either half exists, a dangling symlink included; create_pair checks again."""
    if any(os.path.lexists(path) for path in key_paths()):
        raise KeyCommandRefused(KeyRefusal.KEY_EXISTS)


def require_new_approval(path: Path) -> None:
    """Refuse an approval path inside the repository or already taken, before any prompt."""
    _require_outside_repository(path)
    if os.path.lexists(path):
        raise KeyCommandRefused(KeyRefusal.APPROVAL_EXISTS)


def _ask(prompt: str) -> str:
    try:
        with warnings.catch_warnings():
            # getpass only warns before it reads with echo on; refuse instead.
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(prompt)
    except getpass.GetPassWarning:
        raise KeyCommandRefused(KeyRefusal.NOT_A_TERMINAL) from None
    except (EOFError, KeyboardInterrupt):
        raise KeyCommandRefused(KeyRefusal.CANCELLED) from None
    except UnicodeError:
        raise KeyCommandRefused(KeyRefusal.PASSPHRASE_UNUSABLE) from None


def read_hash_tail(code_sha256: str) -> None:
    """Ask once, without echo, for the last 6 characters of ``code_sha256``; refuse any other
    text. What was typed is not kept, returned or put in a message."""
    require_terminal()
    prompt = "Last 6 characters of the code hash only (the passphrase is asked next): "
    if _ask(prompt) != code_sha256[-6:]:
        raise KeyCommandRefused(KeyRefusal.HASH_TAIL_WRONG)


def read_passphrase(*, confirm: bool) -> bytes:
    """Ask for the passphrase at the terminal without echo, twice when ``confirm``."""
    require_terminal()
    first = _ask("Operator key passphrase: ")
    if first == "":
        raise KeyCommandRefused(KeyRefusal.PASSPHRASE_EMPTY)
    if confirm and _ask("Repeat the passphrase: ") != first:
        raise KeyCommandRefused(KeyRefusal.PASSPHRASE_MISMATCH)
    try:
        encoded = first.encode("utf-8")
    except UnicodeError:
        raise KeyCommandRefused(KeyRefusal.PASSPHRASE_UNUSABLE) from None
    if len(encoded) > 1023:  # the most the cryptography library accepts
        raise KeyCommandRefused(KeyRefusal.PASSPHRASE_UNUSABLE)
    return encoded


def write_new_file(path: Path, data: bytes, mode: int, exists: KeyRefusal) -> None:
    """Create ``path`` exclusively and write ``data``; a failed write removes only this file."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError:
        raise KeyCommandRefused(exists) from None
    except OSError:
        raise KeyCommandRefused(KeyRefusal.WRITE_FAILED) from None
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException as exc:
        path.unlink(missing_ok=True)
        if isinstance(exc, OSError):
            raise KeyCommandRefused(KeyRefusal.WRITE_FAILED) from None
        raise


def create_pair(passphrase: bytes) -> tuple[Path, Path]:
    """Create the pair once and return its (private, public) paths. Each file is created
    exclusively; when the public half cannot be created, the private half just made is removed."""
    private, public = key_paths()
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(passphrase)
    )
    raw = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    try:
        for path in (private, public):
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        raise KeyCommandRefused(KeyRefusal.WRITE_FAILED) from None
    write_new_file(private, pem, 0o600, KeyRefusal.KEY_EXISTS)
    try:
        write_new_file(public, raw, 0o644, KeyRefusal.KEY_EXISTS)
    except BaseException:
        private.unlink(missing_ok=True)
        raise
    return private, public


def read_private_key() -> bytes:
    """The encrypted private key file's bytes, still encrypted."""
    private, _ = key_paths()
    try:
        return private.read_bytes()
    except FileNotFoundError:
        raise KeyCommandRefused(KeyRefusal.KEY_MISSING) from None
    except OSError:
        raise KeyCommandRefused(KeyRefusal.KEY_UNREADABLE) from None


def build_approval(entry: dict[str, Any], key: Ed25519PrivateKey) -> dict[str, str]:
    """An approval of the loaded kept ``entry`` signed with ``key``, its code hash recomputed
    from the entry's in-memory code; not yet checked against any trusted key."""
    name, version = entry["name"], entry["version"]
    digest = contract.code_sha256(entry["operation"]["code"])
    signature = key.sign(reviewed_approval.signed_bytes(name, version, digest))
    return {
        "name": name,
        "version": version,
        "code_sha256": digest,
        "tier": reviewed_approval.REVIEWED_TIER,
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def sign_approval(
    entry: dict[str, Any], pem: bytes, passphrase: bytes, store_root: Path
) -> dict[str, str]:
    """Sign an approval of the loaded kept ``entry``, its code hash recomputed from the same
    in-memory code the caller showed, and return it only when kept_approval.check accepts it."""
    try:
        key = load_pem_private_key(pem, password=passphrase)
    except ValueError:
        raise KeyCommandRefused(KeyRefusal.PASSPHRASE_WRONG) from None
    except (TypeError, UnsupportedAlgorithm):  # TypeError: the stored key is not encrypted
        raise KeyCommandRefused(KeyRefusal.KEY_UNREADABLE) from None
    if not isinstance(key, Ed25519PrivateKey):
        raise KeyCommandRefused(KeyRefusal.KEY_UNREADABLE)
    approval = build_approval(entry, key)
    verdict = kept_approval.check(entry, approval, store_root)
    if isinstance(verdict, kept_approval.Approved):
        if verdict.kind is kept_approval.ApproverKind.OPERATOR:
            return approval
        raise KeyCommandRefused(reviewed_approval.RefusalReason.SIGNATURE_INVALID)
    raise KeyCommandRefused(verdict)
