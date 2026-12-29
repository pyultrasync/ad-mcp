"""Read a real-upstream task file and check observed answers against it.

A real-upstream task names a configured upstream declared allowed for code runs, a question
and an expected answer under one of three deterministic matchers: ``exact``, ``one_of`` and
``number_within``. Every refusal is a typed ``TaskFileError`` whose message is the reason
value only; no expected or observed value appears in a message, a repr or a log record.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ad_mcp import external_config


class TaskFileRefusal(str, Enum):
    UNREADABLE = "real_task_file_unreadable"
    NOT_JSON = "real_task_file_not_json"
    INVALID = "real_task_file_invalid"
    EMPTY_TASK_LIST = "real_task_list_empty"
    DUPLICATE_TASK_ID = "real_task_id_duplicate"
    MISSING_EXPECTED = "real_task_expected_missing"
    UNKNOWN_MATCHER = "real_task_matcher_unknown"
    INVALID_EXPECTED = "real_task_expected_invalid"
    UPSTREAM_NOT_CODE_RUNS_ALLOWED = "real_task_upstream_not_code_runs_allowed"
    ANSWERS_UNREADABLE = "real_task_answers_unreadable"
    ANSWERS_INVALID = "real_task_answers_invalid"


class TaskFileError(Exception):
    def __init__(self, reason: TaskFileRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


class MatcherKind(str, Enum):
    EXACT = "exact"
    ONE_OF = "one_of"
    NUMBER_WITHIN = "number_within"


_MATCHERS = {k.value: k for k in MatcherKind}


class AnswerResult(str, Enum):
    PASS = "pass"
    FAIL = "fail"


@dataclass(frozen=True)
class ExpectedAnswer:
    kind: MatcherKind
    canonical: tuple[str, ...]
    number: float | int | None
    tolerance: float | int | None

    def __repr__(self) -> str:
        return f"ExpectedAnswer(kind={self.kind.value})"


@dataclass(frozen=True)
class RealTask:
    id: str
    upstream: str
    question: str
    expected: ExpectedAnswer


_TOP_KEYS = frozenset({"format_version", "tasks"})
_TASK_KEYS = frozenset({"id", "upstream", "question", "expected"})
_EXACT_KEYS = frozenset({"kind", "value"})
_ONE_OF_KEYS = frozenset({"kind", "values"})
_NUMBER_WITHIN_KEYS = frozenset({"kind", "value", "tolerance"})


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _is_number(v: object) -> bool:
    return type(v) in (int, float) and math.isfinite(v)  # type: ignore[arg-type]


def _canonical_or_refuse(value: object) -> str:
    try:
        return _canonical(value)
    except (TypeError, ValueError):
        raise TaskFileError(TaskFileRefusal.INVALID_EXPECTED) from None


def _expected(expected: object) -> ExpectedAnswer:
    if not isinstance(expected, dict):
        raise TaskFileError(TaskFileRefusal.INVALID_EXPECTED)
    kind_name = expected.get("kind")
    if type(kind_name) is not str or kind_name not in _MATCHERS:
        raise TaskFileError(TaskFileRefusal.UNKNOWN_MATCHER)
    kind = _MATCHERS[kind_name]
    keys = set(expected)
    if kind is MatcherKind.EXACT:
        if keys != _EXACT_KEYS:
            raise TaskFileError(TaskFileRefusal.INVALID_EXPECTED)
        canonical = (_canonical_or_refuse(expected["value"]),)
        return ExpectedAnswer(kind=kind, canonical=canonical, number=None, tolerance=None)
    if kind is MatcherKind.ONE_OF:
        values = expected.get("values")
        if keys != _ONE_OF_KEYS or type(values) is not list or not values:
            raise TaskFileError(TaskFileRefusal.INVALID_EXPECTED)
        canonical = tuple(_canonical_or_refuse(v) for v in values)
        return ExpectedAnswer(kind=kind, canonical=canonical, number=None, tolerance=None)
    value = expected.get("value")
    tolerance = expected.get("tolerance")
    if (
        keys != _NUMBER_WITHIN_KEYS
        or not _is_number(value)
        or not _is_number(tolerance)
        or tolerance < 0  # type: ignore[operator]
    ):
        raise TaskFileError(TaskFileRefusal.INVALID_EXPECTED)
    return ExpectedAnswer(
        kind=kind,
        canonical=(),
        number=value,  # type: ignore[arg-type]
        tolerance=tolerance,  # type: ignore[arg-type]
    )


def _validate(
    doc: object, upstreams: Mapping[str, external_config.UpstreamSpec]
) -> tuple[RealTask, ...]:
    if (
        not isinstance(doc, dict)
        or set(doc) != _TOP_KEYS
        or type(doc["format_version"]) is not int
        or doc["format_version"] != 1
        or type(doc["tasks"]) is not list
    ):
        raise TaskFileError(TaskFileRefusal.INVALID)
    if doc["tasks"] == []:
        raise TaskFileError(TaskFileRefusal.EMPTY_TASK_LIST)
    seen: set[str] = set()
    tasks: list[RealTask] = []
    for task in doc["tasks"]:
        if not isinstance(task, dict):
            raise TaskFileError(TaskFileRefusal.INVALID)
        if "expected" not in task:
            raise TaskFileError(TaskFileRefusal.MISSING_EXPECTED)
        if set(task) != _TASK_KEYS:
            raise TaskFileError(TaskFileRefusal.INVALID)
        for key in ("id", "upstream", "question"):
            if type(task[key]) is not str or not task[key]:
                raise TaskFileError(TaskFileRefusal.INVALID)
        expected = _expected(task["expected"])
        if task["id"] in seen:
            raise TaskFileError(TaskFileRefusal.DUPLICATE_TASK_ID)
        seen.add(task["id"])
        spec = upstreams.get(task["upstream"])
        if spec is None or spec.code_runs_allowed is not True:
            raise TaskFileError(TaskFileRefusal.UPSTREAM_NOT_CODE_RUNS_ALLOWED)
        tasks.append(
            RealTask(
                id=task["id"],
                upstream=task["upstream"],
                question=task["question"],
                expected=expected,
            )
        )
    return tuple(tasks)


def load_task_file(
    path: Path, upstreams: Mapping[str, external_config.UpstreamSpec]
) -> tuple[RealTask, ...]:
    """Read and validate the real-upstream task file at ``path``; return its tasks in file
    order, or raise one ``TaskFileError`` for the first failure.

    It applies no repository-location rule (the runner owns the outside-repository path
    rule), opens no connection and calls no model. ``upstreams`` is the result of
    ``external_config.load_upstreams``; a task's upstream must be declared there with
    ``code_runs_allowed`` true.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise TaskFileError(TaskFileRefusal.UNREADABLE) from None
    try:
        doc = json.loads(text)
    except ValueError:
        raise TaskFileError(TaskFileRefusal.NOT_JSON) from None
    return _validate(doc, upstreams)


