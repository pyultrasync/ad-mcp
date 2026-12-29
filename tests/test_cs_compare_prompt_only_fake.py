"""Hermetic proof that a fake seeing only the rendered prompt and the tool results passes
all four check parts on cs-dev-03 through the direct and code paths.

The one seam fake is ``test_cs_model_client.FakeTransport`` at
``cs_model_client._run_transport``. The real command is never run.
"""

import inspect
import json
from pathlib import Path

import pytest
from test_cs_model_client import FakeTransport, _reply

from ad_mcp import cs_compare, cs_model_client, cs_task_replay, monty_executor
from ad_mcp.cs_model_client import ModelClient

TASK_ID = "cs-dev-03"
_TOOL = "customer_service/list_open_tickets"
_ROWS_KEY = "tickets"
_ROW_ID = "ticket_id"
_PROMPT_KEYS = frozenset(
    {
        "request",
        "output_contract",
        "customer_stated_identifiers",
        "user_turns",
        "tools",
        "tool_results",
        "code_instructions",
        "failed_runs",
        "previous_run_failure",
    }
)
_REFERENCE_KEYS = (
    "required_facts",
    "reference_sequence",
    "derivation",
    "expected_state",
    "consented_write",
)


def _fact_names(contract: str) -> list[str]:
    (line,) = [ln for ln in contract.split("\n") if ln.startswith("facts: ")]
    return [entry.rsplit(" (", 1)[0] for entry in line[len("facts: ") :].split(", ")]


def _prompt_only_reply(prompt: str) -> tuple[int, str]:
    req = json.loads(prompt)
    if req["request"] == "answer" or (req["request"] == "next_step" and req["tool_results"]):
        rows = req["tool_results"][-1]["result"][_ROWS_KEY]
        name = _fact_names(req["output_contract"])[0]
        return _reply(
            {"answer": {"facts": {name: len(rows)}, "rows": {name: [r[_ROW_ID] for r in rows]}}}
        )
    # The answer request offers no tools, so arguments are read only when a call is due.
    tool = next(t for t in req["tools"] if t["name"] == _TOOL)
    args = {k: req["customer_stated_identifiers"][k] for k in tool["input_schema"]["required"]}
    if req["request"] == "write_code":
        assert f"Define {cs_model_client.CODE_ENTRYPOINT}(tools, args)" in req["code_instructions"]
        assert monty_executor._PRELUDE in req["code_instructions"]
        return _reply(
            {"code": f"def run(tools, args):\n    return [tools.call({_TOOL!r}, {args!r})]\n"}
        )
    assert req["request"] == "next_step" and req["tool_results"] == []
    return _reply({"tool": _TOOL, "arguments": args})


@pytest.fixture(autouse=True)
def _hermetic_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


def _assert_prompt_only(fake: FakeTransport, task: dict) -> None:
    assert list(inspect.signature(_prompt_only_reply).parameters) == ["prompt"]
    assert _prompt_only_reply.__code__.co_freevars == ()
    reference = json.dumps(task["reference_sequence"], sort_keys=True)
    for _, prompt, _ in fake.calls:
        assert set(json.loads(prompt)) <= _PROMPT_KEYS
        assert not [key for key in _REFERENCE_KEYS if key in prompt]
        assert reference not in prompt
    first = json.loads(fake.calls[0][1])
    assert first["output_contract"] == cs_model_client.render_output_contract(task)
    assert first["customer_stated_identifiers"] == task["supplied_identifiers"]


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arm) -> tuple[dict, FakeTransport]:
    fake = FakeTransport([_prompt_only_reply] * 4)
    monkeypatch.setattr(cs_model_client, "_run_transport", fake)
    out_dir = tmp_path / arm.value
    cs_compare.run_compare(
        None, out_dir, cap=10, model=ModelClient("model-x"), arm=arm, task_ids=(TASK_ID,)
    )
    report = json.loads((out_dir / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))
    (entry,) = report["tasks"]
    return entry, fake


def _task() -> dict:
    task = next(t for t in cs_task_replay.load_task_file(None)["tasks"] if t["id"] == TASK_ID)
    assert task["kind"] == "read"
    return task


def _assert_wins(entry: dict) -> None:
    assert entry["status"] == "answered"
    assert (entry["facts"], entry["structure"], entry["state"], entry["exposure"]) == ("pass",) * 4
    assert entry["overall"] is True


def test_prompt_only_fake_wins_direct_path(tmp_path, monkeypatch) -> None:
    task = _task()
    entry, fake = _run(tmp_path, monkeypatch, cs_compare.CompareArm.DIRECT)
    _assert_wins(entry)
    assert [json.loads(p)["request"] for _, p, _ in fake.calls] == ["next_step", "next_step"]
    _assert_prompt_only(fake, task)


def test_prompt_only_fake_wins_code_path(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    task = _task()
    entry, fake = _run(tmp_path, monkeypatch, cs_compare.CompareArm.CODE)
    _assert_wins(entry)
    assert [json.loads(p)["request"] for _, p, _ in fake.calls] == ["write_code", "answer"]
    _assert_prompt_only(fake, task)
