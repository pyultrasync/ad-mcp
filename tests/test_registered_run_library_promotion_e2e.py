"""Registered-run mode for condition D, end to end: library promotion on declared inputs.

Hermetic: drives scale_harness.main() with --registered-lock. The model is one stand-in for
condition_d.run_cli, and the operations run under the real pydantic_monty package locally.
scale_harness is imported inside the fixture only, never at collection time, because importing
it sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import hashlib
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

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
NAME = "invoices.sum_open_total"
F1 = "f1_open_total"
F1_PROMOTION_IDS = ("c-004", "c-016", "c-038")
# With family_count 1, this definition seed selects f1 for every stream position.
D = hashlib.sha256(b"definition-7").hexdigest()
M = hashlib.sha256(b"materials").hexdigest()
LOCK = {
    "family_count": 1,
    "rank_exponents": [0, 1, 2],
    "novel_fraction": 0.0,
    "split": 0.5,
    "stream_length": 4,
    "session_length": 2,
    "retriever_top_k": 1,
    "reference_price_ratio": 1,
}
RUN_DIRS = ["rank_exponent_0.0", "rank_exponent_1.0", "rank_exponent_2.0"]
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


def _f1(poc) -> dict:
    return next(f for f in poc.scale_tasks.FAMILIES if f["id"] == F1)


def _registered_main(poc, monkeypatch, tmp_path, code) -> tuple[Path, list]:
    calls = []
    fields = {
        "name": NAME,
        "summary": "Total of a customer's open invoices.",
        "docstring": _f1(poc)["template"],
        "code": code,
        "inputs": {"type": "object"},
        "outputs": {"type": "object"},
    }

    def fake(prompt, system_prompt, extra, model, env=None):
        calls.append((prompt, system_prompt, extra, model, env))
        reply = "```json\n" + json.dumps(fields) + "\n```"
        return {"result": reply, "usage": {}, "_wall_ms": 0.0}

    monkeypatch.setattr(poc.condition_d, "run_cli", fake)
    lock = tmp_path / "lock.json"
    lock.write_text(json.dumps(LOCK))
    out = tmp_path / "out"
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(out), "--conditions", "D", "--retriever", "lexical"]
    argv += ["--registered-lock", str(lock), "--definition-sha256", D, "--materials-sha256", M]
    monkeypatch.setattr(sys, "argv", argv)
    poc.main()
    return out, calls


def _rows(run_dir: Path) -> list[dict]:
    lines = (run_dir / "rows.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _events(run_dir: Path) -> list[dict]:
    return record.read(run_dir / "execution_record.jsonl")


def _op_root(run_dir: Path) -> Path:
    (root,) = list((run_dir / "operations").iterdir())
    return root


def _assert_spans_sessions(rows: list[dict]) -> list[str]:
    assert len(rows) == LOCK["stream_length"]
    assert len(rows) > LOCK["session_length"]
    assert {r["family"] for r in rows} == {F1}
    assert {r["condition"] for r in rows} == {"D"}
    assert all(r["correct"] is True for r in rows)
    sessions = sorted({r["session"] for r in rows})
    prefix = rows[0]["session"].removesuffix("-s0")
    assert sessions == [prefix + "-s0", prefix + "-s1"]
    return sessions


def _assert_no_promotion_inputs(poc, run_dir: Path, events: list[dict]) -> None:
    assert events
    text = (run_dir / "execution_record.jsonl").read_text()
    rows_text = (run_dir / "rows.jsonl").read_text()
    truth_text = (run_dir / "ground_truth.jsonl").read_text()
    assert "promotion_inputs" not in text
    for params in _f1(poc)["promotion_inputs"]:
        for value in params.values():
            needle = json.dumps(value)
            assert needle not in text
            assert needle not in rows_text
            assert needle not in truth_text
    assert not any(e["task_id"].startswith("promotion-check") for e in events)


def test_f1_promotion_inputs_match_one_wrong_code(poc):
    f1 = _f1(poc)
    assert tuple(p["customer_id"] for p in f1["promotion_inputs"]) == F1_PROMOTION_IDS
    assert "c-016" not in [i["customer_id"] for i in f1["instances"]]


def test_registered_run_promotes_operation_passing_every_input(poc, monkeypatch, tmp_path):
    out, calls = _registered_main(poc, monkeypatch, tmp_path, PASS_CODE)
    generated = 0
    for name in RUN_DIRS:
        run_dir = out / name
        rows = _rows(run_dir)
        sessions = _assert_spans_sessions(rows)
        events = _events(run_dir)
        promotions = [e for e in events if e["kind"] == "promotion"]
        assert len(promotions) == 1
        assert promotions[0]["operation"]["name"] == NAME
        assert promotions[0]["operation"]["version"] == "0.1.0"
        assert promotions[0]["session_id"] == sessions[0]
        op = store.get(_op_root(run_dir), NAME, "0.1.0", sessions[1])
        assert op["trust_tier"] == "promoted_reviewed"
        _assert_no_promotion_inputs(poc, run_dir, events)
        generated += sum(r["generated"] for r in rows)
    # The promotion check made no model call: every call is one row's generation.
    assert len(calls) == generated == 3


def test_registered_run_does_not_promote_operation_failing_one_input(poc, monkeypatch, tmp_path):
    out, calls = _registered_main(poc, monkeypatch, tmp_path, ONE_WRONG_CODE)
    generated = 0
    for name in RUN_DIRS:
        run_dir = out / name
        rows = _rows(run_dir)
        sessions = _assert_spans_sessions(rows)
        events = _events(run_dir)
        assert not any(e["kind"] == "promotion" for e in events)
        assert any(e["kind"] == "generation" and e["outcome"] == "ok" for e in events)
        root = _op_root(run_dir)
        entries = 0
        for s in sessions:
            for entry in store.find(root, s):
                op = store.get(root, entry["name"], entry["version"], s)
                assert op["trust_tier"] == "generated_unreviewed"
                assert op["visibility"] == f"session:{s}"
                entries += 1
        assert entries >= 1
        _assert_no_promotion_inputs(poc, run_dir, events)
        generated += sum(r["generated"] for r in rows)
    assert len(calls) == generated
