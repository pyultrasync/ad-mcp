"""The model-free arm-matrix check: ``cs_arm_matrix.run_matrix`` and ``ad-mcp check-cs-arm-matrix``.

Hermetic: the dry-run stand-in, the real Monty executor, task files under ``tmp_path`` only.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import cli, cs_arm_matrix, cs_chain_arm, cs_task_replay, gateway
from ad_mcp.cs_arm_matrix import FAILING, MatrixError, MatrixRefusal, PairVerdict, run_matrix
from ad_mcp.cs_compare import CompareArm
from ad_mcp.cs_expected_outcomes import (
    EXPECTED_OUTCOMES,
    EXPECTED_REFUSAL_STATUS,
    ExpectedOutcome,
    MarkingKind,
)
from ad_mcp.cs_standin import StandIn

ROOT = Path(__file__).resolve().parents[1]
_CHAIN_TASKS = (
    "cs-dev-05",
    "cs-dev-07",
    "cs-dev-09",
    "cs-dev-14",
    "cs-dev-15",
    "cs-dev-16",
    "cs-dev-17",
)
_SETTINGS = (
    "AD_MCP_WRITES_ENABLED",
    "AD_MCP_MONTY_EXECUTOR",
    "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
    "AD_MCP_DATA_FLOW_CHECK",
)


@pytest.fixture(autouse=True)
def _settings_on(monkeypatch) -> None:
    for name in _SETTINGS:
        monkeypatch.setenv(name, "1")


def _task_file(tmp_path: Path, ids: tuple[str, ...], rename: tuple[str, str] | None = None) -> Path:
    doc = cs_task_replay.load_task_file(None)
    tasks = [task for task in doc["tasks"] if task["id"] in ids]
    if rename is not None:
        for task in tasks:
            if task["id"] == rename[0]:
                task["id"] = rename[1]
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps({**doc, "tasks": tasks}), encoding="utf-8")
    return path


def _by_pair(results: list[cs_arm_matrix.PairResult]) -> dict[tuple[str, str], object]:
    return {(result.task, result.arm): result for result in results}


def _lines(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def test_development_file_passes(capsys) -> None:
    results = run_matrix(None)
    assert len(results) == 180
    assert not [r for r in results if r.verdict in FAILING]
    expected = {(r.task, r.arm) for r in results if r.verdict is PairVerdict.EXPECTED}
    assert expected == set(EXPECTED_OUTCOMES)
    capsys.readouterr()
    cli.main(["check-cs-arm-matrix"])
    assert len(_lines(capsys.readouterr().out)) == 180


def test_direct_aggregate_entries_state_the_guard() -> None:
    for task_id in ("cs-dev-14", "cs-dev-15", "cs-dev-16", "cs-dev-17"):
        entry = EXPECTED_OUTCOMES[(task_id, "direct")]
        assert entry.status == "refused"
        assert entry.refusal == gateway.WITHHELD_REASON
        assert "account-binding guard working as designed" in entry.reason


def test_registry_keys_and_shape() -> None:
    task_ids = {task["id"] for task in cs_task_replay.load_task_file(None)["tasks"]}
    arms = {arm.value for arm in CompareArm}
    assert len(EXPECTED_OUTCOMES) == 45
    assert {k.value for k in MarkingKind} == {"arm_level", "stand_in_only"}
    for (task_id, arm), entry in EXPECTED_OUTCOMES.items():
        assert task_id in task_ids
        assert arm in arms
        assert entry.reason
        assert entry.status != EXPECTED_REFUSAL_STATUS
        assert entry.kind is MarkingKind.ARM_LEVEL
    for task_id in _CHAIN_TASKS:
        for arm in ("chains-only", "chains-beside", "chains-plus-search"):
            assert (task_id, arm) not in EXPECTED_OUTCOMES


def test_unmarked_failing_pair_fails(tmp_path, capsys) -> None:
    path = _task_file(tmp_path, ("cs-dev-14",), rename=("cs-dev-14", "cs-tmp-14"))
    pairs = _by_pair(run_matrix(path))
    assert pairs[("cs-tmp-14", "direct")].verdict is PairVerdict.UNEXPECTED
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        cli.main(["check-cs-arm-matrix", str(path)])
    assert raised.value.code == 1
    assert capsys.readouterr().err.endswith("pairs_failed\n")


def test_stale_marking_is_caught(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setitem(
        EXPECTED_OUTCOMES,
        ("cs-dev-14", "direct"),
        ExpectedOutcome("failed", None, "x", MarkingKind.ARM_LEVEL),
    )
    monkeypatch.setitem(
        EXPECTED_OUTCOMES,
        ("cs-dev-01", "direct"),
        ExpectedOutcome("refused", "response_withheld", "x", MarkingKind.ARM_LEVEL),
    )
    path = _task_file(tmp_path, ("cs-dev-01", "cs-dev-14"))
    pairs = _by_pair(run_matrix(path))
    assert pairs[("cs-dev-14", "direct")].verdict is PairVerdict.STALE
    assert pairs[("cs-dev-01", "direct")].verdict is PairVerdict.STALE
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        cli.main(["check-cs-arm-matrix", str(path)])
    assert raised.value.code == 1


def test_stale_stand_in_only_marking_is_caught(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setitem(
        EXPECTED_OUTCOMES,
        ("cs-dev-05", "chains-only"),
        ExpectedOutcome("refused", "tool_not_in_capability", "x", MarkingKind.STAND_IN_ONLY),
    )
    path = _task_file(tmp_path, ("cs-dev-05",))
    pairs = _by_pair(run_matrix(path))
    assert pairs[("cs-dev-05", "chains-only")].verdict is PairVerdict.STALE
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        cli.main(["check-cs-arm-matrix", str(path)])
    assert raised.value.code == 1


def test_chain_arms_pass_with_scripted_chain_call(tmp_path) -> None:
    pairs = _by_pair(run_matrix(_task_file(tmp_path, _CHAIN_TASKS)))
    for task_id in _CHAIN_TASKS:
        for arm in ("chains-only", "chains-beside", "chains-plus-search"):
            result = pairs[(task_id, arm)]
            assert result.verdict is PairVerdict.PASS, result
            assert result.status == "answered"
            assert result.expected is None


def test_chain_calls_selected_by_intent() -> None:
    chain_set = cs_chain_arm.load_chain_index(cs_arm_matrix.CHAINS_PATH)
    tasks = cs_task_replay.load_task_file(None)["tasks"]
    calls = cs_arm_matrix.chain_calls(None)
    assert set(calls) == {t["id"] for t in tasks if t["intent"] in chain_set}
    for task in tasks:
        if task["id"] in calls:
            assert calls[task["id"]].tool == chain_set[task["intent"]]["name"]


def test_path_argument_honoured(tmp_path, monkeypatch, capsys) -> None:
    path = _task_file(tmp_path, ("cs-dev-01", "cs-dev-14"))
    before = path.read_bytes()
    seen: list[object] = []
    real = cs_task_replay.load_task_file

    def spy(task_path=None):
        seen.append(task_path)
        return real(task_path)

    monkeypatch.setattr(cs_task_replay, "load_task_file", spy)
    cli.main(["check-cs-arm-matrix", str(path)])
    assert seen
    assert all(recorded is not None and Path(recorded) == path for recorded in seen)
    lines = _lines(capsys.readouterr().out)
    assert len(lines) == 12
    assert {(line["task"], line["arm"]) for line in lines} == {
        (task_id, arm.value) for task_id in ("cs-dev-01", "cs-dev-14") for arm in CompareArm
    }
    assert path.read_bytes() == before


def test_settings_off_refused(monkeypatch, capsys) -> None:
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED")
    calls: list[str] = []

    def _never(name):
        def method(self, *args, **kwargs):
            calls.append(name)
            raise AssertionError(name)

        return method

    monkeypatch.setattr(StandIn, "step", _never("step"))
    monkeypatch.setattr(StandIn, "write_code", _never("write_code"))
    with pytest.raises(MatrixError) as raised:
        run_matrix(None)
    assert raised.value.reason is MatrixRefusal.SETTINGS_OFF
    assert raised.value.detail == "AD_MCP_WRITES_ENABLED"
    capsys.readouterr()
    with pytest.raises(SystemExit) as exited:
        cli.main(["check-cs-arm-matrix"])
    assert exited.value.code == 2
    assert capsys.readouterr().err == (
        "ad-mcp: check-cs-arm-matrix: settings_off: AD_MCP_WRITES_ENABLED\n"
    )
    assert calls == []


def test_inside_repository_refused(capsys) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(["check-cs-arm-matrix", str(ROOT / "tasks.json")])
    assert exited.value.code == 2
    assert capsys.readouterr().err == (
        "ad-mcp: check-cs-arm-matrix: task_file_inside_repository\n"
    )
