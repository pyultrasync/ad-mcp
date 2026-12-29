"""Summarize scale-and-reuse run directories (rows.jsonl) into markdown tables (stdout).

Usage: python poc/scale_summarize.py DIR [DIR ...]
admissions.jsonl (written by C+v runs) is read from each DIR that has one.
execution_record.jsonl, when present, gives each condition's typed task-event counts.
Library reuse per family and per-condition reuse totals (C, C+v, D) follow the task-event table.
Later-segment lines (rows whose segment is "later") follow the reuse totals.
Repeated demand per condition (demand events whose repeat_of is set) follows the later-segment
lines.
Last, one line per run names its correctness source: ground_truth.jsonl (GROUND_TRUTH_FILE) when
the run has one, else rows.jsonl; the correct column and the correct= counts come from that source.
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

from ad_mcp import record

_COLS = ("turns", "tool_calls", "input_tokens", "output_tokens", "cost_usd", "wall_ms")
GROUND_TRUTH_FILE = "ground_truth.jsonl"  # equal to scale_harness.GROUND_TRUTH_FILE; pinned by test
ROWS_SOURCE = "rows.jsonl"
_VERDICTS = {"pass": True, "fail": False}


def _rows(dirs: list[str]) -> list[dict]:
    rows = []
    for d in dirs:
        for line in (Path(d) / "rows.jsonl").open():
            row = json.loads(line)
            row["_run"] = Path(d).name
            rows.append(row)
    return rows


def correctness_source(dirs: list[str], rows: list[dict]) -> dict[str, str]:
    """Set each row's _correct from its run's GROUND_TRUTH_FILE when the run has one, else from
    its correct; return run -> the source used (GROUND_TRUTH_FILE or ROWS_SOURCE).

    The record's checked entries pair with the run's rows by position: the harness writes one
    entry per row in row order. ValueError, never a fallback, when the task_run_ids differ
    (including an empty record) or a verdict is not pass or fail.
    """
    sources = {}
    for d in dirs:
        run = Path(d).name
        sel = [r for r in rows if r["_run"] == run]
        path = Path(d) / GROUND_TRUTH_FILE
        if not path.is_file():
            for r in sel:
                r["_correct"] = r["correct"]
            sources[run] = ROWS_SOURCE
            continue
        checked = [e for e in map(json.loads, path.open()) if e["kind"] == "checked"]
        if [e["task_run_id"] for e in checked] != [r["task_run_id"] for r in sel]:
            raise ValueError(f"{path}: checked entries do not match the rows of {run}")
        for r, e in zip(sel, checked):
            if e["verdict"] not in _VERDICTS:
                raise ValueError(f"{path}: verdict {e['verdict']!r} is not pass or fail")
            r["_correct"] = _VERDICTS[e["verdict"]]
        sources[run] = GROUND_TRUTH_FILE
    return sources


def _line(label: str, sel: list[dict]) -> str:
    mean = {c: statistics.mean(r.get(c, 0) for r in sel) for c in _COLS}
    return (
        f"| {label} | {sum(r['_correct'] for r in sel)}/{len(sel)} | {mean['turns']:.1f} "
        f"| {mean['tool_calls']:.1f} | {mean['input_tokens']:.0f} | {mean['output_tokens']:.0f} "
        f"| {mean['cost_usd']:.4f} | {statistics.median(r['wall_ms'] for r in sel):.0f} |"
    )


def reuse_by_family(rows: list[dict]) -> dict[tuple[str, str, str], tuple[int, int]]:
    """(run, family, condition) -> (cache hits, incorrect reuses), for rows that carry cache_hit.

    A hit is an incorrect reuse when its answer differs from the row's fixture ground truth.
    """
    out: dict[tuple[str, str, str], tuple[int, int]] = {}
    for r in rows:
        if "cache_hit" not in r:
            continue
        key = (r["_run"], r["family"], r["condition"])
        hits, wrong = out.get(key, (0, 0))
        if r["cache_hit"]:
            hits, wrong = hits + 1, wrong + (r["answer"] != r["expected"])
        out[key] = (hits, wrong)
    return out


_OUTCOMES = ("retrieved", "miss", "wrong_retrieval")


def _admissions(dirs: list[str]) -> list[dict]:
    """admissions.jsonl records of every DIR that has the file, each tagged with its run."""
    records = []
    for d in dirs:
        path = Path(d) / "admissions.jsonl"
        if not path.is_file():
            continue
        for line in path.open():
            entry = json.loads(line)
            entry["_run"] = Path(d).name
            records.append(entry)
    return records


def admissions_refused(
    admissions: list[dict], rows: list[dict]
) -> dict[tuple[str, str, str], int]:
    """(run, family, condition) -> admissions refused (admitted is False).

    The condition is the one on the row with the same run and task_run_id; "no_row" when absent.
    """
    conditions = {(r["_run"], r.get("task_run_id")): r["condition"] for r in rows}
    out: dict[tuple[str, str, str], int] = {}
    for a in admissions:
        cond = conditions.get((a["_run"], a["task_run_id"]), "no_row")
        key = (a["_run"], a["family"], cond)
        out[key] = out.get(key, 0) + (a["admitted"] is False)
    return out


def retrieval_by_family(rows: list[dict]) -> dict[tuple[str, str, str], tuple[int, int, int]]:
    """(run, family, condition) -> (retrieved, miss, wrong_retrieval), for rows with retrieval."""
    out: dict[tuple[str, str, str], tuple[int, int, int]] = {}
    for r in rows:
        if "retrieval" not in r:
            continue
        key = (r["_run"], r["family"], r["condition"])
        counts = list(out.get(key, (0, 0, 0)))
        counts[_OUTCOMES.index(r["retrieval"]["outcome"])] += 1
        out[key] = tuple(counts)
    return out


_REUSE_FIELDS = {"C": "cache_hit", "C+v": "cache_hit", "D": "reused"}


def library_reuse_by_family(rows: list[dict]) -> dict[tuple[str, str, str], tuple[int, int]]:
    """(run, family, condition) -> (library hits, incorrect reuses), for library rows (condition D) that carry reused."""
    out: dict[tuple[str, str, str], tuple[int, int]] = {}
    for r in rows:
        if _REUSE_FIELDS.get(r["condition"]) != "reused" or "reused" not in r:
            continue
        key = (r["_run"], r["family"], r["condition"])
        hits, wrong = out.get(key, (0, 0))
        if r["reused"]:
            hits, wrong = hits + 1, wrong + (r["answer"] != r["expected"])
        out[key] = (hits, wrong)
    return out


def reuse_totals(rows: list[dict]) -> dict[tuple[str, str], tuple[int, int]]:
    """(run, condition) -> (reuse hits, incorrect reuses) for each condition in _REUSE_FIELDS; rows lacking the condition's field are skipped."""
    out: dict[tuple[str, str], tuple[int, int]] = {}
    for r in rows:
        field = _REUSE_FIELDS.get(r["condition"])
        if field is None or field not in r:
            continue
        key = (r["_run"], r["condition"])
        hits, wrong = out.get(key, (0, 0))
        if r[field]:
            hits, wrong = hits + 1, wrong + (r["answer"] != r["expected"])
        out[key] = (hits, wrong)
    return out


