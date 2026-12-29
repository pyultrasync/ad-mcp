"""The Stage 0 throwaway pilot families in poc/pilot_families.py, and their exclusion from the study.

Hermetic: no model, network or tool call. pilot_families and scale_tasks are imported inside
the fixture only, never at collection time, scale_tasks first and pilot_families second.
"""

from __future__ import annotations

import ast
import importlib
import json
import sys
from pathlib import Path

import pytest

POC_DIR = Path(__file__).resolve().parents[1] / "poc"

STUDY_IDS = (
    "f1_open_total",
    "f2_top_open",
    "f3_window_report",
    "f4_most_paid",
    "f5_lookup_names",
    "n1_paid_total",
    "d1_open_total_by_name",
)
PILOT_IDS = ("pilot_largest_invoice", "pilot_status_counts", "pilot_customer_emails")

GEN = {
    "seed": 7,
    "family_count": 7,
    "rank_exponent": 1.1,
    "novel_fraction": 0.2,
    "split": 0.5,
    "length": 30,
}

# Every (family index, pool index) pair: 3 families, each with 3 instances plus 3
# promotion inputs. The total is pinned by test_pool_case_count.
POOL_CASES = [(f, p) for f in range(3) for p in range(6)]


@pytest.fixture
def mods(monkeypatch):
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in ("pilot_families", "scale_tasks"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    scale_tasks = importlib.import_module("scale_tasks")
    pilot_families = importlib.import_module("pilot_families")
    return scale_tasks, pilot_families


def _pool(family: dict) -> list[dict]:
    return [*family["instances"], *family["promotion_inputs"]]


def _shown(params: dict) -> dict:
    return {k: ", ".join(v) if isinstance(v, list) else v for k, v in params.items()}


def _wrong(family_id: str, answer: dict) -> dict:
    if family_id == "pilot_largest_invoice":
        return {**answer, "amount_cents": answer["amount_cents"] + 1}
    if family_id == "pilot_status_counts":
        return {**answer, "open_invoice_count": answer["open_invoice_count"] + 1}
    emails = dict(answer["emails"])
    emails.pop(next(iter(emails)))
    return {"emails": emails}


def test_pool_case_count():
    """Fails if the parametrized (family, pool param) case list is not exactly 18 pairs."""
    assert len(POOL_CASES) == 18


def test_three_pilot_families_in_order(mods):
    """Fails if PILOT_FAMILIES is not exactly the three pilot families, in order and marked."""
    _, pilot = mods
    families = pilot.PILOT_FAMILIES
    assert len(families) == 3
    assert tuple(f["id"] for f in families) == PILOT_IDS
    for f in families:
        assert f["id"].startswith("pilot_")
        assert f["kind"] == "pilot_throwaway"
        assert f["cache_key"] == f["id"]


def test_pool_params_match_param_types(mods):
    """Fails if a pool param's keys or value types disagree with the family's param_types."""
    _, pilot = mods
    for f in pilot.PILOT_FAMILIES:
        assert f["instances"]
        assert f["promotion_inputs"]
        for params in _pool(f):
            assert set(params) == set(f["param_types"])
            for name, kind in f["param_types"].items():
                value = params[name]
                assert isinstance(value, kind)
                if kind is list:
                    assert value
                    assert all(type(x) is str for x in value)


@pytest.mark.parametrize(("family_index", "pool_index"), POOL_CASES)
def test_reference_answer_is_accepted(mods, family_index, pool_index):
    """Fails if a family's checker rejects its own reference answer for a pool param."""
    _, pilot = mods
    family = pilot.PILOT_FAMILIES[family_index]
    pool = _pool(family)
    assert len(pool) == 6
    params = pool[pool_index]
    assert family["acceptance_check"](family, params, family["expected"](params)) is True


@pytest.mark.parametrize(("family_index", "pool_index"), POOL_CASES)
def test_wrong_and_malformed_answers_are_rejected(mods, family_index, pool_index):
    """Fails if a checker accepts a wrong answer, or raises or accepts on None or {}."""
    _, pilot = mods
    family = pilot.PILOT_FAMILIES[family_index]
    params = _pool(family)[pool_index]
    check = family["acceptance_check"]
    wrong = _wrong(family["id"], family["expected"](params))
    assert check(family, params, wrong) is False
    assert check(family, params, None) is False
    assert check(family, params, {}) is False


def test_promotion_inputs_disjoint_from_instances(mods):
    """Fails if a promotion input shares any parameter value with an instance."""
    _, pilot = mods
    for f in pilot.PILOT_FAMILIES:

        def values(pool):
            out = set()
            for params in pool:
                for v in params.values():
                    if isinstance(v, list):
                        out.update(v)
                    else:
                        out.add(v)
            return out

        assert values(f["instances"]).isdisjoint(values(f["promotion_inputs"])), f["id"]


def test_pilot_module_imports_only_allowed_modules():
    """Fails if poc/pilot_families.py imports anything beyond __future__, json and pathlib."""
    tree = ast.parse((POC_DIR / "pilot_families.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0] if node.level == 0 else ".")
    assert imported == {"__future__", "json", "pathlib"}


def test_study_families_unchanged_after_pilot_import(mods):
    """Fails if scale_tasks.FAMILIES is not the pinned study set or holds a pilot id or key."""
    scale_tasks, pilot = mods
    assert tuple(f["id"] for f in scale_tasks.FAMILIES) == STUDY_IDS
    study = {f["id"] for f in scale_tasks.FAMILIES} | {f["cache_key"] for f in scale_tasks.FAMILIES}
    for f in pilot.PILOT_FAMILIES:
        assert f["id"] not in study
        assert f["cache_key"] not in study


def test_default_stream_has_only_study_tasks(mods):
    """Fails if the default scale_tasks.stream() is not exactly the pinned study task ids."""
    scale_tasks, _ = mods
    ids = [t["id"] for t in scale_tasks.stream()]
    assert ids == [f"{fid}_i{i}" for i in range(3) for fid in STUDY_IDS]


def test_default_generated_stream_has_only_study_tasks(mods):
    """Fails if the default generated_stream differs from the study-restricted one or has a pilot."""
    scale_tasks, _ = mods

    def keys(tasks):
        return [
            (t["id"], t["family"], json.dumps(t["params"], sort_keys=True), t["rank"], t["segment"])
            for t in tasks
        ]

    default = scale_tasks.generated_stream(**GEN)
    restricted = scale_tasks.generated_stream(**GEN, families=STUDY_IDS)
    assert keys(default) == keys(restricted)
    assert not any(t["family"].startswith("pilot_") for t in default)


def test_templates_format_for_every_pool_param(mods):
    """Fails if a pilot template does not format for one of its pool params."""
    _, pilot = mods
    for f in pilot.PILOT_FAMILIES:
        for params in _pool(f):
            text = f["template"].format(**_shown(params))
            assert "{customer_id" not in text
