"""EXPERIMENT.md section 6: counts come only from typed events.

A task whose operation fails on its first attempt and succeeds on its
second must yield exactly 1 demand, 2 attempts (attempt_kind first, then
retry) and 1 result: retries are never counted as demand (there is no
separate `retry` event kind; `retry` is one of the `attempt_kind` values),
and only one result is ever written per task regardless of how many
attempts it took.
"""

import time
import uuid
from collections import Counter

from ad_mcp import catalog, contract, record, runner
from ad_mcp.gateway import Capability, Gateway

_COUNT_ATTEMPTS_CODE = (
    "def run(tools, args):\n"
    "    path = args['state_path']\n"
    "    try:\n"
    "        with open(path) as handle:\n"
    "            count = int(handle.read() or '0')\n"
    "    except FileNotFoundError:\n"
    "        count = 0\n"
    "    with open(path, 'w') as handle:\n"
    "        handle.write(str(count + 1))\n"
    "    if count == 0:\n"
    "        raise RuntimeError('synthetic first-attempt failure')\n"
    "    return {'attempt': count + 1}\n"
)

_FAIL_ONCE_THEN_SUCCEED_OPERATION = {
    "name": "fixtures.count_attempts",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _COUNT_ATTEMPTS_CODE,
    "code_sha256": contract.code_sha256(_COUNT_ATTEMPTS_CODE),
    "inputs": {
        "type": "object",
        "required": ["state_path"],
        "properties": {"state_path": {"type": "string"}},
    },
    "outputs": {
        "type": "object",
        "required": ["attempt"],
        "properties": {"attempt": {"type": "integer"}},
    },
}


def _empty_capability() -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={},
        allowed_effects=frozenset(),
        deadline=time.monotonic() + 10.0,
    )


def test_one_failure_then_one_success_yields_exactly_these_counts(tmp_path):
    """Fails if a retried task stops emitting exactly 1 demand, 2 attempts, 1 result."""
    state_path = tmp_path / "attempt_count.txt"
    record_path = tmp_path / "record.jsonl"
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")

    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.count_attempts", "parameters": {}},
        operation=_FAIL_ONCE_THEN_SUCCEED_OPERATION,
        args={"state_path": str(state_path)},
        session_id="session-1",
        max_attempts=2,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=_empty_capability(),
        timeout_s=5.0,
    )

    assert result.ok
    assert result.value == {"attempt": 2}

    events = record.read(record_path)
    kinds = Counter(event["kind"] for event in events)
    assert kinds == {"demand": 1, "attempt": 2, "result": 1}
    attempt_kinds = [event["attempt_kind"] for event in events if event["kind"] == "attempt"]
    assert attempt_kinds == ["first", "retry"]


def test_demand_carries_the_object_intent_key_and_a_null_repeat_of(tmp_path):
    """Fails if demand stops carrying intent_key as {family, parameters} or repeat_of."""
    state_path = tmp_path / "attempt_count.txt"
    record_path = tmp_path / "record.jsonl"
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")

    runner.run_task(
        task_id="task-1",
        intent_key={"family": "fixtures.count_attempts", "parameters": {"x": 1}},
        operation=_FAIL_ONCE_THEN_SUCCEED_OPERATION,
        args={"state_path": str(state_path)},
        session_id="session-1",
        max_attempts=2,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=_empty_capability(),
        timeout_s=5.0,
        repeat_of="task-0",
    )

    demand = next(event for event in record.read(record_path) if event["kind"] == "demand")
    assert demand["intent_key"] == {"family": "fixtures.count_attempts", "parameters": {"x": 1}}
    assert demand["repeat_of"] == "task-0"
