"""The scale harness's per-invocation model-call cap (poc/scale_harness.py --max-model-calls).

Hermetic: the model is a stand-in for run_cli at all three names the harness looks it up by,
and every stand-in call is appended to one shared list, so the count is the number of model
calls the harness made. Snippets run in the real pydantic_monty package locally. scale_harness is
imported inside the fixture only, never at collection time, because importing it sets
POC_FIXTURE and repoints synthetic_tools. The cap's stop is read only from the record's typed
refusal event (kind refusal, error_type model_call_cap), never from printed text.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from ad_mcp import record, synthetic_tools

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
SCHEMA = Path(__file__).resolve().parents[1] / "src" / "ad_mcp" / "schemas" / "event.schema.json"
I0 = "f1_open_total_i0"
DICT_CODE = 'def run(tools, args):\n    return {"open_amount_cents": -1}\n'
OPEN_CODE = (
    "def run(tools, args):\n"
    '    r = tools.call("ledger/list_invoices", '
    '{"customer_id": args["customer_id"], "status": "open"})\n'
    '    return {"open_count": len(r.get("invoices", []))}\n'
)
SCHEMA_KINDS = [
    "demand",
    "attempt",
    "tool_call",
    "reuse_hit",
    "generation",
    "promotion",
    "refusal",
    "incident",
    "result",
    "promotion_repaired",
    "result_masked",
    "upstream_write_forwarded",
]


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


def _reply(text) -> dict:
    return {"result": text, "usage": {}, "_wall_ms": 0.0}


def _python(code) -> dict:
    return _reply("```python\n" + code + "```")


def _stand_ins(monkeypatch, module, b_code=DICT_CODE) -> list:
    """Patch run_cli at all three lookup names; every call appends to the returned list."""
    calls: list = []

    def fake_harness(prompt, system_prompt, extra, model, env=None):
        calls.append("harness")
        if system_prompt == module.harness.PROMPT_A:
            return _reply('{"open_amount_cents": 0}')
        return _python(b_code) if b_code is not None else _reply("no code here")

    def fake_c(prompt, system_prompt, extra, model, env=None):
        calls.append("c")
        return _python(DICT_CODE)

    def fake_d(prompt, system_prompt, extra, model, env=None):
        calls.append("d")
        task = next(t for t in module.scale_tasks.stream() if t["id"] == I0)
        fields = {
            "name": "invoices.sum_open_total",
            "summary": "Total of a customer's open invoices.",
            "docstring": task["text"],
            "code": OPEN_CODE,
            "inputs": {"type": "object"},
            "outputs": {"type": "object"},
        }
        return _reply("```json\n" + json.dumps(fields) + "\n```")

    monkeypatch.setattr(module.harness, "run_cli", fake_harness)
    monkeypatch.setattr(module, "run_cli", fake_c)
    monkeypatch.setattr(module.condition_d, "run_cli", fake_d)
    return calls


def _main(poc, monkeypatch, out, conditions, tasks=(), extra=()) -> list:
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(out), "--conditions", ",".join(conditions)]
    if tasks:
        argv += ["--tasks", ",".join(tasks)]
    monkeypatch.setattr(sys, "argv", [*argv, *extra])
    poc.main()
    rows_path = out / "rows.jsonl"
    if not rows_path.exists():
        return []
    return [json.loads(r) for r in rows_path.read_text().splitlines()]


def _cap_refusals(out) -> list:
    return [
        e
        for e in record.read(out / "execution_record.jsonl")
        if e["kind"] == "refusal" and e["error_type"] == "model_call_cap"
    ]


def _first_ids(poc, n) -> list:
    return [t["id"] for t in poc.scale_tasks.stream()[:n]]


def _no_ms(row) -> dict:
    return {k: v for k, v in row.items() if not k.endswith("_ms")}


def test_cap_stops_before_next_call(poc, monkeypatch, tmp_path):
    """Fails if the cap spends call cap+1, writes a row for the stopped unit or no refusal."""
    calls = _stand_ins(monkeypatch, poc)
    ids = _first_ids(poc, 5)
    rows = _main(poc, monkeypatch, tmp_path, ["B"], ids, ["--max-model-calls", "3"])
    assert len(calls) == 3
    assert len(rows) == 3
    (event,) = _cap_refusals(tmp_path)
    assert event["error_type"] == poc.task_events.MODEL_CALL_CAP
    assert event["detail"]["cap"] == 3
    assert event["detail"]["calls"] == 3
    stopped = f"B-{ids[3]}-r0"
    assert event["task_id"] == stopped
    assert all(row["task_run_id"] != stopped for row in rows)


def test_capped_rows_equal_uncapped_prefix(poc, monkeypatch, tmp_path):
    """Fails if a capped run's completed rows differ from the same units run without a stop."""
    _stand_ins(monkeypatch, poc)
    ids = _first_ids(poc, 5)
    uncapped = _main(poc, monkeypatch, tmp_path / "uncapped", ["B"], ids)
    capped = _main(poc, monkeypatch, tmp_path / "capped", ["B"], ids, ["--max-model-calls", "3"])
    assert [_no_ms(r) for r in capped] == [_no_ms(r) for r in uncapped[:3]]


