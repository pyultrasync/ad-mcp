"""The registered-values lock: the workload and control values a run is registered with.

Format: one UTF-8 JSON object with exactly the eight keys below, plus either all five or none
of the decision values listed after the FLAGGED paragraph, and no other keys.

Hash: the SHA-256 hex digest of ``json.dumps(canonical_values, sort_keys=True,
separators=(",", ":"), ensure_ascii=False).encode("utf-8")``, where ``canonical_values``
has every number-kind field converted with ``float()`` and ``rank_exponents`` sorted
ascending, so key order, whitespace, grid order and ``6`` against ``6.0`` do not change it.

Fields, in checking order (source in
``docs/2026-10-22_stage-0-experiment-definition/EXPERIMENT.md``):

- ``family_count``: int, at least 1 (section 2, K; ``poc/scale_tasks.generated_stream``).
- ``rank_exponents``: list of numbers, at least three, all distinct, each at least 0
  (section 2, "registered grid of at least three values"; ``generated_stream`` s >= 0).
- ``novel_fraction``: number, 0 to 1 (section 2, n).
- ``split``: number, 0 to 1 (section 2, the earlier-to-later split ratio).
- ``stream_length``: int, at least 1 (section 2).
- ``session_length``: int, at least 1 (section 8, L).
- ``retriever_top_k``: int, at least 1 (section 8, retriever top-k).
- ``reference_price_ratio``: number, above 0 (section 10).

FLAGGED: EXPERIMENT.md gives no upper bound for family_count, stream_length,
session_length, retriever_top_k or reference_price_ratio, so only the lower bound the
definition implies is checked, none invented.

Decision values (optional, all or none), in checking order:

- ``correctness_margin``: number, finite, 0 to 1 (section 10, `delta`; a difference of
  correctness rates).
- ``cost_margin``: number, finite, at least 0 (section 11, `m`; a fraction of B's cost per
  correct task).
- ``retrieval_floor``: number, finite, 0 to 1 (a fraction; EXPERIMENT.md does not define it).
- ``replay_count``: int, at least 1 and at least ``replay_count_floor`` (section 11, `r`).
- ``replay_count_floor``: int, at least 1 (EXPERIMENT.md does not define it).

FLAGGED: the ranges are structural only. EXPERIMENT.md (section 13) leaves `delta`
and `m` to be set after the pilot and does not define either floor, so no policy threshold is
checked. A lock without decision values hashes exactly as before: they enter the canonical
values only when present.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import Any

_INT = "int"
_NUMBER = "number"
_GRID = "grid"

# Checking order is this tuple's order.
FIELDS: tuple[tuple[str, str], ...] = (
    ("family_count", _INT),
    ("rank_exponents", _GRID),
    ("novel_fraction", _NUMBER),
    ("split", _NUMBER),
    ("stream_length", _INT),
    ("session_length", _INT),
    ("retriever_top_k", _INT),
    ("reference_price_ratio", _NUMBER),
)

_IN_BOUNDS = {
    "family_count": lambda v: v >= 1,
    "rank_exponents": lambda v: len(v) >= 3 and len(set(v)) == len(v) and all(x >= 0 for x in v),
    "novel_fraction": lambda v: 0 <= v <= 1,
    "split": lambda v: 0 <= v <= 1,
    "stream_length": lambda v: v >= 1,
    "session_length": lambda v: v >= 1,
    "retriever_top_k": lambda v: v >= 1,
    "reference_price_ratio": lambda v: v > 0,
}

# The optional decision-value group: all five or none. Checking order is this tuple's order.
DECISION_FIELDS: tuple[tuple[str, str], ...] = (
    ("correctness_margin", _NUMBER),
    ("cost_margin", _NUMBER),
    ("retrieval_floor", _NUMBER),
    ("replay_count", _INT),
    ("replay_count_floor", _INT),
)

_DECISION_IN_BOUNDS = {
    "correctness_margin": lambda v: math.isfinite(v) and 0 <= v <= 1,
    "cost_margin": lambda v: math.isfinite(v) and v >= 0,
    "retrieval_floor": lambda v: math.isfinite(v) and 0 <= v <= 1,
    "replay_count": lambda v: v >= 1,
    "replay_count_floor": lambda v: v >= 1,
}

_NUMBER_TYPES = (int, float)


class LockRefusal(str, Enum):
    UNREADABLE = "unreadable"
    MALFORMED = "malformed"
    UNKNOWN_KEY = "unknown_key"
    MISSING_VALUE = "missing_value"
    WRONG_TYPE = "wrong_type"
    OUT_OF_RANGE = "out_of_range"
    PARTIAL_DECISION_VALUES = "partial_decision_values"
    REPLAY_COUNT_BELOW_FLOOR = "replay_count_below_floor"


class LockRefused(Exception):
    def __init__(self, reason: LockRefusal, field: str | None) -> None:
        self.reason = reason
        self.field = field
        super().__init__(reason.value)


def _type_ok(kind: str, value: Any) -> bool:
    if kind == _INT:
        return type(value) is int
    if kind == _NUMBER:
        return type(value) in _NUMBER_TYPES
    return type(value) is list and all(type(x) in _NUMBER_TYPES for x in value)


def _canonical_value(name: str, kind: str, value: Any, in_bounds: Callable[[Any], bool]) -> Any:
    if not _type_ok(kind, value):
        raise LockRefused(LockRefusal.WRONG_TYPE, name)
    if not in_bounds(value):
        raise LockRefused(LockRefusal.OUT_OF_RANGE, name)
    if kind == _NUMBER:
        return float(value)
    if kind == _GRID:
        return sorted(float(x) for x in value)
    return value


def validate(document: Any) -> dict[str, Any]:
    """The canonical values, or the first refusal in the fixed checking order."""
    if type(document) is not dict:
        raise LockRefused(LockRefusal.MALFORMED, None)
    unknown = sorted(set(document) - {name for name, _ in FIELDS + DECISION_FIELDS})
    if unknown:
        raise LockRefused(LockRefusal.UNKNOWN_KEY, unknown[0])
    canonical: dict[str, Any] = {}
    for name, kind in FIELDS:
        if name not in document:
            raise LockRefused(LockRefusal.MISSING_VALUE, name)
        canonical[name] = _canonical_value(name, kind, document[name], _IN_BOUNDS[name])
    present = [name for name, _ in DECISION_FIELDS if name in document]
    if not present:
        return canonical
    if len(present) < len(DECISION_FIELDS):
        absent = next(name for name, _ in DECISION_FIELDS if name not in document)
        raise LockRefused(LockRefusal.PARTIAL_DECISION_VALUES, absent)
    for name, kind in DECISION_FIELDS:
        canonical[name] = _canonical_value(
            name, kind, document[name], _DECISION_IN_BOUNDS[name]
        )
    if canonical["replay_count"] < canonical["replay_count_floor"]:
        raise LockRefused(LockRefusal.REPLAY_COUNT_BELOW_FLOOR, "replay_count")
    return canonical


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise ValueError("duplicate key")
        document[key] = value
    return document


def _no_constant(name: str) -> Any:
    raise ValueError("non-finite number")


def load(path: Path) -> dict[str, Any]:
    """The canonical values of the lock file at ``path``, or its first refusal."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LockRefused(LockRefusal.UNREADABLE, None) from exc
    try:
        document = json.loads(
            text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constant
        )
    except (ValueError, RecursionError) as exc:
        raise LockRefused(LockRefusal.MALFORMED, None) from exc
    return validate(document)


def content_sha256(values: dict[str, Any]) -> str:
    """The hash of the canonical values ``validate`` returned."""
    text = json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