NO_SEGMENTS = "later segment: no rows carry segment later"


def later_segment_lines(rows: list[dict]) -> list[str]:
    """One line per (run, condition) over rows whose segment is "later"; [NO_SEGMENTS] when none.

    Cost and correctness use the whole-run basis (sum of cost_usd, sum of correct); reuse counts
    come from reuse_totals over the later rows only.
    """
    later = [r for r in rows if r.get("segment") == "later"]
    if not later:
        return [NO_SEGMENTS]
    totals = reuse_totals(later)
    lines = []
    for run, cond in sorted({(r["_run"], r["condition"]) for r in later}):
        sel = [r for r in later if (r["_run"], r["condition"]) == (run, cond)]
        correct = sum(r["correct"] for r in sel)
        cost = sum(r["cost_usd"] for r in sel)
        per_correct = f"{cost / correct:.4f}" if correct else "undefined"
        line = (
            f"{run} {cond} later: tasks={len(sel)} correct={correct} "
            f"correctness_rate={correct / len(sel):.4f} cost_per_correct_usd={per_correct}"
        )
        if (run, cond) in totals:
            hits, wrong = totals[(run, cond)]
            line += f" reuse_hits={hits} incorrect_reuse={wrong}"
        lines.append(line)
    return lines


_KINDS = ("demand", "attempt", "generation", "reuse_hit", "result")
NO_TASK_EVENTS = "no task events in record"


def task_counts(dirs: list[str], rows: list[dict]) -> dict[tuple[str, str], dict[str, int] | None]:
    """(run, condition) -> count of each _KINDS event in the run's execution_record.jsonl, or None
    when the condition has none of them (records written before the task events existed).

    The condition is the one on the row with the same run and task_run_id as the event's task_id;
    "no_row" when absent. Each record line is counted once; other kinds are ignored.
    """
    conditions = {(r["_run"], r.get("task_run_id")): r["condition"] for r in rows}
    out: dict[tuple[str, str], dict[str, int] | None] = {
        (r["_run"], r["condition"]): None for r in rows
    }
    for d in dirs:
        run = Path(d).name
        for event in record.read(Path(d) / "execution_record.jsonl"):
            if event["kind"] not in _KINDS:
                continue
            key = (run, conditions.get((run, event["task_id"]), "no_row"))
            counts = out.get(key) or dict.fromkeys(_KINDS, 0)
            counts[event["kind"]] += 1
            out[key] = counts
    return out


NO_DEMAND_EVENTS = "no demand events in record"


