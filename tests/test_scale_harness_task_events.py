"""Typed task events for conditions A, B, C and C+v in poc/scale_harness.py.

Hermetic: the model is a stand-in for run_cli, and the snippets run in the real
pydantic_monty package locally. scale_harness is imported inside the fixture only, never at
collection time, because importing it sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import collections
import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from ad_mcp import record, synthetic_tools

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
I0 = "f1_open_total_i0"
I1 = "f1_open_total_i1"
TASK_KINDS = {"demand", "attempt", "generation", "reuse_hit", "result"}
DICT_CODE = 'def run(tools, args):\n    return {"open_amount_cents": -1}\n'
OPEN_CODE = (
    "def run(tools, args):\n"
    '    r = tools.call("ledger/list_invoices", '
    '{"customer_id": args["customer_id"], "status": "open"})\n'
    '    return {"open_count": len(r.get("invoices", []))}\n'
)


@pytest.fixture
def poc(monkeypatch):
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in (
        "scale_harness",
        "scale_tasks",
        "harness",
        "condition_d",
        "lexical_retriever",
        "task_events",
    ):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("scale_harness")
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", module.scale_tasks.FIXTURE_PATH)
    return module


def _task(module, task_id):
    return next(t for t in module.scale_tasks.stream() if t["id"] == task_id)


def _reply(text) -> dict:
    return {"result": text, "usage": {}, "_wall_ms": 0.0}


def _python(code) -> dict:
    return _reply("```python\n" + code + "```")


def _stand_ins(monkeypatch, module, b_code=DICT_CODE, c_code=DICT_CODE):
    def fake_harness(prompt, system_prompt, extra, model, env=None):
        if system_prompt == module.harness.PROMPT_A:
            return _reply('{"open_amount_cents": 0}')
        return _python(b_code) if b_code is not None else _reply("no code here")

    def fake_c(prompt, system_prompt, extra, model, env=None):
        return _python(c_code)

    def fake_d(prompt, system_prompt, extra, model, env=None):
        fields = {
            "name": "invoices.sum_open_total",
            "summary": "Total of a customer's open invoices.",
            "docstring": _task(module, I0)["text"],
            "code": OPEN_CODE,
            "inputs": {"type": "object"},
            "outputs": {"type": "object"},
        }
        return _reply("```json\n" + json.dumps(fields) + "\n```")

    monkeypatch.setattr(module.harness, "run_cli", fake_harness)
    monkeypatch.setattr(module, "run_cli", fake_c)
    monkeypatch.setattr(module.condition_d, "run_cli", fake_d)


def _events(record_path, run_id) -> list:
    return [e for e in record.read(record_path) if e["task_id"] == run_id]


def _kinds(record_path, run_id) -> collections.Counter:
    return collections.Counter(e["kind"] for e in _events(record_path, run_id))


def _main(poc, monkeypatch, tmp_path, conditions, tasks) -> list:
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(tmp_path), "--conditions", ",".join(conditions)]
    monkeypatch.setattr(sys, "argv", [*argv, "--tasks", ",".join(tasks)])
    poc.main()
    return [json.loads(r) for r in (tmp_path / "rows.jsonl").read_text().splitlines()]


def _of(record_path, run_id, kind) -> list:
    return [e for e in _events(record_path, run_id) if e["kind"] == kind]


def test_condition_a_events_match_rows(poc, monkeypatch, tmp_path):
    """Fails if condition A stops writing one demand, one direct attempt and one result."""
    _stand_ins(monkeypatch, poc)
    (row,) = _main(poc, monkeypatch, tmp_path, ["A"], [I0])
    record_path = tmp_path / "execution_record.jsonl"
    kinds = _kinds(record_path, row["task_run_id"])
    assert kinds["demand"] == 1
    assert kinds["attempt"] == row["attempts"] == 1
    assert kinds["generation"] == 0
    assert kinds["reuse_hit"] == 0
    assert kinds["result"] == 1
    (attempt,) = _of(record_path, row["task_run_id"], "attempt")
    assert attempt["executor"] == "mcp_direct"


def test_condition_b_events_match_rows(poc, monkeypatch, tmp_path):
    """Fails if condition B's attempt or generation events diverge from its row's attempts."""
    _stand_ins(monkeypatch, poc)
    (row,) = _main(poc, monkeypatch, tmp_path, ["B"], [I0])
    record_path = tmp_path / "execution_record.jsonl"
    kinds = _kinds(record_path, row["task_run_id"])
    assert kinds["demand"] == 1
    assert kinds["attempt"] == row["attempts"]
    assert kinds["generation"] == row["attempts"]
    assert kinds["result"] == 1
    (result,) = _of(record_path, row["task_run_id"], "result")
    assert result["outcome"] == "ok"
    for event in _of(record_path, row["task_run_id"], "attempt"):
        assert event["executor"] == "monty_executor"


def test_condition_b_no_code_block_counted(poc, monkeypatch, tmp_path):
    """Fails if a reply without a code block is not counted as a failed attempt and generation."""
    _stand_ins(monkeypatch, poc, b_code=None)
    (row,) = _main(poc, monkeypatch, tmp_path, ["B"], [I0])
    record_path = tmp_path / "execution_record.jsonl"
    attempts = _of(record_path, row["task_run_id"], "attempt")
    assert len(attempts) == row["attempts"] == poc.harness.MAX_ATTEMPTS_B
    for event in attempts:
        assert (event["outcome"], event["error_type"]) == ("error", "no_code_block")
    generations = _of(record_path, row["task_run_id"], "generation")
    assert len(generations) == poc.harness.MAX_ATTEMPTS_B
    assert all(e["outcome"] == "error" for e in generations)
    (result,) = _of(record_path, row["task_run_id"], "result")
    assert result["outcome"] == "error"


def _assert_c_rows(record_path, rows):
    for row in rows:
        kinds = _kinds(record_path, row["task_run_id"])
        assert kinds["attempt"] == row["attempts"]
        assert kinds["generation"] == row["generated"]
        assert kinds["reuse_hit"] == int(row["cache_hit"])
        assert kinds["demand"] == 1
        assert kinds["result"] == 1
    assert [r["generated"] for r in rows] == [1, 0]


def test_condition_c_events_match_rows(poc, monkeypatch, tmp_path):
    """Fails if condition C's generation or reuse_hit events diverge from its rows."""
    _stand_ins(monkeypatch, poc)
    rows = _main(poc, monkeypatch, tmp_path, ["C"], [I0, I1])
    _assert_c_rows(tmp_path / "execution_record.jsonl", rows)


