"""The check a registered run must pass before any model call.

``check`` compares one run's resolved configuration with its locked values and returns every
typed ``Refusal`` it finds, in a fixed order; it never raises and never mutates its inputs.
The condition, retriever and setting names below are poc/scale_harness.py's.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any


class ConformanceRefusal(str, Enum):
    FAMILY_KEYED_LOOKUP = "family_keyed_lookup"
    SHARED_OR_SEEDED_STORE = "shared_or_seeded_store"
    TASK_SUBSET = "task_subset"
    HAND_OVERRIDE = "hand_override"
    UNSUPPORTED_VALUE = "unsupported_value"


@dataclass(frozen=True)
class Refusal:
    reason: ConformanceRefusal
    field: str


class ConformanceRefused(Exception):
    def __init__(self, refusals: tuple[Refusal, ...]) -> None:
        self.refusals = refusals
        self.reason = refusals[0].reason
        self.field = refusals[0].field
        super().__init__(self.reason.value)


KEYED_RETRIEVER = "keyed"
# Conditions whose keyed lookup reads the task's cache_key.
CACHE_CONDITIONS = frozenset({"C", "C+v"})
# (lock field, run setting)
LOCKED_SETTINGS: tuple[tuple[str, str], ...] = (
    ("family_count", "family_count"),
    ("rank_exponents", "rank_exponent"),
    ("novel_fraction", "novel_fraction"),
    ("split", "split"),
    ("stream_length", "stream_length"),
    ("session_length", "session_length"),
    ("replay_count", "reps"),
)
# Every lookup (keyed, lexical_retriever.select, condition_d) returns at most one item.
FIXED_VALUES: dict[str, Any] = {"retriever_top_k": 1}
# Applied after the run; no run value can differ from them.
ANALYSIS_VALUES = frozenset(
    {
        "reference_price_ratio",
        "correctness_margin",
        "cost_margin",
        "retrieval_floor",
        "replay_count_floor",
    }
)


@dataclass(frozen=True)
class ProposedRun:
    conditions: tuple[str, ...]
    retriever: str
    cache_in: str
    cache_out: str
    independent_replays: bool
    tasks: tuple[str, ...]
    settings: Mapping[str, Any]


def check(run: ProposedRun, lock: Mapping[str, Any]) -> tuple[Refusal, ...]:
    refusals: list[Refusal] = []
    if run.retriever == KEYED_RETRIEVER and any(c in CACHE_CONDITIONS for c in run.conditions):
        refusals.append(Refusal(ConformanceRefusal.FAMILY_KEYED_LOOKUP, "retriever"))
    if run.cache_in:
        refusals.append(Refusal(ConformanceRefusal.SHARED_OR_SEEDED_STORE, "cache_in"))
    if run.cache_out:
        refusals.append(Refusal(ConformanceRefusal.SHARED_OR_SEEDED_STORE, "cache_out"))
    if run.independent_replays is not True:
        refusals.append(Refusal(ConformanceRefusal.SHARED_OR_SEEDED_STORE, "independent_replays"))
    if run.tasks:
        refusals.append(Refusal(ConformanceRefusal.TASK_SUBSET, "tasks"))
    for lock_name, setting in LOCKED_SETTINGS:
        if lock_name not in lock:
            continue
        value = run.settings.get(setting)
        if lock_name == "rank_exponents":
            ok = value in lock[lock_name]
        else:
            ok = value == lock[lock_name]
        if not ok:
            refusals.append(Refusal(ConformanceRefusal.HAND_OVERRIDE, setting))
    for name, fixed in FIXED_VALUES.items():
        if name in lock and lock[name] != fixed:
            refusals.append(Refusal(ConformanceRefusal.UNSUPPORTED_VALUE, name))
    return tuple(refusals)
