"""The model-free arm-matrix check of the customer-service comparison.

Runs every task of a task file on every ``CompareArm`` through ``cs_compare.run_compare``
(the arms' own construction path, not a re-implementation) with the dry-run stand-in, into a
temporary directory outside the repository, without ``expected_outcomes``, and judges each
(task, arm) pair against ``cs_expected_outcomes.EXPECTED_OUTCOMES``. On chains-only,
chains-beside and chains-plus-search a task whose intent has a chain is driven by a scripted chain call
(``chain_calls``) instead of the reference replay. Settings are read only to refuse up
front; nothing here sets a setting. ``run_search_sizes`` runs the search-only arm at each of
CATALOG_SIZES (today's and cs_catalog_padding's larger catalog) and reports searches and
search_bytes per size.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ad_mcp import (
    cs_catalog_padding,
    cs_chain_arm,
    cs_compare,
    cs_expected_outcomes,
    cs_standin,
    cs_task_replay,
    settings,
)

CHAINS_PATH = Path(__file__).resolve().parents[2] / "examples" / "chains" / "index.json"
_REQUIRED = (("writes_enabled", "AD_MCP_WRITES_ENABLED"), *cs_chain_arm.REQUIRED_SETTINGS)
_CAP = 1_000_000  # a code constant, not a setting
_CHAIN_ARMS = (
    cs_compare.CompareArm.CHAINS_ONLY,
    cs_compare.CompareArm.CHAINS_BESIDE,
    cs_compare.CompareArm.CHAINS_PLUS_SEARCH,
)
# Today's and the larger; code values, no setting.
CATALOG_SIZES: tuple[int, int] = (
    cs_catalog_padding.default_read_count(),
    cs_catalog_padding.larger_catalog_size(),
)


class MatrixRefusal(str, Enum):
    SETTINGS_OFF = "settings_off"


class MatrixError(Exception):
    def __init__(self, reason: MatrixRefusal, detail: str | None = None) -> None:
        super().__init__(reason.value if detail is None else f"{reason.value}: {detail}")
        self.reason = reason
        self.detail = detail


class PairVerdict(str, Enum):
    PASS = "pass"
    EXPECTED = "expected"
    UNEXPECTED = "unexpected"
    STALE = "stale"


FAILING = frozenset({PairVerdict.UNEXPECTED, PairVerdict.STALE})


@dataclass(frozen=True)
class PairResult:
    task: str
    arm: str
    status: str
    refusal: str | None
    overall: bool | None
    expected: cs_expected_outcomes.ExpectedOutcome | None
    verdict: PairVerdict


@dataclass(frozen=True)
class SizeRow:
    catalog_size: int
    searches: int
    search_bytes: int
    pairs: tuple[PairResult, ...]


def judge(entry: Mapping, expected: cs_expected_outcomes.ExpectedOutcome | None) -> PairVerdict:
    """Judge one report entry: an unmarked pair passes only when its overall is true; a
    marked pair matches only when its (status, refusal) equals the declared one exactly and
    it did not pass, and is stale otherwise."""
    if expected is None:
        return PairVerdict.PASS if entry["overall"] is True else PairVerdict.UNEXPECTED
    matches = (entry["status"], entry["refusal"]) == (expected.status, expected.refusal)
    if matches and entry["overall"] is not True:
        return PairVerdict.EXPECTED
    return PairVerdict.STALE


def chain_calls(path: Path | None) -> dict[str, cs_standin.ToolCall]:
    """Per task of ``path`` whose intent has a chain in CHAINS_PATH: one call of that chain
    with its required inputs taken from the task's supplied identifiers."""
    chain_set = cs_chain_arm.load_chain_index(CHAINS_PATH)
    calls = {}
    for task in cs_task_replay.load_task_file(path)["tasks"]:
        doc = chain_set.get(task["intent"])
        if doc is None:
            continue
        ids = task["supplied_identifiers"]
        required = doc["inputs"].get("required", [])
        arguments = {k: ids[k] for k in required if k in ids}
        calls[task["id"]] = cs_standin.ToolCall(doc["name"], arguments)
    return calls


def _refuse_settings_off() -> None:
    loaded = settings.load_settings()
    off = tuple(env for field, env in _REQUIRED if not getattr(loaded, field))
    if off:
        raise MatrixError(MatrixRefusal.SETTINGS_OFF, ",".join(off))


def _pairs(report: Mapping, arm: str) -> list[PairResult]:
    results = []
    for entry in report["tasks"]:
        expected = cs_expected_outcomes.EXPECTED_OUTCOMES.get((entry["task"], arm))
        results.append(
            PairResult(
                entry["task"],
                arm,
                entry["status"],
                entry["refusal"],
                entry["overall"],
                expected,
                judge(entry, expected),
            )
        )
    return results


def run_matrix(path: Path | None) -> list[PairResult]:
    """Run every task of ``path`` (default: the development half) on every arm with the
    dry-run stand-in and judge each pair; refused settings_off, naming the off settings,
    before any run."""
    _refuse_settings_off()
    scripted = chain_calls(path)
    results = []
    with tempfile.TemporaryDirectory() as work:
        for arm in cs_compare.CompareArm:
            out = Path(work) / arm.value
            cs_compare.run_compare(
                path,
                out,
                cap=_CAP,
                model=cs_standin.StandIn(
                    cs_standin.DRY_RUN_MODEL,
                    chain_calls=scripted if arm in _CHAIN_ARMS else None,
                ),
                arm=arm,
                chains=CHAINS_PATH,
            )
            report = json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))
            results.extend(_pairs(report, arm.value))
    return results


def run_search_sizes(path: Path | None) -> list[SizeRow]:
    """Run the search-only arm on every task of ``path`` at each of CATALOG_SIZES, in order,
    with the dry-run stand-in; judge each pair as run_matrix does and carry the report's
    searches and search_bytes per size; refused settings_off before any run."""
    _refuse_settings_off()
    rows = []
    arm = cs_compare.CompareArm.SEARCH_ONLY
    with tempfile.TemporaryDirectory() as work:
        for size in CATALOG_SIZES:
            out = Path(work) / f"{arm.value}-{size}"
            cs_compare.run_compare(
                path,
                out,
                cap=_CAP,
                model=cs_standin.StandIn(cs_standin.DRY_RUN_MODEL),
                arm=arm,
                catalog_size=size,
            )
            report = json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))
            rows.append(
                SizeRow(
                    size,
                    report["searches"],
                    report["search_bytes"],
                    tuple(_pairs(report, arm.value)),
                )
            )
    return rows
