"""A gateway invalid_args refusal carries the bare reason and no validator text."""

import asyncio
import json
import time
from uuid import uuid4

import pytest
from mcp import Client

from ad_mcp import catalog, contract, executor, mcp_server, monty_executor, record, runner
from ad_mcp.gateway import Capability, Gateway, Refused

_MARKER = "zq-marker-5f81c0d7e2"
_TOOL = "ledger/list_invoices"
_BAD = {"customer_id": "c-001", "status": _MARKER}


def _capability(tool_catalog):
    return Capability(
        execution_id=str(uuid4()),
        allowed_tools={_TOOL: tool_catalog[_TOOL].schema_sha256},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10,
    )


def _gateway(record_path, binding):
    return Gateway(
        catalog.build_catalog(), record_path, "session-1", "task-1", "local",
        account_binding=binding,
    )


def _assert_marker_absent(record_path, *texts):
    assert _MARKER.encode() not in record_path.read_bytes()
    for text in texts:
        assert _MARKER not in text


def _refusal_types(record_path):
    return [e["error_type"] for e in record.read(record_path) if e["kind"] == "refusal"]


@pytest.mark.parametrize("binding", [None, "c-001"])
def test_gateway_refusal_reason_is_bare(tmp_path, binding):
    """Fails if the validator message reaches the Refused reason or the record."""
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path, binding)
    capability = _capability(catalog.build_catalog())

    with pytest.raises(Refused) as exc:
        gateway.call(capability, _TOOL, dict(_BAD))

    assert exc.value.reason == "invalid_args"
    assert str(exc.value) == "invalid_args"
    assert _refusal_types(record_path) == ["invalid_args"]
    _assert_marker_absent(record_path, repr(exc.value))


def _executor_code(exc):
    return (
        "def run(tools, args):\n"
        "    try:\n"
        f"        return tools.call({_TOOL!r}, {{'customer_id': 'c-001', 'status': args['status']}})\n"
        f"    except {exc} as error:\n"
        "        return {'seen': str(error)}\n"
    )


def test_process_executor_code_sees_bare_reason(tmp_path):
    """Fails if code in the process executor sees validator text in the refusal."""
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path, None)
    capability = _capability(catalog.build_catalog())

    result = executor.run(
        _executor_code("Exception"),
        "run",
        {"status": _MARKER},
        lambda n, a: gateway.call(capability, n, a),
        timeout_s=10.0,
    )

    assert result.value == {"seen": "invalid_args"}
    assert result.tool_refusal_reason == "invalid_args"
    _assert_marker_absent(
        record_path,
        json.dumps(result.value),
        str(result.error_message),
        str(result.tool_refusal_reason),
    )


def test_monty_executor_code_sees_bare_reason(tmp_path):
    """Fails if code under Monty sees validator text in the refusal."""
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path, None)
    capability = _capability(catalog.build_catalog())

    result = monty_executor.run(
        _executor_code("PermissionError"),
        "run",
        {"status": _MARKER},
        lambda n, a: gateway.call(capability, n, a),
        timeout_s=10.0,
    )

    assert result.value == {"seen": "tool_refused: invalid_args"}
    assert result.tool_refusal_reason == "invalid_args"
    _assert_marker_absent(
        record_path,
        str(result.value),
        str(result.error_message),
        str(result.tool_refusal_reason),
    )


_RUNNER_CODE = (
    "def run(tools, args):\n"
    "    return tools.call('ledger/list_invoices', "
    "{'customer_id': 'c-001', 'status': args['status']})\n"
)


@pytest.mark.parametrize("binding", [None, "c-001"])
@pytest.mark.parametrize("use_monty", [False, True])
def test_runner_attempt_and_result_carry_bare_reason(tmp_path, use_monty, binding):
    """Fails if an attempt, result or any other event carries validator text."""
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path, binding)
    capability = _capability(catalog.build_catalog())
    operation = {
        "name": "fixtures.bad_status",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": _RUNNER_CODE,
        "inputs": {"type": "object"},
        "outputs": {"type": "object"},
        "code_sha256": contract.code_sha256(_RUNNER_CODE),
    }

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.bad_status", "parameters": {}},
        operation=operation,
        args={"status": _MARKER},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=capability,
        timeout_s=10.0,
        use_monty_executor=use_monty,
    )

    events = record.read(record_path)
    attempts = [e for e in events if e["kind"] == "attempt"]
    results = [e for e in events if e["kind"] == "result"]
    assert result.error_type == "invalid_args"
    assert attempts
    assert all((e["outcome"], e["error_type"]) == ("refused", "invalid_args") for e in attempts)
    assert [e["error_type"] for e in results] == ["invalid_args"]
    assert _refusal_types(record_path) == ["invalid_args"]
    _assert_marker_absent(record_path, repr(result))


def test_serve_stdio_reply_is_bare_reason(tmp_path):
    """Fails if the serve-stdio reply or record carries validator text."""
    record_path = tmp_path / "record.jsonl"
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    server = mcp_server.build_server(
        gateway, mcp_server.capability_minter(tool_catalog, (_TOOL,), 10.0, time.monotonic)
    )

    async def scenario():
        async with Client(server) as client:
            return await client.call_tool("list_invoices", dict(_BAD))

    result = asyncio.run(scenario())

    assert result.is_error is True
    assert result.content[0].text == "invalid_args"
    assert _MARKER not in result.model_dump_json()
    events = record.read(record_path)
    assert [e["kind"] for e in events] == ["refusal"]
    assert events[0]["error_type"] == "invalid_args"
    _assert_marker_absent(record_path)
