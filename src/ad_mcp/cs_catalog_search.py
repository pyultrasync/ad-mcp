"""Model-free word search over the customer_service catalog.

``search`` ranks the catalog keys in a caller's allow list by exact lower-case word overlap
with a query (a bare-name word weighs ``NAME_WEIGHT``, a description word ``SUMMARY_WEIGHT``),
ties broken by key, and returns the matches up to a count cap and a ``compact_bytes`` size
cap. An invalid input is refused with a typed ``SearchRefusal`` and a recorded ``refusal``
event, never answered with an empty result. ``ledger_section`` runs it once per task for the
context ledger. It reads no environment, no settings, and calls no model or network.
Every ``search`` call returns exactly one typed ``SearchEvent`` (arm, task, status, count,
bytes, refusal) on its outcome; ``search_columns`` turns them into the comparison report's
searches and search_bytes.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ad_mcp import catalog, cs_catalog_padding, record
from ad_mcp.cs_context_ledger import compact_bytes
from ad_mcp.customer_service_tools import SERVER_NAME

DEFAULT_MAX_RESULTS = 8
DEFAULT_MAX_BYTES = 8192
SIZE_MEASURE = "compact_bytes"
ALLOW_LIST_LABEL = "customer_service_catalog"
SESSION_ID = "cs-catalog-search"
_CALLER = "local"
_PROVENANCE_REF = "catalog_search"
NAME_WEIGHT = 2
SUMMARY_WEIGHT = 1
_WORD = re.compile(r"[a-z0-9]+")
STOP_WORDS = frozenset(
    {
        "a", "an", "and", "are", "be", "can", "could", "d", "did", "do", "does", "for",
        "how", "i", "in", "is", "it", "m", "me", "my", "of", "on", "or", "s", "the", "to",
        "was", "what", "which", "with", "you", "your",
    }
)


class SearchRefusal(str, Enum):
    QUERY_EMPTY = "search_query_empty"
    ALLOW_LIST_EMPTY = "search_allow_list_empty"
    ALLOW_LIST_UNKNOWN = "search_allow_list_unknown_tool"
    MAX_RESULTS_INVALID = "search_max_results_invalid"
    MAX_BYTES_INVALID = "search_max_bytes_invalid"


LEDGER_ARM = "context_ledger"


class SearchStatus(str, Enum):
    SEARCHED = "searched"
    REFUSED = "refused"


@dataclass(frozen=True)
class SearchEvent:
    """One catalog search, emitted exactly once per ``search`` call, refused calls included.
    ``result_bytes`` is the size of what the search returned to the caller: the UTF-8 length of
    the compact, key-sorted JSON of the returned match list (``compact_bytes``), so 2 for zero
    matches ("[]"), and 0 for a refused search, which returns no payload."""

    arm: str
    task_id: str
    status: SearchStatus
    result_count: int
    result_bytes: int
    refusal: SearchRefusal | None


@dataclass(frozen=True)
class CatalogSearchResult:
    matches: tuple[dict, ...]
    result_bytes: int
    truncated: bool
    event: SearchEvent


@dataclass(frozen=True)
class CatalogSearchRefusal:
    reason: SearchRefusal
    event: SearchEvent


def words(text: str) -> frozenset[str]:
    """The lower-case ``[a-z0-9]+`` words of ``text``, minus ``STOP_WORDS``."""
    return frozenset(_WORD.findall(text.lower())) - STOP_WORDS


def customer_service_keys() -> list[str]:
    """Every customer_service catalog key, sorted."""
    return sorted(
        key for key in catalog.build_catalog() if key.split("/", 1)[0] == SERVER_NAME
    )


def _record_refusal(record_path: Path, task_id: str, reason: SearchRefusal) -> None:
    record.append(
        record_path,
        record.make_event(
            kind="refusal",
            session_id=SESSION_ID,
            task_id=task_id,
            caller=_CALLER,
            provenance_ref=_PROVENANCE_REF,
            outcome="refused",
            error_type=reason.value,
            detail={"search": "catalog_word_search"},
        ),
    )


def _valid_cap(value: object) -> bool:
    return type(value) is int and value >= 1


def _refusal(
    query: str, allow_list: Sequence[str], max_results: int, max_bytes: int, known: set[str]
) -> SearchRefusal | None:
    if not _valid_cap(max_results):
        return SearchRefusal.MAX_RESULTS_INVALID
    if not _valid_cap(max_bytes):
        return SearchRefusal.MAX_BYTES_INVALID
    if len(allow_list) == 0:
        return SearchRefusal.ALLOW_LIST_EMPTY
    if any(key not in known for key in allow_list):
        return SearchRefusal.ALLOW_LIST_UNKNOWN
    if not words(query):
        return SearchRefusal.QUERY_EMPTY
    return None


def search(
    query: str,
    allow_list: Sequence[str],
    *,
    arm: str,
    record_path: Path,
    task_id: str,
    max_results: int = DEFAULT_MAX_RESULTS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    catalog_entries: Mapping[str, catalog.CatalogEntry] | None = None,
) -> CatalogSearchResult | CatalogSearchRefusal:
    """Rank the allow-listed tools by word overlap with ``query``, within both caps.

    ``catalog_entries`` (None: today's catalog) is the catalog the allow list is checked
    against and effect classes are read from; cs_catalog_padding distractors in it are
    searchable like any tool."""
    built = catalog.build_catalog() if catalog_entries is None else catalog_entries
    known = {
        key
        for key in built
        if key.split("/", 1)[0] in (SERVER_NAME, cs_catalog_padding.SERVER_NAME)
    }
    reason = _refusal(query, allow_list, max_results, max_bytes, known)
    if reason is not None:
        _record_refusal(record_path, task_id, reason)
        return CatalogSearchRefusal(
            reason, SearchEvent(arm, task_id, SearchStatus.REFUSED, 0, 0, reason)
        )
    query_words = words(query)
    ranked: list[tuple[int, str, dict]] = []
    for key in sorted(set(allow_list)):
        definition = catalog.tool_definition(key)
        name_tokens = set(key.split("/", 1)[1].split("_"))
        summary_tokens = set(_WORD.findall(definition["description"].lower()))
        score = sum(
            NAME_WEIGHT * (w in name_tokens) + SUMMARY_WEIGHT * (w in summary_tokens)
            for w in query_words
        )
        if score > 0:
            match = {
                "name": key,
                "summary": definition["description"],
                "effect_class": built[key].effect_class,
                "input_schema": definition["inputSchema"],
            }
            ranked.append((-score, key, match))
    ranked.sort(key=lambda item: (item[0], item[1]))
    selected: list[dict] = []
    for _, _, match in ranked:
        if len(selected) == max_results or compact_bytes(selected + [match]) > max_bytes:
            break
        selected.append(match)
    result_bytes = compact_bytes(selected)
    return CatalogSearchResult(
        tuple(selected),
        result_bytes,
        len(selected) < len(ranked),
        SearchEvent(arm, task_id, SearchStatus.SEARCHED, len(selected), result_bytes, None),
    )


def search_columns(events: Iterable[SearchEvent], *, arm: str, task_id: str) -> dict[str, int]:
    """The report's ``searches`` and ``search_bytes`` for one (arm, task), read only from typed
    SearchEvents: the count of events with exactly that arm and task id, refused ones included,
    and the sum of their result_bytes."""
    mine = [e for e in events if e.arm == arm and e.task_id == task_id]
    return {"searches": len(mine), "search_bytes": sum(e.result_bytes for e in mine)}


def ledger_section(tasks: list[dict], record_path: Path) -> dict:
    """One search row per task, in file order, over the full customer_service catalog."""
    allow = customer_service_keys()
    rows: list[dict] = []
    for task in tasks:
        query = " ".join(task["simulated_user"])
        reference = sorted({step["tool"] for step in task["reference_sequence"]})
        outcome = search(
            query, allow, arm=LEDGER_ARM, record_path=record_path, task_id=task["id"]
        )
        if isinstance(outcome, CatalogSearchRefusal):
            rows.append(
                {
                    "task": task["id"],
                    "status": "refused",
                    "refusal": outcome.reason.value,
                    "reference_tools": reference,
                    "all_reference_tools_found": None,
                    "missed_reference_tools": None,
                    "result_count": None,
                    "result_bytes": None,
                }
            )
            continue
        found = {match["name"] for match in outcome.matches}
        missed = [tool for tool in reference if tool not in found]
        rows.append(
            {
                "task": task["id"],
                "status": "searched",
                "refusal": None,
                "reference_tools": reference,
                "all_reference_tools_found": not missed,
                "missed_reference_tools": missed,
                "result_count": len(outcome.matches),
                "result_bytes": outcome.result_bytes,
            }
        )
    return {
        "allow_list": ALLOW_LIST_LABEL,
        "allow_list_size": len(allow),
        "max_results": DEFAULT_MAX_RESULTS,
        "max_bytes": DEFAULT_MAX_BYTES,
        "size_measure": SIZE_MEASURE,
        "tasks": rows,
        "all_found_tasks": sum(1 for row in rows if row["all_reference_tools_found"] is True),
        "refused_tasks": sum(1 for row in rows if row["status"] == "refused"),
    }
