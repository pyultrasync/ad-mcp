"""Summary tables in poc/scale_summarize.py; existing output pinned from the pre-change script."""

from __future__ import annotations

import ast
import importlib
import json
import sys
from pathlib import Path

import pytest

from ad_mcp import record

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
F1, N1 = "f1_open_total", "n1_paid_total"


@pytest.fixture
def summarize(monkeypatch):
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    monkeypatch.delitem(sys.modules, "scale_summarize", raising=False)
    return importlib.import_module("scale_summarize")


def _row(cond, task, family, correct, generated, outcome=None, snippet_family=None) -> dict:
    row = {
        "task_run_id": f"{cond}-{task}-r0",
        "condition": cond,
        "task": task,
        "family": family,
        "rep": 0,
        "executor": "monty",
        "correct": correct,
        "answer": {"v": 1},
        "expected": {"v": 1 if correct else 2},
        "attempts": 1,
        "errors": [],
        "generated": generated,
        "cache_hit": generated == 0,
        "input_tokens": 100,
        "output_tokens": 10,
        "cost_usd": 0.002 * generated,
        "turns": generated,
        "api_ms": 0,
        "wall_ms": 50.0,
        "tool_calls": 1,
        "tool_errors": 0,
        "refusals": 0,
    }
    if outcome is not None:
        row["retrieval"] = {
            "outcome": outcome,
            "task_family": family,
            "snippet_family": snippet_family,
        }
    return row


ROWS = [
    _row("C", "f1_open_total_i0", F1, True, 1, "miss"),
    _row("C+v", "f1_open_total_i0", F1, True, 1, "miss"),
    _row("C", "n1_paid_total_i0", N1, False, 0, "wrong_retrieval", F1),
    _row("C+v", "n1_paid_total_i0", N1, False, 1, "miss"),
    _row("C+v", "f1_open_total_i1", F1, True, 0, "retrieved", F1),
    _row("C+v", "n1_paid_total_i1", N1, False, 0, "wrong_retrieval", F1),
]

ADMISSIONS = [
    {
        "task_run_id": "C+v-f1_open_total_i0-r0",
        "family": F1,
        "snippet_sha256": "a" * 64,
        "admitted": True,
        "reason": None,
    },
    {
        "task_run_id": "C+v-n1_paid_total_i0-r0",
        "family": N1,
        "snippet_sha256": "b" * 64,
        "admitted": False,
        "reason": "acceptance_failed",
    },
]

EXISTING = """\
| family / condition | correct | turns | tool calls | input tok | output tok | cost USD | median wall ms |
|---|---|---|---|---|---|---|---|
| r1 f1_open_total C | 1/1 | 1.0 | 1.0 | 100 | 10 | 0.0020 | 50 |
| r1 f1_open_total C+v | 2/2 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |
| r1 n1_paid_total C | 0/1 | 0.0 | 1.0 | 100 | 10 | 0.0000 | 50 |
| r1 n1_paid_total C+v | 0/2 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |
| **r1 all C** | 1/2 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |
| **r1 all C+v** | 2/4 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |

r1 C: runs=2 correct=1 total_cost_usd=0.0020 model_calls=1 errors=0 cache_hits=1 incorrect_reuse=1
r1 C+v: runs=4 correct=2 total_cost_usd=0.0040 model_calls=2 errors=0

r1 f1_open_total C: cache_hits=0 incorrect_reuse=0
r1 f1_open_total C+v: cache_hits=1 incorrect_reuse=0
r1 n1_paid_total C: cache_hits=1 incorrect_reuse=1
r1 n1_paid_total C+v: cache_hits=1 incorrect_reuse=1
"""

NEW_TABLES = """
| run | family | condition | admissions refused |
|---|---|---|---|
| r1 | f1_open_total | C+v | 0 |
| r1 | n1_paid_total | C+v | 1 |

| run | family | condition | retrieved | miss | wrong_retrieval |
|---|---|---|---|---|---|
| r1 | f1_open_total | C | 0 | 1 | 0 |
| r1 | f1_open_total | C+v | 1 | 1 | 0 |
| r1 | n1_paid_total | C | 0 | 0 | 1 |
| r1 | n1_paid_total | C+v | 0 | 1 | 1 |
"""

