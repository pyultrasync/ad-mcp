"""Registered-run promotion on each family's declared promotion_inputs in poc/condition_d.py.

Hermetic: the model is one stand-in for run_cli, and the operations run through the product
runner under the real pydantic_monty package locally. scale_harness is imported inside the
fixture only, never at collection time, because importing it sets POC_FIXTURE and repoints
synthetic_tools.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from ad_mcp import record, store, synthetic_tools

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)

ROOT = Path(__file__).resolve().parents[1]
POC_DIR = ROOT / "poc"
NAME = "invoices.sum_open_total"
TASK_IDS = ["f1_open_total_i0", "f1_open_total_i1"]
F1_PROMOTION_IDS = ("c-004", "c-016", "c-038")
PASS_CODE = (
    "def run(tools, args):\n"
    '    r = tools.call("ledger/list_invoices", '
    '{"customer_id": args["customer_id"], "status": "open"})\n'
    '    return {"open_amount_cents": sum(i["amount_cents"] for i in r.get("invoices", []))}\n'
)
ONE_WRONG_CODE = (
    "def run(tools, args):\n"
    '    if args["customer_id"] == "c-016":\n'
    '        return {"open_amount_cents": -1}\n'
    '    r = tools.call("ledger/list_invoices", '
    '{"customer_id": args["customer_id"], "status": "open"})\n'
    '    return {"open_amount_cents": sum(i["amount_cents"] for i in r.get("invoices", []))}\n'
)


@pytest.fixture
def poc(monkeypatch):
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in ("scale_harness", "scale_tasks", "harness", "condition_d", "lexical_retriever"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("scale_harness")
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", module.scale_tasks.FIXTURE_PATH)
    return module


def _task(module, task_id):
    return next(t for t in module.scale_tasks.stream() if t["id"] == task_id)


def _f1(module) -> dict:
    return next(f for f in module.scale_tasks.FAMILIES if f["id"] == "f1_open_total")


def _stand_in(monkeypatch, module, code) -> None:
    fields = {
        "name": NAME,
        "summary": "Total of a customer's open invoices.",
        "docstring": _task(module, "f1_open_total_i0")["text"],
        "code": code,
        "inputs": {"type": "object"},
        "outputs": {"type": "object"},
    }

    def fake(prompt, system_prompt, extra, model, env=None):
        reply = "```json\n" + json.dumps(fields) + "\n```"
        return {"result": reply, "usage": {}, "_wall_ms": 0.0}

    monkeypatch.setattr(module.condition_d, "run_cli", fake)


def _run_d(module, task_id, record_path, library) -> dict:
    task = _task(module, task_id)
    return module.condition_d.condition_d(
        task,
        "stand-in",
        record_path,
        task_id,
        library,
        module.PROMPT_C,
        module._family_prompt(task),
    )


def _sessions(poc, tmp_path, registered=True):
    families = {f["id"]: f for f in poc.scale_tasks.FAMILIES} if registered else None
    return poc.condition_d.Sessions(
        tmp_path / "ops", "run", 1, tmp_path / "record.jsonl", promotion_families=families
    )


def _run_sessions(poc, monkeypatch, tmp_path, code, registered=True):
    _stand_in(monkeypatch, poc, code)
    sessions = _sessions(poc, tmp_path, registered)
    record_path = tmp_path / "record.jsonl"
    results = []
    for task_id in TASK_IDS:
        task = _task(poc, task_id)
        library, _ = sessions.start(task)
        res = _run_d(poc, task_id, record_path, library)
        sessions.finish(task, task_id, res)
        results.append(res)
    return sessions, record_path, results


def _promotions(record_path) -> list[dict]:
    return [e for e in record.read(record_path) if e["kind"] == "promotion"]


def test_f1_declares_the_promotion_inputs_these_tests_use(poc):
    """Fails if f1's declared promotion inputs drift from the ids the codes below rely on."""
    ids = tuple(p["customer_id"] for p in _f1(poc)["promotion_inputs"])
    assert ids == F1_PROMOTION_IDS
    assert "c-016" not in [p["customer_id"] for p in _f1(poc)["instances"]]


def test_registered_promotes_when_every_promotion_input_passes(poc, monkeypatch, tmp_path):
    """Fails if an operation passing every declared promotion input is not promoted once."""
    _, record_path, _ = _run_sessions(poc, monkeypatch, tmp_path, PASS_CODE)
    promotions = _promotions(record_path)
    assert len(promotions) == 1
    ref = promotions[0]["operation"]
    stored = store.get(tmp_path / "ops", ref["name"], ref["version"], "run-s1")
    assert stored["trust_tier"] == "promoted_reviewed"


