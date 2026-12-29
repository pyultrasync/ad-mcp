"""The store lookup that leaves out an operation whose invented-tool dependency has drifted.

A dependency on an invented (in-process) tool has drifted when ``catalog.build_catalog()``
no longer holds the tool or holds it under another schema hash.
With an ``upstreams`` callable given, each dependency on a configured upstream is first judged
by ``discovered_admission.admit_operation_dependencies``, the rule ``ad-mcp run-operation``
applies, and a refused operation is left out with that rule's typed reason. This module opens
no connection itself (the callable lists), reads no setting or environment variable and writes
nothing. With no callable, upstream dependencies are not judged. A callable that raises
``UpstreamUnreachable`` for an upstream excludes only the operations naming it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ad_mcp import catalog, store

if TYPE_CHECKING:
    from ad_mcp.account_scope import BindingRefusal
    from ad_mcp.discovered_admission import DiscoveredRefusal
    from ad_mcp.external_admission import AdmissionReason
    from ad_mcp.external_config import ConfigErrorReason
    from ad_mcp.promotion import UpstreamListing
    from ad_mcp.upstream_word_search import UpstreamFailure, UpstreamFailureReason


class DriftReason(str, Enum):
    """Why a dependency drifted; each value equals ``contract.validate``'s code for it."""

    TOOL_MISSING = "DEPENDENCY_UNKNOWN"
    HASH_CHANGED = "DEPENDENCY_HASH_MISMATCH"


class UpstreamUnreachable(Exception):
    """Raised by an ``upstreams`` callable when a needed upstream gives no listing; ``lookup``
    leaves out only the operations naming it and reports ``failure`` once in ``unreachable``."""

    def __init__(self, failure: UpstreamFailure) -> None:
        super().__init__(f"{failure.reason.value}: {failure.upstream}")
        self.failure = failure


@dataclass(frozen=True)
class Excluded:
    """One operation left out of a lookup, with its first drifted dependency.

    An upstream exclusion carries the run rule's reason.
    """

    name: str
    version: str
    tool: str
    reason: (
        DriftReason
        | DiscoveredRefusal
        | AdmissionReason
        | BindingRefusal
        | ConfigErrorReason
        | UpstreamFailureReason
    )


@dataclass(frozen=True)
class LookupResult:
    """What one lookup offers, could not read, left out, and could not reach."""

    entries: list[dict[str, str]]
    problems: list[store.BadStoreFile]
    excluded: list[Excluded]
    unreachable: list[UpstreamFailure] = field(default_factory=list)


def drift(
    operation: Mapping[str, Any], tool_catalog: Mapping[str, catalog.CatalogEntry]
) -> tuple[str, DriftReason] | None:
    """Return the first drifted invented-tool dependency as (tool, reason), else None."""
    dependencies = operation.get("dependencies")
    if type(dependencies) is not list:
        return None
    for dependency in dependencies:
        if type(dependency) is not dict:
            continue
        tool = dependency.get("tool")
        declared = dependency.get("schema_sha256")
        if type(tool) is not str or type(declared) is not str:
            continue
        server, sep, _ = tool.partition("/")
        if sep != "/" or server not in catalog.SERVER_MODULES:
            continue
        entry = tool_catalog.get(tool)
        if entry is None:
            return (tool, DriftReason.TOOL_MISSING)
        if entry.schema_sha256 != declared:
            return (tool, DriftReason.HASH_CHANGED)
    return None


def upstream_drift(
    operation: Mapping[str, Any], upstreams: Callable[[dict[str, Any]], UpstreamListing]
) -> tuple[str, DiscoveredRefusal | AdmissionReason | BindingRefusal | ConfigErrorReason] | None:
    """The run rule over the operation's configured-upstream dependencies: (tool, reason) for
    the first refusal, else None."""
    # Function-level: an unconfigured lookup loads neither module.
    from ad_mcp import discovered_admission
    from ad_mcp.external_config import ConfigError

    try:
        listing = upstreams(dict(operation))
    except ConfigError as exc:
        return (exc.field, exc.reason)
    judged = discovered_admission.admit_operation_dependencies(
        operation, listing.listed, listing.recorded_pins, listing.read_only_overrides
    )
    if isinstance(judged, discovered_admission.DependencyRefusal):
        return (judged.tool, judged.reason)
    return None


def lookup(
    root: Path,
    session_id: str,
    *,
    name: str | None = None,
    word: str | None = None,
    tool_catalog: Mapping[str, catalog.CatalogEntry] | None = None,
    upstreams: Callable[[dict[str, Any]], UpstreamListing] | None = None,
) -> LookupResult:
    """``store.scan``, leaving out every operation that ``drift`` reports.

    ``excluded`` holds one item per left-out operation, sorted by (name, version).
    ``store.InvalidSearchFilter`` propagates from ``scan`` unchanged.
    ``upstreams``, when given, is called once per narrowed, visible operation, before the
    invented-tool check, matching run-operation's order (admission before contract.validate).
    An UpstreamUnreachable from ``upstreams`` leaves out only that operation, with the failure's
    reason and the upstream as tool; each such upstream appears once in ``unreachable``, sorted
    by name.
    """
    current = catalog.build_catalog() if tool_catalog is None else tool_catalog
    excluded: list[Excluded] = []
    unreachable: dict[str, UpstreamFailure] = {}

    def keep(operation: dict[str, Any]) -> bool:
        try:
            found = upstream_drift(operation, upstreams) if upstreams is not None else None
        except UpstreamUnreachable as exc:
            unreachable.setdefault(exc.failure.upstream, exc.failure)
            found = (exc.failure.upstream, exc.failure.reason)
        if found is None:
            found = drift(operation, current)
        if found is None:
            return True
        tool, reason = found
        excluded.append(Excluded(operation["name"], operation["version"], tool, reason))
        return False

    entries, problems = store.scan(root, session_id, name=name, word=word, keep=keep)
    return LookupResult(
        entries,
        problems,
        sorted(excluded, key=lambda e: (e.name, e.version)),
        [unreachable[k] for k in sorted(unreachable)],
    )