NO_RECORDS = "\nadmissions refused: no admissions.jsonl records\n\nretrieval outcomes: no retrieval records\n"
ABSENT = "no task events in record"
TASK_ABSENT = (
    "\n| run | condition | demand | attempt | generation | reuse_hit | result |\n"
    "|---|---|---|---|---|---|---|\n"
    "| r1 | C | " + " | ".join([ABSENT] * 5) + " |\n"
    "| r1 | C+v | " + " | ".join([ABSENT] * 5) + " |\n"
)
REUSE_TAIL = (
    "\nlibrary reuse: no library rows\n"
    "\nr1 C total: reuse_hits=1 incorrect_reuse=1\n"
    "r1 C+v total: reuse_hits=2 incorrect_reuse=1\n"
)
NO_SEGMENTS_TAIL = "\nlater segment: no rows carry segment later\n"
REPEAT_HEADER = "\n| run | condition | repeated demand |\n|---|---|---|\n"
REPEAT_ABSENT = (
    REPEAT_HEADER
    + "| r1 | C | no demand events in record |\n"
    + "| r1 | C+v | no demand events in record |\n"
)
SOURCE_ROWS_R1 = "\nr1 correctness source: rows.jsonl\n"
SOURCE_RECORD_R1 = "\nr1 correctness source: ground_truth.jsonl\n"


def _write(run_dir: Path, rows: list[dict], admissions: list[dict] | None) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "rows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    if admissions is not None:
        (run_dir / "admissions.jsonl").write_text("".join(json.dumps(a) + "\n" for a in admissions))


def _ground_truth(run_dir: Path, rows: list[dict], verdicts: dict | None = None) -> None:
    verdicts = verdicts or {}
    (run_dir / "ground_truth.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "kind": "checked",
                    "task_run_id": r["task_run_id"],
                    "task": r["task"],
                    "verdict": verdicts.get(r["task_run_id"], "pass" if r["correct"] else "fail"),
                    "checker_version": "exact-equality-v1",
                }
            )
            + "\n"
            for r in rows
        )
    )


def _main(summarize, monkeypatch, capsys, run_dir: Path) -> str:
    monkeypatch.setattr(sys, "argv", ["scale_summarize", str(run_dir)])
    capsys.readouterr()
    summarize.main()
    return capsys.readouterr().out


def test_new_tables_follow_unchanged_existing_output(summarize, monkeypatch, capsys, tmp_path):
    """Fails if the existing output changes or the tables after it are missing, wrong or misplaced."""
    _write(tmp_path / "r1", ROWS, ADMISSIONS)
    assert _main(summarize, monkeypatch, capsys, tmp_path / "r1") == (
        EXISTING
        + NEW_TABLES
        + TASK_ABSENT
        + REUSE_TAIL
        + NO_SEGMENTS_TAIL
        + REPEAT_ABSENT
        + SOURCE_ROWS_R1
    )


def test_counts_match_hand_derived(summarize, tmp_path):
    """Fails if refused-admission or retrieval-outcome counts differ from the hand-derived ones."""
    d = tmp_path / "r1"
    _write(d, ROWS, ADMISSIONS)
    rows = summarize._rows([str(d)])
    assert summarize.admissions_refused(summarize._admissions([str(d)]), rows) == {
        ("r1", F1, "C+v"): 0,
        ("r1", N1, "C+v"): 1,
    }
    assert summarize.retrieval_by_family(rows) == {
        ("r1", F1, "C"): (0, 1, 0),
        ("r1", F1, "C+v"): (1, 1, 0),
        ("r1", N1, "C"): (0, 0, 1),
        ("r1", N1, "C+v"): (0, 1, 1),
    }


