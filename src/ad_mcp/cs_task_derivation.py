"""Interprets the four closed derivation measures over a task's step results.

The measures (``value``, ``count``, ``rank``, ``position``) are those of
``docs/2026-11-17_cs-task-format/FORMAT.md``. A derivation is data only: it is read by
dict lookup and compared by type-exact equality, never through eval, exec, getattr
dispatch or a regular expression. Every failure is a typed ``DerivationError``.
"""

from __future__ import annotations

from enum import Enum
from typing import Any


class DerivationRefusal(str, Enum):
    UNKNOWN_STEP = "unknown_step"
    UNKNOWN_MEASURE = "unknown_measure"
    PATH_NOT_FOUND = "path_not_found"
    ROWS_NOT_A_LIST = "rows_not_a_list"
    ORDER_FIELD_UNSORTABLE = "order_field_unsortable"
    NO_MATCHING_ROW = "no_matching_row"


class DerivationError(Exception):
    def __init__(self, reason: DerivationRefusal, fact: str) -> None:
        super().__init__(f"{fact}: {reason.value}")
        self.reason = reason
        self.fact = fact


def _step_result(derivation: dict, step_results: list, fact: str) -> Any:
    step = derivation.get("step")
    if not (type(step) is int and 1 <= step <= len(step_results)):
        raise DerivationError(DerivationRefusal.UNKNOWN_STEP, fact)
    return step_results[step - 1]


def _walk(node: Any, keys: list, fact: str) -> Any:
    for key in keys:
        in_dict = isinstance(key, str) and isinstance(node, dict) and key in node
        in_list = type(key) is int and isinstance(node, list) and 0 <= key < len(node)
        if not (in_dict or in_list):
            raise DerivationError(DerivationRefusal.PATH_NOT_FOUND, fact)
        node = node[key]
    return node


def _rows(derivation: dict, step_results: list, fact: str) -> list:
    rows = _walk(_step_result(derivation, step_results, fact), derivation["rows"], fact)
    if not isinstance(rows, list):
        raise DerivationError(DerivationRefusal.ROWS_NOT_A_LIST, fact)
    return rows


def _holds(row: Any, conditions: list) -> bool:
    return isinstance(row, dict) and all(
        c["field"] in row
        and type(row[c["field"]]) is type(c["equals"])
        and row[c["field"]] == c["equals"]
        for c in conditions
    )


def _first_index(rows: list, match: list, fact: str) -> int:
    index = next((i for i, row in enumerate(rows, 1) if _holds(row, match)), None)
    if index is None:
        raise DerivationError(DerivationRefusal.NO_MATCHING_ROW, fact)
    return index


def _value(d: dict, r: list, f: str) -> Any:
    return _walk(_step_result(d, r, f), d["path"], f)


def counted_rows(derivation: dict, step_results: list, fact: str) -> list:
    """Return the rows at ``rows`` in the step's result that satisfy every ``where``
    condition, in result order."""
    rows = _rows(derivation, step_results, fact)
    return [row for row in rows if _holds(row, derivation["where"])]


def _count(d: dict, r: list, f: str) -> int:
    return len(counted_rows(d, r, f))


def _position(d: dict, r: list, f: str) -> int:
    return _first_index(_rows(d, r, f), d["match"], f)


def _rank(d: dict, r: list, f: str) -> int:
    rows = _rows(d, r, f)
    try:
        sorted_rows = sorted(
            rows, key=lambda row: row[d["order_by"]], reverse=d["direction"] == "descending"
        )
    except (KeyError, TypeError):
        raise DerivationError(DerivationRefusal.ORDER_FIELD_UNSORTABLE, f) from None
    return _first_index(sorted_rows, d["match"], f)


_MEASURES = {"value": _value, "count": _count, "rank": _rank, "position": _position}


def evaluate_facts(facts: list, step_results: list) -> dict[str, Any]:
    """Return the derived value for each fact, keyed by the fact's name.

    Only derives; it never compares a derived value with ``fact['value']``.
    """
    out: dict[str, Any] = {}
    for fact in facts:
        measure = _MEASURES.get(fact["derivation"].get("measure"))
        if measure is None:
            raise DerivationError(DerivationRefusal.UNKNOWN_MEASURE, fact["name"])
        out[fact["name"]] = measure(fact["derivation"], step_results, fact["name"])
    return out