def test_condition_cv_events_match_rows(poc, monkeypatch, tmp_path):
    """Fails if condition C+v's generation or reuse_hit events diverge from its rows."""
    code = f"def run(tools, args):\n    return {_task(poc, I0)['expected']()!r}\n"
    _stand_ins(monkeypatch, poc, c_code=code)
    rows = _main(poc, monkeypatch, tmp_path, ["C+v"], [I0, I1])
    _assert_c_rows(tmp_path / "execution_record.jsonl", rows)


def test_condition_d_events_once_per_task(poc, monkeypatch, tmp_path):
    """Fails if D's task events are written twice or through the A/B/C/C+v writer."""
    _stand_ins(monkeypatch, poc)
    rows = _main(poc, monkeypatch, tmp_path, ["A", "B", "C", "C+v", "D"], [I0])
    record_path = tmp_path / "execution_record.jsonl"
    for row in rows:
        kinds = _kinds(record_path, row["task_run_id"])
        assert kinds["demand"] == 1
        assert kinds["result"] == 1
    (d_row,) = [r for r in rows if r["condition"] == "D"]
    kinds = _kinds(record_path, d_row["task_run_id"])
    assert kinds["attempt"] == 1
    assert kinds["generation"] == 1
    assert kinds["reuse_hit"] == 0
    provenance = poc.task_events.PROVENANCE_REF
    assert all(
        e["provenance_ref"] != provenance for e in _events(record_path, d_row["task_run_id"])
    )


