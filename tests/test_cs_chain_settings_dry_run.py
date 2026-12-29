"""Dry run of both chain settings over the development half.

Hermetic: the scripted ``cs_standin.StandIn`` only, real Monty for each chain run, outputs
under ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import cli, cs_chain_arm, cs_chain_tools, cs_compare, cs_task_replay, gateway, record
from ad_mcp.cs_compare import CompareArm, CompareOutcome
from ad_mcp.cs_standin import StandIn, ToolCall

ROOT = Path(__file__).resolve().parents[1]
CHAINS = ROOT / "examples" / "chains" / "index.json"
DEV = cs_task_replay.DEVELOPMENT_PATH
READY = tuple(env for _f, env in cs_chain_arm.REQUIRED_SETTINGS)
OPT_IN = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
SWITCH = "AD_MCP_DATA_FLOW_CHECK"
CHAIN_ARMS = (CompareArm.CHAINS_ONLY, CompareArm.CHAINS_BESIDE)
MULTI = "customer_service/list_callback_queue"
GENERIC = "customer_service/get_account"
CALLBACK_CHAIN = "queues.count_callback_queue_load"
DISPATCH_CHAIN = "queues.count_dispatch_batch_load"
CHAIN_TASK = {CALLBACK_CHAIN: "cs-dev-15", DISPATCH_CHAIN: "cs-dev-16"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch) -> None:
    for env in (*READY, "AD_MCP_WRITES_ENABLED"):
        monkeypatch.delenv(env, raising=False)


@pytest.fixture
def ready(monkeypatch) -> None:
    for env in READY:
        monkeypatch.setenv(env, "1")


@pytest.fixture
def dispatched(monkeypatch) -> list[tuple]:
    captured: list[tuple] = []
    original = cs_chain_tools.dispatch_chain_call

    def wrapper(*args, **kwargs):
        result = original(*args, **kwargs)
        captured.append((args[1], result))
        return result

    monkeypatch.setattr(cs_chain_tools, "dispatch_chain_call", wrapper)
    return captured


def _tasks() -> dict[str, dict]:
    return {task["id"]: task for task in cs_task_replay.load_task_file(DEV)["tasks"]}


def _required(task: dict) -> dict:
    return {fact["name"]: fact["value"] for fact in task["required_facts"]}


def _answer(task: dict) -> str:
    return json.dumps({"facts": _required(task)}, sort_keys=True)


def _scripts(arm: CompareArm, tasks: dict[str, dict]) -> dict[str, list]:
    if arm is CompareArm.CHAINS_ONLY:
        direct = [ToolCall(GENERIC, {"account_id": "cs-acct-01"})]
    else:
        direct = [ToolCall(MULTI, {"offset": 0})]
    return {
        "cs-dev-15": [
            ToolCall(CALLBACK_CHAIN, {"account_id": "cs-acct-05"}),
            _answer(tasks["cs-dev-15"]),
        ],
        "cs-dev-16": [
            ToolCall(DISPATCH_CHAIN, {"account_id": "cs-acct-03"}),
            _answer(tasks["cs-dev-16"]),
        ],
        "cs-dev-14": direct,
    }


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _run(
    out: Path, arm: CompareArm, model: StandIn, chains: Path | None = CHAINS
) -> tuple[CompareOutcome, dict]:
    outcome = cs_compare.run_compare(DEV, out, cap=1000, model=model, arm=arm, chains=chains)
    return outcome, _report(out)


def _without_time(value: object) -> object:
    if isinstance(value, dict):
        return {k: _without_time(v) for k, v in value.items() if k != "wall_time_s"}
    if isinstance(value, list):
        return [_without_time(v) for v in value]
    return value


def _events(out: Path) -> list[dict]:
    path = out / "record.jsonl"
    return record.read(path) if path.exists() else []


def _entry(report: dict, task_id: str) -> dict:
    (entry,) = [e for e in report["tasks"] if e["task"] == task_id]
    return entry


def _shape(events: list[dict], task_id: str) -> list[tuple]:
    return [
        (e["kind"], e["error_type"], e["tool"] or e["detail"].get("tool"))
        for e in events
        if e["task_id"] == task_id and e["kind"] in {"tool_call", "refusal"}
    ]


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_both_chain_settings_complete_over_development_half(
    tmp_path, ready, dispatched, arm
) -> None:
    """Fails if a chain setting does not finish the half, or an answer is not the chain's."""
    tasks = _tasks()
    outcome, report = _run(tmp_path / "out", arm, StandIn("dry-run", scripts=_scripts(arm, tasks)))
    assert outcome is CompareOutcome.COMPLETED
    assert report["outcome"] == "completed"
    assert [e["task"] for e in report["tasks"]] == list(tasks)
    assert all(e["status"] not in {"interrupted", "not run", "not_run"} for e in report["tasks"])
    for task_id in CHAIN_TASK.values():
        entry = _entry(report, task_id)
        assert entry["status"] == "answered"
        assert entry["refusal"] is None
        assert entry["overall"] is True
    chained = [(name, result) for name, result in dispatched if name in CHAIN_TASK]
    assert sorted(name for name, _ in chained) == sorted(CHAIN_TASK)
    for name, result in chained:
        assert result.kind == "completed"
        for fact, value in _required(tasks[CHAIN_TASK[name]]).items():
            got = result.value["facts"][fact]
            assert type(got) is type(value)
            assert got == value


