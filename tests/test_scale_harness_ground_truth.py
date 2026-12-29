"""The ground-truth record poc/scale_harness.py writes beside rows.jsonl.

Hermetic: the model is a stand-in for run_cli, and the snippets run in the real
pydantic_monty package locally. scale_harness is imported inside the fixture only, never at
collection time, because importing it sets POC_FIXTURE and repoints synthetic_tools. The
committed run1 fixture is read only.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from ad_mcp import synthetic_tools

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
FIXTURE_ROWS = (
    Path(__file__).resolve().parents[1] / "docs/2026-10-25_poc-scale-and-reuse/run1/rows.jsonl"
)
DICT_CODE = 'def run(tools, args):\n    return {"open_amount_cents": -1}\n'
SEED_ARGS = [
    "--stream-seed",
    "7",
    "--family-count",
    "2",
    "--rank-exponent",
    "1.0",
    "--novel-fraction",
    "0.0",
    "--split",
    "0.5",
    "--stream-length",
    "4",
]
ROUND_ROBIN_ARGS = ["--conditions", "A,B,C", "--tasks", "f1_open_total_i0"]
REPEATED_ARGS = ["--conditions", "A,C", "--reps", "2", *SEED_ARGS]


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
    _stand_ins(monkeypatch, module)
    return module


def _reply(text) -> dict:
    return {"result": text, "usage": {}, "_wall_ms": 0.0}


def _python(code) -> dict:
    return _reply("```python\n" + code + "```")


def _stand_ins(monkeypatch, module):
    def fake_harness(prompt, system_prompt, extra, model, env=None):
        if system_prompt == module.harness.PROMPT_A:
            return _reply('{"open_amount_cents": 0}')
        return _python(DICT_CODE)

    def fake_c(prompt, system_prompt, extra, model, env=None):
        return _python(DICT_CODE)

    monkeypatch.setattr(module.harness, "run_cli", fake_harness)
    monkeypatch.setattr(module, "run_cli", fake_c)


def _jsonl(path) -> list:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _run(poc, monkeypatch, out, argv_tail) -> tuple[list, list]:
    monkeypatch.setenv("POC_MODEL", "stand-in")
    monkeypatch.setattr(sys, "argv", ["scale_harness", "--out", str(out), *argv_tail])
    poc.main()
    return _jsonl(out / "rows.jsonl"), _jsonl(out / poc.GROUND_TRUTH_FILE)


def test_ground_truth_file_beside_rows(poc, monkeypatch, tmp_path):
    """Fails if the record is not written as ground_truth.jsonl beside rows.jsonl."""
    _run(poc, monkeypatch, tmp_path, ROUND_ROBIN_ARGS)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "execution_record.jsonl",
        "ground_truth.jsonl",
        "raw.jsonl",
        "rows.jsonl",
        "snippet_cache.json",
    ]
    assert poc.GROUND_TRUTH_FILE == "ground_truth.jsonl"


def test_one_entry_per_task_run(poc, monkeypatch, tmp_path):
    """Fails if the record does not hold exactly one entry per row, in row order."""
    rows, entries = _run(poc, monkeypatch, tmp_path, REPEATED_ARGS)
    ids = [e["task_run_id"] for e in entries]
    assert rows
    assert ids == [r["task_run_id"] for r in rows]
    assert len(set(ids)) == len(ids)


def test_entry_fields_and_verdict_agree_with_rows(poc, monkeypatch, tmp_path):
    """Fails if an entry's keys, order, task, checker version or verdict disagree with its row."""
    rows, entries = _run(poc, monkeypatch, tmp_path, REPEATED_ARGS)
    for row, entry in zip(rows, entries, strict=True):
        assert list(entry) == ["kind", "task_run_id", "task", "verdict", "checker_version"]
        assert entry["kind"] == "checked"
        assert entry["task"] == row["task"]
        assert entry["checker_version"] == poc.CHECKER_VERSION
        assert entry["verdict"] == {True: "pass", False: "fail"}[row["correct"]]
    passed = poc._ground_truth_entry({"task_run_id": "A-t-r0", "task": "t", "correct": True})
    failed = poc._ground_truth_entry({"task_run_id": "C-t-r1", "task": "t", "correct": False})
    assert passed == {
        "kind": "checked",
        "task_run_id": "A-t-r0",
        "task": "t",
        "verdict": "pass",
        "checker_version": poc.CHECKER_VERSION,
    }
    assert failed["verdict"] == "fail"
    assert failed["task_run_id"] == "C-t-r1"


def test_rows_match_committed_fixture(poc, monkeypatch, tmp_path):
    """Fails if writing the record changes any row's keys, order or deterministic values."""
    rows, _ = _run(poc, monkeypatch, tmp_path, ROUND_ROBIN_ARGS)
    fixture = {r["task_run_id"]: r for r in _jsonl(FIXTURE_ROWS)}
    assert len(rows) == 3
    for row in rows:
        expected = fixture[row["task_run_id"]]
        assert list(row) == list(expected)
        for k in ("condition", "task", "family", "rep", "executor", "expected"):
            assert row[k] == expected[k]
        assert not any("verdict" in k or "checker_version" in k for k in row)


def test_no_component_under_test_names_the_record():
    """Fails if any component under test names the ground-truth record."""
    root = Path(__file__).resolve().parents[1]
    poc_names = ("condition_d.py", "lexical_retriever.py", "task_events.py", "ledger_mcp_server.py")
    paths = sorted((root / "src/ad_mcp").rglob("*.py")) + [root / "poc" / n for n in poc_names]
    for path in paths:
        text = path.read_text()
        assert "ground_truth.jsonl" not in text, path
        assert "GROUND_TRUTH_FILE" not in text, path
