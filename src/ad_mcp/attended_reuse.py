"""Per-invocation in-memory reuse of an attended need's clean code.

The key is the exact need str, with no normalisation: no stripping, no case folding and no
fuzzy match. For each derived tool the snapshot kept is its recorded pin (a dict) and its
upstream's recorded identity (a str, or None when none is recorded).

A lookup hits only when, for every derived tool, the upstream's recorded identity, the tool's
recorded pin and the tool's current listing all still equal the snapshot. Misses are checked
in a fixed order (identity, pin, listing) over the derived tools sorted by name, and the
first one found is returned as a typed ``MissReason``.

This module does no I/O and reads no setting; the cache lives only in memory for the one
invocation that holds it.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ad_mcp import tool_pins


class MissReason(str, Enum):
    NOT_RECORDED = "not_recorded"
    IDENTITY_CHANGED = "identity_changed"
    PIN_REWRITTEN = "pin_rewritten"
    LISTING_DRIFTED = "listing_drifted"


@dataclass(frozen=True)
class ReuseEntry:
    need: str
    code: str
    derived: tuple[str, ...]
    pins: dict[str, dict[str, str]]
    identities: dict[str, str | None]


@dataclass(frozen=True)
class Lookup:
    code: str | None
    derived: tuple[str, ...]
    miss: MissReason | None


class AttendedReuseCache:
    """Clean code kept per exact need text, for one invocation only."""

    def __init__(self) -> None:
        self._entries: dict[str, ReuseEntry] = {}

    def record(
        self,
        need: Any,
        code: Any,
        derived: Any,
        recorded_pins: Mapping[str, Mapping[str, Any]],
        identities: Mapping[str, str | None],
    ) -> bool:
        """Keep ``code`` for ``need`` with a snapshot of each derived tool; False keeps nothing."""
        if type(need) is not str or type(code) is not str:
            return False
        pins: dict[str, dict[str, str]] = {}
        kept: dict[str, str | None] = {}
        for tool in derived:
            upstream, _, bare = tool.partition("/")
            pin = recorded_pins.get(upstream, {}).get(bare)
            if type(pin) is not dict or upstream not in identities:
                return False
            pins[tool] = copy.deepcopy(pin)
            kept[upstream] = identities[upstream]
        self._entries[need] = ReuseEntry(need, code, tuple(derived), pins, kept)
        return True

    def derived_of(self, need: Any) -> tuple[str, ...]:
        """The derived tools kept for ``need``, or () when none is kept."""
        if type(need) is str and need in self._entries:
            return self._entries[need].derived
        return ()

    def lookup(
        self,
        need: Any,
        listed: Mapping[str, Mapping[str, Any]],
        recorded_pins: Mapping[str, Mapping[str, Any]],
        identities: Mapping[str, str | None],
    ) -> Lookup:
        """The kept code for ``need`` if every snapshot still holds, else the first miss."""
        if type(need) is not str or need not in self._entries:
            return Lookup(None, (), MissReason.NOT_RECORDED)
        entry = self._entries[need]
        for tool in sorted(entry.derived):
            upstream, _, bare = tool.partition("/")
            if upstream not in identities or identities.get(upstream) != entry.identities[upstream]:
                return Lookup(None, (), MissReason.IDENTITY_CHANGED)
            pin = entry.pins[tool]
            if recorded_pins.get(upstream, {}).get(bare) != pin:
                return Lookup(None, (), MissReason.PIN_REWRITTEN)
            found = listed.get(upstream, {}).get(bare)
            if (
                found is None
                or any(
                    pin.get(part) != digest for part, digest in tool_pins.fingerprint(found).items()
                )
                or pin.get(tool_pins.DESCRIPTION) != tool_pins.description_digest(found)
            ):
                return Lookup(None, (), MissReason.LISTING_DRIFTED)
        return Lookup(entry.code, entry.derived, None)
