"""Per-call argument checking of discovered upstream tools (``discovered_admission.check_args``).

Hermetic: no network (sockets are blocked where a fetch could happen), no subprocess,
every path under tmp_path.
"""

import dataclasses
import json
import socket
from types import SimpleNamespace

import pytest

from ad_mcp import catalog, external_admission, record, tool_pins
from ad_mcp.args_detail import to_wire
from ad_mcp.discovered_admission import (
    ArgsCheck,
    ArgsOutcome,
    ArgsRefusal,
    DiscoveredRefusal,
    check_args,
)
from ad_mcp.gateway import Capability, Gateway, Refused

_CODED = {
    "type": "object",
    "properties": {
        "n": {"type": "integer"},
        "code": {"type": "string", "pattern": "^[A-Z]{3}[0-9]{5}$", "minLength": 8},
    },
    "required": ["code"],
}
_MISMATCH = ArgsCheck(ArgsOutcome.MISMATCH, ArgsRefusal.INVALID_ARGS)
_VALID = ArgsCheck(ArgsOutcome.VALID, None)
_UNEVALUABLE = ArgsCheck(ArgsOutcome.UNEVALUABLE, ArgsRefusal.SCHEMA_UNEVALUABLE)
_REMOTE_REFS = ("https://schemas.example.invalid/n.json", "http://schemas.example.invalid/n.json")


def _remote(ref: str) -> dict:
    return {"type": "object", "properties": {"n": {"$ref": ref}}}


def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_pattern_violation_is_mismatch():
    r = check_args(_CODED, {"code": "zz-919191"})
    assert (r.outcome, r.refusal) == (_MISMATCH.outcome, _MISMATCH.refusal)


def test_min_length_violation_is_mismatch():
    schema = {"type": "object", "properties": {"code": {"type": "string", "minLength": 8}}}
    assert check_args(schema, {"code": "AB12345"}).outcome is ArgsOutcome.MISMATCH


def test_missing_required_property_is_mismatch():
    assert check_args(_CODED, {"n": 5}).outcome is ArgsOutcome.MISMATCH


def test_valid_args_are_valid():
    assert check_args(_CODED, {"n": 5, "code": "ABC12345"}) == _VALID


def test_dangling_local_ref_is_unevaluable_even_when_args_skip_it():
    schema = {
        "type": "object",
        "properties": {"n": {"$ref": "#/$defs/missing"}, "m": {"type": "integer"}},
    }
    # The args never reach "n", so validation alone would not notice the dangling ref.
    assert check_args(schema, {"m": 1}) == _UNEVALUABLE


@pytest.mark.parametrize("ref", _REMOTE_REFS)
def test_remote_ref_is_unevaluable(ref):
    assert check_args(_remote(ref), {"n": 1}) == _UNEVALUABLE


@pytest.mark.parametrize("ref", _REMOTE_REFS)
def test_remote_ref_is_unevaluable_with_sockets_blocked(monkeypatch, ref):
    _block_sockets(monkeypatch)
    assert check_args(_remote(ref), {"n": 1}) == _UNEVALUABLE


def test_result_carries_outcome_refusal_and_detail_only():
    fields = tuple(f.name for f in dataclasses.fields(ArgsCheck))
    assert fields == ("outcome", "refusal", "detail")
    sent = {"n": 646464, "code": "qq-marker-sent"}
    result = check_args(_CODED, sent)
    assert (result.outcome, result.refusal) == (_MISMATCH.outcome, _MISMATCH.refusal)
    for text in (repr(result), to_wire(result.detail)):
        for value in sent.values():
            assert str(value) not in text


def test_refusals_are_typed_and_valid_refusal_events():
    values = {r.value for r in ArgsRefusal}
    assert values == {
        "upstream_invalid_args",
        "upstream_schema_unevaluable",
        "upstream_args_check_timeout",
    }
    assert values.isdisjoint({"invalid_args"})
    assert values.isdisjoint({a.value for a in external_admission.AdmissionReason})
    assert values.isdisjoint({d.value for d in DiscoveredRefusal})
    for refusal in ArgsRefusal:
        record.validate_event(
            record.make_event(
                kind="refusal",
                session_id="s",
                task_id="t",
                caller="local",
                provenance_ref="r",
                tool="external/a",
                outcome="refused",
                error_type=refusal.value,
                detail={"upstream": "external", "tool": "a"},
            )
        )


def test_resolvable_local_ref_with_valid_args_is_valid():
    schema = {
        "type": "object",
        "$defs": {"n": {"type": "integer"}},
        "properties": {"n": {"$ref": "#/$defs/n"}},
    }
    assert check_args(schema, {"n": 3}) == _VALID


class _FakeUpstream:
    def __init__(self, tools: list) -> None:
        self._tools = tools
        self.calls: list = []

    def list_tools(self) -> list:
        return list(self._tools)

    def call(self, name, arguments):
        self.calls.append(arguments)
        raise AssertionError("a refused call must not be sent upstream")


def _tool(name: str, input_schema: dict) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=f"synthetic {name}",
        input_schema=input_schema,
        output_schema=None,
        annotations={"readOnlyHint": True},
    )


def test_gateway_refuses_unevaluable_schema_without_sending(tmp_path, monkeypatch):
    listing = [_tool("remote", _remote(_REMOTE_REFS[0]))]
    fake = _FakeUpstream(listing)
    pins = tmp_path / "pins.json"
    tool_pins.write_pins(pins, "stub", tool_pins.pins_of(listing))
    record_path = tmp_path / "record.jsonl"
    gateway = Gateway(
        catalog.build_catalog(),
        record_path,
        "s",
        "t",
        "local",
        discovered_sessions={"stub": fake},
        discovered_overrides={"stub": {}},
        tool_pin_path=pins,
    )
    _block_sockets(monkeypatch)
    capability = Capability("x", {"stub/remote": ""}, frozenset({"read_only"}), float("inf"))
    marker = "zq-sent-marker-737373"

    with pytest.raises(Refused) as refused:
        gateway.call(capability, "stub/remote", {"n": marker})

    assert refused.value.reason == "upstream_schema_unevaluable"
    assert fake.calls == []
    lines = record_path.read_text().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["kind"] == "refusal"
    assert event["error_type"] == "upstream_schema_unevaluable"
    assert marker not in lines[0]
