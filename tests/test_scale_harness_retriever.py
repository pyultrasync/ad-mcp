"""The opt-in lexical retriever for conditions C and C+v in poc/scale_harness.py.

Hermetic: the model is one stand-in for run_cli, and the snippets run in the real
pydantic_monty package locally. scale_harness and lexical_retriever are imported inside the
fixture or the tests only, never at collection time, because importing scale_harness sets
POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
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
STAND_IN_CODE = 'def run(tools, args):\n    return {"stand_in": 1}\n'
TASKS = "f1_open_total_i0,n1_paid_total_i0"


@pytest.fixture
def poc(monkeypatch):
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in ("scale_harness", "scale_tasks", "harness", "lexical_retriever"):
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


def _retriever():
    return importlib.import_module("lexical_retriever")


def _run_main(poc, monkeypatch, tmp_path, *extra) -> list:
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(tmp_path), "--conditions", "C", "--tasks", TASKS]
    monkeypatch.setattr(sys, "argv", [*argv, *extra])
    _stand_in(monkeypatch, poc, STAND_IN_CODE)
    poc.main()
    return [json.loads(r) for r in (tmp_path / "rows.jsonl").read_text().splitlines()]


def test_lexical_retrieves_from_request_text_alone(poc, monkeypatch, tmp_path):
    """Fails if lexical lookup depends on the cache key or the retriever sees more than texts."""
    lexical = _retriever()
    spy_calls = []

    def spy(*args, **kwargs):
        spy_calls.append((args, kwargs))
        return lexical.select(*args, **kwargs)

    calls = _stand_in(monkeypatch, poc, STAND_IN_CODE)
    cache: dict = {}
    first = _task(poc, "f1_open_total_i0")
    res = poc.condition_c(first, "stand-in", tmp_path / "r.jsonl", "t0", cache, retriever=spy)
    assert res["retrieval"].outcome is poc.RetrievalOutcome.MISS
    assert res["generated"] == 1
    [stored] = list(cache)
    cache["dummy-key"] = cache.pop(stored)
    second = _task(poc, "f1_open_total_i1")
    res = poc.condition_c(second, "stand-in", tmp_path / "r.jsonl", "t1", cache, retriever=spy)
    assert res["retrieval"].outcome is poc.RetrievalOutcome.RETRIEVED
    assert res["retrieval"].task_family == "f1_open_total"
    assert res["retrieval"].snippet_family == "f1_open_total"
    assert res["cache_hit"] is True
    assert len(calls) == 1
    assert [args[0] for args, _ in spy_calls] == [first["text"], second["text"]]
    for args, kwargs in spy_calls:
        assert kwargs == {}
        assert len(args) == 2
        assert isinstance(args[1], list)
        assert all(isinstance(text, str) for text in args[1])


def test_lexical_miss_below_threshold(poc, monkeypatch, tmp_path):
    """Fails if a request below the threshold reuses the closest snippet instead of missing."""
    lexical = _retriever()
    f1 = _task(poc, "f1_open_total_i0")
    f2 = _task(poc, "f2_top_open_i0")
    assert 0 < lexical.score(f2["text"], f1["text"]) < lexical.THRESHOLD
    assert lexical.select(f2["text"], [f1["text"]]) is None
    _stand_in(monkeypatch, poc, STAND_IN_CODE)
    cache: dict = {}
    retriever = lexical.select
    poc.condition_c(f1, "stand-in", tmp_path / "r.jsonl", "t0", cache, retriever=retriever)
    res = poc.condition_c(f2, "stand-in", tmp_path / "r.jsonl", "t1", cache, retriever=retriever)
    assert res["retrieval"] == poc.Retrieval(poc.RetrievalOutcome.MISS, "f2_top_open", None)
    assert res["generated"] == 1
    assert sorted(cache) == ["f1_open_total", "f2_top_open"]


def test_near_miss_recorded_as_wrong_retrieval(poc, monkeypatch, tmp_path):
    """Fails if a near-miss reusing another family's snippet is not attributed as wrong."""
    lexical = _retriever()
    _stand_in(monkeypatch, poc, STAND_IN_CODE)
    cache: dict = {}
    f1 = _task(poc, "f1_open_total_i0")
    n1 = _task(poc, "n1_paid_total_i0")
    poc.condition_c(f1, "stand-in", tmp_path / "r.jsonl", "t0", cache, retriever=lexical.select)
    res = poc.condition_c(
        n1, "stand-in", tmp_path / "r.jsonl", "t1", cache, retriever=lexical.select
    )
    assert res["retrieval"] == poc.Retrieval(
        poc.RetrievalOutcome.WRONG_RETRIEVAL, "n1_paid_total", "f1_open_total"
    )
    assert res["cache_hit"] is True


def test_retrieval_rejects_inconsistent_fields(poc):
    """Fails if a retrieval whose outcome contradicts its families is accepted."""
    outcome = poc.RetrievalOutcome
    with pytest.raises(ValueError):
        poc.Retrieval(outcome.MISS, "a", "a")
    with pytest.raises(ValueError):
        poc.Retrieval(outcome.RETRIEVED, "a", "b")
    with pytest.raises(ValueError):
        poc.Retrieval(outcome.WRONG_RETRIEVAL, "a", "a")
    with pytest.raises(ValueError):
        poc.Retrieval("miss", "a", None)


def test_default_run_unchanged(poc, monkeypatch, tmp_path):
    """Fails if a run without --retriever changes its rows, cache keys or cache entries."""
    assert poc.CONDITIONS == ("A", "B", "C", "C+v")
    assert poc.DEFAULT_CONDITIONS == "A,B,C"
    assert poc.DEFAULT_RETRIEVER == "keyed"
    rows = _run_main(poc, monkeypatch, tmp_path)
    assert [row["condition"] for row in rows] == ["C", "C"]
    assert all("retrieval" not in row for row in rows)
    assert rows[1]["cache_hit"] is True
    cache = json.loads((tmp_path / "snippet_cache.json").read_text())
    assert list(cache) == ["f1_open_total"]
    assert set(cache["f1_open_total"]) == {"code", "created_by", "created_ts", "uses"}


def test_lexical_selectable_through_main(poc, monkeypatch, tmp_path):
    """Fails if --retriever lexical is not wired into condition C's rows."""
    rows = _run_main(poc, monkeypatch, tmp_path, "--retriever", "lexical")
    assert rows[1]["retrieval"] == {
        "outcome": "wrong_retrieval",
        "task_family": "n1_paid_total",
        "snippet_family": "f1_open_total",
    }


def test_unknown_retriever_refused(poc, monkeypatch, tmp_path):
    """Fails if an unknown retriever name runs anything instead of stopping the run."""
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(tmp_path), "--retriever", "embed"]
    monkeypatch.setattr(sys, "argv", argv)
    calls = _stand_in(monkeypatch, poc, STAND_IN_CODE)
    with pytest.raises(SystemExit):
        poc.main()
    assert len(calls) == 0


def test_retriever_source_reads_no_ground_truth(poc):
    """Fails if the retriever's source names the cache key or the family ground truth."""
    source = inspect.getsource(_retriever())
    assert "cache_key" not in source
    assert "family" not in source