def test_missing_records_print_markers_and_existing_output_unchanged(
    summarize, monkeypatch, capsys, tmp_path
):
    """Fails if missing admissions or retrieval records crash, print no marker, or alter output."""
    rows = [{k: v for k, v in r.items() if k != "retrieval"} for r in ROWS]
    _write(tmp_path / "r1", rows, None)
    assert _main(summarize, monkeypatch, capsys, tmp_path / "r1") == (
        EXISTING
        + NO_RECORDS
        + TASK_ABSENT
        + REUSE_TAIL
        + NO_SEGMENTS_TAIL
        + REPEAT_ABSENT
        + SOURCE_ROWS_R1
    )


def test_admission_without_row_counted_under_no_row(summarize):
    """Fails if an admission with no matching row is dropped or given a guessed condition."""
    assert summarize.admissions_refused([{**ADMISSIONS[1], "_run": "r1"}], []) == {
        ("r1", N1, "no_row"): 1
    }


def test_record_counts_match_rows_for_every_condition(summarize, monkeypatch, capsys, tmp_path):
    """Fails if record-derived counts for A, B, C, C+v or D differ from the rows or the literal."""
    d = tmp_path / "r2"
    task = "f1_open_total_i0"
    shape = {"A": (1, 0, False), "B": (2, 2, False), "C": (1, 0, True), "C+v": (1, 1, False)}
    shape["D"] = (1, 0, True)
    rows = [
        {
            **_row(cond, task, F1, True, generated),
            "task_run_id": f"{cond}-{task}-r0",
            "attempts": attempts,
            "generated": generated,
            "cache_hit": cache_hit,
        }
        for cond, (attempts, generated, cache_hit) in shape.items()
    ]
    _write(d, rows, None)
    path = d / "execution_record.jsonl"
    task_events = importlib.import_module("task_events")
    demand_task = {"family": F1, "params": {}}

    a = task_events.TaskEvents(path, f"A-{task}-r0")
    a.demand(demand_task)
    a.direct([])
    a.result({"v": 1}, [])

    b = task_events.TaskEvents(path, f"B-{task}-r0")
    b.demand(demand_task)
    b.generation(True)
    b.attempt(1, "error", "x", "monty_executor")
    b.generation(True)
    b.attempt(2, "ok", None, "monty_executor")
    b.result({"v": 1}, [])

    c = task_events.TaskEvents(path, f"C-{task}-r0")
    c.demand(demand_task)
    c.reuse_hit()
    c.attempt(1, "ok", None, "monty_executor")
    c.result({"v": 1}, [])

    cv = task_events.TaskEvents(path, f"C+v-{task}-r0")
    cv.demand(demand_task)
    cv.generation(True)
    cv.attempt(1, "ok", None, "monty_executor")
    cv.result({"v": 1}, [])

    def _d(kind, **fields):
        record.append(
            path,
            record.make_event(
                kind=kind,
                session_id="poc-d-standin",
                task_id=f"D-{task}-r0",
                caller="local",
                provenance_ref="poc-condition-d",
                **fields,
            ),
        )

    _d("reuse_hit")
    _d("demand", intent_key={"family": F1, "parameters": {}})
    _d("attempt", attempt_no=1, attempt_kind="first", outcome="ok", executor="monty_executor")
    _d("result", outcome="ok")

    for kind, fields in (("tool_call", {"tool": "ledger.list_invoices"}), ("refusal", {})):
        record.append(
            path,
            record.make_event(
                kind=kind,
                session_id="poc-session",
                task_id=f"B-{task}-r0",
                caller="local",
                provenance_ref="poc-scale-harness",
                **fields,
            ),
        )

    counts = summarize.task_counts([str(d)], summarize._rows([str(d)]))
    assert counts == {
        ("r2", "A"): {"demand": 1, "attempt": 1, "generation": 0, "reuse_hit": 0, "result": 1},
        ("r2", "B"): {"demand": 1, "attempt": 2, "generation": 2, "reuse_hit": 0, "result": 1},
        ("r2", "C"): {"demand": 1, "attempt": 1, "generation": 0, "reuse_hit": 1, "result": 1},
        ("r2", "C+v"): {"demand": 1, "attempt": 1, "generation": 1, "reuse_hit": 0, "result": 1},
        ("r2", "D"): {"demand": 1, "attempt": 1, "generation": 0, "reuse_hit": 1, "result": 1},
    }
    from_rows: dict = {}
    for r in rows:
        k = from_rows.setdefault(
            ("r2", r["condition"]),
            {"demand": 0, "attempt": 0, "generation": 0, "reuse_hit": 0, "result": 0},
        )
        k["demand"] += 1
        k["attempt"] += r["attempts"]
        k["generation"] += r["generated"]
        k["reuse_hit"] += int(r["cache_hit"])
        k["result"] += 1
    assert counts == from_rows

    lines = _main(summarize, monkeypatch, capsys, d).splitlines()
    assert lines.count("| r2 | A | 1 | 1 | 0 | 0 | 1 |") == 1
    assert lines.count("| r2 | D | 1 | 1 | 0 | 1 | 1 |") == 1


