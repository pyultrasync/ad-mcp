"""cs-compare arm selection and task subset: ``--arm``, ``--task`` and their typed refusals.

Hermetic: no network; the dry-run stand-in only, outputs under ``tmp_path``.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from ad_mcp import cli, cs_compare, cs_expected_outcomes, cs_standin, record
from ad_mcp.cs_compare import CompareArm, CompareError, CompareRefusal
from ad_mcp.cs_standin import StandIn

SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
WRITES = "AD_MCP_WRITES_ENABLED"
DATA_FLOW = "AD_MCP_DATA_FLOW_CHECK"
_METHODS = ("step", "write_code", "answer")


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _without_time(value: object) -> object:
    if isinstance(value, dict):
        return {k: _without_time(v) for k, v in value.items() if k != "wall_time_s"}
    if isinstance(value, list):
        return [_without_time(v) for v in value]
    return value


def _task_ids(out: Path) -> list[str]:
    return [entry["task"] for entry in _report(out)["tasks"]]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch) -> None:
    monkeypatch.delenv(WRITES, raising=False)
    monkeypatch.delenv(DATA_FLOW, raising=False)
    monkeypatch.delenv(SWITCH, raising=False)


@pytest.fixture
def calls(monkeypatch) -> dict[str, list[str]]:
    counted: dict[str, list[str]] = {name: [] for name in _METHODS}
    for name in _METHODS:
        original = getattr(cs_standin.StandIn, name)

        def wrapper(self, task, *rest, _name=name, _original=original):
            counted[_name].append(task["id"])
            return _original(self, task, *rest)

        monkeypatch.setattr(cs_standin.StandIn, name, wrapper)
    return counted


@pytest.fixture
def spy(monkeypatch) -> list[dict]:
    recorded: list[dict] = []
    original = cli.run_submitted_operation

    def spy_call(operation, args, **kwargs):
        recorded.append({"operation": operation, "args": args, **kwargs})
        return original(operation, args, **kwargs)

    monkeypatch.setattr(cli, "run_submitted_operation", spy_call)
    return recorded


def _main(out: Path, *extra: str) -> None:
    cli.main(["cs-compare", "--cap", "1000", "--model", "dry-run", *extra, "--out", str(out)])


def _refused(out: Path, capsys, *extra: str) -> str:
    with pytest.raises(SystemExit) as raised:
        _main(out, *extra)
    assert raised.value.code == 2
    return capsys.readouterr().err


def test_direct_subset_runs_only_named_tasks(tmp_path, calls) -> None:
    """Fails if --task does not run exactly the named tasks, in task-file order."""
    out = tmp_path / "out"
    _main(out, "--arm", "direct", "--task", "cs-dev-03", "--task", "cs-dev-01")
    wanted = {"cs-dev-01", "cs-dev-03"}
    assert _report(out)["arm"] == "direct"
    assert _task_ids(out) == ["cs-dev-01", "cs-dev-03"]
    events = record.read(out / "record.jsonl")
    assert events
    assert all(event["task_id"] in wanted for event in events)
    assert calls["step"]
    assert set(calls["step"]) <= wanted


def test_code_subset_runs_only_named_tasks(tmp_path, monkeypatch, calls, spy) -> None:
    """Fails if --arm code --task does not run only that task, bound to its account."""
    monkeypatch.setenv(SWITCH, "1")
    out = tmp_path / "out"
    _main(out, "--arm", "code", "--task", "cs-dev-02")
    assert _report(out)["arm"] == "code"
    assert _task_ids(out) == ["cs-dev-02"]
    assert spy
    assert all(call["account_binding"] == "cs-acct-01" for call in spy)
    assert calls["write_code"]
    assert set(calls["write_code"]) == {"cs-dev-02"}


@pytest.mark.parametrize("arm", ["direct", "code"])
def test_unknown_task_refused_before_any_model_call(
    tmp_path, monkeypatch, capsys, calls, spy, arm
) -> None:
    """Fails if an unknown --task id is not refused, named, before any model call or write."""
    if arm == "code":
        monkeypatch.setenv(SWITCH, "1")
    out = tmp_path / "out"
    err = _refused(out, capsys, "--arm", arm, "--task", "cs-dev-01", "--task", "cs-dev-99")
    assert err == "ad-mcp: cs-compare: task_unknown: cs-dev-99\n"
    assert calls == {name: [] for name in _METHODS}
    assert spy == []
    assert not out.exists()


def test_run_compare_unknown_task_typed(tmp_path) -> None:
    """Fails if run_compare does not raise a typed task_unknown refusal naming the id."""
    out = tmp_path / "out"
    model = StandIn("dry-run")
    with pytest.raises(CompareError) as raised:
        cs_compare.run_compare(None, out, cap=1000, model=model, task_ids=("nope",))
    assert raised.value.reason is CompareRefusal.TASK_UNKNOWN
    assert raised.value.detail == "nope"
    assert not out.exists()
    assert model.invocations == 0


@pytest.mark.parametrize("value", [None, "", "0", "true", " 1x"])
def test_code_arm_opt_in_off_refused_before_any_model_call(
    tmp_path, monkeypatch, capsys, calls, spy, value
) -> None:
    """Fails if --arm code is not refused up front while the opt-in setting is off."""
    if value is not None:
        monkeypatch.setenv(SWITCH, value)
    out = tmp_path / "out"
    err = _refused(out, capsys, "--arm", "code")
    assert err == "ad-mcp: cs-compare: code_arm_opt_in_off\n"
    assert calls == {name: [] for name in _METHODS}
    assert spy == []
    assert not out.exists()


@pytest.mark.parametrize("arm", ["Code", "DIRECT", "both", ""])
def test_unknown_arm_refused(tmp_path, capsys, calls, arm) -> None:
    """Fails if an --arm value other than exactly direct or code is not refused as typed."""
    out = tmp_path / "out"
    err = _refused(out, capsys, "--arm", arm)
    assert err == "ad-mcp: cs-compare: arm_unknown\n"
    assert calls == {name: [] for name in _METHODS}
    assert not out.exists()


def test_parse_arm_exact() -> None:
    """Fails if parse_arm does not map omitted to direct and the exact values to their arm."""
    assert cs_compare.parse_arm(None) is CompareArm.DIRECT
    assert cs_compare.parse_arm("direct") is CompareArm.DIRECT
    assert cs_compare.parse_arm("code") is CompareArm.CODE


def test_omitted_options_match_default_run(tmp_path) -> None:
    """Fails if omitting --arm and --task changes the default all-tasks direct run."""
    out_cli = tmp_path / "cli"
    out_api = tmp_path / "api"
    _main(out_cli)
    cs_compare.run_compare(
        None,
        out_api,
        cap=1000,
        model=StandIn("dry-run"),
        expected_outcomes=cs_expected_outcomes.EXPECTED_OUTCOMES,
    )
    report = _report(out_cli)
    assert _without_time(report) == _without_time(_report(out_api))
    assert report["arm"] == "direct"
    assert len(report["tasks"]) == 30


def test_direct_arm_reads_no_setting(tmp_path, monkeypatch) -> None:
    """Fails if the direct arm reads a setting through cs_compare."""

    def refuse() -> None:
        raise AssertionError("the direct arm read a setting")

    monkeypatch.setattr(cs_compare, "settings", types.SimpleNamespace(load_settings=refuse))
    out = tmp_path / "out"
    _main(out, "--arm", "direct", "--task", "cs-dev-01")
    assert (out / cs_compare.REPORT_NAME).exists()


def test_duplicate_task_ids_run_once(tmp_path, calls) -> None:
    """Fails if a repeated --task id runs its task more than once."""
    twice = tmp_path / "twice"
    _main(twice, "--task", "cs-dev-01", "--task", "cs-dev-01")
    assert _task_ids(twice) == ["cs-dev-01"]
    steps_twice = list(calls["step"])
    calls["step"].clear()
    _main(tmp_path / "once", "--task", "cs-dev-01")
    assert steps_twice
    assert steps_twice == calls["step"]
