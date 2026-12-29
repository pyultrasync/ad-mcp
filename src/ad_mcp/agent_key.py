"""The agent key pair and prompt-free signing of one kept program, for ``ad-mcp create-agent-key``
and ``ad-mcp sign-kept-program-as-agent``.

The private half is NOT encrypted: any process of the same account can read it. Creating a pair
trusts nothing: an agent approval counts only once the operator installs the public half at
``kept_approval.trusted_agent_key_path()``, and then only under the read-only rule of
``kept_approval.decide``. No file is ever overwritten, and no message holds key material.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
)

from ad_mcp import kept_approval, operator_key, reviewed_approval
from ad_mcp.operator_key import KeyCommandRefused, KeyRefusal


def agent_key_paths() -> tuple[Path, Path]:
    """The agent's fixed (private, public) locations, refused when either is inside the
    repository. Neither is a trusted location."""
    operator = kept_approval.trusted_key_path()
    if operator is None:
        raise KeyCommandRefused(KeyRefusal.LOCATION_UNAVAILABLE)
    folder = operator.parent.with_name("ad-mcp-agent")
    private, public = folder / "approval.key", folder / "approval.pub"
    operator_key._require_outside_repository(private)
    operator_key._require_outside_repository(public)
    return private, public


def create_agent_pair() -> tuple[Path, Path]:
    """Create the unencrypted pair once and return its (private, public) paths. When the public
    half cannot be created, the private half just made is removed."""
    private, public = agent_key_paths()
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    raw = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    try:
        private.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        raise KeyCommandRefused(KeyRefusal.WRITE_FAILED) from None
    operator_key.write_new_file(private, pem, 0o600, KeyRefusal.KEY_EXISTS)
    try:
        operator_key.write_new_file(public, raw, 0o644, KeyRefusal.KEY_EXISTS)
    except BaseException:
        private.unlink(missing_ok=True)
        raise
    return private, public


def sign_as_agent(entry: dict[str, Any], store_root: Path) -> dict[str, str]:
    """Sign an approval of the loaded kept ``entry`` with the agent key, and return it only when
    kept_approval.check accepts it as an agent's. The read-only rule is not judged here: it is
    applied at promotion and before every run."""
    private, _ = agent_key_paths()
    try:
        pem = private.read_bytes()
    except FileNotFoundError:
        raise KeyCommandRefused(KeyRefusal.KEY_MISSING) from None
    except OSError:
        raise KeyCommandRefused(KeyRefusal.KEY_UNREADABLE) from None
    try:
        key = load_pem_private_key(pem, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise KeyCommandRefused(KeyRefusal.KEY_UNREADABLE) from None
    if not isinstance(key, Ed25519PrivateKey):
        raise KeyCommandRefused(KeyRefusal.KEY_UNREADABLE)
    trusted = kept_approval.trusted_agent_key_path()
    if trusted is None or not os.path.lexists(trusted):
        raise KeyCommandRefused(KeyRefusal.AGENT_KEY_NOT_TRUSTED)
    approval = operator_key.build_approval(entry, key)
    verdict = kept_approval.check(entry, approval, store_root)
    if verdict == kept_approval.Approved(kept_approval.ApproverKind.AGENT):
        return approval
    if isinstance(verdict, kept_approval.Approved):
        raise KeyCommandRefused(reviewed_approval.RefusalReason.SIGNATURE_INVALID)
    raise KeyCommandRefused(verdict)
