"""Near-miss and drift families and per-family reuse counts in poc/scale_harness.py.

Hermetic: the model is one stand-in for run_cli, and the snippets run in the real
pydantic_monty package locally. scale_harness and scale_summarize are imported after the
fixture only, never at collection time, because importing scale_harness sets POC_FIXTURE and
repoints synthetic_tools.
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
NEW_FAMILIES = {"f1_open_total", "n1_paid_total", "d1_open_total_by_name"}


@pytest.fixture
def poc(monkeypatch):
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in ("scale_harness", "scale_tasks", "harness", "scale_summarize"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("scale_harness")
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", module.scale_tasks.FIXTURE_PATH)
    return module


def _stand_in(monkeypatch, module, code) -> list:
    calls = []

    def fake(prompt, system_prompt, extra, model, env=None):
        calls.append(prompt)
        return {"result": "```python\n" + code + "```", "usage": {}, "_wall_ms": 0.0}

    monkeypatch.setattr(module, "run_cli", fake)
    return calls


def _scripted_code(poc) -> str:
    table = {cid: poc.scale_tasks._open_total(cid) for cid in poc.scale_tasks._NAMES}
    return (
        "def run(tools, args):\n"
        f'    return {{"open_amount_cents": {table!r}.get(args.get("customer_id"), 0)}}\n'
    )


def _run_main(poc, monkeypatch, tmp_path, tasks: str) -> list:
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(tmp_path), "--conditions", "C", "--tasks", tasks]
    monkeypatch.setattr(sys, "argv", argv)
    calls = _stand_in(monkeypatch, poc, _scripted_code(poc))
    poc.main()
    return calls


def test_new_families_declared_from_fixture(poc):
    """Fails if near-miss or drift families are missing, mis-keyed or lack differing answers."""
    families = poc.scale_tasks.FAMILIES
    by_id = {f["id"]: f for f in families}
    kinds = [f["kind"] for f in families]
    assert kinds.count("near_miss") >= 1
    assert kinds.count("drift") >= 1
    in_dist = {f["id"] for f in families if f["kind"] == "in_distribution"}
    for family in families:
        if family["kind"] == "in_distribution":
            assert family["cache_key"] == family["id"]
        else:
            assert family["cache_key"] in in_dist
    n1 = by_id["n1_paid_total"]
    for params in n1["instances"]:
        assert set(n1["expected"](params)) == {"paid_amount_cents"}
    d1 = by_id["d1_open_total_by_name"]
    for params in d1["instances"]:
        assert d1["expected"](params)["open_amount_cents"] > 0


def test_new_families_flow_through_stream_and_summary(poc, monkeypatch, tmp_path, capsys):
    """Fails if a new family's tasks never reach rows.jsonl or its reuse line in the summary."""
    tasks = "f1_open_total_i0,n1_paid_total_i0,d1_open_total_by_name_i0"
    _run_main(poc, monkeypatch, tmp_path, tasks)
    rows = [json.loads(r) for r in (tmp_path / "rows.jsonl").read_text().splitlines()]
    assert {r["family"] for r in rows} == NEW_FAMILIES
    scale_summarize = importlib.import_module("scale_summarize")
    monkeypatch.setattr(sys, "argv", ["scale_summarize", str(tmp_path)])
    capsys.readouterr()
    scale_summarize.main()
    lines = capsys.readouterr().out.splitlines()
    for family in NEW_FAMILIES:
        prefix = f"{tmp_path.name} {family} C: cache_hits="
        assert any(line.startswith(prefix) for line in lines)
    assert lines[-1] == f"{tmp_path.name} correctness source: ground_truth.jsonl"


def test_scripted_wrong_reuse_counted_per_family(poc, monkeypatch, tmp_path):
    """Fails if a near-miss or drift hit on f1's snippet is not counted as incorrect reuse."""
    tasks = "f1_open_total_i0,f1_open_total_i1,n1_paid_total_i0,d1_open_total_by_name_i0"
    calls = _run_main(poc, monkeypatch, tmp_path, tasks)
    assert len(calls) == 1
    scale_summarize = importlib.import_module("scale_summarize")
    run = tmp_path.name
    assert scale_summarize.reuse_by_family(scale_summarize._rows([str(tmp_path)])) == {
        (run, "f1_open_total", "C"): (1, 0),
        (run, "n1_paid_total", "C"): (1, 1),
        (run, "d1_open_total_by_name", "C"): (1, 1),
    }


def test_reuse_counts_zero_without_hits(poc):
    """Fails if a miss row is not counted as zero or a row without cache_hit is counted."""
    scale_summarize = importlib.import_module("scale_summarize")
    rows = [
        {
            "_run": "r",
            "family": "f1_open_total",
            "condition": "C",
            "cache_hit": False,
            "answer": {"open_amount_cents": 1},
            "expected": {"open_amount_cents": 2},
        },
        {
            "_run": "r",
            "family": "f2_top_open",
            "condition": "A",
            "answer": {"rows": []},
            "expected": {"rows": []},
        },
    ]
    assert scale_summarize.reuse_by_family(rows) == {("r", "f1_open_total", "C"): (0, 0)}
