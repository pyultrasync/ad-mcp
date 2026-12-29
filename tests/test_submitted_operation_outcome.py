"""``cli.run_submitted_operation``: the in-process entry for a submitted operation as data.

Hermetic: no network. The process and container executors are replaced at their ``run``
attribute so they raise; the Monty executor is wrapped by a spy that records each call and
delegates to the real one, against the in-process synthetic tools. The environment switch
is set opposite to the parameter where it could matter, proving only the parameter counts.
"""

from __future__ import annotations

import dataclasses
import json
import typing
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, container_executor, contract, executor, monty_executor, record

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
_ARGS = {"customer_id": "c-001"}
_EXPECTED = {"customer_id": "c-001", "open_amount_cents": 134999}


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


def _raise(**kw):
    raise AssertionError("this executor must not run")


@pytest.fixture
def monty_calls(monkeypatch) -> list:
    """Make the process and container executors raise; spy on the real Monty executor."""
    for module in (executor, container_executor):
        monkeypatch.setattr(module, "run", _raise)
    calls: list = []
    original = monty_executor.run

    def _spy(**kw):
        calls.append(kw)
        return original(**kw)

    monkeypatch.setattr(monty_executor, "run", _spy)
    return calls


def _of_kind(events, kind):
    return [event for event in events if event["kind"] == kind]


def test_valid_operation_completed(tmp_path, monkeypatch, monty_calls):
    """Fails if a valid submission with the parameter on does not complete with its value."""
    monkeypatch.delenv(SWITCH, raising=False)
    outcome = cli.run_submitted_operation(
        _operation(),
        dict(_ARGS),
        record_path=tmp_path / "record.jsonl",
        monty_runs_generated_unreviewed=True,
    )
    assert outcome.kind == "completed"
    assert outcome.value == _EXPECTED
    assert outcome.reason is None
    assert len(monty_calls) == 1


def test_content_check_refused_code_never_runs(tmp_path, monkeypatch, monty_calls):
    """Fails if a non read_only submission reaches the runner or writes any record."""
    monkeypatch.setenv(SWITCH, "1")
    record_path = tmp_path / "record.jsonl"
    outcome = cli.run_submitted_operation(
        _operation(effect_class="write"),
        dict(_ARGS),
        record_path=record_path,
        monty_runs_generated_unreviewed=True,
    )
    assert outcome.kind == "refused"
    assert outcome.reason == "not_read_only: effect_class"
    assert outcome.decided_before_runner is True
    assert monty_calls == []
    assert not record_path.exists()


def test_contract_invalid_refused_and_recorded_once(tmp_path, monkeypatch, monty_calls):
    """Fails if a contract-invalid submission runs, or is not recorded as exactly one
    contract_invalid result event with the contract's own code."""
    monkeypatch.setenv(SWITCH, "1")
    dependencies = json.loads(EXAMPLE.read_text())["dependencies"] + [
        {"tool": "external/lookup", "schema_sha256": "0" * 64, "effect_class": "read_only"}
    ]
    operation = _operation(dependencies=dependencies)
    forced = dict(operation, trust_tier="generated_unreviewed")
    with pytest.raises(contract.ContractError) as expected:
        contract.validate(forced, catalog.build_catalog())
    record_path = tmp_path / "record.jsonl"
    outcome = cli.run_submitted_operation(
        operation,
        dict(_ARGS),
        record_path=record_path,
        monty_runs_generated_unreviewed=True,
    )
    assert outcome.kind == "refused"
    assert outcome.reason == f"contract_invalid: {expected.value.code}"
    assert outcome.decided_before_runner is True
    events = record.read(record_path)
    assert [(e["kind"], e["error_type"]) for e in events] == [("result", "contract_invalid")]
    assert monty_calls == []


def test_switch_off_refused_model_written(tmp_path, monkeypatch, monty_calls):
    """Fails if, with the parameter off, the environment switch lets the code run, or the
    refusal is not a typed model_written_code decided by the runner."""
    monkeypatch.setenv(SWITCH, "1")
    record_path = tmp_path / "record.jsonl"
    outcome = cli.run_submitted_operation(
        _operation(),
        dict(_ARGS),
        record_path=record_path,
        monty_runs_generated_unreviewed=False,
    )
    assert outcome.kind == "refused"
    assert outcome.reason == "model_written_code"
    assert outcome.decided_before_runner is False
    assert monty_calls == []
    refusals = _of_kind(record.read(record_path), "refusal")
    assert [event["error_type"] for event in refusals] == ["model_written_code"]


def test_raising_operation_failed(tmp_path, monkeypatch, monty_calls):
    """Fails if an operation that raises during execution is not classified failed."""
    monkeypatch.delenv(SWITCH, raising=False)
    code = 'def run(tools, args):\n    raise ValueError("boom")\n'
    outcome = cli.run_submitted_operation(
        _operation(code),
        dict(_ARGS),
        record_path=tmp_path / "record.jsonl",
        monty_runs_generated_unreviewed=True,
    )
    assert outcome.kind == "failed"
    assert outcome.reason
    assert outcome.reason != "model_written_code"
    assert len(monty_calls) == 1


def test_tool_refusal_during_execution_is_failed(tmp_path, monkeypatch, monty_calls):
    """Fails if a tool refusal decided during execution is classified as refused."""
    monkeypatch.delenv(SWITCH, raising=False)
    code = 'def run(tools, args):\n    return tools.call("external/lookup", {"key": "k"})\n'
    outcome = cli.run_submitted_operation(
        _operation(code),
        dict(_ARGS),
        record_path=tmp_path / "record.jsonl",
        monty_runs_generated_unreviewed=True,
    )
    assert outcome.kind == "failed"
    assert outcome.reason == "tool_not_in_capability"
    assert len(monty_calls) == 1


def test_outcome_is_typed():
    """Fails if the outcome kind stops being a closed Literal or the outcome is mutable."""
    assert typing.get_args(cli.OutcomeKind) == ("completed", "refused", "failed")
    outcome = cli.SubmittedOutcome("completed", value=1)
    with pytest.raises(dataclasses.FrozenInstanceError):
        outcome.kind = "failed"  # type: ignore[misc]


def test_command_routes_through_entry(tmp_path, monkeypatch, capsys, monty_calls):
    """Fails if ``ad-mcp run-submitted-code`` does not hand the entry the file's content as
    data, with the parsed arguments, exactly once."""
    monkeypatch.setenv(SWITCH, "1")
    seen: list = []
    original = cli.run_submitted_operation

    def _spy(operation, args, **kw):
        seen.append((operation, args, kw))
        return original(operation, args, **kw)

    monkeypatch.setattr(cli, "run_submitted_operation", _spy)
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(_operation()))
    record_path = tmp_path / "record.jsonl"
    argv = ["run-submitted-code", str(path), "--record", str(record_path)]
    cli.main(argv + ["--arg", 'customer_id="c-001"'])
    assert json.loads(capsys.readouterr().out) == _EXPECTED
    [(operation, args, kw)] = seen
    assert type(operation) is dict
    assert args == _ARGS
    assert kw["record_path"] == record_path
    assert kw["monty_runs_generated_unreviewed"] is True