def test_retries_take_from_the_cap(poc, monkeypatch, tmp_path):
    """Fails if B's retry does not take from the cap."""
    calls = _stand_ins(monkeypatch, poc, b_code=None)
    ids = _first_ids(poc, 5)
    rows = _main(poc, monkeypatch, tmp_path, ["B"], ids, ["--max-model-calls", "3"])
    assert len(calls) == 3
    assert len(rows) == 1
    assert len(_cap_refusals(tmp_path)) == 1


def test_condition_c_and_d_share_the_counter(poc, monkeypatch, tmp_path):
    """Fails if C and D each get their own counter."""
    calls = _stand_ins(monkeypatch, poc)
    rows = _main(poc, monkeypatch, tmp_path, ["C", "D"], [I0], ["--max-model-calls", "1"])
    assert len(calls) == 1
    (row,) = rows
    assert row["condition"] == "C"
    (event,) = _cap_refusals(tmp_path)
    assert event["task_id"].startswith("D-")


def test_replays_share_the_counter(poc, monkeypatch, tmp_path):
    """Fails if the counter resets at a replay boundary."""
    calls = _stand_ins(monkeypatch, poc)
    rows = _main(
        poc, monkeypatch, tmp_path, ["B"], [I0], ["--reps", "3", "--max-model-calls", "2"]
    )
    assert len(calls) == 2
    assert len(rows) == 2


def test_default_cap_is_60(poc, monkeypatch, tmp_path):
    """Fails if the cap is off by default or its default is not 60."""
    assert poc.harness.DEFAULT_MAX_MODEL_CALLS == 60
    calls = _stand_ins(monkeypatch, poc, b_code=None)
    _main(poc, monkeypatch, tmp_path, ["B"], extra=["--reps", "2"])
    assert len(calls) == 60
    (event,) = _cap_refusals(tmp_path)
    assert event["detail"]["cap"] == 60


def test_under_cap_unchanged(poc, monkeypatch, tmp_path):
    """Fails if a run under the cap changes its rows or records a cap refusal."""
    _stand_ins(monkeypatch, poc)
    ids = _first_ids(poc, 5)
    default = _main(poc, monkeypatch, tmp_path / "default", ["B"], ids)
    high = _main(
        poc, monkeypatch, tmp_path / "high", ["B"], ids, ["--max-model-calls", "1000"]
    )
    assert len(default) == 5
    assert [_no_ms(r) for r in default] == [_no_ms(r) for r in high]
    assert _cap_refusals(tmp_path / "default") == []
    assert _cap_refusals(tmp_path / "high") == []
    assert not any("model_call" in key for row in default + high for key in row)


def test_cap_below_one_refused(poc, monkeypatch, tmp_path):
    """Fails if a cap of 0 is accepted, which would switch the cap off silently."""
    calls = _stand_ins(monkeypatch, poc)
    with pytest.raises(SystemExit):
        _main(poc, monkeypatch, tmp_path, ["B"], [I0], ["--max-model-calls", "0"])
    assert calls == []


def test_model_call_cap_unit(poc):
    """Fails if take() lets call cap+1 through or a non-positive or bool cap is accepted."""
    cap = poc.harness.ModelCallCap(2)
    cap.take()
    cap.take()
    with pytest.raises(poc.harness.ModelCallCapReached) as exc:
        cap.take()
    assert exc.value.cap == 2
    assert exc.value.calls == 2
    for bad in (0, True):
        with pytest.raises(ValueError):
            poc.harness.ModelCallCap(bad)


def test_no_new_event_kind(poc, monkeypatch, tmp_path):
    """Fails if the cap's stop writes a kind outside the schema or the schema's kind set grows."""
    _stand_ins(monkeypatch, poc)
    _main(poc, monkeypatch, tmp_path, ["B"], _first_ids(poc, 5), ["--max-model-calls", "3"])
    enum = json.loads(SCHEMA.read_text())["properties"]["kind"]["enum"]
    assert enum == SCHEMA_KINDS
    kinds = {e["kind"] for e in record.read(tmp_path / "execution_record.jsonl")}
    assert kinds <= set(enum)