@pytest.mark.parametrize("state", ["missing", "empty", "other_kinds_only"])
def test_no_task_events_is_absence_not_zero(summarize, monkeypatch, capsys, tmp_path, state):
    """Fails if a run with no task events is counted as zero instead of marked absent."""
    d = tmp_path / "r1"
    _write(d, [_row("C", "f1_open_total_i0", F1, True, 1)], None)
    path = d / "execution_record.jsonl"
    if state == "empty":
        path.write_text("")
    elif state == "other_kinds_only":
        record.append(
            path,
            record.make_event(
                kind="tool_call",
                session_id="poc-session",
                task_id="C-f1_open_total_i0-r0",
                caller="local",
                provenance_ref="poc-scale-harness",
                tool="ledger.list_invoices",
            ),
        )
    assert summarize.task_counts([str(d)], summarize._rows([str(d)])) == {("r1", "C"): None}
    lines = _main(summarize, monkeypatch, capsys, d).splitlines()
    start = lines.index("| run | condition | demand | attempt | generation | reuse_hit | result |")
    assert lines[start + 2 : lines.index("", start)] == [
        "| r1 | C | " + " | ".join(["no task events in record"] * 5) + " |"
    ]


def test_committed_runs_report_absence(summarize, monkeypatch, capsys):
    """Fails if a committed run without task events shows a count instead of the absence marker."""
    base = Path(__file__).resolve().parents[1] / "docs/2026-10-25_poc-scale-and-reuse"
    dirs = [str(base / name) for name in ("run1", "run2_persisted")]
    monkeypatch.setattr(sys, "argv", ["scale_summarize", *dirs])
    capsys.readouterr()
    summarize.main()
    lines = capsys.readouterr().out.splitlines()
    start = lines.index("| run | condition | demand | attempt | generation | reuse_hit | result |")
    assert lines[start + 1] == "|---|---|---|---|---|---|---|"
    absent = " | ".join(["no task events in record"] * 5)
    assert [line for line in lines[start + 2 : lines.index("", start)] if line] == [
        f"| run1 | A | {absent} |",
        f"| run1 | B | {absent} |",
        f"| run1 | C | {absent} |",
        f"| run2_persisted | C | {absent} |",
    ]


