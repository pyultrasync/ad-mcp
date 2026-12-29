"""``ad-mcp run-submitted-code``: a submitted file always runs as model-written, on Monty only.

Hermetic: no network. Executors that must not run are replaced at their ``run`` attribute;
the switch-on tests use the real Monty executor against the in-process synthetic tools.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    cli,
    container_executor,
    contract,
    executor,
    monty_executor,
    operation_file,
    record,
    runner,
    synthetic_tools,
)
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway
from ad_mcp.operation_file import OperationFileError, OperationFileReason

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
_ARG = 'customer_id="c-001"'
_EXPECTED = {"customer_id": "c-001", "open_amount_cents": 134999}


def _write_submission(tmp_path: Path, code: str | None = None, **overrides) -> Path:
    operation = json.loads(EXAMPLE.read_text())
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    if code is not None:
        operation["code"] = code
    operation.update(overrides)
    operation["code_sha256"] = contract.code_sha256(operation["code"])
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(operation))
    return path


def _raise(**kw):
    raise AssertionError("this executor must not run")


def _patch_all_raise(monkeypatch) -> None:
    for module in (executor, container_executor, monty_executor):
        monkeypatch.setattr(module, "run", _raise)


def _patch_non_monty_raise(monkeypatch) -> None:
    for module in (executor, container_executor):
        monkeypatch.setattr(module, "run", _raise)


def _main(path: Path, record_path: Path) -> None:
    cli.main(["run-submitted-code", str(path), "--record", str(record_path), "--arg", _ARG])


def _of_kind(events, kind):
    return [event for event in events if event["kind"] == kind]


def test_load_submission_overrides_claim(tmp_path):
    """Fails if a submission keeps its claimed trust_tier, the claim is not reported apart
    from the operation, an unknown claim is reported, or load_operation changes."""
    path = _write_submission(tmp_path)
    submission = operation_file.load_submission(path)
    assert submission.operation["trust_tier"] == "generated_unreviewed"
    assert submission.claimed_trust_tier == "primitive"
    assert operation_file.load_operation(path)["trust_tier"] == "primitive"

    bogus = operation_file.load_submission(_write_submission(tmp_path, trust_tier="bogus"))
    assert bogus.operation["trust_tier"] == "generated_unreviewed"
    assert bogus.claimed_trust_tier is None


def test_switch_off_refuses_model_written_code_and_never_executes(tmp_path, monkeypatch, capsys):
    """Fails if, with the switch off, any executor runs the submission, the executor settings
    change the path, or the refusal is not a typed model_written_code event."""
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setenv("AD_MCP_CONTAINER_EXECUTOR", "1")
    monkeypatch.setenv("AD_MCP_MONTY_EXECUTOR", "1")
    _patch_all_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main(_write_submission(tmp_path), record_path)
    assert exc.value.code == 1
    events = record.read(record_path)
    refusals = _of_kind(events, "refusal")
    assert [event["error_type"] for event in refusals] == ["model_written_code"]
    assert refusals[0]["detail"]["pep"] == "executor_select"
    attempts = _of_kind(events, "attempt")
    assert [event["outcome"] for event in attempts] == ["refused"]
    assert attempts[0]["executor"] == "monty_executor"
    assert _of_kind(events, "tool_call") == []
    assert all(event["code_origin"] is None for event in events)
    assert "run-submitted-code failed: model_written_code" in capsys.readouterr().err


def test_switch_on_runs_once_and_records_model_written_attempt(tmp_path, monkeypatch, capsys):
    """Fails if, with the switch on, the submission does not run exactly once on real Monty,
    or its attempt is not marked model_written."""
    monkeypatch.setenv(SWITCH, "1")
    _patch_non_monty_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    _main(_write_submission(tmp_path), record_path)
    output = json.loads(capsys.readouterr().out)
    assert output == _EXPECTED
    events = record.read(record_path)
    attempts = _of_kind(events, "attempt")
    assert len(attempts) == 1
    assert attempts[0]["outcome"] == "ok"
    assert attempts[0]["executor"] == "monty_executor"
    assert attempts[0]["code_origin"] == "model_written"
    results = _of_kind(events, "result")
    assert [event["outcome"] for event in results] == ["ok"]
    assert results[0]["detail"]["value"] == output
    assert [event["tool"] for event in _of_kind(events, "tool_call")] == ["ledger/list_invoices"]
    for event in events:
        record.validate_event(event)


def test_honest_claim_handled_the_same(tmp_path, monkeypatch, capsys):
    """Fails if an honest generated_unreviewed claim is treated differently from an override,
    or leaves anything in the demand detail."""
    monkeypatch.setenv(SWITCH, "1")
    _patch_non_monty_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    _main(_write_submission(tmp_path, trust_tier="generated_unreviewed"), record_path)
    assert json.loads(capsys.readouterr().out) == _EXPECTED
    events = record.read(record_path)
    attempts = _of_kind(events, "attempt")
    assert [(a["outcome"], a["executor"], a["code_origin"]) for a in attempts] == [
        ("ok", "monty_executor", "model_written")
    ]
    assert [event["detail"] for event in _of_kind(events, "demand")] == [{}]


def test_override_recorded_on_demand(tmp_path, monkeypatch, capsys):
    """Fails if an overridden claim is not recorded on the demand event."""
    monkeypatch.setenv(SWITCH, "1")
    _patch_non_monty_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    _main(_write_submission(tmp_path), record_path)
    capsys.readouterr()
    demands = _of_kind(record.read(record_path), "demand")
    assert [event["detail"] for event in demands] == [{"trust_tier_claimed": "primitive"}]


def test_call_outside_synthetic_set_is_typed_refusal(tmp_path, monkeypatch, capsys):
    """Fails if a call to a tool outside the capability reaches any tool or is not refused
    with a typed tool_not_in_capability event."""
    monkeypatch.setenv(SWITCH, "1")
    _patch_non_monty_raise(monkeypatch)
    calls = []
    original = synthetic_tools.call

    def _spy(tool_name, args):
        calls.append(tool_name)
        return original(tool_name, args)

    monkeypatch.setattr(synthetic_tools, "call", _spy)
    code = 'def run(tools, args):\n    return tools.call("external/lookup", {"key": "k"})\n'
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main(_write_submission(tmp_path, code), record_path)
    assert exc.value.code == 1
    events = record.read(record_path)
    refusals = _of_kind(events, "refusal")
    assert [(r["error_type"], r["detail"]["tool"]) for r in refusals] == [
        ("tool_not_in_capability", "external/lookup")
    ]
    attempts = _of_kind(events, "attempt")
    assert [(a["outcome"], a["error_type"]) for a in attempts] == [
        ("refused", "tool_not_in_capability")
    ]
    assert _of_kind(events, "tool_call") == []
    assert calls == []


def test_undeclared_non_synthetic_dependency_never_runs(tmp_path, monkeypatch, capsys):
    """Fails if a submission depending on a tool outside the synthetic catalog reaches the
    runner instead of being refused as contract_invalid."""
    monkeypatch.setenv(SWITCH, "1")
    _patch_all_raise(monkeypatch)
    dependencies = json.loads(EXAMPLE.read_text())["dependencies"] + [
        {"tool": "external/lookup", "schema_sha256": "0" * 64, "effect_class": "read_only"}
    ]
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main(_write_submission(tmp_path, dependencies=dependencies), record_path)
    assert exc.value.code == 2
    events = record.read(record_path)
    assert [event["error_type"] for event in _of_kind(events, "result")] == ["contract_invalid"]
    assert _of_kind(events, "attempt") == []


@pytest.mark.parametrize("switch", ["1", None], ids=["on", "off"])
def test_goes_through_product_checks(tmp_path, monkeypatch, capsys, switch):
    """Fails if the command skips contract validation, the declared-dependency capability or
    the runner, or passes anything but the fixed Monty-only, one-attempt flags."""
    if switch is None:
        monkeypatch.delenv(SWITCH, raising=False)
    else:
        monkeypatch.setenv(SWITCH, switch)
    _patch_non_monty_raise(monkeypatch)
    seen: dict[str, list] = {"validate": [], "capability": [], "run_task": []}
    validate, capability_for, run_task = (
        cli.contract.validate,
        cli.capability_for,
        cli.runner.run_task,
    )

    def _validate(*a, **kw):
        seen["validate"].append((a, kw))
        return validate(*a, **kw)

    def _capability_for(*a, **kw):
        capability = capability_for(*a, **kw)
        seen["capability"].append(capability)
        return capability

    def _run_task(*a, **kw):
        seen["run_task"].append(kw)
        return run_task(*a, **kw)

    monkeypatch.setattr(cli.contract, "validate", _validate)
    monkeypatch.setattr(cli, "capability_for", _capability_for)
    monkeypatch.setattr(cli.runner, "run_task", _run_task)
    path = _write_submission(tmp_path)
    try:
        _main(path, tmp_path / "record.jsonl")
    except SystemExit:
        pass
    assert len(seen["validate"]) == 1
    assert seen["validate"][0][0][1] == catalog.build_catalog()
    deps = json.loads(path.read_text())["dependencies"]
    assert [c.allowed_tools for c in seen["capability"]] == [
        {d["tool"]: d["schema_sha256"] for d in deps}
    ]
    [kw] = seen["run_task"]
    assert kw["max_attempts"] == 1
    assert kw["use_monty_executor"] is True
    assert kw["use_container_executor"] is False
    assert kw["monty_runs_generated_unreviewed"] is (switch == "1")
    assert kw["operation"]["trust_tier"] == "generated_unreviewed"
    assert kw["gateway"]._external is None


def test_inside_repository_refused(tmp_path):
    """Fails if a submission inside the repository root loads instead of being refused."""
    path = _write_submission(tmp_path)
    with pytest.raises(OperationFileError) as exc:
        operation_file.load_submission(path, repo_root=tmp_path)
    assert exc.value.reason is OperationFileReason.INSIDE_REPOSITORY


def test_run_task_default_demand_detail_empty(tmp_path, monkeypatch):
    """Fails if a run_task call without demand_detail records anything in the demand detail."""
    monkeypatch.setattr(
        monty_executor, "run", lambda **kw: ExecutionResult("ok", value={"ok": True})
    )
    code = "def run(tools, args):\n    return {'ok': True}\n"
    operation = {
        "name": "fixtures.noop",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": code,
        "code_sha256": contract.code_sha256(code),
        "inputs": {"type": "object"},
        "outputs": {"type": "object"},
    }
    record_path = tmp_path / "record.jsonl"
    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": {}},
        operation=operation,
        args={},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local"),
        capability=Capability(
            execution_id=str(uuid.uuid4()),
            allowed_tools={},
            allowed_effects=frozenset({"read_only"}),
            deadline=time.monotonic() + 10.0,
        ),
        timeout_s=5.0,
        use_monty_executor=True,
    )
    assert result.ok
    demands = _of_kind(record.read(record_path), "demand")
    assert [event["detail"] for event in demands] == [{}]
