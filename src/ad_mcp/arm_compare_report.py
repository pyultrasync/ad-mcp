"""Pure two-arm comparison core for a direct arm and a Code Mode arm.

Nothing here calls a model, touches an upstream, writes the execution record or reads a
setting; the only I/O is ``Path.resolve`` in the output guard ``check_output_path``. The
report holds only task ids, booleans and counts. The verdict is pass when the code_mode
arm's correct count is at least the direct arm's and twice the code_mode arm's input
tokens is at most the direct arm's, both summed only over tasks finished in both arms;
with no such task the verdict is ``no_compared_tasks``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ad_mcp import cs_task_replay

CAP_MIN = 1
CAP_MAX = 60


class ReportRefusal(str, Enum):
    CAP_INVALID = "cap_invalid"
    ROWS_INVALID = "rows_invalid"
    CALLS_OVER_CAP = "calls_over_cap"
    ARM_REPORT_INVALID = "arm_report_invalid"
    OUTPUT_INSIDE_REPOSITORY = "output_inside_repository"
    OUTPUT_EXISTS = "output_exists"
    OUTPUT_UNWRITABLE = "output_unwritable"


class ReportError(Exception):
    """A typed refusal; ``reason`` is one ``ReportRefusal`` value."""

    def __init__(self, reason: ReportRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


class Verdict(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    NO_COMPARED_TASKS = "no_compared_tasks"


@dataclass(frozen=True)
class TaskRow:
    """One task's outcome in one arm: id, booleans and counts only."""

    task: str
    finished: bool
    correct: bool
    input_tokens: int
    model_calls: int

    def __post_init__(self) -> None:
        if not (
            type(self.task) is str
            and self.task != ""
            and type(self.finished) is bool
            and type(self.correct) is bool
            and type(self.input_tokens) is int
            and self.input_tokens >= 0
            and type(self.model_calls) is int
            and self.model_calls >= 0
        ):
            raise ReportError(ReportRefusal.ROWS_INVALID)


def validate_cap(cap: object, cap_max: int = CAP_MAX) -> int:
    """Return ``cap`` when it is an int (not a bool) from CAP_MIN to ``cap_max``."""
    if type(cap) is int and CAP_MIN <= cap <= cap_max:
        return cap
    raise ReportError(ReportRefusal.CAP_INVALID)


def parse_cap(raw: str | None, cap_max: int = CAP_MAX) -> int:
    """Parse a cap given as ASCII decimal digits; anything else is ``cap_invalid``."""
    if raw is None or not (raw.isascii() and raw.isdecimal()):
        raise ReportError(ReportRefusal.CAP_INVALID)
    return validate_cap(int(raw), cap_max)


def _by_id(rows: Sequence[TaskRow]) -> dict[str, TaskRow]:
    by_id: dict[str, TaskRow] = {}
    for row in rows:
        if row.task in by_id:
            raise ReportError(ReportRefusal.ROWS_INVALID)
        by_id[row.task] = row
    return by_id


def compared_tasks(direct: Sequence[TaskRow], code_mode: Sequence[TaskRow]) -> list[str]:
    """Task ids, in direct order, finished in both arms."""
    code_by_id = {row.task: row for row in code_mode}
    ids = []
    for row in direct:
        other = code_by_id.get(row.task)
        if row.finished and other is not None and other.finished:
            ids.append(row.task)
    return ids


def verdict(direct: Sequence[TaskRow], code_mode: Sequence[TaskRow]) -> Verdict:
    """Pass iff code_mode is as correct and at least twice cheaper in input tokens, summed
    only over tasks finished in both arms; no such task gives ``no_compared_tasks``."""
    direct_by_id = _by_id(direct)
    code_by_id = _by_id(code_mode)
    ids = compared_tasks(direct, code_mode)
    if not ids:
        return Verdict.NO_COMPARED_TASKS
    direct_correct = sum(1 for i in ids if direct_by_id[i].correct)
    code_correct = sum(1 for i in ids if code_by_id[i].correct)
    direct_tokens = sum(direct_by_id[i].input_tokens for i in ids)
    code_tokens = sum(code_by_id[i].input_tokens for i in ids)
    if code_correct >= direct_correct and 2 * code_tokens <= direct_tokens:
        return Verdict.PASS
    return Verdict.FAIL


