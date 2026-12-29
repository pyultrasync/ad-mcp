"""Independent replay mode (--independent-replays) of poc/scale_harness.py.

Hermetic: the model is a stand-in for run_cli, and the snippets run in the real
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
    "family_count": 2,
    "rank_exponent": 1.0,
    "novel_fraction": 0.0,
    "split": 0.5,
    "length": 4,
}
VOLATILE = frozenset({"wall_ms", "api_ms", "exec_ms"})
ARGS = [*SEED_ARGS, "--reps", "2", "--conditions", "A,C,C+v"]
UNSET_DIGEST = "7469a57143809a874b3d7b4ed734e4b6e59b0837aa55aa531b0b252c1de8017e"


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


def _first_c_row(rows, rep) -> dict:
    return next(r for r in rows if r["condition"] == "C" and r["rep"] == rep)


def test_unset_rows_match_today(poc, monkeypatch, tmp_path):
    """Fails if unset mode changes any row key, its order or its value, or stops sharing stores."""
    rows = _main(poc, monkeypatch, tmp_path, ARGS)
    assert len(rows) == 24
    assert all("replay_seed" not in r for r in rows)
    stable = [{k: v for k, v in r.items() if k not in VOLATILE} for r in rows]
    assert hashlib.sha256(json.dumps(stable).encode()).hexdigest() == UNSET_DIGEST
    rep1_c = [r for r in rows if r["condition"] == "C" and r["rep"] == 1]
    assert rep1_c
    assert all(r["cache_hit"] is True for r in rep1_c)


def test_replays_start_with_empty_stores(poc, monkeypatch, tmp_path):
    """Fails if any replay starts with a store another replay has written to."""
    snapshots = []
    original = poc._stores

    def spy(args, out_dir, record_path, cache):
        s = original(args, out_dir, record_path, cache)
        snapshots.append(
            (dict(s.cache), dict(s.cv_cache), s.library.root.exists(), s.library.session_id)
        )
        return s

    monkeypatch.setattr(poc, "_stores", spy)
    rows = _main(poc, monkeypatch, tmp_path, [*ARGS, "--independent-replays"])
    assert len(snapshots) == 3
    for cache, cv_cache, root_exists, _ in snapshots[1:]:
        assert (cache, cv_cache, root_exists) == ({}, {}, False)
    assert len({s[3] for s in snapshots}) == 3
    for rep in (0, 1):
        assert _first_c_row(rows, rep)["cache_hit"] is False


def test_replay_seeds_recorded_distinct_and_derived(poc, monkeypatch, tmp_path):
    """Fails if a row's replay_seed or its replay's stream is not derived from the stream seed."""
    rows = _main(poc, monkeypatch, tmp_path, [*ARGS, "--independent-replays"])
    assert rows
    for row in rows:
        assert row["replay_seed"] == poc._replay_seed(7, row["rep"])
        assert list(row)[-1] == "replay_seed"
    assert len({r["replay_seed"] for r in rows}) == 2
    assert poc._replay_seed(7, 0) == 17725994237439495539
    assert poc._replay_seed(7, 1) == 15537646209016443107
    for rep in (0, 1):
        ids = [r["task"] for r in rows if r["condition"] == "A" and r["rep"] == rep]
        stream = poc.scale_tasks.generated_stream(seed=poc._replay_seed(7, rep), **GEN)
        assert ids == [t["id"] for t in stream]


def test_replay_mode_refusals(poc, monkeypatch, tmp_path):
    """Fails if replay mode runs without a stream seed or with a --cache-in store."""
    with pytest.raises(SystemExit):
        _main(poc, monkeypatch, tmp_path / "unseeded", ["--independent-replays"])
    path = tmp_path / "cache.json"
    path.write_text("{}")
    with pytest.raises(SystemExit):
        _main(
            poc,
            monkeypatch,
            tmp_path / "cached",
            [*SEED_ARGS, "--cache-in", str(path), "--independent-replays"],
        )
