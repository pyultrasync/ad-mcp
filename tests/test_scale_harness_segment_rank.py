"""Stream rank and segment on the rows poc/scale_harness.py writes to rows.jsonl.

Hermetic: the model is a stand-in for run_cli, and the snippets run in the real
pydantic_monty package locally. scale_harness is imported inside the fixture only, never at
collection time, because importing it sets POC_FIXTURE and repoints synthetic_tools.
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
GEN = {
    "seed": 7,
    "family_count": 2,
    "rank_exponent": 1.0,
    "novel_fraction": 0.0,
    "split": 0.5,
    "length": 4,
}
VOLATILE = frozenset({"wall_ms", "api_ms", "exec_ms"})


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


def _main(poc, monkeypatch, out, extra) -> list:
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(out), "--conditions", "A,C", *extra]
    monkeypatch.setattr(sys, "argv", argv)
    poc.main()
    return [json.loads(r) for r in (out / "rows.jsonl").read_text().splitlines()]


def test_seeded_rows_carry_stream_segment_and_rank(poc, monkeypatch, tmp_path):
    """Fails if a generated-stream row drops or alters its task's rank or segment."""
    rows = _main(poc, monkeypatch, tmp_path, SEED_ARGS)
    by_id = {t["id"]: t for t in poc.scale_tasks.generated_stream(**GEN)}
    assert rows
    for row in rows:
        assert row["rank"] == by_id[row["task"]]["rank"]
        assert row["segment"] == by_id[row["task"]]["segment"]
    assert {r["segment"] for r in rows} == {"earlier", "later"}


def test_round_robin_rows_carry_no_segment_or_rank(poc, monkeypatch, tmp_path):
    """Fails if a round-robin row gains a rank or segment key."""
    rows = _main(poc, monkeypatch, tmp_path, ["--tasks", "f1_open_total_i0"])
    assert rows
    for row in rows:
        assert "rank" not in row
        assert "segment" not in row


def test_existing_row_fields_unchanged(poc, monkeypatch, tmp_path):
    """Fails if adding rank and segment changes any other row key, its order or its value."""
    labeled = _main(poc, monkeypatch, tmp_path / "seeded", SEED_ARGS)
    unlabeled = [
        {k: v for k, v in t.items() if k not in ("rank", "segment")}
        for t in poc.scale_tasks.generated_stream(**GEN)
    ]
    monkeypatch.setattr(poc.scale_tasks, "stream", lambda: unlabeled)
    plain = _main(poc, monkeypatch, tmp_path / "plain", [])
    assert len(labeled) == len(plain)
    for a, b in zip(labeled, plain, strict=True):
        assert list(a)[-2:] == ["rank", "segment"]
        assert list(a)[:-2] == list(b)
        assert {k: v for k, v in a.items() if k not in VOLATILE | {"rank", "segment"}} == {
            k: v for k, v in b.items() if k not in VOLATILE
        }
