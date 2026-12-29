"""The gateway: tools are reached only through here, by design.

Enforced only against code that does not try to bypass it (AUTHZ.md
boundary 0); this milestone's executor runs developer-written code only.
"""

import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import catalog, record
from ad_mcp.gateway import Capability, Gateway, Refused


@pytest.fixture
def tool_catalog():
    return catalog.build_catalog()


def _capability(tool_catalog, *, tools=None, effects=None, deadline=None):
    allowed_tools = (
        tools
        if tools is not None
        else {
            "ledger/list_invoices": tool_catalog["ledger/list_invoices"].schema_sha256,
        }
    )
    allowed_effects = effects if effects is not None else frozenset({"read_only"})
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools=allowed_tools,
        allowed_effects=allowed_effects,
        deadline=deadline if deadline is not None else time.monotonic() + 10.0,
    )


def test_tool_outside_capability_is_refused_with_a_refusal_event(tmp_path, tool_catalog):
    """Fails if a tool absent from the capability stops being refused."""
    record_path: Path = tmp_path / "record.jsonl"
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    capability = _capability(tool_catalog, tools={})  # no tool allowed at all
    with pytest.raises(Refused) as excinfo:
        gateway.call(capability, "ledger/list_invoices", {"customer_id": "c-001"})
    assert excinfo.value.reason == "tool_not_in_capability"
    events = record.read(record_path)
    assert len(events) == 1
    assert events[0]["kind"] == "refusal"
    assert events[0]["outcome"] == "refused"
    assert events[0]["error_type"] == "tool_not_in_capability"


def test_non_read_only_tool_is_refused_when_only_read_only_is_allowed(tmp_path, tool_catalog):
    """Fails if effect-class enforcement stops checking the capability's allowed set."""
    record_path: Path = tmp_path / "record.jsonl"
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    capability = _capability(tool_catalog, effects=frozenset({"idempotent_write"}))
    with pytest.raises(Refused) as excinfo:
        gateway.call(capability, "ledger/list_invoices", {"customer_id": "c-001"})
    assert excinfo.value.reason == "effect_class_not_allowed"
    events = record.read(record_path)
    assert events[0]["error_type"] == "effect_class_not_allowed"


def test_expired_deadline_is_refused(tmp_path, tool_catalog):
    """Fails if a call past the capability's deadline stops being refused."""
    record_path: Path = tmp_path / "record.jsonl"
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    capability = _capability(tool_catalog, deadline=time.monotonic() - 1.0)
    with pytest.raises(Refused) as excinfo:
        gateway.call(capability, "ledger/list_invoices", {"customer_id": "c-001"})
    assert excinfo.value.reason == "deadline_passed"
    events = record.read(record_path)
    assert events[0]["error_type"] == "deadline_passed"


def test_schema_hash_mismatch_is_refused(tmp_path, tool_catalog):
    """Fails if a stale pinned schema hash in the capability stops being refused."""
    record_path: Path = tmp_path / "record.jsonl"
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    capability = _capability(tool_catalog, tools={"ledger/list_invoices": "0" * 64})
    with pytest.raises(Refused) as excinfo:
        gateway.call(capability, "ledger/list_invoices", {"customer_id": "c-001"})
    assert excinfo.value.reason == "schema_hash_mismatch"


def test_a_successful_call_is_recorded_in_memory_and_as_a_tool_call_event(tmp_path, tool_catalog):
    """Fails if a call allowed by the capability stops being recorded on the gateway."""
    record_path: Path = tmp_path / "record.jsonl"
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    capability = _capability(tool_catalog)
    result = gateway.call(capability, "ledger/list_invoices", {"customer_id": "c-001"})
    assert "invoices" in result
    assert gateway.calls == [{"tool": "ledger/list_invoices", "args": {"customer_id": "c-001"}}]
    events = record.read(record_path)
    assert len(events) == 1  # no refusal: one tool_call, nothing else
    assert events[0]["kind"] == "tool_call"
    assert events[0]["tool"] == "ledger/list_invoices"
    assert events[0]["outcome"] == "ok"
    assert events[0]["latency_ms"] >= 0


def test_tool_call_count_cap_refuses_once_exceeded(tmp_path, tool_catalog):
    """Fails if Gateway stops refusing a call past max_calls_per_execution."""
    record_path: Path = tmp_path / "record.jsonl"
    gateway = Gateway(
        tool_catalog, record_path, "session-1", "task-1", "local", max_calls_per_execution=1
    )
    capability = _capability(tool_catalog)
    gateway.call(capability, "ledger/list_invoices", {"customer_id": "c-001"})  # uses up the cap
    with pytest.raises(Refused) as excinfo:
        gateway.call(capability, "ledger/list_invoices", {"customer_id": "c-001"})
    assert excinfo.value.reason == "tool_call_count_exceeded"
    events = record.read(record_path)
    assert events[-1]["kind"] == "refusal"
    assert events[-1]["error_type"] == "tool_call_count_exceeded"


def test_a_tool_that_raises_is_recorded_as_an_error_tool_call_and_reraised(tmp_path, tool_catalog):
    """Fails if a tool's own exception stops being recorded before it is re-raised:
    the call still reached the tool, so it still gets a tool_call event, now with
    outcome 'error' rather than none at all.
    """
    record_path: Path = tmp_path / "record.jsonl"
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    capability = _capability(
        tool_catalog,
        tools={"ledger/get_customer": tool_catalog["ledger/get_customer"].schema_sha256},
    )
    with pytest.raises(LookupError):
        gateway.call(capability, "ledger/get_customer", {"customer_id": "c-999"})
    events = record.read(record_path)
    assert len(events) == 1
    assert events[0]["kind"] == "tool_call"
    assert events[0]["outcome"] == "error"
    assert events[0]["error_type"] == "LookupError"


def test_oversized_result_is_refused(tmp_path, tool_catalog):
    """Fails if Gateway stops refusing a result past max_result_bytes.

    Also pins that the call still gets its tool_call event: the call did
    reach the tool (it is forwarded either way), only the hand-back of an
    oversized result is refused.
    """
    record_path: Path = tmp_path / "record.jsonl"
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local", max_result_bytes=1)
    capability = _capability(tool_catalog)
    with pytest.raises(Refused) as excinfo:
        gateway.call(capability, "ledger/list_invoices", {"customer_id": "c-001"})
    assert excinfo.value.reason == "result_too_large"
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["tool_call", "refusal"]
    assert events[0]["outcome"] == "ok"
    assert events[-1]["error_type"] == "result_too_large"
