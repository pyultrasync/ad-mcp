"""The one approval check of a kept program, used at promotion and before every reviewed run.

The trusted operator key is read on every check from one fixed place, ``trusted_key_path()``:
``ad-mcp-operator/approval.pub`` under the account's home folder as the password database gives
it. No argument, setting or environment variable, ``HOME`` included, moves it. The file holds the
raw 32-byte Ed25519 public key; the private key never belongs there. A key found in the kept
store or in a kept entry is never read, and a trusted key file that resolves inside the kept
store is refused.

One agent key may also be trusted, at ``trusted_agent_key_path()``: ``non-production-agent.pub``
beside the operator key. Its presence is the operator's opt-in for the non-production test setup;
while it is absent no agent is trusted. An agent approval counts only under the read-only rule of
``decide``.
"""

from __future__ import annotations

import os
import pwd
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from ad_mcp import code_wrap, contract, reviewed_approval

_KEY_PARTS = ("ad-mcp-operator", "approval.pub")
_AGENT_KEY_NAME = "non-production-agent.pub"


class ApprovalRefusal(StrEnum):
    """Refusals decided before reviewed_approval.verify, whose own RefusalReason set is closed."""

    APPROVAL_MISSING = "approval_missing"
    TRUSTED_KEY_UNREADABLE = "trusted_key_unreadable"
    TRUSTED_KEY_IN_STORE = "trusted_key_in_store"
    AGENT_KEY_UNUSABLE = "agent_key_unusable"
    AGENT_KEY_SAME_AS_OPERATOR = "agent_key_same_as_operator"
    AGENT_TOOLS_UNDETERMINED = "agent_approval_tools_undetermined"
    AGENT_TOOL_NOT_READ_ONLY = "agent_approval_tool_not_read_only"


class ApproverKind(StrEnum):
    OPERATOR = "operator"
    AGENT = "agent"


@dataclass(frozen=True)
class Approved:
    """An accepted approval; ``kind`` comes only from which trusted key verified it."""

    kind: ApproverKind


TRUSTED_KEY_REASONS = frozenset(
    {
        ApprovalRefusal.TRUSTED_KEY_UNREADABLE.value,
        ApprovalRefusal.TRUSTED_KEY_IN_STORE.value,
        reviewed_approval.RefusalReason.TRUSTED_KEY_INVALID.value,
    }
)


def _home() -> Path:
    # The seam tests/conftest.py replaces. Not Path.home(), which follows $HOME.
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def trusted_key_path() -> Path | None:
    """The one trusted key location, or None when the account has no password-database entry."""
    try:
        return _home().joinpath(*_KEY_PARTS)
    except KeyError:
        return None


def trusted_agent_key_path() -> Path | None:
    """The one trusted agent key location, beside the operator key; None when that is None."""
    operator = trusted_key_path()
    return None if operator is None else operator.with_name(_AGENT_KEY_NAME)


def _trusted_key(path: Path | None, store_root: Path) -> bytes | ApprovalRefusal:
    if path is None:
        return ApprovalRefusal.TRUSTED_KEY_UNREADABLE
    try:
        resolved = path.resolve(strict=True)
        if store_root.exists() and any(p.samefile(store_root) for p in resolved.parents):
            return ApprovalRefusal.TRUSTED_KEY_IN_STORE
        if not resolved.is_file():
            return ApprovalRefusal.TRUSTED_KEY_UNREADABLE
        return resolved.read_bytes()
    except (OSError, RuntimeError):
        return ApprovalRefusal.TRUSTED_KEY_UNREADABLE


def check(
    entry: dict[str, Any], approval: object, store_root: Path
) -> Approved | ApprovalRefusal | reviewed_approval.RefusalReason:
    """Check ``approval`` against a loaded kept ``entry`` and the trusted keys.

    The code hash is recomputed from the entry's own in-memory code, never taken from a stored
    digest. The operator key is tried first, and its fault refuses every approval. The returned
    kind says only which trusted key verified the signature; ``decide`` adds the read-only rule
    for an agent. Writes nothing and emits no event.
    """
    if approval is None:
        return ApprovalRefusal.APPROVAL_MISSING
    key = _trusted_key(trusted_key_path(), store_root)
    if isinstance(key, ApprovalRefusal):
        return key
    agent_path = trusted_agent_key_path()
    agent: bytes | ApprovalRefusal | None = None
    if agent_path is not None and os.path.lexists(agent_path):
        agent = _trusted_key(agent_path, store_root)
    if agent == key:
        return ApprovalRefusal.AGENT_KEY_SAME_AS_OPERATOR
    expected = {
        "name": entry["name"],
        "version": entry["version"],
        "current_code_sha256": contract.code_sha256(entry["operation"]["code"]),
    }
    verdict = reviewed_approval.verify(approval, **expected, public_key=key)
    if isinstance(verdict, reviewed_approval.Accepted):
        return Approved(ApproverKind.OPERATOR)
    if verdict.reason is not reviewed_approval.RefusalReason.SIGNATURE_INVALID or agent is None:
        return verdict.reason
    if isinstance(agent, ApprovalRefusal) or len(agent) != 32:
        return ApprovalRefusal.AGENT_KEY_UNUSABLE
    verdict = reviewed_approval.verify(approval, **expected, public_key=agent)
    if isinstance(verdict, reviewed_approval.Accepted):
        return Approved(ApproverKind.AGENT)
    return verdict.reason


def decide(
    entry: dict[str, Any], approval: object, store_root: Path, specs: Mapping[str, Any]
) -> Approved | ApprovalRefusal | reviewed_approval.RefusalReason:
    """The one acceptance rule for promotion and for every run of a reviewed kept program.

    An operator approval passes as ``check`` says. An agent approval passes only when the
    operator's config (``specs``, upstream name to external_config.UpstreamSpec) declares every
    tool the code names ``read_only: true``. Only that config is read, never the entry's
    called_tools or an upstream's readOnlyHint; the code-run gate refuses any call outside the
    same derived list.
    """
    verdict = check(entry, approval, store_root)
    if verdict != Approved(ApproverKind.AGENT):
        return verdict
    try:
        tools = code_wrap.derive_tool_names(entry["operation"]["code"])
    except (code_wrap.WrapRefused, RecursionError):
        return ApprovalRefusal.AGENT_TOOLS_UNDETERMINED
    for tool in tools:
        upstream, _, bare = tool.partition("/")
        spec = specs.get(upstream)
        if spec is None or spec.read_only_overrides.get(bare) is not True:
            return ApprovalRefusal.AGENT_TOOL_NOT_READ_ONLY
    return verdict
