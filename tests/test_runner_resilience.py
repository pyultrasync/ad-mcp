"""Runner resilience: how run_task classifies an attempt and ends a task.

Each test below would fail if the behaviour it names were reverted: that is the
point of a mutant-killing test, not only exercising the happy path a second time.
"""

from __future__ import annotations

import threading
import time
import uuid

from ad_mcp import catalog, contract, executor, record, runner
from ad_mcp.gateway import Capability, Gateway

_NOOP_CODE = "def run(tools, args):\n    return {'ok': True}\n"

_NOOP_OPERATION = {
    "name": "fixtures.noop",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _NOOP_CODE,
    "code_sha256": contract.code_sha256(_NOOP_CODE),
    "inputs": {"type": "object"},
    "outputs": {"type": "object"},
}


def _capability(*, allowed_tools=None, deadline_offset_s=10.0) -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools=allowed_tools or {},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + deadline_offset_s,
    )


def _gateway(record_path) -> Gateway:
    return Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local")


def test_an_unexpected_tool_exception_yields_an_attempt_error_and_a_result(tmp_path):
    """Fails if a tool's own exception (LookupError from an unknown customer id)
    stops reaching the record as an attempt error."""
    record_path = tmp_path / "record.jsonl"
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    capability = _capability(
        allowed_tools={"ledger/get_customer": tool_catalog["ledger/get_customer"].schema_sha256}
    )
    operation = {
        "name": "fixtures.get_customer",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": (
            "def run(tools, args):\n"
            "    return tools.call('ledger/get_customer', {'customer_id': args['customer_id']})\n"
        ),
        "inputs": {
            "type": "object",
            "required": ["customer_id"],
            "properties": {"customer_id": {"type": "string"}},
        },
        "outputs": {"type": "object"},
    }
    operation["code_sha256"] = contract.code_sha256(operation["code"])

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.get_customer", "parameters": {}},
        operation=operation,
        args={"customer_id": "c-999"},  # not in the fixture
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=capability,
        timeout_s=5.0,
    )

    assert not result.ok
    assert result.error_type == "ToolExecutionError"
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["demand", "tool_call", "attempt", "result"]
    assert events[1]["outcome"] == "error"
    assert events[1]["error_type"] == "LookupError"
    assert events[2]["outcome"] == "error"
    assert events[2]["error_type"] == "ToolExecutionError"
    assert events[-1]["outcome"] == "error"
    assert events[-1]["error_type"] == "ToolExecutionError"


def test_a_refusal_served_mid_attempt_forces_outcome_refused_and_the_runner_retries(tmp_path):
    """Fails if an attempt the gateway refused mid-flight stops being recorded as
    outcome 'refused', even when the operation's own code catches the refusal and
    returns a value anyway."""
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path)
    capability = _capability(allowed_tools={})  # no tool allowed at all
    operation = {
        "name": "fixtures.swallows_refusal",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": (
            "def run(tools, args):\n"
            "    try:\n"
            "        tools.call('ledger/get_customer', {'customer_id': 'c-001'})\n"
            "    except Exception:\n"
            "        pass\n"
            "    return {'swallowed': True}\n"
        ),
        "inputs": {"type": "object"},
        "outputs": {"type": "object"},
    }
    operation["code_sha256"] = contract.code_sha256(operation["code"])

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.swallows_refusal", "parameters": {}},
        operation=operation,
        args={},
        session_id="session-1",
        max_attempts=2,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=capability,
        timeout_s=5.0,
    )

    assert not result.ok
    assert result.error_type == "tool_not_in_capability"
    events = record.read(record_path)
    assert [event["kind"] for event in events] == [
        "demand",
        "refusal",
        "attempt",
        "refusal",
        "attempt",
        "result",
    ]
    attempts = [event for event in events if event["kind"] == "attempt"]
    assert [event["outcome"] for event in attempts] == ["refused", "refused"]
    assert [event["attempt_kind"] for event in attempts] == ["first", "retry"]
    assert [event["error_type"] for event in attempts] == [
        "tool_not_in_capability",
        "tool_not_in_capability",
    ]


def test_cancel_event_stops_retrying_and_writes_a_cancelled_result(tmp_path):
    """Fails if a cancel_event set before run_task stops short-circuiting the
    retry loop with a 'cancelled' result."""
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path)
    capability = _capability()
    cancel_event = threading.Event()
    cancel_event.set()

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.noop", "parameters": {}},
        operation=_NOOP_OPERATION,
        args={},
        session_id="session-1",
        max_attempts=3,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=capability,
        timeout_s=5.0,
        cancel_event=cancel_event,
    )

    assert not result.ok
    assert result.error_type == "cancelled"
    assert result.attempts == 1  # never retried past the first cancelled attempt
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["demand", "attempt", "result"]
    assert events[1]["outcome"] == "cancelled"
    assert events[-1]["outcome"] == "cancelled"