def check_answer(task: RealTask, observed: object) -> AnswerResult:
    """Return whether ``observed`` matches the task's expected answer; pure, logs nothing."""
    expected = task.expected
    if expected.kind is MatcherKind.NUMBER_WITHIN:
        if not _is_number(observed):
            return AnswerResult.FAIL
        distance = abs(observed - expected.number)  # type: ignore[operator]
        if distance <= expected.tolerance:  # type: ignore[operator]
            return AnswerResult.PASS
        return AnswerResult.FAIL
    try:
        canonical = _canonical(observed)
    except (TypeError, ValueError):
        return AnswerResult.FAIL
    if expected.kind is MatcherKind.EXACT:
        matched = canonical == expected.canonical[0]
    else:
        matched = canonical in expected.canonical
    return AnswerResult.PASS if matched else AnswerResult.FAIL


def load_answers(path: Path, tasks: Sequence[RealTask]) -> dict[str, object]:
    """Read a JSON object of task id to observed answer; every key must name a task."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise TaskFileError(TaskFileRefusal.ANSWERS_UNREADABLE) from None
    try:
        answers = json.loads(text)
    except ValueError:
        raise TaskFileError(TaskFileRefusal.ANSWERS_INVALID) from None
    ids = {task.id for task in tasks}
    if not isinstance(answers, dict) or not all(key in ids for key in answers):
        raise TaskFileError(TaskFileRefusal.ANSWERS_INVALID)
    return answers
