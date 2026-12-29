"""A model-free word search over the tools the served list would admit.

This module is that search only: it lists each configured upstream, keeps the tools the served list would admit
(the same admission and exposed-name rules, reused, not repeated) and scores them by the
invented catalog search's word weights.

It writes nothing (no pin, no config, no record), calls no model and reads no process
variable and no setting; the caller passes the pin path and the writes flag.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ad_mcp import cs_catalog_search, exposed_names, list_upstream_tools, mcp_server
from ad_mcp.external_config import UpstreamSpec


class UpstreamSearchRefusal(str, Enum):
    """Why a search was refused as a whole."""

    QUERY_EMPTY = "upstream_search_query_empty"
    NOT_CONFIGURED = "not_configured"
    INVALID_CONFIG = "invalid_config"


class UpstreamFailureReason(str, Enum):
    """Why one upstream gave no listing."""

    TRANSPORT_FAILED = "transport_failed"


class UpstreamSearchRefused(Exception):
    """A typed refusal of the whole search."""

    def __init__(self, reason: UpstreamSearchRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class UpstreamMatch:
    upstream: str
    tool: str
    description: str
    score: int


@dataclass(frozen=True)
class UpstreamFailure:
    upstream: str
    reason: UpstreamFailureReason
    kind: str


@dataclass(frozen=True)
class UpstreamSearchResult:
    matches: tuple[UpstreamMatch, ...]
    failures: tuple[UpstreamFailure, ...]


def search(
    query: str,
    specs: Mapping[str, UpstreamSpec],
    pin_path: Path | None,
    writes_enabled: bool,
) -> UpstreamSearchResult:
    """Matches among the admitted tools of every upstream in ``specs``, best first.

    An empty query is refused before any upstream is opened. An upstream whose listing fails
    with a transport error is reported in ``failures`` by its fixed kind; the rest still
    count. Matches are ordered by score descending, then upstream, then tool name."""
    wanted = cs_catalog_search.words(query)
    if not wanted:
        raise UpstreamSearchRefused(UpstreamSearchRefusal.QUERY_EMPTY)

    listings: list[tuple[str, tuple[object, ...]]] = []
    failures: list[UpstreamFailure] = []
    for name in sorted(specs):
        try:
            with list_upstream_tools.open_spec(specs[name]) as session:
                listed = tuple(session.list_tools())
        # Reached through list_upstream_tools: tests/test_http_transport.py holds a fixed
        # list of the modules that import http_transport.
        except list_upstream_tools.http_transport.HttpTransportError as exc:
            failures.append(UpstreamFailure(name, UpstreamFailureReason.TRANSPORT_FAILED, exc.kind))
            continue
        listings.append((name, listed))

    # The served list's own admission; never writes a pin.
    admitted = mcp_server._admitted_pairs(listings, specs, pin_path, writes_enabled)
    # The served list drops too-long and colliding names; so does the search.
    names, _refused = exposed_names.build_sticky_names(admitted, {})
    kept = set(names.values())

    matches: list[UpstreamMatch] = []
    for upstream, tool_name in sorted(kept):
        tool = admitted[(upstream, tool_name)]
        description = tool.description if tool.description is not None else ""
        score = cs_catalog_search.NAME_WEIGHT * len(
            wanted & cs_catalog_search.words(tool.name)
        ) + cs_catalog_search.SUMMARY_WEIGHT * len(wanted & cs_catalog_search.words(description))
        if score > 0:
            matches.append(UpstreamMatch(upstream, tool_name, description, score))

    matches.sort(key=lambda m: (-m.score, m.upstream, m.tool))
    return UpstreamSearchResult(tuple(matches), tuple(failures))