PRE_CHANGE_R3 = (
    "| family / condition | correct | turns | tool calls | input tok | output tok | c"
    "ost USD | median wall ms |\n"
    "|---|---|---|---|---|---|---|---|\n"
    "| r3 f1_open_total A | 1/1 | 0.0 | 1.0 | 100 | 10 | 0.0000 | 50 |\n"
    "| r3 f1_open_total B | 1/1 | 1.0 | 1.0 | 100 | 10 | 0.0020 | 50 |\n"
    "| r3 f1_open_total C | 1/1 | 1.0 | 1.0 | 100 | 10 | 0.0020 | 50 |\n"
    "| r3 f1_open_total C+v | 2/2 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |\n"
    "| r3 f1_open_total D | 2/2 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |\n"
    "| r3 n1_paid_total C | 0/1 | 0.0 | 1.0 | 100 | 10 | 0.0000 | 50 |\n"
    "| r3 n1_paid_total D | 1/2 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |\n"
    "| **r3 all A** | 1/1 | 0.0 | 1.0 | 100 | 10 | 0.0000 | 50 |\n"
    "| **r3 all B** | 1/1 | 1.0 | 1.0 | 100 | 10 | 0.0020 | 50 |\n"
    "| **r3 all C** | 1/2 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |\n"
    "| **r3 all C+v** | 2/2 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |\n"
    "| **r3 all D** | 3/4 | 0.5 | 1.0 | 100 | 10 | 0.0010 | 50 |\n"
    "\n"
    "r3 A: runs=1 correct=1 total_cost_usd=0.0000 model_calls=0 errors=0\n"
    "r3 B: runs=1 correct=1 total_cost_usd=0.0020 model_calls=1 errors=0\n"
    "r3 C: runs=2 correct=1 total_cost_usd=0.0020 model_calls=1 errors=0 cache_hits=1"
    " incorrect_reuse=1\n"
    "r3 C+v: runs=2 correct=2 total_cost_usd=0.0020 model_calls=1 errors=0\n"
    "r3 D: runs=4 correct=3 total_cost_usd=0.0040 model_calls=2 errors=0\n"
    "\n"
    "r3 f1_open_total C: cache_hits=0 incorrect_reuse=0\n"
    "r3 f1_open_total C+v: cache_hits=1 incorrect_reuse=0\n"
    "r3 n1_paid_total C: cache_hits=1 incorrect_reuse=1\n"
    "\n"
    "admissions refused: no admissions.jsonl records\n"
    "\n"
    "retrieval outcomes: no retrieval records\n"
    "\n"
    "| run | condition | demand | attempt | generation | reuse_hit | result |\n"
    "|---|---|---|---|---|---|---|\n"
    "| r3 | A | no task events in record | no task events in record | no task events "
    "in record | no task events in record | no task events in record |\n"
    "| r3 | B | no task events in record | no task events in record | no task events "
    "in record | no task events in record | no task events in record |\n"
    "| r3 | C | no task events in record | no task events in record | no task events "
    "in record | no task events in record | no task events in record |\n"
    "| r3 | C+v | no task events in record | no task events in record | no task event"
    "s in record | no task events in record | no task events in record |\n"
    "| r3 | D | no task events in record | no task events in record | no task events "
    "in record | no task events in record | no task events in record |\n"
)


def test_library_and_reuse_totals_follow_unchanged_output(
    summarize, monkeypatch, capsys, tmp_path
):
    """Fails if existing output changes, or library lines or per-condition reuse totals are wrong, misplaced or emitted for A/B."""
    d = tmp_path / "r3"
    rows = []
    for cond, task, family, correct, generated, reused in [
        ("A", "f1_open_total_i0", F1, True, 0, None),
        ("B", "f1_open_total_i0", F1, True, 1, None),
        ("C", "f1_open_total_i0", F1, True, 1, None),
        ("C", "n1_paid_total_i0", N1, False, 0, None),
        ("C+v", "f1_open_total_i0", F1, True, 1, None),
        ("C+v", "f1_open_total_i1", F1, True, 0, None),
        ("D", "f1_open_total_i0", F1, True, 1, False),
        ("D", "f1_open_total_i1", F1, True, 0, True),
        ("D", "n1_paid_total_i0", N1, False, 0, True),
        ("D", "n1_paid_total_i1", N1, True, 1, True),
    ]:
        row = _row(cond, task, family, correct, generated)
        if cond in ("A", "B", "D"):
            del row["cache_hit"]
        if cond == "D":
            row["reused"] = reused
        rows.append(row)
    _write(d, rows, None)
    out = _main(summarize, monkeypatch, capsys, d)
    assert out.startswith(PRE_CHANGE_R3)
    assert out[len(PRE_CHANGE_R3) :] == (
        "\nr3 f1_open_total D: library_hits=1 incorrect_reuse=0\n"
        "r3 n1_paid_total D: library_hits=2 incorrect_reuse=1\n"
        "\nr3 C total: reuse_hits=1 incorrect_reuse=1\n"
        "r3 C+v total: reuse_hits=1 incorrect_reuse=0\n"
        "r3 D total: reuse_hits=3 incorrect_reuse=1\n"
        + NO_SEGMENTS_TAIL
        + REPEAT_HEADER
        + "".join(f"| r3 | {c} | no demand events in record |\n" for c in ("A", "B", "C", "C+v", "D"))
        + "\nr3 correctness source: rows.jsonl\n"
    )
    rows_read = summarize._rows([str(d)])
    assert summarize.reuse_totals(rows_read) == {
        ("r3", "C"): (1, 1),
        ("r3", "C+v"): (1, 0),
        ("r3", "D"): (3, 1),
    }
    assert summarize.library_reuse_by_family(rows_read) == {
        ("r3", F1, "D"): (1, 0),
        ("r3", N1, "D"): (2, 1),
    }
    assert not [
        line for line in out.splitlines() if line.startswith(("r3 A total", "r3 B total"))
    ]