def test_combined_direct_call_withheld_as_direct_arm_while_chain_admitted(
    tmp_path, ready, dispatched
) -> None:
    """Fails if a direct combined call differs from the direct arm, or the chain is refused."""
    direct_out, beside_out = tmp_path / "direct", tmp_path / "beside"
    direct_model = StandIn("dry-run", scripts={"cs-dev-14": [ToolCall(MULTI, {"offset": 0})]})
    _, direct = _run(direct_out, CompareArm.DIRECT, direct_model)
    beside_model = StandIn("dry-run", scripts=_scripts(CompareArm.CHAINS_BESIDE, _tasks()))
    _, beside = _run(beside_out, CompareArm.CHAINS_BESIDE, beside_model)
    for report in (direct, beside):
        entry = _entry(report, "cs-dev-14")
        assert entry["status"] == "refused"
        assert entry["refusal"] == gateway.WITHHELD_REASON
    direct_shape = _shape(_events(direct_out), "cs-dev-14")
    assert direct_shape == _shape(_events(beside_out), "cs-dev-14")
    assert ("refusal", "response_foreign_account", MULTI) in direct_shape
    entry = _entry(beside, "cs-dev-15")
    assert entry["status"] == "answered"
    assert entry["overall"] is True
    ids = {e["task"] for e in beside["tasks"]}
    in_chain = [e for e in _events(beside_out) if e["task_id"] not in ids]
    assert any(e["kind"] == "tool_call" and e["tool"] == MULTI for e in in_chain)
    assert [e for e in in_chain if e["kind"] == "refusal"] == []
    callback = [result for name, result in dispatched if name == CALLBACK_CHAIN]
    assert callback
    assert all(result.kind == "completed" for result in callback)


def test_chains_only_refuses_generic_read_tool(tmp_path, ready) -> None:
    """Fails if chains-only offers or lets through a generic direct read tool."""
    specs = cs_chain_tools.build_chain_tools(cs_chain_arm.load_chain_index(CHAINS))
    assert GENERIC not in {spec["name"] for spec in specs}
    out = tmp_path / "out"
    model = StandIn("dry-run", scripts=_scripts(CompareArm.CHAINS_ONLY, _tasks()))
    _, report = _run(out, CompareArm.CHAINS_ONLY, model)
    entry = _entry(report, "cs-dev-14")
    assert entry["status"] == "refused"
    assert entry["refusal"] == "tool_not_in_capability"
    mine = [e for e in _events(out) if e["task_id"] == "cs-dev-14"]
    assert [e["error_type"] for e in mine if e["kind"] == "refusal"] == ["tool_not_in_capability"]
    assert [e for e in mine if e["kind"] == "tool_call"] == []


@pytest.mark.parametrize("off", (OPT_IN, SWITCH))
def test_setting_off_not_run_and_direct_report_unchanged(tmp_path, monkeypatch, off) -> None:
    """Fails if a chain setting runs with a required setting off, or the direct arm changes."""
    _, baseline = _run(tmp_path / "baseline", CompareArm.DIRECT, StandIn("dry-run"), chains=None)
    for env in READY:
        monkeypatch.setenv(env, "1")
    monkeypatch.delenv(off)

    def refuse(*args, **kwargs):
        raise AssertionError("ran while a required setting was off")

    monkeypatch.setattr(cs_chain_tools, "dispatch_chain_call", refuse)
    monkeypatch.setattr(cli, "run_submitted_operation", refuse)
    for arm in CHAIN_ARMS:
        model = StandIn("dry-run")
        out = tmp_path / arm.value
        _, report = _run(out, arm, model)
        entries = report["tasks"]
        assert len(entries) == len(_tasks())
        assert all(e["status"] == cs_chain_arm.ChainOutcome.NOT_RUN.value for e in entries)
        assert model.invocations == 0
        assert report["invocations"] == 0
        assert _events(out) == []
    _, direct = _run(tmp_path / "direct", CompareArm.DIRECT, StandIn("dry-run"))
    assert _without_time(direct) == _without_time(baseline)
