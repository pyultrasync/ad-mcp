"""The rehearsed model-call count of the approved pilot shape (poc/pilot_call_count.py, B28).

Hermetic: the model is poc/pilot_call_count.py's ScriptedModel, the only model seam, and
subprocess.run raises for the whole test, so a path that reaches the real model CLI fails it.
Snippets run in the real pydantic_monty package in-process. pilot_call_count is imported inside
the fixture only, never at collection time, because importing scale_harness sets POC_FIXTURE.
The expected counts follow from harness.MAX_ATTEMPTS_B (2), the 12 tasks over three families
and the 2 replays with fresh stores: B makes one call per task run plus one per failed reply
up to the limit; C, C+v and D call only on a store miss.
"""

from __future__ import annotations

import dataclasses
import importlib
import subprocess
import sys
from pathlib import Path

import pytest

from ad_mcp import synthetic_tools

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
EXPECTED = {
    "all_hit": ((("B", 24), ("C", 6), ("C+v", 6), ("D", 6)), 42, True),
    "miss_one_retry": ((("B", 48), ("C", 12), ("C+v", 12), ("D", 12)), 84, False),
    "miss_retries_exhausted": ((("B", 48), ("C", 72), ("C+v", 72), ("D", 48)), 240, False),
}


@pytest.fixture
def pcc(monkeypatch):
    def real_model_reached(*args, **kwargs):
        raise AssertionError("a code path reached subprocess.run, the real model CLI's route")

    monkeypatch.setattr(subprocess, "run", real_model_reached)
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in (
        "pilot_call_count",
        "scale_harness",
        "scale_tasks",
        "pilot_families",
        "harness",
        "condition_d",
        "lexical_retriever",
        "task_events",
    ):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module("pilot_call_count")


def test_patterns_declared(pcc):
    """Fails if the three named patterns or the pilot shape constants differ."""
    assert pcc.PATTERNS == (pcc.ALL_HIT, pcc.MISS_ONE_RETRY, pcc.MISS_RETRIES_EXHAUSTED)
    assert pcc.ALL_HIT == pcc.CallCountPattern("all_hit", 0)
    assert pcc.MISS_ONE_RETRY == pcc.CallCountPattern("miss_one_retry", 1)
    assert pcc.MISS_RETRIES_EXHAUSTED == pcc.CallCountPattern("miss_retries_exhausted", None)
    assert pcc.PILOT_CONDITIONS == ("B", "C", "C+v", "D")
    assert (pcc.PILOT_TASKS, pcc.PILOT_REPLAYS) == (12, 2)
    assert pcc.harness.MAX_ATTEMPTS_B == 2
    assert pcc.harness.DEFAULT_MAX_MODEL_CALLS == 60


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_exact_call_count_per_pattern(pcc, name):
    """Fails if a pattern's typed result does not carry its exact per-condition and total count."""
    pattern = next(p for p in pcc.PATTERNS if p.name == name)
    model = pcc.ScriptedModel(pattern.failing_replies)
    result = pcc.measure(pattern, model)
    per_condition, total, fits = EXPECTED[name]
    assert type(result) is pcc.PilotCallCount
    assert result == pcc.PilotCallCount(
        pattern=name,
        failing_replies=pattern.failing_replies,
        retry_limit=2,
        per_condition=per_condition,
        model_calls=total,
        cap=60,
        fits_cap=fits,
    )
    assert len(model.calls) == total


def test_scripted_model_is_the_only_seam_and_is_restored(pcc):
    """Fails if measure leaves the scripted model or the fixture path installed afterwards."""
    before = (
        pcc.harness.run_cli,
        pcc.scale_harness.run_cli,
        pcc.condition_d.run_cli,
        synthetic_tools._FIXTURE_PATH,
    )
    pcc.measure(pcc.ALL_HIT)
    after = (
        pcc.harness.run_cli,
        pcc.scale_harness.run_cli,
        pcc.condition_d.run_cli,
        synthetic_tools._FIXTURE_PATH,
    )
    assert after == before


def test_scripted_model_is_deterministic(pcc):
    """Fails if two runs of one pattern record different invocation sequences."""
    first, second = pcc.ScriptedModel(1), pcc.ScriptedModel(1)
    pcc.measure(pcc.MISS_ONE_RETRY, first)
    pcc.measure(pcc.MISS_ONE_RETRY, second)
    assert first.calls == second.calls
    assert first.calls[:2] == [("B-p0-r0", "failed"), ("B-p0-r0", "working")]


def test_result_is_frozen(pcc):
    """Fails if the typed result can be changed after it is returned."""
    result = pcc.measure(pcc.ALL_HIT)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.model_calls = 0