def repeated_demand(dirs: list[str], rows: list[dict]) -> dict[tuple[str, str], int | None]:
    """(run, condition) -> demand events whose repeat_of is not None, or None when the condition
    has no demand events (records written before the demand events existed).

    Counting rule 1, EXPERIMENT.md section 6: each demand event is counted once. The condition is
    the one on the row with the same run and task_run_id as the event's task_id; "no_row" when
    absent.
    """
    conditions = {(r["_run"], r.get("task_run_id")): r["condition"] for r in rows}
    out: dict[tuple[str, str], int | None] = {(r["_run"], r["condition"]): None for r in rows}
    for d in dirs:
        run = Path(d).name
        for event in record.read(Path(d) / "execution_record.jsonl"):
            if event["kind"] != "demand":
                continue
            key = (run, conditions.get((run, event["task_id"]), "no_row"))
            out[key] = (out.get(key) or 0) + (event["repeat_of"] is not None)
    return out


def main() -> None:
    dirs = sys.argv[1:]
    rows = _rows(dirs)
    sources = correctness_source(dirs, rows)
    print(
        "| family / condition | correct | turns | tool calls | input tok | output tok "
        "| cost USD | median wall ms |"
    )
    print("|---|---|---|---|---|---|---|---|")
    keys = sorted({(r["_run"], r["family"], r["condition"]) for r in rows})
    for run, fam, cond in keys:
        sel = [r for r in rows if (r["_run"], r["family"], r["condition"]) == (run, fam, cond)]
        print(_line(f"{run} {fam} {cond}", sel))
    for run, cond in sorted({(r["_run"], r["condition"]) for r in rows}):
        sel = [r for r in rows if (r["_run"], r["condition"]) == (run, cond)]
        print(_line(f"**{run} all {cond}**", sel))
    print()
    for run, cond in sorted({(r["_run"], r["condition"]) for r in rows}):
        sel = [r for r in rows if (r["_run"], r["condition"]) == (run, cond)]
        line = (
            f"{run} {cond}: runs={len(sel)} correct={sum(r['_correct'] for r in sel)} "
            f"total_cost_usd={sum(r['cost_usd'] for r in sel):.4f} "
            f"model_calls={sum(r.get('generated', r['attempts']) for r in sel)} "
            f"errors={sum(len(r['errors']) for r in sel)}"
        )
        if cond == "C":
            hits = [r for r in sel if r.get("cache_hit")]
            line += f" cache_hits={len(hits)} incorrect_reuse={sum(not r['correct'] for r in hits)}"
        print(line)
    print()
    for (run, fam, cond), (hits, wrong) in sorted(reuse_by_family(rows).items()):
        print(f"{run} {fam} {cond}: cache_hits={hits} incorrect_reuse={wrong}")
    print()
    refused = admissions_refused(_admissions(dirs), rows)
    if refused:
        print("| run | family | condition | admissions refused |")
        print("|---|---|---|---|")
        for (run, fam, cond), n in sorted(refused.items()):
            print(f"| {run} | {fam} | {cond} | {n} |")
    else:
        print("admissions refused: no admissions.jsonl records")
    print()
    outcomes = retrieval_by_family(rows)
    if outcomes:
        print("| run | family | condition | retrieved | miss | wrong_retrieval |")
        print("|---|---|---|---|---|---|")
        for (run, fam, cond), (hit, miss, wrong) in sorted(outcomes.items()):
            print(f"| {run} | {fam} | {cond} | {hit} | {miss} | {wrong} |")
    else:
        print("retrieval outcomes: no retrieval records")
    print()
    print("| run | condition | demand | attempt | generation | reuse_hit | result |")
    print("|---|---|---|---|---|---|---|")
    for (run, cond), counts in sorted(task_counts(dirs, rows).items()):
        cells = (
            [NO_TASK_EVENTS] * len(_KINDS) if counts is None else [str(counts[k]) for k in _KINDS]
        )
        print(f"| {run} | {cond} | " + " | ".join(cells) + " |")
    print()
    library = library_reuse_by_family(rows)
    if library:
        for (run, fam, cond), (hits, wrong) in sorted(library.items()):
            print(f"{run} {fam} {cond}: library_hits={hits} incorrect_reuse={wrong}")
    else:
        print("library reuse: no library rows")
    print()
    totals = reuse_totals(rows)
    if totals:
        for (run, cond), (hits, wrong) in sorted(totals.items()):
            print(f"{run} {cond} total: reuse_hits={hits} incorrect_reuse={wrong}")
    else:
        print("reuse totals: no reusing conditions")
    print()
    for line in later_segment_lines(rows):
        print(line)
    print()
    print("| run | condition | repeated demand |")
    print("|---|---|---|")
    for (run, cond), n in sorted(repeated_demand(dirs, rows).items()):
        print(f"| {run} | {cond} | {NO_DEMAND_EVENTS if n is None else n} |")
    print()
    for run, source in sorted(sources.items()):
        print(f"{run} correctness source: {source}")


if __name__ == "__main__":
    main()
