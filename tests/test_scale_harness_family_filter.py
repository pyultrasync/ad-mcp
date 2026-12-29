"""The family restriction on poc/scale_tasks.py streams and poc/scale_harness.py --families.

Hermetic: no model is called and nothing touches the network. scale_harness and scale_tasks
are imported inside the fixture only, never at collection time, because importing
scale_harness sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import sys
from pathlib import Path

import pytest

from ad_mcp import synthetic_tools

POC_DIR = Path(__file__).resolve().parents[1] / "poc"

GEN = {
    "seed": 7,
    "family_count": 3,
    "rank_exponent": 1.0,
    "novel_fraction": 0.0,
    "split": 0.5,
    "length": 30,
}
SUBSET = frozenset({"f1_open_total", "f4_most_paid", "n1_paid_total"})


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


def _namespace(**overrides) -> argparse.Namespace:
    fields = {
        "stream_seed": None,
        "family_count": None,
        "rank_exponent": None,
        "novel_fraction": None,
        "split": None,
        "stream_length": None,
        "families": None,
    }
    return argparse.Namespace(**{**fields, **overrides})


def _digest(x) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()


def _key(tasks: list[dict]) -> list:
    return [(t["id"], t["family"], t["params"], t["rank"], t["segment"]) for t in tasks]


def test_restricted_generated_stream_draws_only_named_families(poc):
    """Fails if a restricted generated stream is empty or draws a family outside the set."""
    tasks = poc.scale_tasks.generated_stream(**GEN, families=SUBSET)
    assert len(tasks) > 0
    assert all(t["family"] in SUBSET for t in tasks)


def test_task_stream_reads_families_flag(poc):
    """Fails if _task_stream ignores args.families on either the generated or round-robin path."""
    generated = poc._task_stream(
        _namespace(
            stream_seed=7,
            family_count=3,
            rank_exponent=1.0,
            novel_fraction=0.0,
            split=0.5,
            stream_length=30,
            families="f1_open_total,f4_most_paid,n1_paid_total",
        )
    )
    assert len(generated) > 0
    assert {t["family"] for t in generated} <= SUBSET
    round_robin = poc._task_stream(_namespace(families="f2_top_open"))
    assert [t["id"] for t in round_robin] == [
        "f2_top_open_i0",
        "f2_top_open_i1",
        "f2_top_open_i2",
    ]


def test_unknown_family_refused_before_any_task(poc, monkeypatch):
    """Fails if an unknown id is not refused, or is refused only after the rng or a task."""
    tasks = poc.scale_tasks

    def forbidden(*args, **kwargs):
        raise AssertionError("called before the restriction was refused")

    monkeypatch.setattr(tasks, "_task", forbidden)
    monkeypatch.setattr(tasks.random, "Random", forbidden)
    with pytest.raises(tasks.FamilyRestrictionRefused) as exc:
        tasks.generated_stream(**GEN, families={"f1_open_total", "zz_typo", "aa_typo"})
    assert exc.value.reason is tasks.FamilyRestrictionRefusal.UNKNOWN_FAMILY
    assert exc.value.names == ("aa_typo", "zz_typo")
    with pytest.raises(tasks.FamilyRestrictionRefused) as exc:
        tasks.stream(families={"zz_typo"})
    assert exc.value.reason is tasks.FamilyRestrictionRefusal.UNKNOWN_FAMILY
    assert exc.value.names == ("zz_typo",)


def test_empty_restriction_refused(poc):
    """Fails if an empty restriction is treated as unrestricted rather than refused."""
    tasks = poc.scale_tasks
    with pytest.raises(tasks.FamilyRestrictionRefused) as exc:
        tasks.generated_stream(**GEN, families=frozenset())
    assert exc.value.reason is tasks.FamilyRestrictionRefusal.EMPTY_RESTRICTION
    assert exc.value.names == ()
    with pytest.raises(tasks.FamilyRestrictionRefused) as exc:
        poc._task_stream(_namespace(families=""))
    assert exc.value.reason is tasks.FamilyRestrictionRefusal.EMPTY_RESTRICTION


def test_unrestricted_stream_unchanged(poc):
    """Fails if families=None or every family changes either stream, or the pinned digest moves."""
    tasks = poc.scale_tasks
    pinned = {
        "seed": 7,
        "family_count": 7,
        "rank_exponent": 1.0,
        "novel_fraction": 0.3,
        "split": 0.5,
        "length": 20,
    }
    every = [f["id"] for f in tasks.FAMILIES]
    for params in (pinned, GEN):
        base = _key(tasks.generated_stream(**params))
        assert base == _key(tasks.generated_stream(**params, families=None))
        assert base == _key(tasks.generated_stream(**params, families=every))
    g = tasks.generated_stream(**pinned, families=None)
    rows = [[t["id"], t["rank"], t["segment"], t["params"], t["expected"]()] for t in g]
    assert _digest(rows) == "1f81202a1bc67449c3ce6537a469e96f5816b4c02dce100124e34dd51c694256"
    ids = [t["id"] for t in tasks.stream(None)]
    assert ids == [t["id"] for t in tasks.stream()]
    assert len(ids) == 21


def test_family_count_over_restriction_raises(poc):
    """Fails if family_count may exceed the restricted pool."""
    with pytest.raises(ValueError):
        poc.scale_tasks.generated_stream(**{**GEN, "family_count": 4}, families=SUBSET)


def test_registered_run_refuses_families(poc):
    """Fails if --families is accepted alongside a registered lock."""
    args = argparse.Namespace(
        stream_seed=None,
        family_count=None,
        rank_exponent=None,
        novel_fraction=None,
        split=None,
        stream_length=None,
        session_length=None,
        families="f1_open_total",
        cache_in="",
    )
    with pytest.raises(poc.RegisteredRunRefused) as exc:
        poc._registered_runs(args)
    assert exc.value.reason is poc.RegisteredRunRefusal.CONFLICTING_FLAG
    assert exc.value.field == "families"


def test_cli_parses_families(poc, monkeypatch, tmp_path):
    """Fails if main does not parse --families into args.families."""
    captured = {}

    def fake_run(args, model, out_dir, cap=None):
        captured["args"] = args
        return False

    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness.py", "--out", str(tmp_path), "--families", "f1_open_total,f2_top_open"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(poc, "_run", fake_run)
    poc.main()
    assert captured["args"].families == "f1_open_total,f2_top_open"
