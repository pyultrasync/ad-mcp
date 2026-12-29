"""Maps admitted (server, tool) pairs to client-visible names '<server>__<tool>'.

Refuses a name longer than 64 UTF-8 bytes (equals 64 characters for ASCII; a non-ASCII name is
measured in bytes so no client that limits bytes rejects it) and two pairs with the same name.
Never renames or truncates."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import Enum

SEPARATOR = "__"
MAX_NAME_BYTES = 64


class ExposedNameReason(str, Enum):
    NAME_TOO_LONG = "name_too_long"
    NAME_COLLISION = "name_collision"


class ExposedNameError(Exception):
    """A refused exposed name, with its typed reason and the (server, tool) pairs behind it."""

    def __init__(
        self, reason: ExposedNameReason, name: str, sources: tuple[tuple[str, str], ...]
    ) -> None:
        super().__init__(f"{reason.value}: {name}")
        self.reason = reason
        self.name = name
        self.sources = sources


def exposed_name(server: str, tool: str) -> str:
    """The client-visible name of one server's tool."""
    return f"{server}{SEPARATOR}{tool}"


def build_exposed_names(pairs: Iterable[tuple[str, str]]) -> dict[str, tuple[str, str]]:
    """Exposed name to (server, tool), over the pairs in sorted order. Raises ExposedNameError
    at the first name that is too long or already taken."""
    mapping: dict[str, tuple[str, str]] = {}
    for server, tool in sorted(pairs):
        name = exposed_name(server, tool)
        if len(name.encode("utf-8")) > MAX_NAME_BYTES:
            raise ExposedNameError(ExposedNameReason.NAME_TOO_LONG, name, ((server, tool),))
        if name in mapping:
            raise ExposedNameError(
                ExposedNameReason.NAME_COLLISION, name, (mapping[name], (server, tool))
            )
        mapping[name] = (server, tool)
    return mapping


def build_sticky_names(
    pairs: Iterable[tuple[str, str]], bound: Mapping[str, tuple[str, str]]
) -> tuple[dict[str, tuple[str, str]], tuple[ExposedNameError, ...]]:
    """Exposed name to (server, tool) after start-up, plus the refused names; never raises.

    A name over MAX_NAME_BYTES is left out (NAME_TOO_LONG, sources ((server, tool),)). A name in
    ``bound`` keeps only its bound pair and every other pair under it is left out
    (NAME_COLLISION, sources (bound pair, *others)). An unbound name shared by two or more pairs
    leaves all of them out (NAME_COLLISION, sources = those pairs sorted). Refusals come in the
    order found: too-long names in pair order, then collisions in name order. Never renames or
    truncates."""
    refusals: list[ExposedNameError] = []
    groups: dict[str, list[tuple[str, str]]] = {}
    for server, tool in sorted(pairs):
        name = exposed_name(server, tool)
        if len(name.encode("utf-8")) > MAX_NAME_BYTES:
            refusals.append(
                ExposedNameError(ExposedNameReason.NAME_TOO_LONG, name, ((server, tool),))
            )
            continue
        groups.setdefault(name, []).append((server, tool))
    mapping: dict[str, tuple[str, str]] = {}
    for name in sorted(groups):
        sources = groups[name]
        owner = bound.get(name)
        if owner is not None:
            if owner in sources:
                mapping[name] = owner
            others = tuple(s for s in sources if s != owner)
            if others:
                refusals.append(
                    ExposedNameError(ExposedNameReason.NAME_COLLISION, name, (owner, *others))
                )
        elif len(sources) == 1:
            mapping[name] = sources[0]
        else:
            refusals.append(
                ExposedNameError(ExposedNameReason.NAME_COLLISION, name, tuple(sources))
            )
    return mapping, tuple(refusals)