def test_registered_one_failing_promotion_input_blocks_promotion(poc, monkeypatch, tmp_path):
    """Fails if one failing promotion input does not block promotion of a correct producer."""
    _, record_path, results = _run_sessions(poc, monkeypatch, tmp_path, ONE_WRONG_CODE)
    assert results[0]["answer"] == _task(poc, TASK_IDS[0])["expected"]()
    assert _promotions(record_path) == []
    stored = store.get(tmp_path / "ops", NAME, "0.1.0", "run-s0")
    assert stored["trust_tier"] == "generated_unreviewed"
    assert stored["visibility"] == "session:run-s0"


def test_registered_check_makes_no_model_call(poc, monkeypatch, tmp_path):
    """Fails if the promotion check or the boundary that uses it calls the model."""
    _stand_in(monkeypatch, poc, PASS_CODE)
    sessions = _sessions(poc, tmp_path)
    record_path = tmp_path / "record.jsonl"
    task = _task(poc, TASK_IDS[0])
    library, _ = sessions.start(task)
    res = _run_d(poc, TASK_IDS[0], record_path, library)

    def forbidden(*args, **kwargs):
        raise AssertionError("the promotion check must not call the model")

    monkeypatch.setattr(poc.condition_d, "run_cli", forbidden)
    monkeypatch.setattr(poc.harness, "run_cli", forbidden)
    sessions.finish(task, TASK_IDS[0], res)
    sessions.start(_task(poc, TASK_IDS[1]))
    assert len(_promotions(record_path)) == 1


def test_registered_check_writes_nothing_to_record(poc, monkeypatch, tmp_path):
    """Fails if the promotion check writes any event or promotion-input value to the record."""
    _stand_in(monkeypatch, poc, PASS_CODE)
    sessions = _sessions(poc, tmp_path)
    record_path = tmp_path / "record.jsonl"
    task = _task(poc, TASK_IDS[0])
    library, _ = sessions.start(task)
    res = _run_d(poc, TASK_IDS[0], record_path, library)
    before = record_path.read_bytes()
    sessions.finish(task, TASK_IDS[0], res)
    assert record_path.read_bytes() == before
    count = len(record.read(record_path))
    sessions.start(_task(poc, TASK_IDS[1]))
    new = record.read(record_path)[count:]
    assert [e["kind"] for e in new] == ["promotion"]
    text = record_path.read_text()
    for cid in F1_PROMOTION_IDS:
        assert cid not in text
    assert not [e for e in record.read(record_path) if e["task_id"].startswith("promotion-check")]


def test_check_false_when_no_promotion_inputs(poc, monkeypatch, tmp_path):
    """Fails if a family declaring no promotion inputs lets an operation pass the check."""
    _stand_in(monkeypatch, poc, PASS_CODE)
    library = poc.condition_d.Library(tmp_path / "ops" / "s1", "s1")
    _run_d(poc, TASK_IDS[0], tmp_path / "record.jsonl", library)
    op = store.get(library.root, NAME, "0.1.0", "s1")
    family = _f1(poc)
    assert poc.condition_d.passes_promotion_inputs(op, family) is True
    assert poc.condition_d.passes_promotion_inputs(op, {**family, "promotion_inputs": []}) is False


def test_stand_in_unchanged_outside_registered_mode(poc, monkeypatch, tmp_path):
    """Fails if Sessions without promotion_families stops using the producing task's answer."""

    def forbidden(*args, **kwargs):
        raise AssertionError("passes_promotion_inputs must not run outside registered-run mode")

    monkeypatch.setattr(poc.condition_d, "passes_promotion_inputs", forbidden)
    _, record_path, _ = _run_sessions(poc, monkeypatch, tmp_path, ONE_WRONG_CODE, registered=False)
    assert len(_promotions(record_path)) == 1


def test_stores_passes_families_only_in_registered_mode(poc, tmp_path):
    """Fails if _stores does not hand Sessions the FAMILIES objects exactly in registered mode."""
    record_path = tmp_path / "record.jsonl"
    plain = poc._stores(
        argparse.Namespace(session_length=2, registered_lock=None), tmp_path, record_path, {}
    )
    assert plain.sessions._promotion_families is None
    registered = poc._stores(
        argparse.Namespace(session_length=2, registered_lock="lock.json"),
        tmp_path,
        record_path,
        {},
    )
    families = registered.sessions._promotion_families
    assert list(families) == [f["id"] for f in poc.scale_tasks.FAMILIES]
    for family in poc.scale_tasks.FAMILIES:
        assert families[family["id"]] is family
