"""Hermetic tests for the derivation evaluator over hand-built invented step results."""

from __future__ import annotations

import pytest

from ad_mcp.cs_task_derivation import DerivationError, DerivationRefusal, evaluate_facts

ROWS = [
    {"id": "r-1", "tier": "gold", "score": 3, "open": 1},
    {"id": "r-2", "tier": "silver", "score": 5, "open": True},
    {"id": "r-3", "tier": "gold", "score": 3, "open": 1},
    {"id": "r-4", "tier": "bronze", "score": 1, "open": 0},
]
RESULTS = [
    {"account": {"name": "Invented Co", "tags": ["alpha", "beta"]}},
    {"rows": ROWS, "meta": {"total": 4}},
]


def _fact(name: str, **derivation: object) -> dict:
    return {"name": name, "derivation": derivation}


def _derive(**derivation: object) -> object:
    return evaluate_facts([_fact("f", **derivation)], RESULTS)["f"]


def test_value_reads_nested_key_and_list_index() -> None:
    assert _derive(measure="value", step=1, path=["account", "tags", 1]) == "beta"
    assert _derive(measure="value", step=2, path=["rows", 2, "id"]) == "r-3"


def test_count_all_rows_and_exact_matches() -> None:
    assert _derive(measure="count", step=2, rows=["rows"], where=[]) == 4
    gold = [{"field": "tier", "equals": "gold"}]
    assert _derive(measure="count", step=2, rows=["rows"], where=gold) == 2


def test_count_is_type_exact() -> None:
    # r-2 holds True, which equals 1 in Python but must not match.
    where = [{"field": "open", "equals": 1}]
    assert _derive(measure="count", step=2, rows=["rows"], where=where) == 2
    where_true = [{"field": "open", "equals": True}]
    assert _derive(measure="count", step=2, rows=["rows"], where=where_true) == 1


def test_position_is_one_based_first_match_in_result_order() -> None:
    match = [{"field": "tier", "equals": "gold"}]
    assert _derive(measure="position", step=2, rows=["rows"], match=match) == 1
    match = [{"field": "tier", "equals": "bronze"}]
    assert _derive(measure="position", step=2, rows=["rows"], match=match) == 4


@pytest.mark.parametrize(
    ("direction", "row_id", "expected"),
    [
        ("ascending", "r-4", 1),
        ("ascending", "r-1", 2),
        ("ascending", "r-3", 3),
        ("ascending", "r-2", 4),
        ("descending", "r-2", 1),
        ("descending", "r-1", 2),
        ("descending", "r-3", 3),
        ("descending", "r-4", 4),
    ],
)
def test_rank_is_stable_for_ties(direction: str, row_id: str, expected: int) -> None:
    match = [{"field": "id", "equals": row_id}]
    rank = _derive(
        measure="rank", step=2, rows=["rows"], order_by="score", direction=direction, match=match
    )
    assert rank == expected


def test_evaluate_facts_returns_value_per_name() -> None:
    facts = [
        _fact("name", measure="value", step=1, path=["account", "name"]),
        _fact("total", measure="value", step=2, path=["meta", "total"]),
        _fact("rows", measure="count", step=2, rows=["rows"], where=[]),
        {
            "name": "ignored_value",
            "value": "anything",
            "derivation": {"measure": "value", "step": 2, "path": ["rows", 0, "tier"]},
        },
    ]
    assert evaluate_facts(facts, RESULTS) == {
        "name": "Invented Co",
        "total": 4,
        "rows": 4,
        "ignored_value": "gold",
    }


_MISSING = object()


@pytest.mark.parametrize("step", [0, len(RESULTS) + 1, True, "1", _MISSING])
def test_unknown_step_is_typed(step: object) -> None:
    derivation: dict = {"measure": "value", "path": []}
    if step is not _MISSING:
        derivation["step"] = step
    with pytest.raises(DerivationError) as raised:
        evaluate_facts([{"name": "bad_step", "derivation": derivation}], RESULTS)
    assert type(raised.value) is DerivationError
    assert raised.value.reason is DerivationRefusal.UNKNOWN_STEP
    assert raised.value.fact == "bad_step"


NEGATIVE_CASES = {
    DerivationRefusal.UNKNOWN_STEP: {"measure": "value", "step": 0, "path": []},
    DerivationRefusal.UNKNOWN_MEASURE: {"measure": "median", "step": 2, "rows": ["rows"]},
    DerivationRefusal.PATH_NOT_FOUND: {"measure": "value", "step": 1, "path": ["missing"]},
    DerivationRefusal.ROWS_NOT_A_LIST: {
        "measure": "count",
        "step": 2,
        "rows": ["meta"],
        "where": [],
    },
    DerivationRefusal.NO_MATCHING_ROW: {
        "measure": "position",
        "step": 2,
        "rows": ["rows"],
        "match": [{"field": "tier", "equals": "platinum"}],
    },
    DerivationRefusal.ORDER_FIELD_UNSORTABLE: {
        "measure": "rank",
        "step": 2,
        "rows": ["rows"],
        "order_by": "absent",
        "direction": "ascending",
        "match": [{"field": "id", "equals": "r-1"}],
    },
}


@pytest.mark.parametrize("reason", list(NEGATIVE_CASES), ids=lambda r: r.value)
def test_negative_case_is_typed(reason: DerivationRefusal) -> None:
    with pytest.raises(DerivationError) as raised:
        evaluate_facts([{"name": "bad", "derivation": NEGATIVE_CASES[reason]}], RESULTS)
    assert type(raised.value) is DerivationError
    assert raised.value.reason is reason
    assert raised.value.fact == "bad"
    assert str(raised.value) == f"bad: {reason.value}"


def test_every_refusal_is_produced() -> None:
    seen = set()
    for derivation in NEGATIVE_CASES.values():
        with pytest.raises(DerivationError) as raised:
            evaluate_facts([{"name": "any", "derivation": derivation}], RESULTS)
        seen.add(raised.value.reason)
    assert seen == set(DerivationRefusal)