def test_later_segment_lines_follow_unchanged_output(summarize, monkeypatch, capsys, tmp_path):
    """Fails if the existing output changes, or later lines are wrong, misplaced, or divide by zero."""
    rows = [
        dict(r, segment=s)
        for r, s in zip(ROWS, ["earlier", "later", "later", "earlier", "earlier", "later"])
    ]
    _write(tmp_path / "r1", rows, ADMISSIONS)
    assert _main(summarize, monkeypatch, capsys, tmp_path / "r1") == (
        EXISTING
        + NEW_TABLES
        + TASK_ABSENT
        + REUSE_TAIL
        + "\nr1 C later: tasks=1 correct=0 correctness_rate=0.0000 cost_per_correct_usd=undefined"
        " reuse_hits=1 incorrect_reuse=1\n"
        "r1 C+v later: tasks=2 correct=1 correctness_rate=0.5000 cost_per_correct_usd=0.0020"
        " reuse_hits=1 incorrect_reuse=1\n"
        + REPEAT_ABSENT
        + SOURCE_ROWS_R1
    )


def test_later_segment_reuse_comes_from_reuse_totals(summarize, monkeypatch):
    """Fails if later-segment reuse counts do not come from reuse_totals over the later rows only."""
    seen = []
    real = summarize.reuse_totals
    monkeypatch.setattr(summarize, "reuse_totals", lambda rs: seen.append(rs) or real(rs))
    rows = [
        dict(_row("C", "f1_open_total_i0", F1, True, 0), _run="r1", segment="later"),
        dict(_row("C", "f1_open_total_i1", F1, False, 0), _run="r1", segment="earlier"),
    ]
    summarize.later_segment_lines(rows)
    assert seen == [[rows[0]]]


def test_later_segment_omits_reuse_for_non_reusing_condition(summarize):
    """Fails if a non-reusing condition's later line carries reuse counts or a wrong cost basis."""
    row = _row("A", "f1_open_total_i0", F1, True, 1)
    del row["cache_hit"]
    assert summarize.later_segment_lines([dict(row, _run="r1", segment="later")]) == [
        "r1 A later: tasks=1 correct=1 correctness_rate=1.0000 cost_per_correct_usd=0.0020"
    ]


def test_earlier_only_rows_print_no_segments(summarize):
    """Fails if rows with no later segment print anything other than the single NO_SEGMENTS line."""
    assert summarize.later_segment_lines(
        [dict(_row("C", "f1_open_total_i0", F1, True, 1), _run="r1", segment="earlier")]
    ) == [summarize.NO_SEGMENTS]


