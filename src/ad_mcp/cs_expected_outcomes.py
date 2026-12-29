"""Declared expected outcomes of the customer-service comparison, per task and arm.

The registry is keyed by ``(task id, CompareArm value)``. Each entry gives the report
entry's exact ``status`` and ``refusal`` that the dry-run stand-in's reference replay
reaches on that arm, plus a human-readable reason. ``ad-mcp check-cs-arm-matrix`` fails on
an unmarked non-passing pair and on a stale entry; each entry has a ``MarkingKind``;
``ad-mcp cs-compare`` never sends an ARM_LEVEL pair to a model and sends a STAND_IN_ONLY
pair to it as unmarked; the matrix check judges both kinds alike. No prompt-building path
imports this module. Held-out tasks have
no entry. Nothing here reads a setting.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

EXPECTED_REFUSAL_STATUS = "expected_refusal"


class MarkingKind(str, Enum):
    """ARM_LEVEL: no model could pass the pair on this arm (the arm, the guard or the task).
    STAND_IN_ONLY: true only of the dry-run stand-in's reference replay."""

    ARM_LEVEL = "arm_level"
    STAND_IN_ONLY = "stand_in_only"


@dataclass(frozen=True)
class ExpectedOutcome:
    """One declared outcome: the report entry's status and refusal, why, and its kind."""

    status: str
    refusal: str | None
    reason: str
    kind: MarkingKind


_DIRECT_AGGREGATE = (
    "the aggregate task reads a multi-account list, and the account-bound gateway withholds a "
    "response holding other accounts' rows: the account-binding guard working as designed"
)
_DIRECT_FILTERABLE = (
    "the filterable task reads a multi-account list, which is withheld whole, not filtered "
    "(gateway.pep_response_attribution): the guard working as designed"
)
_BESIDE = (
    "chains-beside keeps direct tools on the direct arm's Gateway.call path and the task's "
    "intent has no chain, so the multi-account list is withheld as on the direct arm"
)
_CODE = (
    "the code arm runs bound with data_flow_check=False, so the multi-account list is "
    "withheld and both code runs fail response_withheld; report status failed, refusal null"
)
_NO_CHAIN = (
    "the task's intent has no chain in examples/chains/index.json; reported "
    "no_chain_for_label before any model call"
)

_PLUS_SEARCH = (
    "chains-plus-search reaches a raw tool through search on the direct arm's bound "
    "Gateway.call path and the task's intent has no chain, so the multi-account list is "
    "withheld as on the direct arm"
)

_SEARCH_ONLY = (
    "the search-only arm runs its code through the code arm's bound submitted-code path with "
    "data_flow_check=False, so the multi-account list is withheld and both code runs fail "
    "response_withheld; report status failed, refusal null"
)

_DIRECT_AGGREGATE_IDS = ("cs-dev-14", "cs-dev-15", "cs-dev-16", "cs-dev-17")
_DIRECT_FILTERABLE_IDS = ("cs-dev-18", "cs-dev-19")
_WITHHELD_IDS = ("cs-dev-14", "cs-dev-15", "cs-dev-16", "cs-dev-17", "cs-dev-18", "cs-dev-19")
_NO_CHAIN_IDS = (
    "cs-dev-01",
    "cs-dev-02",
    "cs-dev-03",
    "cs-dev-04",
    "cs-dev-06",
    "cs-dev-08",
    "cs-dev-10",
    "cs-dev-11",
    "cs-dev-12",
    "cs-dev-13",
    "cs-dev-18",
    "cs-dev-19",
    "cs-dev-20",
    "cs-dev-21",
    "cs-dev-22",
    "cs-dev-23",
    "cs-dev-24",
    "cs-dev-25",
    "cs-dev-26",
    "cs-dev-27",
    "cs-dev-28",
    "cs-dev-29",
    "cs-dev-30",
)

EXPECTED_OUTCOMES: dict[tuple[str, str], ExpectedOutcome] = {
    **{
        (task, "direct"): ExpectedOutcome(
            "refused", "response_withheld", _DIRECT_AGGREGATE, MarkingKind.ARM_LEVEL
        )
        for task in _DIRECT_AGGREGATE_IDS
    },
    **{
        (task, "direct"): ExpectedOutcome(
            "refused", "response_withheld", _DIRECT_FILTERABLE, MarkingKind.ARM_LEVEL
        )
        for task in _DIRECT_FILTERABLE_IDS
    },
    **{
        (task, "chains-beside"): ExpectedOutcome(
            "refused", "response_withheld", _BESIDE, MarkingKind.ARM_LEVEL
        )
        for task in _DIRECT_FILTERABLE_IDS
    },
    **{
        (task, "code"): ExpectedOutcome("failed", None, _CODE, MarkingKind.ARM_LEVEL)
        for task in _WITHHELD_IDS
    },
    **{
        (task, "search-only"): ExpectedOutcome(
            "failed", None, _SEARCH_ONLY, MarkingKind.ARM_LEVEL
        )
        for task in _WITHHELD_IDS
    },
    **{
        (task, "chains-only"): ExpectedOutcome(
            "no_chain_for_label", None, _NO_CHAIN, MarkingKind.ARM_LEVEL
        )
        for task in _NO_CHAIN_IDS
    },
    **{
        (task, "chains-plus-search"): ExpectedOutcome(
            "refused", "response_withheld", _PLUS_SEARCH, MarkingKind.ARM_LEVEL
        )
        for task in _DIRECT_FILTERABLE_IDS
    },
}
