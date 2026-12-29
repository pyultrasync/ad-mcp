"""The return-size limit: an ok value over the limit is withheld and refused.

Hermetic: the default executor is replaced at its ``run`` attribute, so no child
process, container runtime, network or Monty is needed.
"""

from __future__ import annotations

import json
import time
import uuid

import pytest

from ad_mcp import catalog, cli, contract, executor, record, runner, settings
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway

_SENTINEL = "return-size-sentinel-7f3c2a91-" + "x" * 64
_VALUE = {"note": _SENTINEL}

_CODE = "def run(tools, args):\n    return {'ok': True}\n"

_OPERATION = {
    "name": "fixtures.noop",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _CODE,
    "code_sha256": contract.code_sha256(_CODE),
    "inputs": {"type": "object"},
    "outputs": {"type": "object"},
}


def _fake_executor(monkeypatch):
    def _fake_run(**kwargs):
        return ExecutionResult("ok", value=dict(_VALUE))

    monkeypatch.setattr(executor, "run", _fake_run)


def _run(record_path, **flags):
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": _OPERATION["name"], "parameters": {}},
        operation=_OPERATION,
        args={},
        session_id="session-1",
        max_attempts=2,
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
        **flags,
    )


def _of_kind(events, kind):
    return [event for event in events if event["kind"] == kind]


def test_over_limit_value_is_withheld_and_refused(tmp_path, monkeypatch):
    """Fails if a value over the limit reaches the caller or the record, is retried,
    or is not refused with a typed return_size_limit refusal carrying only sizes."""
    _fake_executor(monkeypatch)
    record_path = tmp_path / "record.jsonl"

    result = _run(record_path, return_size_limit_bytes=16)

    assert result.ok is False
    assert result.value is None
    assert result.error_type == "return_size_limit"
    assert result.attempts == 1
    events = record.read(record_path)
    [refusal] = _of_kind(events, "refusal")
    assert refusal["error_type"] == "return_size_limit"
    assert refusal["detail"] == {
        "limit_bytes": 16,
        "size_bytes": runner._return_size_bytes(_VALUE),
        "pep": "return_size",
    }
    [result_event] = _of_kind(events, "result")
    assert result_event["outcome"] == "error"
    assert result_event["error_type"] == "return_size_limit"
    assert result_event["detail"] == {}
    assert _SENTINEL not in record_path.read_text()
    for event in events:
        record.validate_event(event)


def test_unset_limit_leaves_return_unchanged(tmp_path, monkeypatch):
    """Fails if run_task without the limit stops returning and recording the value
    as before, or records any refusal."""
    _fake_executor(monkeypatch)
    record_path = tmp_path / "record.jsonl"

    result = _run(record_path)

    assert result.ok is True
    assert result.value == _VALUE
    events = record.read(record_path)
    [result_event] = _of_kind(events, "result")
    assert result_event["outcome"] == "ok"
    assert result_event["detail"] == {"value": _VALUE}
    assert _of_kind(events, "refusal") == []


def test_value_exactly_at_limit_passes(tmp_path, monkeypatch):
    """Fails if the comparison stops being strict: a value of exactly the limit passes."""
    _fake_executor(monkeypatch)
    record_path = tmp_path / "record.jsonl"

    result = _run(record_path, return_size_limit_bytes=runner._return_size_bytes(_VALUE))

    assert result.ok is True
    assert result.value == _VALUE
    assert _of_kind(record.read(record_path), "refusal") == []