def test_repeated_demand_counts_exact_repeats(summarize, monkeypatch, capsys, tmp_path):
    """Fails if repeats are miscounted, a 0 is shown as absent, or the earlier output changes."""
    d = tmp_path / "r1"
    _write(d, ROWS, ADMISSIONS)
    path = d / "execution_record.jsonl"
    task_events = importlib.import_module("task_events")
    repeats = {
        "C+v-f1_open_total_i1-r0": "C+v-f1_open_total_i0-r0",
        "C+v-n1_paid_total_i1-r0": "C+v-n1_paid_total_i0-r0",
    }
    for r in ROWS:
        task_events.TaskEvents(path, r["task_run_id"]).demand(
            {"family": r["family"], "params": {}}, repeat_of=repeats.get(r["task_run_id"])
        )
    rows = summarize._rows([str(d)])
    assert summarize.repeated_demand([str(d)], rows) == {("r1", "C"): 0, ("r1", "C+v"): 2}
    assert _main(summarize, monkeypatch, capsys, d) == (
        EXISTING
        + NEW_TABLES
        + "\n| run | condition | demand | attempt | generation | reuse_hit | result |\n"
        "|---|---|---|---|---|---|---|\n"
        "| r1 | C | 2 | 0 | 0 | 0 | 0 |\n"
        "| r1 | C+v | 4 | 0 | 0 | 0 | 0 |\n"
        + REUSE_TAIL
        + NO_SEGMENTS_TAIL
        + REPEAT_HEADER
        + "| r1 | C | 0 |\n| r1 | C+v | 2 |\n"
        + SOURCE_ROWS_R1
    )


@pytest.mark.parametrize("state", ["missing", "empty", "other_kinds_only"])
def test_no_demand_events_is_absence_not_zero(summarize, monkeypatch, capsys, tmp_path, state):
    """Fails if a condition with no demand events is counted as zero instead of marked absent."""
    d = tmp_path / "r1"
    _write(d, [_row("C", "f1_open_total_i0", F1, True, 1)], None)
    path = d / "execution_record.jsonl"
    if state == "empty":
        path.write_text("")
    elif state == "other_kinds_only":
        task_events = importlib.import_module("task_events")
        task_events.TaskEvents(path, "C-f1_open_total_i0-r0").result({"v": 1}, [])
    assert summarize.repeated_demand([str(d)], summarize._rows([str(d)])) == {("r1", "C"): None}
    lines = _main(summarize, monkeypatch, capsys, d).splitlines()
    assert lines[-3:] == [
        "| r1 | C | no demand events in record |",
        "",
        "r1 correctness source: rows.jsonl",
    ]


def test_repeated_demand_unmatched_and_non_demand(summarize, tmp_path):
    """Fails if an unmatched repeat is dropped, a result is counted, or an absent condition is 0."""
    d = tmp_path / "r1"
    _write(d, [_row("C", "f1_open_total_i0", F1, True, 1)], None)
    path = d / "execution_record.jsonl"
    task_events = importlib.import_module("task_events")
    task_events.TaskEvents(path, "X-unknown-r0").demand(
        {"family": F1, "params": {}}, repeat_of="X-earliest-r0"
    )
    task_events.TaskEvents(path, "C-f1_open_total_i0-r0").result({"v": 1}, [])
    assert summarize.repeated_demand([str(d)], summarize._rows([str(d)])) == {
        ("r1", "C"): None,
        ("r1", "no_row"): 1,
    }


def test_ground_truth_record_agreeing_gives_same_counts(summarize, monkeypatch, capsys, tmp_path):
    """Fails if an agreeing record changes any count or is not named as the correctness source."""
    d = tmp_path / "r1"
    _write(d, ROWS, ADMISSIONS)
    _ground_truth(d, ROWS)
    assert _main(summarize, monkeypatch, capsys, d) == (
        EXISTING
        + NEW_TABLES
        + TASK_ABSENT
        + REUSE_TAIL
        + NO_SEGMENTS_TAIL
        + REPEAT_ABSENT
        + SOURCE_RECORD_R1
    )
    rows = summarize._rows([str(d)])
    assert summarize.correctness_source([str(d)], rows) == {"r1": "ground_truth.jsonl"}
    assert [r["_correct"] for r in rows] == [r["correct"] for r in ROWS]


