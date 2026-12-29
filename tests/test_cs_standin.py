"""The dry-run stand-in model: deterministic, scripted, offline."""

import json
from pathlib import Path

import pytest

from ad_mcp import cs_standin, cs_task_replay
from ad_mcp.cs_standin import StandIn, StandInError, ToolCall

_OTHER_TOOL = "customer_service/list_ticket_categories"


def _tasks() -> list[dict]:
    return [t for t in cs_task_replay.load_task_file()["tasks"] if t["kind"] == "read"]


def test_default_follows_reference_sequence_then_answers(tmp_path: Path) -> None:
    for task in _tasks():
        replay = cs_task_replay.replay_task(task, tmp_path / "record.jsonl", bound=False)
        model = StandIn("dry-run")
        turns: list[dict] = [{"role": "user", "text": t} for t in task["simulated_user"]]
        calls = []
        for result in replay.step_results:
            step = model.step(task, tuple(turns))
            assert step.text is None
            calls.append({"tool": step.tool_call.tool, "arguments": step.tool_call.arguments})
            turns.append({"role": "assistant", **calls[-1]})
            turns.append({"role": "tool", "result": result})
        assert calls == task["reference_sequence"]
        final = model.step(task, tuple(turns))
        assert final.tool_call is None
        answer = json.loads(final.text)
        assert isinstance(answer, dict)
        assert answer["facts"] == {f["name"]: f["value"] for f in task["required_facts"]}
        assert model.invocations == len(calls) + 1


def test_two_instances_agree() -> None:
    task = _tasks()[0]
    turns = tuple({"role": "user", "text": t} for t in task["simulated_user"])
    a = StandIn("dry-run").step(task, turns)
    b = StandIn("dry-run").step(task, turns)
    assert a == b
    assert (a.input_tokens, a.output_tokens) == (b.input_tokens, b.output_tokens)
    assert (a.input_tokens, a.output_tokens) == (
        cs_standin.STEP_INPUT_TOKENS,
        cs_standin.STEP_OUTPUT_TOKENS,
    )


def test_script_overrides_default() -> None:
    task = _tasks()[0]
    assert _OTHER_TOOL not in [s["tool"] for s in task["reference_sequence"]]
    model = StandIn("dry-run", {task["id"]: [ToolCall(_OTHER_TOOL, {}), '{"facts": {}}']})
    first = model.step(task, ())
    assert first.tool_call == ToolCall(_OTHER_TOOL, {})
    second = model.step(task, ())
    assert second.tool_call is None and second.text == '{"facts": {}}'


def test_failed_and_exhausted_steps_count() -> None:
    task = _tasks()[0]
    call = ToolCall(_OTHER_TOOL, {})
    model = StandIn("dry-run", {task["id"]: [None, call]})
    with pytest.raises(StandInError):
        model.step(task, ())
    assert model.step(task, ()).tool_call == call
    assert model.invocations == 2
    with pytest.raises(StandInError):
        model.step(task, ())
    assert model.invocations == 3


def test_model_ref_is_constant() -> None:
    assert StandIn("anything").model_ref == cs_standin.MODEL_REF
