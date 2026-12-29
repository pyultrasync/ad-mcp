"""The opt-in input-token split poc/scale_harness.py writes into rows.jsonl.

Hermetic: the model is a stand-in for run_cli, and the snippets run in the real
pydantic_monty package locally. scale_harness is imported inside the fixture only, never at
collection time, because importing it sets POC_FIXTURE and repoints synthetic_tools. Every
run writes only under tmp_path.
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
DICT_CODE = 'def run(tools, args):\n    return {"open_amount_cents": -1}\n'
SAMPLE = {
    "input_tokens": 11,
    "cache_read_input_tokens": 220,
    "cache_creation_input_tokens": 3300,
    "output_tokens": 7,
}
SPLIT_KEYS = ("uncached_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
ZERO_SPLIT = dict.fromkeys(SPLIT_KEYS, 0)
VOLATILE = {"wall_ms", "api_ms", "exec_ms"}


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


def _run(poc, monkeypatch, out, usage, flag) -> list:
    def reply(text) -> dict:
        return {"result": text, "usage": usage, "_wall_ms": 0.0}

    def fake_harness(prompt, system_prompt, extra, model, env=None):
        if system_prompt == poc.harness.PROMPT_A:
            return reply('{"open_amount_cents": 0}')
        return reply("```python\n" + DICT_CODE + "```")

    def fake_c(prompt, system_prompt, extra, model, env=None):
        return reply("```python\n" + DICT_CODE + "```")

    monkeypatch.setattr(poc.harness, "run_cli", fake_harness)
    monkeypatch.setattr(poc, "run_cli", fake_c)
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(out), "--conditions", "A,B,C"]
    argv += ["--tasks", "f1_open_total_i0"]
    if flag:
        argv.append("--split-input-tokens")
    monkeypatch.setattr(sys, "argv", argv)
    poc.main()
    return [json.loads(line) for line in (out / "rows.jsonl").read_text().splitlines()]


def test_split_fields_carry_sample_values(poc, monkeypatch, tmp_path):
    """Fails if a flagged row does not carry the sample's three input-token classes."""
    rows = _run(poc, monkeypatch, tmp_path, SAMPLE, True)
    assert len(rows) == 3
    for row in rows:
        assert row["uncached_input_tokens"] == 11
        assert row["cache_read_input_tokens"] == 220
        assert row["cache_creation_input_tokens"] == 3300


def test_combined_total_unchanged_and_equals_split_sum(poc, monkeypatch, tmp_path):
    """Fails if the flag changes input_tokens or the split fields do not sum to it."""
    rows = _run(poc, monkeypatch, tmp_path, SAMPLE, True)
    combined = poc.harness.usage_of({"usage": SAMPLE, "_wall_ms": 0.0})["input_tokens"]
    assert combined == 3531
    for row in rows:
        assert row["input_tokens"] == combined
        assert sum(row[k] for k in SPLIT_KEYS) == row["input_tokens"]


def test_absent_or_empty_cache_fields_are_zero(poc, monkeypatch, tmp_path):
    """Fails if an absent, null or empty usage field is not counted as 0."""
    for row in _run(poc, monkeypatch, tmp_path / "empty", {}, True):
        assert {k: row[k] for k in SPLIT_KEYS} == ZERO_SPLIT
        assert row["input_tokens"] == 0
    for row in _run(poc, monkeypatch, tmp_path / "uncached", {"input_tokens": 5}, True):
        assert row["uncached_input_tokens"] == 5
        assert row["cache_read_input_tokens"] == 0
        assert row["cache_creation_input_tokens"] == 0
        assert row["input_tokens"] == 5
    assert poc.harness.input_split_of({}) == ZERO_SPLIT
    assert poc.harness.input_split_of({"usage": None}) == ZERO_SPLIT
    assert poc.harness.input_split_of({"usage": {"cache_read_input_tokens": None}}) == ZERO_SPLIT
    assert poc._input_split([]) == ZERO_SPLIT


def test_unset_flag_rows_unchanged(poc, monkeypatch, tmp_path):
    """Fails if a run without the flag carries split keys or differs from a flagged run."""
    unset = _run(poc, monkeypatch, tmp_path / "unset", SAMPLE, False)
    flagged = _run(poc, monkeypatch, tmp_path / "set", SAMPLE, True)
    assert len(unset) == len(flagged) == 3
    for plain, split in zip(unset, flagged, strict=True):
        assert not any(k in plain for k in SPLIT_KEYS)
        plain = {k: v for k, v in plain.items() if k not in VOLATILE}
        split = {k: v for k, v in split.items() if k not in VOLATILE and k not in SPLIT_KEYS}
        assert plain == split
        assert list(plain) == list(split)
