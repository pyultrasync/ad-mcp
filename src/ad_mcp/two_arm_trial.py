"""Both arms of a real-upstream task file under one model call cap, with the verdict.

The arms run task by task, the direct arm first, so a cap that runs out leaves whole pairs
behind. Both must hold the same ``direct_arm.CallBudget``. The verdict is
``arm_compare_report``'s own rule over the two arms' results. This module opens no upstream,
calls no model itself and reads no setting.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ad_mcp import arm_compare_report, real_upstream_tasks, store
from ad_mcp.direct_arm import DirectArmError, DirectArmRun

CAP_MAX = 200  # Q5 of the owner entry of 2026-12-22; a code constant, not a setting

_CAP_STOPPED = frozenset({DirectArmRun.Status.CAP_REACHED.value, DirectArmRun.Status.NOT_RUN.value})
_UNFINISHED = _CAP_STOPPED | {DirectArmRun.Status.MODEL_FAILED.value}


def _rows(
    tasks: Sequence[real_upstream_tasks.RealTask], arm: DirectArmRun
) -> list[arm_compare_report.TaskRow]:
    """One row per task. A task whose programs all failed is finished and wrong; one stopped by
    the cap or a failed model call, or with no token count, is unfinished."""
    rows = []
    for task, entry in zip(tasks, arm.report()["tasks"], strict=True):
        tokens = entry["input_tokens_total"]
        finished = entry["status"] not in _UNFINISHED and tokens is not None
        correct = (
            finished
            and task.id in arm.answers
            and real_upstream_tasks.check_answer(task, arm.answers[task.id])
            is real_upstream_tasks.AnswerResult.PASS
        )
        rows.append(
            arm_compare_report.TaskRow(
                task=task.id,
                finished=finished,
                correct=correct,
                input_tokens=0 if tokens is None else tokens,
                model_calls=entry["model_calls"],
            )
        )
    return rows


def _results(
    name: str, arm: DirectArmRun, rows: Sequence[arm_compare_report.TaskRow]
) -> list[dict[str, Any]]:
    """The arm's value-free entries, each with its arm and correct, wrong or unfinished."""
    return [
        {
            **entry,
            "arm": name,
            "result": ("correct" if row.correct else "wrong") if row.finished else "unfinished",
        }
        for entry, row in zip(arm.report()["tasks"], rows, strict=True)
    ]


def run(
    direct: DirectArmRun,
    code_mode: DirectArmRun,
    *,
    tasks: Sequence[real_upstream_tasks.RealTask],
    cap: int,
    out: Path,
) -> dict[str, Any]:
    """Run both arms, write ``out/report.json`` and return it: the two-arm report plus
    ``results``, one entry per arm and task. Raises ``DirectArmError``."""
    direct.start()
    code_mode.start()
    for index in range(len(tasks)):
        if not (direct.run_at(index) and code_mode.run_at(index)):
            break
    direct_rows, code_rows = _rows(tasks, direct), _rows(tasks, code_mode)
    results = _results("direct", direct, direct_rows) + _results("code_mode", code_mode, code_rows)
    report = arm_compare_report.build_report(
        direct_rows,
        code_rows,
        cap=cap,
        stopped_at_cap=any(entry["status"] in _CAP_STOPPED for entry in results),
        cap_max=CAP_MAX,
    )
    report["results"] = results
    data = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        store._replace_atomically(out / "report.json", data, mode=0o600)
    except OSError:
        raise DirectArmError(DirectArmError.Reason.OUTPUT_UNWRITABLE) from None
    return report
