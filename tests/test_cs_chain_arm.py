"""The chain arm: label-only lookup, five outcomes, dark by default, record-derived counts."""

import dataclasses
import json
from pathlib import Path

import pytest

from ad_mcp import cli, cs_chain_arm, cs_context_ledger, cs_task_replay, record
from ad_mcp.cs_chain_arm import ChainOutcome
from ad_mcp.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]
INDEX_PATH = ROOT / "examples" / "chains" / "index.json"
ON = {
    "AD_MCP_MONTY_EXECUTOR": "1",
    "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED": "1",
    "AD_MCP_DATA_FLOW_CHECK": "1",
}
MATCHED = {
    "cs-dev-05",
    "cs-dev-07",
    "cs-dev-09",
    "cs-dev-14",
    "cs-dev-15",
    "cs-dev-16",
    "cs-dev-17",
}


def _tasks() -> list[dict]:
    return cs_task_replay.load_task_file()["tasks"]


def _task(task_id: str) -> dict:
    return next(t for t in _tasks() if t["id"] == task_id)


def _reads() -> list[dict]:
    return [t for t in _tasks() if t["kind"] == "read"]


def _must_not_run(*args, **kwargs):
    raise AssertionError("run_submitted_operation called")


def test_matched_set_and_tool_calls_equal_record(tmp_path: Path) -> None:
    index = cs_chain_arm.load_chain_index(INDEX_PATH)
    settings = load_settings(ON)
    matched = set()
    for task in _reads():
        path = tmp_path / f"{task['id']}.jsonl"
        (result,) = cs_chain_arm.evaluate_chains([task], index, settings, path)
        if result.task in MATCHED:
            assert result.outcome is ChainOutcome.MATCHED, result
            matched.add(result.task)
            events = record.read(path)
            assert result.in_chain_tool_calls == sum(1 for e in events if e["kind"] == "tool_call")
            assert result.agent_calls == 1
            assert isinstance(result.result_bytes, int) and result.result_bytes > 0
        else:
            assert result.outcome is ChainOutcome.NO_CHAIN_FOR_LABEL, result
    assert matched == MATCHED


def test_failing_chain_is_unmatched(tmp_path: Path) -> None:
    index = cs_chain_arm.load_chain_index(INDEX_PATH)
    chains = {"ticket_status": index["ticket_order_payment"]}
    task = _task("cs-dev-10")
    assert task["intent"] == "ticket_status"
    (result,) = cs_chain_arm.evaluate_chains(
        [task], chains, load_settings(ON), tmp_path / "r.jsonl"
    )
    assert result.outcome is ChainOutcome.UNMATCHED
    assert result.agent_calls is None
    assert result.in_chain_tool_calls is None
    assert result.result_bytes is None


def test_passing_chain_under_other_label_is_no_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = cs_chain_arm.load_chain_index(INDEX_PATH)
    chains = {"not_ticket_order_payment": index["ticket_order_payment"]}
    monkeypatch.setattr(cli, "run_submitted_operation", _must_not_run)
    (result,) = cs_chain_arm.evaluate_chains(
        [_task("cs-dev-05")], chains, load_settings(ON), tmp_path / "r.jsonl"
    )
    assert result.outcome is ChainOutcome.NO_CHAIN_FOR_LABEL


OFF_CASES = [pytest.param((name,), id=name) for name in ON] + [
    pytest.param(tuple(ON), id="all-off")
]


@pytest.mark.parametrize("off", OFF_CASES)
def test_not_run_names_off_setting(
    off: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "run_submitted_operation", _must_not_run)
    env = {k: v for k, v in ON.items() if k not in off}
    path = tmp_path / "r.jsonl"
    index = cs_chain_arm.load_chain_index(INDEX_PATH)
    results = cs_chain_arm.evaluate_chains(_tasks(), index, load_settings(env), path)
    expected = tuple(env_name for _, env_name in cs_chain_arm.REQUIRED_SETTINGS if env_name in off)
    assert len(results) == len(_reads())
    for result in results:
        assert result.outcome is ChainOutcome.NOT_RUN
        assert result.off_settings == expected
    assert not path.exists()


def test_runner_refusal_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli,
        "run_submitted_operation",
        lambda *a, **k: cli.SubmittedOutcome("refused", reason="model_written_code"),
    )
    index = cs_chain_arm.load_chain_index(INDEX_PATH)
    (result,) = cs_chain_arm.evaluate_chains(
        [_task("cs-dev-05")], index, load_settings(ON), tmp_path / "r.jsonl"
    )
    assert result.outcome is ChainOutcome.REFUSED
    assert result.reason == "model_written_code"
    assert result.agent_calls is None
    assert result.in_chain_tool_calls is None
    assert result.result_bytes is None


def test_settings_unchanged(tmp_path: Path) -> None:
    settings = load_settings(ON)
    copy = dataclasses.replace(settings)
    index = cs_chain_arm.load_chain_index(INDEX_PATH)
    cs_chain_arm.evaluate_chains(_tasks(), index, settings, tmp_path / "r.jsonl")
    assert settings == copy
    assert settings == load_settings(ON)


def test_write_tasks_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "run_submitted_operation", _must_not_run)
    tasks = _tasks()
    assert any(t["kind"] == "write" for t in tasks)
    results = cs_chain_arm.evaluate_chains(tasks, {}, load_settings(ON), tmp_path / "r.jsonl")
    assert [r.task for r in results] == [t["id"] for t in tasks if t["kind"] == "read"]


def _write_index(tmp_path: Path, chains: list[dict]) -> Path:
    path = tmp_path / "index.json"
    path.write_text(json.dumps({"index_version": 1, "chains": chains}), encoding="utf-8")
    (tmp_path / "a.json").write_text("{}", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "chains",
    [
        pytest.param(
            [{"intent": "x", "operation": "a.json"}, {"intent": "x", "operation": "a.json"}],
            id="duplicate-intent",
        ),
        pytest.param([{"intent": "x", "operation": "../x.json"}], id="path-operation"),
    ],
)
def test_bad_index_refused(chains: list[dict], tmp_path: Path) -> None:
    path = _write_index(tmp_path, chains)
    with pytest.raises(cs_context_ledger.LedgerError) as raised:
        cs_chain_arm.load_chain_index(path)
    assert raised.value.reason is cs_context_ledger.LedgerRefusal.CHAIN_INDEX_INVALID
