"""In-session reuse of a cleanly completed operation for a repeated stated need.

The cache lives in process memory only: one `SessionReuseCache` instance per session,
created by the caller and dropped with it. This module does no I/O, reads no environment
and holds no model client.

The need key is the exact stated need text (`--need NEED`), compared by exact `str`
equality with no normalisation: no stripping, no case folding, no fuzzy match.

A tool pin is `catalog.CatalogEntry.schema_sha256`, passed in by the caller as a mapping
`server/tool -> schema_sha256`. The recorded tools are the operation's `dependencies`
tools (the run's capability, which bounds every tool the run can call). A tool with no
current pin (anything outside the invented catalog, for example an upstream tool) makes
an entry unstorable and unofferable.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ReuseEntry:
    """One kept operation for one need, with the pins of its recorded tools."""

    need: str
    operation: dict[str, Any]
    pins: dict[str, str]


class SessionReuseCache:
    """At most one kept operation per exact need text, for one session."""

    def __init__(self) -> None:
        self._entries: dict[str, ReuseEntry] = {}

    def store(
        self, need: str, operation: Mapping[str, Any], current_pins: Mapping[str, str]
    ) -> bool:
        """Keep `operation` for `need`; return False and keep nothing if unstorable."""
        if type(need) is not str:
            return False
        dependencies = operation.get("dependencies")
        if not isinstance(dependencies, list):
            return False
        tools: list[str] = []
        for item in dependencies:
            if not isinstance(item, dict):
                return False
            tool = item.get("tool")
            if type(tool) is not str or tool not in current_pins:
                return False
            tools.append(tool)
        self._entries[need] = ReuseEntry(
            need,
            copy.deepcopy(dict(operation)),
            {tool: current_pins[tool] for tool in tools},
        )
        return True

    def lookup(self, need: str, current_pins: Mapping[str, str]) -> ReuseEntry | None:
        """Return a copy of the entry for `need` if every recorded pin is unchanged."""
        entry = self._entries.get(need) if type(need) is str else None
        if entry is None:
            return None
        for tool, pin in entry.pins.items():
            if tool not in current_pins or current_pins[tool] != pin:
                return None
        return ReuseEntry(entry.need, copy.deepcopy(entry.operation), dict(entry.pins))
