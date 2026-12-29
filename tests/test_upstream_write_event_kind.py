"""The upstream_write_forwarded event kind: registered, typed, and emitted only by the gateway."""

import json
from pathlib import Path

import pytest

from ad_mcp import record

ROOT = Path(__file__).resolve().parents[1]
KIND = "upstream_write_forwarded"
SCHEMA_PATH = ROOT / "src" / "ad_mcp" / "schemas" / "event.schema.json"


def _event(**over):
    event = record.make_event(
        kind=KIND,
        session_id="s",
        task_id="t",
        caller="local",
        provenance_ref="p",
        tool="up/write_thing",
        outcome="ok",
        detail={"upstream": "up", "tool_name": "write_thing"},
    )
    event.update(over)
    return event


def test_kind_registered_last():
    """Fails if the kind is not the last, single entry of the schema's kind enum."""
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    enum = schema["properties"]["kind"]["enum"]
    assert enum[-1] == KIND
    assert enum.count(KIND) == 1


def test_well_formed_event_validates():
    """Fails if a well-formed upstream_write_forwarded event is refused."""
    record.validate_event(_event())


@pytest.mark.parametrize("key", ["arguments", "result", "credential"])
def test_detail_extra_key_refused(key):
    """Fails if detail may carry a key beyond upstream and tool_name."""
    event = _event(detail={"upstream": "up", "tool_name": "write_thing", key: "x"})
    with pytest.raises(record.EventValidationError):
        record.validate_event(event)


@pytest.mark.parametrize(
    "detail",
    [{"tool_name": "write_thing"}, {"upstream": "up"}],
    ids=["missing_upstream", "missing_tool_name"],
)
def test_detail_missing_field_refused(detail):
    """Fails if detail missing upstream or tool_name is accepted."""
    with pytest.raises(record.EventValidationError):
        record.validate_event(_event(detail=detail))


def test_tool_required():
    """Fails if an upstream_write_forwarded event without a tool is accepted."""
    with pytest.raises(record.EventValidationError):
        record.validate_event(_event(tool=None))


def test_other_kinds_detail_unconstrained():
    """Fails if the typed detail constraint leaks onto other event kinds."""
    event = record.make_event(
        kind="tool_call",
        session_id="s",
        task_id="t",
        caller="local",
        provenance_ref="p",
        tool="ledger/list_invoices",
        outcome="ok",
        detail={"arguments": {"a": 1}},
    )
    record.validate_event(event)


def test_only_the_gateway_emits_kind():
    """Fails if a source file other than gateway.py names the kind."""
    paths = list((ROOT / "src" / "ad_mcp").rglob("*.py"))
    assert paths
    naming = sorted(p.name for p in paths if KIND in p.read_text(encoding="utf-8"))
    assert naming == ["gateway.py"]