def _arm(row: TaskRow | None) -> dict | None:
    if row is None:
        return None
    return {
        "finished": row.finished,
        "correct": row.correct,
        "input_tokens": row.input_tokens,
        "model_calls": row.model_calls,
    }


def build_report(
    direct: Sequence[TaskRow],
    code_mode: Sequence[TaskRow],
    *,
    cap: int,
    stopped_at_cap: bool,
    cap_max: int = CAP_MAX,
) -> dict:
    """The two-arm report: task ids, booleans and counts, with the verdict."""
    validate_cap(cap, cap_max)
    if type(stopped_at_cap) is not bool:
        raise ReportError(ReportRefusal.ROWS_INVALID)
    direct_by_id = _by_id(direct)
    code_by_id = _by_id(code_mode)
    calls_direct = sum(row.model_calls for row in direct)
    calls_code = sum(row.model_calls for row in code_mode)
    if calls_direct + calls_code > cap:
        raise ReportError(ReportRefusal.CALLS_OVER_CAP)
    order = [row.task for row in direct]
    order += [row.task for row in code_mode if row.task not in direct_by_id]
    tasks = [
        {
            "task": task_id,
            "direct": _arm(direct_by_id.get(task_id)),
            "code_mode": _arm(code_by_id.get(task_id)),
        }
        for task_id in order
    ]
    ids = compared_tasks(direct, code_mode)
    return {
        "cap": cap,
        "stopped_at_cap": stopped_at_cap,
        "model_calls": {
            "direct": calls_direct,
            "code_mode": calls_code,
            "total": calls_direct + calls_code,
        },
        "tasks": tasks,
        "compared_tasks": len(ids),
        "partial": (len(ids) != len(tasks)) or stopped_at_cap,
        "correct": {
            "direct": sum(1 for i in ids if direct_by_id[i].correct),
            "code_mode": sum(1 for i in ids if code_by_id[i].correct),
        },
        "input_tokens": {
            "direct": sum(direct_by_id[i].input_tokens for i in ids),
            "code_mode": sum(code_by_id[i].input_tokens for i in ids),
        },
        "verdict": verdict(direct, code_mode).value,
    }


_UNFINISHED_STATUSES = frozenset({"not run", "interrupted"})
_OUTCOMES = frozenset({"completed", "cap_reached"})


def rows_from_compare_report(doc: object, arm: str) -> tuple[list[TaskRow], bool]:
    """Rows from one cs-compare report.json of the named arm, and whether it stopped at its
    cap. Reads only each entry's task, status, overall, input_tokens_total and invocations."""
    if not (
        isinstance(doc, dict)
        and doc.get("arm") == arm
        and isinstance(doc.get("tasks"), list)
        and doc.get("outcome") in _OUTCOMES
    ):
        raise ReportError(ReportRefusal.ARM_REPORT_INVALID)
    rows = []
    for entry in doc["tasks"]:
        if not isinstance(entry, dict):
            raise ReportError(ReportRefusal.ARM_REPORT_INVALID)
        try:
            tokens = entry["input_tokens_total"]
            finished = (
                entry["status"] not in _UNFINISHED_STATUSES
                and entry["overall"] is not None
                and tokens is not None
            )
            rows.append(
                TaskRow(
                    task=entry["task"],
                    finished=finished,
                    correct=entry["overall"] is True,
                    input_tokens=0 if tokens is None else tokens,
                    model_calls=entry["invocations"],
                )
            )
        except (KeyError, TypeError, ReportError):
            raise ReportError(ReportRefusal.ARM_REPORT_INVALID) from None
    return rows, doc["outcome"] == "cap_reached"


def check_output_path(path: Path) -> Path:
    """The resolved output path, refused when inside the repository or already present."""
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        raise ReportError(ReportRefusal.OUTPUT_UNWRITABLE) from None
    if cs_task_replay.inside_repository(resolved):
        raise ReportError(ReportRefusal.OUTPUT_INSIDE_REPOSITORY)
    if resolved.exists():
        raise ReportError(ReportRefusal.OUTPUT_EXISTS)
    return resolved
