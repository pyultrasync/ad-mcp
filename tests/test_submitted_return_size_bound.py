"""The default return-size bound on every submitted run, and the setting that overrides it.

Hermetic: no network. Submitted code runs on in-process Monty against the synthetic tools;
records are written under ``tmp_path`` only.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    cli,
    contract,
    cs_chain_arm,
    cs_compare,
    cs_task_replay,
    record,
    runner,
    settings,
)
from ad_mcp.cs_chain_arm import ChainOutcome
from ad_mcp.cs_compare import CompareArm
from ad_mcp.cs_standin import StandIn, ToolCall
from ad_mcp.customer_service_tools import BackendState

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
SETTING = "AD_MCP_RETURN_SIZE_LIMIT_BYTES"
BIG = 'def run(tools, args):\n    return {"customer_id": "c" * 70000, "open_amount_cents": 1}\n'
_BIG_VALUE = {"customer_id": "c" * 70000, "open_amount_cents": 1}
CHAINS = ROOT / "examples" / "chains" / "index.json"
READY = tuple(env for _field, env in cs_chain_arm.REQUIRED_SETTINGS)
_CODE_TASK = "cs-dev-01"
_OVERSIZED_CODE = "def run(tools, args):\n    return ['x' * 70000]\n"
_CHAIN_TASK = "cs-dev-14"
_CHAIN_SCRIPT = {
    _CHAIN_TASK: [
        ToolCall("queues.count_callback_queue_load", {"account_id": "cs-acct-01"}),
        "{}",
    ]
}
_FITTING = 'def run(tools, args):\n    return {"customer_id": "c" * 2000, "open_amount_cents": 1}\n'


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(SETTING, raising=False)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


def _operation(code: str | None = None, **overrides) -> dict:
    operation = json.loads(EXAMPLE.read_text())
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    if code is not None:
        operation["code"] = code
    operation.update(overrides)
    operation["code_sha256"] = contract.code_sha256(operation["code"])
    return operation


def _of_kind(events, kind):
    return [event for event in events if event["kind"] == kind]


def _size_refusal(record_path: Path) -> dict:
    [refusal] = [
        event
        for event in _of_kind(record.read(record_path), "refusal")
        if event["error_type"] == "return_size_limit"
    ]
    return refusal


def _command(tmp_path: Path, code: str) -> Path:
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(_operation(code)))
    record_path = tmp_path / "record.jsonl"
    cli.main(
        [
            "run-submitted-code",
            str(path),
            "--record",
            str(record_path),
            "--arg",
            'customer_id="c-001"',
        ]
    )
    return record_path


def test_default_bound_value_and_derivation():
    """Fails if the default bound is not 65536 or no longer exceeds the largest measured
    development reference result (36435 bytes)."""
    assert cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES == 65536
    assert cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES > 36435


def test_entry_refuses_oversize_with_no_override(tmp_path):
    """Fails if the entry, given no override, does not withhold an oversized value and
    report it refused with a typed return_size_limit refusal at the default bound."""
    record_path = tmp_path / "record.jsonl"
    outcome = cli.run_submitted_operation(
        _operation(BIG),
        {"customer_id": "c-001"},
        record_path=record_path,
        monty_runs_generated_unreviewed=True,
    )
    assert outcome.kind == "refused"
    assert outcome.reason == "return_size_limit"
    assert outcome.value is None
    assert outcome.decided_before_runner is False
    events = record.read(record_path)
    [refusal] = _of_kind(events, "refusal")
    assert refusal["detail"] == {
        "limit_bytes": 65536,
        "size_bytes": runner._return_size_bytes(_BIG_VALUE),
        "pep": "return_size",
    }
    assert any(event["outcome"] == "error" for event in _of_kind(events, "result"))
    assert "c" * 1000 not in record_path.read_text()


def test_command_refuses_oversize_with_setting_unset(tmp_path, monkeypatch, capsys):
    """Fails if run-submitted-code with the setting unset does not refuse an oversized
    value at the default bound, exit 1 and print nothing on stdout."""
    monkeypatch.setenv(SWITCH, "1")
    with pytest.raises(SystemExit) as exc:
        _command(tmp_path, BIG)
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "ad-mcp: run-submitted-code failed: return_size_limit\n"
    assert _size_refusal(tmp_path / "record.jsonl")["detail"]["limit_bytes"] == 65536


def test_command_setting_larger_accepts(tmp_path, monkeypatch, capsys):
    """Fails if a setting larger than the default does not let the oversized value through."""
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(SETTING, "100000")
    try:
        _command(tmp_path, BIG)
    except SystemExit as exc:
        assert exc.code == 0
    assert json.loads(capsys.readouterr().out) == _BIG_VALUE


def test_command_setting_smaller_refuses_fitting_value(tmp_path, monkeypatch, capsys):
    """Fails if a setting smaller than the default does not refuse a value the default
    would let through, at the setting's bound."""
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(SETTING, "1000")
    with pytest.raises(SystemExit) as exc:
        _command(tmp_path, _FITTING)
    assert exc.value.code == 1
    assert capsys.readouterr().out == ""
    assert _size_refusal(tmp_path / "record.jsonl")["detail"]["limit_bytes"] == 1000


