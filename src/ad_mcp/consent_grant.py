"""Single-use consent grants for the gateway's non-read-only tool calls.

A grant is issued only by the run starter, through ``Gateway.issue_consent_grant`` on the
Gateway object it holds. Nothing operation code receives can reach one: the executor is
handed only the gateway's call, never the Gateway, and no tool argument, tool result,
setting or environment value issues, names or spends a grant. Grants live in memory per
Gateway and are never persisted.

A grant matches one call exactly: the same tool and the same top-level arguments apart from
the ``idempotency_key`` argument, compared as canonical JSON so 1, 1.0 and True never match
each other.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

IDEMPOTENCY_KEY_ARGUMENT = "idempotency_key"


class ConsentRefusal(str, Enum):
    """Why a non-read-only call had no usable grant; the value is the refusal's error_type."""

    GRANT_MISSING = "consent_grant_missing"
    GRANT_MISMATCH = "consent_grant_mismatch"
    GRANT_SPENT = "consent_grant_spent"
    GRANT_EXPIRED = "consent_grant_expired"


@dataclass
class _Grant:
    grant_id: str
    tool: str
    args_key: str
    expires_at: float
    spent: bool = False


def _args_key(args: Mapping[str, Any]) -> str:
    """Canonical JSON of the top-level args minus exactly the idempotency key."""
    return json.dumps(
        {k: v for k, v in args.items() if k != IDEMPOTENCY_KEY_ARGUMENT},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


@dataclass(frozen=True)
class GrantDecision:
    """A live matching grant's id, or the typed refusal; exactly one is set."""

    grant_id: str | None
    refusal: ConsentRefusal | None


class GrantBook:
    """The grants one Gateway has issued, in issue order."""

    def __init__(self) -> None:
        self._grants: list[_Grant] = []

    def issue(self, tool: str, args: Mapping[str, Any], expires_at: float) -> str:
        """Record one grant for this tool and these args; return its id."""
        if not isinstance(tool, str) or not tool or not isinstance(args, Mapping):
            raise ValueError("tool must be a non-empty string and args a mapping")
        try:
            key = _args_key(args)
        except (TypeError, ValueError) as error:
            raise ValueError("args must be JSON-serialisable") from error
        grant_id = str(uuid.uuid4())
        self._grants.append(_Grant(grant_id, tool, key, expires_at))
        return grant_id

    def decide(self, tool: str, args: Mapping[str, Any], now: float) -> GrantDecision:
        """Live match, else expired, else spent, else mismatch (any grant issued), else missing."""
        try:
            key = _args_key(args)
        except (TypeError, ValueError):
            key = None
        matching = [g for g in self._grants if g.tool == tool and g.args_key == key]
        for grant in matching:
            if not grant.spent and now <= grant.expires_at:
                return GrantDecision(grant.grant_id, None)
        if any(not g.spent for g in matching):
            return GrantDecision(None, ConsentRefusal.GRANT_EXPIRED)
        if matching:
            return GrantDecision(None, ConsentRefusal.GRANT_SPENT)
        if self._grants:
            return GrantDecision(None, ConsentRefusal.GRANT_MISMATCH)
        return GrantDecision(None, ConsentRefusal.GRANT_MISSING)

    def spend(self, grant_id: str) -> None:
        """Mark the grant with exactly this id spent."""
        for grant in self._grants:
            if grant.grant_id == grant_id:
                grant.spent = True