def test_pep_execute_denies_a_past_deadline_and_records_a_refusal(tmp_path):
    """Fails if pep_execute stops being checked at the start of each attempt:
    a capability already past its deadline must never reach the executor at all."""
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path)
    capability = _capability(deadline_offset_s=-1.0)  # already past its deadline

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.noop", "parameters": {}},
        operation=_NOOP_OPERATION,
        args={},
        session_id="session-1",
        max_attempts=2,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=capability,
        timeout_s=5.0,
    )

    assert not result.ok
    assert result.error_type == "deadline_passed"
    events = record.read(record_path)
    assert [event["kind"] for event in events] == [
        "demand",
        "refusal",
        "attempt",
        "refusal",
        "attempt",
        "result",
    ]
    attempts = [event for event in events if event["kind"] == "attempt"]
    assert [event["outcome"] for event in attempts] == ["refused", "refused"]
    assert [event["error_type"] for event in attempts] == ["deadline_passed", "deadline_passed"]


def test_invalid_args_is_refused_before_any_attempt(tmp_path):
    """Fails if args stop being validated against 'inputs' before the first
    attempt: invalid args must never reach the executor."""
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path)
    capability = _capability()
    operation = {
        "name": "fixtures.needs_customer_id",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": "def run(tools, args):\n    raise AssertionError('must not run: args were invalid')\n",
        "inputs": {
            "type": "object",
            "required": ["customer_id"],
            "properties": {"customer_id": {"type": "string"}},
        },
        "outputs": {"type": "object"},
    }
    operation["code_sha256"] = contract.code_sha256(operation["code"])

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.needs_customer_id", "parameters": {}},
        operation=operation,
        args={},  # missing the required customer_id
        session_id="session-1",
        max_attempts=2,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=capability,
        timeout_s=5.0,
    )

    assert not result.ok
    assert result.error_type == "invalid_args"
    assert result.attempts == 0  # the operation's code never ran
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["demand", "refusal", "result"]
    assert events[1]["error_type"] == "invalid_args"
    assert events[-1]["outcome"] == "error"
    assert events[-1]["error_type"] == "invalid_args"


def test_output_schema_mismatch_is_recorded_as_an_output_schema_invalid_attempt(tmp_path):
    """Fails if the runner stops validating a successful run's value against the
    operation's own 'outputs' schema."""
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path)
    capability = _capability()
    operation = {
        "name": "fixtures.wrong_shape",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": "def run(tools, args):\n    return {'unexpected': True}\n",
        "inputs": {"type": "object"},
        "outputs": {
            "type": "object",
            "required": ["expected_field"],
            "properties": {"expected_field": {"type": "string"}},
        },
    }
    operation["code_sha256"] = contract.code_sha256(operation["code"])

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.wrong_shape", "parameters": {}},
        operation=operation,
        args={},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=capability,
        timeout_s=5.0,
    )

    assert not result.ok
    assert result.error_type == "OutputSchemaInvalid"
    events = record.read(record_path)
    attempt_event = next(event for event in events if event["kind"] == "attempt")
    assert attempt_event["outcome"] == "error"
    assert attempt_event["error_type"] == "OutputSchemaInvalid"


def test_an_executor_exception_that_escapes_run_still_yields_an_attempt_error_and_a_result(
    tmp_path, monkeypatch
):
    """Fails if _one_attempt's own try/except around executor.run() stops catching
    an exception executor.run itself raises, rather than reports as an
    ExecutionResult: without that catch-all, run_task would crash instead of
    recording an attempt error and a result. executor.run() turns every tool-call
    and protocol failure, malformed child messages included, into an
    ExecutionResult rather than raising, so no operation code can reach this
    catch-all; the test reaches it by replacing executor.run with a function that
    raises.
    """
    record_path = tmp_path / "record.jsonl"
    gateway = _gateway(record_path)
    capability = _capability()

    def _raise(**kwargs):
        raise RuntimeError("synthetic executor failure")

    monkeypatch.setattr(executor, "run", _raise)

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.noop", "parameters": {}},
        operation=_NOOP_OPERATION,
        args={},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=capability,
        timeout_s=5.0,
    )

    assert not result.ok
    assert result.error_type == "RuntimeError"
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["demand", "attempt", "result"]
    assert events[1]["outcome"] == "error"
    assert events[1]["error_type"] == "RuntimeError"
    assert events[-1]["outcome"] == "error"
    assert events[-1]["error_type"] == "RuntimeError"


def test_generated_unreviewed_is_refused_under_the_default_executor(tmp_path, monkeypatch):
    """Fails if a generated_unreviewed operation reaches the default process executor."""
    calls = []
    monkeypatch.setattr(executor, "run", lambda **kwargs: calls.append(kwargs))
    operation = {**_NOOP_OPERATION, "trust_tier": "generated_unreviewed"}
    record_path = tmp_path / "record.jsonl"

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.noop", "parameters": {}},
        operation=operation,
        args={},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=_gateway(record_path),
        capability=_capability(),
        timeout_s=5.0,
    )

    events = record.read(record_path)
    assert calls == []
    assert not result.ok
    assert result.error_type == "model_written_code"
    refusals = [event for event in events if event["kind"] == "refusal"]
    assert [event["error_type"] for event in refusals] == ["model_written_code"]
    assert refusals[0]["detail"]["pep"] == "executor_select"
    assert [event["kind"] for event in events] == ["demand", "refusal", "attempt", "result"]
