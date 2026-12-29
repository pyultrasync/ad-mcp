"""The default round-robin stream and the seeded task stream generator in poc/scale_tasks.py.

Hermetic: no model is called and nothing touches the network. scale_harness and scale_tasks
are imported inside the fixture only, never at collection time, because importing
scale_harness sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from collections import Counter
from pathlib import Path

import pytest

from ad_mcp import synthetic_tools

POC_DIR = Path(__file__).resolve().parents[1] / "poc"

# Captured from scale_tasks.stream() before the generator was added; never re-derived.
ROUND_ROBIN_IDS = [
    "f1_open_total_i0",
    "f2_top_open_i0",
    "f3_window_report_i0",
    "f4_most_paid_i0",
    "f5_lookup_names_i0",
    "n1_paid_total_i0",
    "d1_open_total_by_name_i0",
    "f1_open_total_i1",
    "f2_top_open_i1",
    "f3_window_report_i1",
    "f4_most_paid_i1",
    "f5_lookup_names_i1",
    "n1_paid_total_i1",
    "d1_open_total_by_name_i1",
    "f1_open_total_i2",
    "f2_top_open_i2",
    "f3_window_report_i2",
    "f4_most_paid_i2",
    "f5_lookup_names_i2",
    "n1_paid_total_i2",
    "d1_open_total_by_name_i2",
]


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
    }
    return argparse.Namespace(**{**fields, **overrides})


def _generated(poc, **overrides) -> list[dict]:
    params = {
        "seed": 7,
        "family_count": 5,
        "rank_exponent": 1.0,
        "novel_fraction": 0.4,
        "split": 0.5,
        "length": 40,
    }
    return poc.scale_tasks.generated_stream(**{**params, **overrides})


def _key(stream: list[dict]) -> list[tuple]:
    return [(t["id"], t["family"], t["params"]) for t in stream]


def test_default_stream_is_round_robin_lock(poc):
    """Fails if the default stream's ids, order, families or params change."""
    tasks = poc._task_stream(_namespace())
    assert [t["id"] for t in tasks] == ROUND_ROBIN_IDS
    families = {f["id"]: f for f in poc.scale_tasks.FAMILIES}
    for task in tasks:
        prefix, _, suffix = task["id"].rpartition("_i")
        assert task["family"] == prefix
        assert task["params"] == families[prefix]["instances"][int(suffix)]


def test_same_seed_same_stream(poc):
    """Fails if one seed does not replay the same stream."""
    assert _key(_generated(poc, seed=7)) == _key(_generated(poc, seed=7))


def test_different_seed_different_stream(poc):
    """Fails if the seed does not change the stream."""
    assert _key(_generated(poc, seed=7)) != _key(_generated(poc, seed=8))


def test_family_count_limits_distinct_families(poc):
    """Fails if family_count does not set the number of distinct families."""
    for k in (1, 3, 7):
        stream = _generated(poc, family_count=k, novel_fraction=0.0, length=60)
        assert len({t["family"] for t in stream}) == k


def test_rank_exponent_concentrates_on_top_rank(poc):
    """Fails if the rank exponent does not shift weight toward rank 1, or s=0 is not uniform."""
    shares = {}
    for s in (0.0, 2.0):
        stream = _generated(
            poc, seed=11, family_count=7, rank_exponent=s, novel_fraction=0.0, length=600
        )
        shares[s] = {r: n / len(stream) for r, n in Counter(t["rank"] for t in stream).items()}
    assert shares[2.0][1] > shares[0.0][1]
    assert shares[2.0][1] > 0.5
    assert len(shares[0.0]) == 7
    for share in shares[0.0].values():
        assert abs(share - 1 / 7) <= 0.05


def test_novel_fraction_controls_late_first_appearance(poc):
    """Fails if the lowest-ranked novel families are not exactly those first seen after split."""
    boundary = 18
    for novel_fraction, expected in ((0.5, {4, 5, 6}), (0.0, set())):
        stream = _generated(
            poc, seed=3, family_count=6, novel_fraction=novel_fraction, split=0.5, length=36
        )
        first = {}
        for position, task in enumerate(stream):
            first.setdefault(task["rank"], position)
        late = {rank for rank, position in first.items() if position >= boundary}
        assert late == expected
        assert all(t["rank"] not in late for t in stream[:boundary])


def test_split_sets_boundary(poc):
    """Fails if split does not set the boundary between the earlier and later segments."""
    stream = _generated(poc, seed=5, family_count=4, novel_fraction=0.25, split=0.25, length=40)
    assert [t["segment"] for t in stream] == ["earlier"] * 10 + ["later"] * 30


def test_ids_unique_in_generated_stream(poc):
    """Fails if a generated stream repeats an id, which would merge runs in the record."""
    ids = [t["id"] for t in _generated(poc)]
    assert len(set(ids)) == len(ids)


def test_partial_generator_options_exit(poc):
    """Fails if partial generator options are accepted instead of exiting."""
    with pytest.raises(SystemExit):
        poc._task_stream(_namespace(family_count=3))
    with pytest.raises(SystemExit):
        poc._task_stream(
            _namespace(stream_seed=1, family_count=3, rank_exponent=1.0, novel_fraction=0.0)
        )


def test_invalid_parameters_raise(poc):
    """Fails if an out-of-range parameter or an unfittable split is accepted."""
    for overrides in (
        {"family_count": 0},
        {"rank_exponent": -1},
        {"novel_fraction": 1.5},
    ):
        with pytest.raises(ValueError):
            _generated(poc, **overrides)
    # n_novel=2 cannot fit in the single position after boundary=9.
    with pytest.raises(ValueError, match="do not fit after"):
        _generated(poc, family_count=4, novel_fraction=0.5, split=0.9, length=10)
