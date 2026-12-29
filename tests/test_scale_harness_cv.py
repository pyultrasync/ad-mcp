"""Condition C+v (cache admission behind an acceptance check) in poc/scale_harness.py.

Hermetic: the model is one stand-in for run_cli, and the snippets run in the real
pydantic_monty package locally. scale_harness is imported inside the fixture only, never at
collection time, because importing it sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import hashlib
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
FAMILY_IDS = ["f1_open_total", "f2_top_open", "f3_window_report", "f4_most_paid", "f5_lookup_names"]
FAILING_CODE = 'def run(tools, args):\n    return {"open_amount_cents": -1}\n'


@pytest.fixture
def poc(monkeypatch):
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in ("scale_harness", "scale_tasks", "harness"):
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


def _task(module, task_id):
    return next(t for t in module.scale_tasks.stream() if t["id"] == task_id)


def _passing_code(task) -> str:
    return f"def run(tools, args):\n    return {task['expected']()!r}\n"


def test_every_family_declares_one_acceptance_check(poc):
    """Fails if a family stops declaring an acceptance check or a task loses its accept."""
    for family in poc.scale_tasks.FAMILIES:
        assert callable(family["acceptance_check"])
    for task in poc.scale_tasks.stream():
        assert callable(task["accept"])


def test_family_without_acceptance_check_fails_at_stream(poc, monkeypatch):
    """Fails if a family missing its acceptance check is silently skipped."""
    families = [dict(f) for f in poc.scale_tasks.FAMILIES]
    del families[0]["acceptance_check"]
    monkeypatch.setattr(poc.scale_tasks, "FAMILIES", families)
    with pytest.raises(KeyError):
        poc.scale_tasks.stream()


def test_cv_rejects_snippet_failing_acceptance(poc, monkeypatch, tmp_path):
    """Fails if a snippet whose answer fails acceptance is admitted, or is regenerated."""
    calls = _stand_in(monkeypatch, poc, FAILING_CODE)
    task = _task(poc, "f1_open_total_i0")
    cache: dict = {}
    res = poc.condition_c(task, "stand-in", tmp_path / "r.jsonl", "t", cache, verify=True)
    assert cache == {}
    assert res["admission"] == poc.Admission(
        "f1_open_total",
        hashlib.sha256(FAILING_CODE.encode()).hexdigest(),
        False,
        poc.AdmissionReason.ACCEPTANCE_FAILED,
    )
    assert res["answer"] == {"open_amount_cents": -1}
    assert len(calls) == 1


def test_cv_admits_snippet_passing_acceptance(poc, monkeypatch, tmp_path):
    """Fails if a snippet whose answer passes acceptance is not stored."""
    task = _task(poc, "f1_open_total_i0")
    code = _passing_code(task)
    _stand_in(monkeypatch, poc, code)
    cache: dict = {}
    res = poc.condition_c(task, "stand-in", tmp_path / "r.jsonl", "t", cache, verify=True)
    assert cache["f1_open_total"]["code"] == code
    assert res["admission"].admitted is True
    assert res["admission"].reason is None


def test_cv_cache_hit_makes_no_admission_decision(poc, monkeypatch, tmp_path):
    """Fails if a hit on an admitted snippet re-checks acceptance or calls the model."""
    first = _task(poc, "f1_open_total_i0")
    calls = _stand_in(monkeypatch, poc, _passing_code(first))
    cache: dict = {}
    poc.condition_c(first, "stand-in", tmp_path / "r.jsonl", "t0", cache, verify=True)
    second = _task(poc, "f1_open_total_i1")
    res = poc.condition_c(second, "stand-in", tmp_path / "r.jsonl", "t1", cache, verify=True)
    assert res["cache_hit"] is True
    assert res["admission"] is None
    assert len(calls) == 1


def test_admission_rejects_inconsistent_reason(poc):
    """Fails if an admission with a reason that contradicts admitted is accepted."""
    with pytest.raises(ValueError):
        poc.Admission("f", "x", True, poc.AdmissionReason.ACCEPTANCE_FAILED)
    with pytest.raises(ValueError):
        poc.Admission("f", "x", False, None)


def test_default_conditions_unchanged(poc):
    """Fails if C+v joins the default run or the condition set changes."""
    assert poc.DEFAULT_CONDITIONS == "A,B,C"
    assert "C+v" not in poc.DEFAULT_CONDITIONS.split(",")
    assert poc.CONDITIONS == ("A", "B", "C", "C+v")


def test_default_condition_c_unchanged(poc, monkeypatch, tmp_path):
    """Fails if plain C (verify off) changes its cache writes, generations or returned keys."""
    calls = _stand_in(monkeypatch, poc, 'def run(tools, args):\n    return {"stand_in": 1}\n')
    cache: dict = {}
    keys = {"answer", "usage", "attempts", "errors", "raw", "generated", "cache_hit"}
    for task in (t for t in poc.scale_tasks.stream() if t["family"] in FAMILY_IDS):
        res = poc.condition_c(task, "stand-in", tmp_path / "r.jsonl", task["id"], cache)
        assert set(res) == keys
        assert res["answer"] == {"stand_in": 1}
        assert res["generated"] == (1 if task["id"].endswith("_i0") else 0)
    assert sorted(cache) == FAMILY_IDS
    assert all(entry["uses"] == 3 for entry in cache.values())
    assert len(calls) == 5


def test_cv_selectable_through_main(poc, monkeypatch, tmp_path):
    """Fails if C+v cannot be chosen from the command line or writes into C's cache file."""
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(tmp_path), "--conditions", "C+v"]
    monkeypatch.setattr(sys, "argv", [*argv, "--tasks", "f1_open_total_i0"])
    _stand_in(monkeypatch, poc, FAILING_CODE)
    poc.main()
    admissions = (tmp_path / "admissions.jsonl").read_text().splitlines()
    assert len(admissions) == 1
    line = json.loads(admissions[0])
    assert line["admitted"] is False
    assert line["reason"] == "acceptance_failed"
    rows = [json.loads(r) for r in (tmp_path / "rows.jsonl").read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["condition"] == "C+v"
    assert json.loads((tmp_path / "snippet_cache_cv.json").read_text()) == {}
    assert not (tmp_path / "snippet_cache.json").exists()


def test_unknown_condition_refused(poc, monkeypatch, tmp_path):
    """Fails if an unknown condition name runs anything instead of stopping the run."""
    monkeypatch.setenv("POC_MODEL", "stand-in")
    monkeypatch.setattr(
        sys, "argv", ["scale_harness", "--out", str(tmp_path), "--conditions", "C,Z"]
    )
    calls = _stand_in(monkeypatch, poc, FAILING_CODE)
    with pytest.raises(SystemExit):
        poc.main()
    assert len(calls) == 0