@pytest.mark.parametrize("value", ["", "0", "abc"])
def test_invalid_setting_keeps_default(tmp_path, monkeypatch, capsys, value):
    """Fails if a blank, zero or non-numeric setting lifts the default bound."""
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(SETTING, value)
    with pytest.raises(SystemExit) as exc:
        _command(tmp_path, BIG)
    assert exc.value.code == 1
    assert capsys.readouterr().out == ""
    assert _size_refusal(tmp_path / "record.jsonl")["detail"]["limit_bytes"] == 65536


def test_every_development_reference_result_fits_default_bound(tmp_path):
    """Fails if any development task's reference code-arm result is refused over the
    default bound, exceeds it, or the number of completing tasks is not 24."""
    built = catalog.build_catalog()
    completed = 0
    for task in cs_task_replay.load_task_file()["tasks"]:
        code = StandIn("dry-run").write_code(task, 0).text
        outcome = cli.run_submitted_operation(
            cs_compare._code_operation(task, code, built, "m"),
            {},
            record_path=tmp_path / f"{task['id']}.jsonl",
            monty_runs_generated_unreviewed=True,
            account_binding=task["account"],
            data_flow_check=True,
            tool_backend=BackendState().call,
        )
        assert outcome.reason != "return_size_limit", task["id"]
        if outcome.kind == "completed":
            completed += 1
            size = runner._return_size_bytes(outcome.value)
            assert size <= cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES, task["id"]
    assert completed == 24


# --- the comparison arms -------------------------------------------------------------------


def _compare(out: Path, model: StandIn, arm: CompareArm, task_ids=None, chains=None) -> dict:
    cs_compare.run_compare(
        None, out, cap=1000, model=model, arm=arm, task_ids=task_ids, chains=chains
    )
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _size_refusals(out: Path) -> list[dict]:
    path = out / "record.jsonl"
    events = record.read(path) if path.exists() else []
    return [
        event for event in _of_kind(events, "refusal") if event["error_type"] == "return_size_limit"
    ]


def _oversized_code_model() -> StandIn:
    return StandIn("dry-run", codes={_CODE_TASK: [_OVERSIZED_CODE]})


def test_code_arm_oversize_recorded_refused(tmp_path, monkeypatch):
    """Fails if the compare code arm does not report an oversized value refused
    return_size_limit, with a record refusal at the default bound."""
    monkeypatch.setenv(SWITCH, "1")
    out = tmp_path / "out"
    report = _compare(out, _oversized_code_model(), CompareArm.CODE, (_CODE_TASK,))
    [entry] = report["tasks"]
    assert entry["status"] == "refused", entry
    assert entry["refusal"] == "return_size_limit", entry
    [refusal] = _size_refusals(out)
    assert refusal["detail"]["limit_bytes"] == 65536


def test_code_arm_setting_overrides(tmp_path, monkeypatch):
    """Fails if the setting does not override the code arm's bound, larger or smaller."""
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(SETTING, "100000")
    large = tmp_path / "large"
    [entry] = _compare(large, _oversized_code_model(), CompareArm.CODE, (_CODE_TASK,))["tasks"]
    assert entry["status"] != "refused", entry
    assert _size_refusals(large) == []

    monkeypatch.setenv(SETTING, "16")
    small = tmp_path / "small"
    [entry] = _compare(small, StandIn("dry-run"), CompareArm.CODE, (_CODE_TASK,))["tasks"]
    assert entry["status"] == "refused", entry
    assert entry["refusal"] == "return_size_limit", entry


def _chain_ready(monkeypatch) -> None:
    for env in READY:
        monkeypatch.setenv(env, "1")
    monkeypatch.setattr(cli, "DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES", 16)


def _chain_entry(out: Path) -> dict:
    model = StandIn("dry-run", scripts=_CHAIN_SCRIPT)
    report = _compare(out, model, CompareArm.CHAINS_ONLY, (_CHAIN_TASK,), CHAINS)
    [entry] = report["tasks"]
    return entry


def test_chain_arm_oversize_recorded_refused(tmp_path, monkeypatch):
    """Fails if a compare chain run over the default bound is not reported refused
    return_size_limit, with a record refusal at that bound."""
    _chain_ready(monkeypatch)
    out = tmp_path / "out"
    entry = _chain_entry(out)
    assert entry["status"] == "refused", entry
    assert entry["refusal"] == "return_size_limit", entry
    [refusal] = _size_refusals(out)
    assert refusal["detail"]["limit_bytes"] == 16


def test_chain_arm_setting_overrides(tmp_path, monkeypatch):
    """Fails if the setting does not override the default bound for a compare chain run."""
    _chain_ready(monkeypatch)
    monkeypatch.setenv(SETTING, "100000")
    entry = _chain_entry(tmp_path / "out")
    assert entry["status"] == "answered", entry


def test_reference_results_complete_in_both_arms_under_default(tmp_path, monkeypatch):
    """Fails if any reference result in the code arm or the chain arm is refused over the
    default bound."""
    monkeypatch.setenv(SWITCH, "1")
    out = tmp_path / "code"
    report = _compare(out, StandIn("dry-run"), CompareArm.CODE)
    for entry in report["tasks"]:
        assert entry.get("refusal") != "return_size_limit", entry
    assert _size_refusals(out) == []

    loaded = settings.load_settings({env: "1" for env in READY})
    results = cs_chain_arm.evaluate_chains(
        cs_task_replay.load_task_file()["tasks"],
        cs_chain_arm.load_chain_index(CHAINS),
        loaded,
        tmp_path / "chains.jsonl",
    )
    for result in results:
        assert result.reason != "return_size_limit", result
        assert result.outcome is not ChainOutcome.REFUSED, result