def test_conditions_without_events_write_no_task_events(poc, monkeypatch, tmp_path):
    """Fails if condition B or C writes task events when no events writer is passed."""
    code = (
        "def run(tools, args):\n"
        '    tools.call("ledger/list_invoices", {"status": "open"})\n'
        '    return {"open_amount_cents": -1}\n'
    )
    _stand_ins(monkeypatch, poc, b_code=code, c_code=code)
    record_path = tmp_path / "record.jsonl"
    task = _task(poc, I0)
    poc.harness.condition_b(task, "stand-in", record_path, "b-run")
    poc.condition_c(task, "stand-in", record_path, "c-run", {})
    events = record.read(record_path)
    assert {e["task_id"] for e in events} == {"b-run", "c-run"}
    assert not [e for e in events if e["kind"] in TASK_KINDS]


def _repeat_stream(poc) -> list:
    t0, t1 = _task(poc, I0), _task(poc, I1)
    return [
        {**t0, "id": "rep_a"},
        {**t1, "id": "rep_b"},
        {**t0, "id": "rep_c"},
        {**t0, "id": "rep_d"},
        {**t1, "id": "rep_e"},
    ]


def _demands(record_path) -> dict:
    demands = [e for e in record.read(record_path) if e["kind"] == "demand"]
    by_task = {e["task_id"]: e for e in demands}
    assert len(by_task) == len(demands), "duplicate demand events for one task"
    return by_task


def _run_repeat_stream(poc, monkeypatch, tmp_path, extra_argv) -> dict:
    # Patch main's stream seam, not scale_tasks.stream: the D stand-in reads that at call time.
    stream = _repeat_stream(poc)
    monkeypatch.setattr(poc, "_task_stream", lambda args: [dict(t) for t in stream])
    monkeypatch.setenv("POC_MODEL", "stand-in")
    monkeypatch.setattr(sys, "argv", ["scale_harness", "--out", str(tmp_path), *extra_argv])
    poc.main()
    return _demands(tmp_path / "execution_record.jsonl")


def test_demand_repeat_of_names_earliest_per_condition_and_pass(poc, monkeypatch, tmp_path):
    """Fails if repeat_of is null, names a later task, or crosses a pass or a condition."""
    _stand_ins(monkeypatch, poc)
    d = _run_repeat_stream(
        poc, monkeypatch, tmp_path, ["--conditions", "A,B,C,C+v,D", "--reps", "2"]
    )
    for cond in ("A", "B", "C", "C+v", "D"):
        for r in (0, 1):

            def rid(t, cond=cond, r=r):
                return f"{cond}-{t}-r{r}"

            assert d[rid("rep_a")]["repeat_of"] is None
            assert d[rid("rep_b")]["repeat_of"] is None
            assert d[rid("rep_c")]["repeat_of"] == d[rid("rep_d")]["repeat_of"] == rid("rep_a")
            assert d[rid("rep_e")]["repeat_of"] == rid("rep_b")
            for t in ("rep_a", "rep_b", "rep_c", "rep_d", "rep_e"):
                event = d[rid(t)]
                v = event["repeat_of"]
                if v is None:
                    continue
                assert v in d
                assert d[v]["intent_key"] == event["intent_key"]
                assert v.endswith(f"-r{r}")
                assert v.startswith(f"{cond}-")
    for event in d.values():
        record.validate_event(event)


def test_demand_repeat_of_tracks_only_tasks_that_ran(poc, monkeypatch, tmp_path):
    """Fails if a task skipped by --tasks is tracked as the earliest occurrence."""
    _stand_ins(monkeypatch, poc)
    d = _run_repeat_stream(
        poc, monkeypatch, tmp_path, ["--conditions", "A", "--tasks", "rep_c,rep_d"]
    )
    assert d["A-rep_c-r0"]["repeat_of"] is None
    assert d["A-rep_d-r0"]["repeat_of"] == "A-rep_c-r0"
