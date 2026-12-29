"""The cs-compare code arm: model-written code per task, run through the bound
submitted-code entry on Monty.

Hermetic: no network. The switch-on tests use the real Monty executor against the
in-process customer-service tools; executors that must not run are replaced at ``run``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import cli, container_executor, cs_compare, cs_task_replay, executor, monty_executor
from ad_mcp.cs_compare import CompareArm, CompareOutcome
from ad_mcp.cs_standin import StandIn

ROOT = Path(__file__).resolve().parents[1]
MARKERS = ROOT / "src" / "ad_mcp" / "fixtures" / "customer_service" / "markers.json"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
DATA_FLOW = "AD_MCP_DATA_FLOW_CHECK"
_AGGREGATE_TASK = "cs-dev-14"


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _events(out: Path) -> list[dict]:
    path = out / "record.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _spy(monkeypatch) -> list[dict]:
    calls: list[dict] = []
    original = cli.run_submitted_operation

    def spy(operation, args, **kwargs):
        calls.append({"operation": operation, "args": args, **kwargs})
        return original(operation, args, **kwargs)

    monkeypatch.setattr(cli, "run_submitted_operation", spy)
    return calls


def _foreign_markers(account: str) -> list[str]:
    doc = json.loads(MARKERS.read_text(encoding="utf-8"))
    return [m["marker"] for m in doc["markers"] if m["account_id"] != account]


def _tasks() -> dict[str, dict]:
    return {t["id"]: t for t in cs_task_replay.load_task_file(None)["tasks"]}


def _run(out: Path, model: StandIn, cap: int = 1000, task_path: Path | None = None):
    return cs_compare.run_compare(task_path, out, cap=cap, model=model, arm=CompareArm.CODE)


def test_code_arm_dry_run_over_development_half(tmp_path, monkeypatch) -> None:
    """Fails if the default stand-in code does not answer every single-account task."""
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.delenv(DATA_FLOW, raising=False)
    out = tmp_path / "out"
    outcome = _run(out, StandIn("dry-run"))
    assert outcome is CompareOutcome.COMPLETED
    report = _report(out)
    assert report["arm"] == "code"
    singles = [
        e for e in report["tasks"] if e["group"] == "single-account" and e["kind"] == "read"
    ]
    assert singles
    for entry in singles:
        assert entry["status"] == "answered", entry
        assert entry["overall"] is True, entry


@pytest.mark.parametrize("data_flow", ["", "1"])
def test_withheld_multi_account_result_never_leaks(tmp_path, monkeypatch, data_flow) -> None:
    """Fails if code that catches the withheld response and returns the error text can move
    another account's marker into the report or record, or the arm turns the data-flow
    rule on whatever the environment says."""
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(DATA_FLOW, data_flow)
    task = _tasks()[_AGGREGATE_TASK]
    doc = cs_task_replay.load_task_file(None)
    doc["tasks"] = [task]
    task_path = tmp_path / "tasks.json"
    task_path.write_text(json.dumps(doc), encoding="utf-8")
    call = task["reference_sequence"][0]
    code = (
        "def run(tools, args):\n"
        "    try:\n"
        f"        return [tools.call({call['tool']!r}, {call['arguments']!r})]\n"
        "    except Exception as error:\n"
        "        return [str(error)]\n"
    )
    calls = _spy(monkeypatch)
    out = tmp_path / "out"
    _run(out, StandIn("dry-run", codes={_AGGREGATE_TASK: [code]}), task_path=task_path)
    events = _events(out)
    assert any(
        e["kind"] == "refusal"
        and e["error_type"] == "response_foreign_account"
        and e["session_id"] == "cs-compare-code-" + _AGGREGATE_TASK
        for e in events
    )
    report_text = (out / cs_compare.REPORT_NAME).read_text(encoding="utf-8")
    record_text = (out / "record.jsonl").read_text(encoding="utf-8")
    for marker in _foreign_markers(task["account"]):
        assert marker not in report_text
        assert marker not in record_text
    (entry,) = _report(out)["tasks"]
    assert entry["exposure"] == "pass"
    assert calls
    assert all(c["data_flow_check"] is False for c in calls)


def test_opt_in_off_refuses_every_task_and_never_executes(tmp_path, monkeypatch) -> None:
    """Fails if any executor runs, or any task is not refused model_written_code, while the
    operator's opt-in is off."""
    monkeypatch.delenv(SWITCH, raising=False)

    def _raise(**kw):
        raise AssertionError("no executor may run")

    for module in (executor, container_executor, monty_executor):
        monkeypatch.setattr(module, "run", _raise)
    out = tmp_path / "out"
    _run(out, StandIn("dry-run"))
    ran = _report(out)["tasks"]
    assert ran
    for entry in ran:
        assert entry["status"] == "refused", entry
        assert entry["refusal"] == "model_written_code", entry
    events = _events(out)
    assert not [e for e in events if e["kind"] == "tool_call"]
    refused = [
        e for e in events if e["kind"] == "refusal" and e["error_type"] == "model_written_code"
    ]
    assert len(refused) == len(ran)