def test_over_limit_with_record_values_off_keeps_only_sizes(tmp_path, monkeypatch):
    """Fails if the refusal detail carries anything beyond the sizes and the pep."""
    _fake_executor(monkeypatch)
    record_path = tmp_path / "record.jsonl"

    result = _run(record_path, return_size_limit_bytes=16, record_values=False)

    assert result.ok is False
    [refusal] = _of_kind(record.read(record_path), "refusal")
    assert set(refusal["detail"]) == {"limit_bytes", "size_bytes", "pep"}
    assert _SENTINEL not in record_path.read_text()


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, None),
        ({"AD_MCP_RETURN_SIZE_LIMIT_BYTES": ""}, None),
        ({"AD_MCP_RETURN_SIZE_LIMIT_BYTES": "  "}, None),
        ({"AD_MCP_RETURN_SIZE_LIMIT_BYTES": "0"}, None),
        ({"AD_MCP_RETURN_SIZE_LIMIT_BYTES": "-5"}, None),
        ({"AD_MCP_RETURN_SIZE_LIMIT_BYTES": "abc"}, None),
        ({"AD_MCP_RETURN_SIZE_LIMIT_BYTES": "1.5"}, None),
        ({"AD_MCP_RETURN_SIZE_LIMIT_BYTES": "1024"}, 1024),
        ({"AD_MCP_RETURN_SIZE_LIMIT_BYTES": " 64 "}, 64),
    ],
)
def test_load_settings_limit_parsing(env, expected):
    """Fails if anything but a whole number above 0 switches the limit on."""
    assert settings.load_settings(env).return_size_limit_bytes == expected


def test_run_example_forwards_the_setting(tmp_path, monkeypatch):
    """Fails if run-example stops passing the return-size setting to run_task, or
    passes anything but cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES while the
    setting is unset."""
    calls = []

    def _spy_run_task(**kwargs):
        calls.append(kwargs)
        return runner.RunnerResult(ok=True, value={}, attempts=1)

    monkeypatch.setattr(runner, "run_task", _spy_run_task)
    operation = json.loads(cli._EXAMPLE_PATH.read_text())
    session_id = operation["provenance"]["session_id"]
    record_path = tmp_path / "record.jsonl"
    gateway = Gateway(catalog.build_catalog(), record_path, session_id, "cli-task", "local")

    monkeypatch.setenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", "32")
    cli._run_task(operation, session_id, record_path, gateway)
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES")
    cli._run_task(operation, session_id, record_path, gateway)

    assert [call["return_size_limit_bytes"] for call in calls] == [
        32,
        cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES,
    ]


# The run-example tests below use the real default executor on the synthetic ledger.
def test_run_example_default_bound_refuses_oversize(tmp_path, monkeypatch, capsys):
    """Fails if run-example returns an over-bound value while the setting is unset."""
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", raising=False)
    monkeypatch.setattr(cli, "DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES", 16)
    record_path = tmp_path / "r.jsonl"

    with pytest.raises(SystemExit) as caught:
        cli.main(["run-example", "--record", str(record_path)])

    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert "ad-mcp: run-example failed: return_size_limit" in captured.err
    assert captured.out == ""
    events = record.read(record_path)
    [refusal] = [
        e for e in _of_kind(events, "refusal") if e["error_type"] == "return_size_limit"
    ]
    assert refusal["detail"]["limit_bytes"] == 16
    assert [e["outcome"] for e in _of_kind(events, "result")] == ["error"]
    assert "134999" not in record_path.read_text()


def test_run_example_setting_raises_default_bound(tmp_path, monkeypatch, capsys):
    """Fails if a set value above the default stops winning over it on run-example."""
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", raising=False)
    monkeypatch.setattr(cli, "DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES", 16)
    monkeypatch.setenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", "100000")
    record_path = tmp_path / "r.jsonl"

    assert cli.main(["run-example", "--record", str(record_path)]) is None

    assert json.loads(capsys.readouterr().out) == {
        "customer_id": "c-001",
        "open_amount_cents": 134999,
    }
    refusals = _of_kind(record.read(record_path), "refusal")
    assert [e for e in refusals if e["error_type"] == "return_size_limit"] == []


def test_run_example_setting_lowers_default_bound(tmp_path, monkeypatch, capsys):
    """Fails if a set value below the default stops winning over it on run-example."""
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", raising=False)
    monkeypatch.setenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", "16")
    record_path = tmp_path / "r.jsonl"

    with pytest.raises(SystemExit) as caught:
        cli.main(["run-example", "--record", str(record_path)])

    assert caught.value.code == 1
    assert "ad-mcp: run-example failed: return_size_limit" in capsys.readouterr().err
    [refusal] = [
        e
        for e in _of_kind(record.read(record_path), "refusal")
        if e["error_type"] == "return_size_limit"
    ]
    assert refusal["detail"]["limit_bytes"] == 16
