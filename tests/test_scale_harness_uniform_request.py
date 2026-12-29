"""The opt-in --uniform-request option of poc/scale_harness.py.

Hermetic: the model is one stand-in for run_cli, so condition A never starts the ledger MCP
server, and the snippets run in the real pydantic_monty package locally. scale_harness is
imported inside the fixture only, never at collection time, because importing it sets
POC_FIXTURE and repoints synthetic_tools. Every run writes only under tmp_path.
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
OPEN_CODE = (
    "def run(tools, args):\n"
    '    r = tools.call("ledger/list_invoices", '
    '{"customer_id": args["customer_id"], "status": "open"})\n'
    '    return {"open_count": len(r.get("invoices", []))}\n'
)
TASK_ID = "f1_open_total_i0"
CONDITIONS = ("A", "B", "C", "D")
UNIFORM_SENTENCE = (
    "args is a dict holding the task's parameters, with the keys named in the task template; "
    "read every parameter from args and never hard-code an example value."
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


def _task(poc) -> dict:
    return next(t for t in poc.scale_tasks.stream() if t["id"] == TASK_ID)


def _fields(poc) -> dict:
    return {
        "name": "invoices.sum_open_total",
        "summary": "Total of a customer's open invoices.",
        "docstring": _task(poc)["text"],
        "code": OPEN_CODE,
        "inputs": {"type": "object"},
        "outputs": {"type": "object"},
    }


def _prompts(poc, monkeypatch, out, cond, flag) -> tuple[list, list]:
    calls = []

    def fake(prompt, system_prompt, extra, model, env=None):
        calls.append((prompt, system_prompt))
        if cond == "A":
            text = '{"open_amount_cents": 0}'
        elif cond == "D":
            text = "```json\n" + json.dumps(_fields(poc)) + "\n```"
        else:
            text = "```python\n" + DICT_CODE + "```"
        return {"result": text, "usage": {}, "_wall_ms": 0.0}

    monkeypatch.setattr(poc.harness, "run_cli", fake)
    monkeypatch.setattr(poc, "run_cli", fake)
    monkeypatch.setattr(poc.condition_d, "run_cli", fake)
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(out), "--conditions", cond, "--tasks", TASK_ID]
    if flag:
        argv.append("--uniform-request")
    monkeypatch.setattr(sys, "argv", argv)
    poc.main()
    rows = [json.loads(line) for line in (out / "rows.jsonl").read_text().splitlines()]
    return calls, rows


def test_option_off_prompts_unchanged(poc, monkeypatch, tmp_path):
    """Fails if, without the flag, any condition's request or B's system prompt changes."""
    task = _task(poc)
    for cond in CONDITIONS:
        calls, rows = _prompts(poc, monkeypatch, tmp_path / cond, cond, False)
        expected = task["text"] if cond in ("A", "B") else poc._family_prompt(task)
        assert calls[0][0] == expected
        if cond == "B":
            assert calls[0][1] == poc.harness.PROMPT_B
        assert rows
        assert not any("uniform_request" in row for row in rows)


def test_option_on_every_condition_gets_template_and_params(poc, monkeypatch, tmp_path):
    """Fails if, with the flag, any condition's request is not the template with its params."""
    task = _task(poc)
    for cond in CONDITIONS:
        calls, rows = _prompts(poc, monkeypatch, tmp_path / cond, cond, True)
        prompt = calls[0][0]
        assert prompt == poc._family_prompt(task)
        assert task["template"] in prompt
        assert json.dumps(task["params"]) in prompt
        assert prompt != task["text"]
        if cond == "B":
            assert calls[0][1] == poc.PROMPT_B_UNIFORM
            assert calls[0][1] != poc.harness.PROMPT_B
        assert rows
        assert all(row["uniform_request"] is True for row in rows)


def test_option_on_b_runs_with_params(poc, monkeypatch, tmp_path):
    """Fails if B's code does not run with the task's parameters as args under the flag."""
    task = _task(poc)
    seen = []
    real_run = poc.harness.monty_executor.run

    def spy(*args, **kwargs):
        seen.append(args[2])
        return real_run(*args, **kwargs)

    monkeypatch.setattr(poc.harness.monty_executor, "run", spy)
    _prompts(poc, monkeypatch, tmp_path / "on", "B", True)
    assert seen and all(args == task["params"] for args in seen)
    seen.clear()
    _prompts(poc, monkeypatch, tmp_path / "off", "B", False)
    assert seen and all(args == {} for args in seen)


def test_prompt_b_uniform_differs_only_in_args_sentence(poc):
    """Fails if PROMPT_B_UNIFORM keeps the empty-args sentence or loses B's domain text."""
    assert "args is an empty dict." not in poc.PROMPT_B_UNIFORM
    assert UNIFORM_SENTENCE in poc.PROMPT_B_UNIFORM
    assert poc.PROMPT_B_UNIFORM.startswith(poc.harness.DOMAIN)