def test_output_before_source_lines_identical_with_and_without_record(
    summarize, monkeypatch, capsys, tmp_path
):
    """Fails if an agreeing record changes any output line before the source line."""
    _write(tmp_path / "a" / "r1", ROWS, ADMISSIONS)
    _write(tmp_path / "b" / "r1", ROWS, ADMISSIONS)
    _ground_truth(tmp_path / "b" / "r1", ROWS)
    without = _main(summarize, monkeypatch, capsys, tmp_path / "a" / "r1").splitlines()
    with_record = _main(summarize, monkeypatch, capsys, tmp_path / "b" / "r1").splitlines()
    assert without[-1] == "r1 correctness source: rows.jsonl"
    assert with_record[-1] == "r1 correctness source: ground_truth.jsonl"
    assert without[:-1] == with_record[:-1]


def test_ground_truth_record_overrides_rows_correctness(summarize, monkeypatch, capsys, tmp_path):
    """Fails if the record does not set correct counts, or moves incorrect reuse off the rows."""
    d = tmp_path / "r1"
    _write(d, ROWS, ADMISSIONS)
    _ground_truth(d, ROWS, {"C-n1_paid_total_i0-r0": "pass"})
    lines = _main(summarize, monkeypatch, capsys, d).splitlines()
    assert any(line.startswith("| r1 n1_paid_total C | 1/1 |") for line in lines)
    c_lines = [line for line in lines if line.startswith("r1 C: runs=2 correct=2 ")]
    assert len(c_lines) == 1
    assert c_lines[0].endswith("cache_hits=1 incorrect_reuse=1")
    assert "r1 n1_paid_total C: cache_hits=1 incorrect_reuse=1" in lines
    assert "r1 C total: reuse_hits=1 incorrect_reuse=1" in lines


def test_no_ground_truth_record_prints_rows_source(summarize, monkeypatch, capsys, tmp_path):
    """Fails if a run with no record does not end with exactly one rows.jsonl source line."""
    d = tmp_path / "r1"
    _write(d, ROWS, ADMISSIONS)
    lines = _main(summarize, monkeypatch, capsys, d).splitlines()
    assert lines[-1] == "r1 correctness source: rows.jsonl"
    assert len([line for line in lines if " correctness source: " in line]) == 1


@pytest.mark.parametrize("state", ["empty", "missing_entry", "wrong_order", "bad_verdict"])
def test_bad_ground_truth_record_fails_loud(summarize, monkeypatch, capsys, tmp_path, state):
    """Fails if a bad record falls back to rows or prints anything instead of raising ValueError."""
    d = tmp_path / "r1"
    _write(d, ROWS, ADMISSIONS)
    _ground_truth(d, ROWS)
    path = d / "ground_truth.jsonl"
    entries = path.read_text().splitlines(keepends=True)
    if state == "empty":
        entries = []
    elif state == "missing_entry":
        entries = entries[:-1]
    elif state == "wrong_order":
        entries = entries[::-1]
    else:
        _ground_truth(d, ROWS, {ROWS[0]["task_run_id"]: "maybe"})
        entries = path.read_text().splitlines(keepends=True)
    path.write_text("".join(entries))
    monkeypatch.setattr(sys, "argv", ["scale_summarize", str(d)])
    capsys.readouterr()
    with pytest.raises(ValueError):
        summarize.main()
    assert capsys.readouterr().out == ""


def test_ground_truth_file_matches_harness(summarize):
    """Fails if the summary's GROUND_TRUTH_FILE differs from the harness's literal."""
    tree = ast.parse((POC_DIR / "scale_harness.py").read_text())
    values = [
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "GROUND_TRUTH_FILE" for t in node.targets)
    ]
    assert values == [summarize.GROUND_TRUTH_FILE]