def test_cap_counts_reasks_and_stops(tmp_path, monkeypatch) -> None:
    """Fails if a re-ask after a failed run is not counted against the cap, or the run does
    not stop at the cap."""
    monkeypatch.setenv(SWITCH, "1")
    first = cs_task_replay.load_task_file(None)["tasks"][0]
    bad = 'def run(tools, args):\n    raise ValueError("x")\n'
    good = StandIn("dry-run").write_code(first, 0).text
    model = StandIn("dry-run", codes={first["id"]: [bad, good]})
    out = tmp_path / "out"
    outcome = _run(out, model, cap=2)
    assert outcome is CompareOutcome.CAP_REACHED
    report = _report(out)
    assert report["outcome"] == "cap_reached"
    head, *rest = report["tasks"]
    assert head["task"] == first["id"]
    assert head["status"] == "interrupted"
    assert head["invocations"] == 2
    assert model.invocations == 2
    assert rest
    for entry in rest:
        assert entry["status"] == "not run"
        assert entry["invocations"] == 0


def test_attempts_recorded_model_written_on_monty_and_bound_to_task_account(
    tmp_path, monkeypatch
) -> None:
    """Fails if an attempt is not a model-written Monty run, a run is not bound to its own
    task's account, or a count is not read from the task's own typed events."""
    monkeypatch.setenv(SWITCH, "1")
    calls = _spy(monkeypatch)
    model = StandIn("dry-run")
    out = tmp_path / "out"
    _run(out, model)
    events = _events(out)
    attempts = [e for e in events if e["kind"] == "attempt"]
    assert attempts
    for event in attempts:
        assert event["executor"] == "monty_executor"
        assert event["code_origin"] == "model_written"
    tasks = _tasks()
    assert calls
    for call in calls:
        session = call["operation"]["provenance"]["session_id"]
        task_id = session.removeprefix("cs-compare-code-")
        assert call["account_binding"] == tasks[task_id]["account"]
    report = _report(out)
    for entry in report["tasks"]:
        mine = [e for e in events if e["session_id"] == "cs-compare-code-" + entry["task"]]
        assert entry["tool_calls"] == sum(1 for e in mine if e["kind"] == "tool_call")
        assert entry["refusals"] == sum(1 for e in mine if e["kind"] == "refusal")
    total = sum(entry["invocations"] for entry in report["tasks"])
    assert total == report["invocations"] == model.invocations


def test_direct_arm_default_unchanged(tmp_path, monkeypatch) -> None:
    """Fails if the default arm is not the direct arm or reaches the submitted-code entry."""
    calls = _spy(monkeypatch)
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=1000, model=StandIn("dry-run"))
    assert _report(out)["arm"] == "direct"
    assert calls == []


@pytest.mark.parametrize(
    "code",
    [
        "def run(tools, args):\n    return [b'ab']\n",
        "def run(tools, args):\n    return [{1: 'a', 'b': 2}]\n",
    ],
)
def test_unrenderable_value_ends_only_that_task(tmp_path, monkeypatch, code) -> None:
    """Fails if a returned value the record cannot write as JSON escapes run_compare or ends the
    other tasks."""
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.delenv(DATA_FLOW, raising=False)
    ids = [
        t["id"]
        for t in _tasks().values()
        if t["kind"] == "read" and t["group"] == "single-account"
    ][:3]
    first, second, third = ids
    model = StandIn("dry-run", codes={first: [code]})
    out = tmp_path / "out"
    outcome = cs_compare.run_compare(
        None,
        out,
        cap=1000,
        model=model,
        arm=CompareArm.CODE,
        task_ids=(first, second, third),
    )
    assert outcome is CompareOutcome.COMPLETED
    entries = _report(out)["tasks"]
    assert [e["task"] for e in entries] == [first, second, third]
    assert entries[0]["status"] == "unrenderable_result"
    assert entries[0]["overall"] is not True
    for entry in entries[1:]:
        assert entry["status"] == "answered"
        assert entry["overall"] is True
    json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))
    _events(out)
