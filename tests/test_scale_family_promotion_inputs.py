"""The promotion_inputs each family in poc/scale_tasks.py declares, and locks on its streams.

Hermetic: no model is called and nothing touches the network; scale_tasks reads only the
committed fixture. scale_tasks is imported inside the fixture only, never at collection time.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
from pathlib import Path

import pytest

POC_DIR = Path(__file__).resolve().parents[1] / "poc"

FAMILY_IDS = [
    "f1_open_total",
    "f2_top_open",
    "f3_window_report",
    "f4_most_paid",
    "f5_lookup_names",
    "n1_paid_total",
    "d1_open_total_by_name",
]


@pytest.fixture
def tasks(monkeypatch):
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    monkeypatch.delitem(sys.modules, "scale_tasks", raising=False)
    return importlib.import_module("scale_tasks")


def _atoms(params: dict) -> set:
    atoms = set()
    for value in params.values():
        if isinstance(value, list):
            atoms.update(value)
        else:
            atoms.add(value)
    return atoms


def _digest(x) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()


def test_seven_families_declare_promotion_inputs(tasks):
    """Fails if a family is added, dropped or reordered, or lacks three promotion_inputs."""
    assert [f["id"] for f in tasks.FAMILIES] == FAMILY_IDS
    for family in tasks.FAMILIES:
        inputs = family["promotion_inputs"]
        assert isinstance(inputs, list)
        assert len(inputs) == 3


def test_promotion_inputs_have_instance_keys(tasks):
    """Fails if a promotion input's keys differ from its family's instance keys."""
    for family in tasks.FAMILIES:
        for params in family["promotion_inputs"]:
            assert set(params) == set(family["instances"][0]), family["id"]


def test_reference_answers_every_promotion_input(tasks):
    """Fails if a family's reference function raises or returns None on a promotion input."""
    for family in tasks.FAMILIES:
        for params in family["promotion_inputs"]:
            assert family["expected"](params) is not None, family["id"]


def test_promotion_inputs_share_no_value_with_instances(tasks):
    """Fails if any promotion input value equals any value of an instance of its family."""
    for family in tasks.FAMILIES:
        held_out = set().union(*(_atoms(p) for p in family["promotion_inputs"]))
        seen = set().union(*(_atoms(p) for p in family["instances"]))
        assert held_out & seen == set(), family["id"]


# Captured at HEAD before promotion_inputs existed; never re-derived.
def test_stream_unchanged(tasks):
    """Fails if stream() changes its tasks, their order or their expected answers."""
    rows = [
        [t["id"], t["family"], t["cache_key"], t["text"], t["params"], t["expected"]()]
        for t in tasks.stream()
    ]
    assert _digest(rows) == "53bf3cc365693f05716944a39c24a7896a929744389803cb04ba86c61cf435be"


# Captured at HEAD before promotion_inputs existed; never re-derived.
def test_generated_stream_unchanged(tasks):
    """Fails if generated_stream(seed=7) changes its tasks, order or expected answers."""
    g = tasks.generated_stream(
        seed=7, family_count=7, rank_exponent=1.0, novel_fraction=0.3, split=0.5, length=20
    )
    rows = [[t["id"], t["rank"], t["segment"], t["params"], t["expected"]()] for t in g]
    assert _digest(rows) == "1f81202a1bc67449c3ce6537a469e96f5816b4c02dce100124e34dd51c694256"
