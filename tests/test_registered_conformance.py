"""The registered-run conformance check: each refusal class, the conforming case, the lock partition."""

import copy
import dataclasses

import pytest

from ad_mcp import registered_values
from ad_mcp.registered_conformance import (
    ANALYSIS_VALUES,
    FIXED_VALUES,
    LOCKED_SETTINGS,
    ConformanceRefusal,
    ConformanceRefused,
    ProposedRun,
    check,
)

LOCK_DOCUMENT = {
    "family_count": 2,
    "rank_exponents": [0, 1, 2],
    "novel_fraction": 0.0,
    "split": 0.5,
    "stream_length": 4,
    "session_length": 2,
    "retriever_top_k": 1,
    "reference_price_ratio": 1,
}
LOCK = registered_values.validate(LOCK_DOCUMENT)
DECIDED = registered_values.validate(
    {
        **LOCK_DOCUMENT,
        "correctness_margin": 0.1,
        "cost_margin": 0.1,
        "retrieval_floor": 0.5,
        "replay_count": 2,
        "replay_count_floor": 1,
    }
)
CONFORMING = ProposedRun(
    conditions=("A", "C"),
    retriever="lexical",
    cache_in="",
    cache_out="",
    independent_replays=True,
    tasks=(),
    settings={
        "family_count": 2,
        "rank_exponent": 1.0,
        "novel_fraction": 0.0,
        "split": 0.5,
        "stream_length": 4,
        "session_length": 2,
        "reps": 2,
    },
)


def _settings(**changes):
    return {**CONFORMING.settings, **changes}


def _found(run, lock):
    return [(r.reason, r.field) for r in check(run, lock)]


def test_conforming_run_passes():
    """Fails if a run matching its lock, with or without decision values, is refused."""
    assert check(CONFORMING, LOCK) == ()
    assert check(CONFORMING, DECIDED) == ()


@pytest.mark.parametrize(
    ("changes", "lock", "expected"),
    [
        ({"retriever": "keyed"}, LOCK, (ConformanceRefusal.FAMILY_KEYED_LOOKUP, "retriever")),
        ({"cache_in": "x"}, LOCK, (ConformanceRefusal.SHARED_OR_SEEDED_STORE, "cache_in")),
        ({"cache_out": "x"}, LOCK, (ConformanceRefusal.SHARED_OR_SEEDED_STORE, "cache_out")),
        (
            {"independent_replays": False},
            LOCK,
            (ConformanceRefusal.SHARED_OR_SEEDED_STORE, "independent_replays"),
        ),
        ({"tasks": ("t1",)}, LOCK, (ConformanceRefusal.TASK_SUBSET, "tasks")),
        (
            {"settings": _settings(split=0.25)},
            LOCK,
            (ConformanceRefusal.HAND_OVERRIDE, "split"),
        ),
        (
            {"settings": _settings(rank_exponent=3.0)},
            LOCK,
            (ConformanceRefusal.HAND_OVERRIDE, "rank_exponent"),
        ),
        (
            {"settings": _settings(reps=3)},
            DECIDED,
            (ConformanceRefusal.HAND_OVERRIDE, "reps"),
        ),
    ],
)
def test_each_class_refused(changes, lock, expected):
    """Fails if one nonconforming field is not refused with exactly its reason and field."""
    assert _found(dataclasses.replace(CONFORMING, **changes), lock) == [expected]


def test_keyed_without_cache_condition_passes():
    """Fails if a keyed retriever is refused for a run with no cache condition."""
    run = dataclasses.replace(CONFORMING, retriever="keyed", conditions=("A", "B", "D"))
    assert check(run, LOCK) == ()


def test_reps_unchecked_without_replay_count():
    """Fails if reps is compared against a lock that holds no replay_count."""
    run = dataclasses.replace(CONFORMING, settings=_settings(reps=3))
    assert check(run, LOCK) == ()


def test_fixed_value_differs_refused():
    """Fails if a retriever_top_k other than the fixed value passes, or the fixed value fails."""
    fixed = FIXED_VALUES["retriever_top_k"]
    assert check(CONFORMING, {**LOCK, "retriever_top_k": fixed}) == ()
    assert _found(CONFORMING, {**LOCK, "retriever_top_k": fixed + 1}) == [
        (ConformanceRefusal.UNSUPPORTED_VALUE, "retriever_top_k")
    ]


def test_refusal_vocabulary_is_closed():
    """Fails if ConformanceRefusal gains or loses a member."""
    assert len(set(ConformanceRefusal)) == 5


def test_lock_fields_partitioned():
    """Fails if a lock field is neither locked, fixed nor analysis-only, or is more than one."""
    locked = {name for name, _ in LOCKED_SETTINGS}
    fixed = set(FIXED_VALUES)
    analysis = set(ANALYSIS_VALUES)
    all_fields = {name for name, _ in registered_values.FIELDS + registered_values.DECISION_FIELDS}
    assert locked | fixed | analysis == all_fields
    assert not locked & fixed
    assert not locked & analysis
    assert not fixed & analysis


def test_check_pure_and_exception_exposes_first():
    """Fails if check mutates its inputs or ConformanceRefused does not expose the first refusal."""
    run = dataclasses.replace(
        CONFORMING, retriever="keyed", tasks=("t1",), settings=_settings(split=0.25)
    )
    lock = {**DECIDED, "retriever_top_k": 2}
    run_before, lock_before = copy.deepcopy(run), copy.deepcopy(lock)
    refusals = check(run, lock)
    assert run == run_before
    assert lock == lock_before
    refused = ConformanceRefused(refusals)
    assert refused.refusals == refusals
    assert refused.reason is refusals[0].reason is ConformanceRefusal.FAMILY_KEYED_LOOKUP
    assert refused.field == refusals[0].field == "retriever"
    assert str(refused) == ConformanceRefusal.FAMILY_KEYED_LOOKUP.value
