"""The schema refusal's client text and event detail carry the rule and field, nothing else.

Hermetic: no network; the only subprocess is the validation worker
(src/ad_mcp/_validation_worker.py). Every path is under tmp_path.
"""

import json
from types import SimpleNamespace

import pytest
from test_args_detail import RULE_CASES

from ad_mcp import args_detail, bounded_validation, catalog, tool_pins
from ad_mcp.discovered_admission import ArgsRefusal, check_args
from ad_mcp.gateway import Capability, Gateway, Refused

_PLANTED = {
    "type": "object",
    "properties": {
        "n": {"type": "integer"},
        "obj": {"type": "object", "properties": {"k": {}}, "additionalProperties": False},
    },
}
_PLANTED_VALUE = "zq-planted-value-515151"
_PLANTED_KEY = "zq_undeclared_key_626262"
_BREAKING_ARGS = {"n": _PLANTED_VALUE, "obj": {_PLANTED_KEY: 1}}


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


def _gateway(tmp_path, listing):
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
    return gateway, fake, record_path


def _capability(name: str) -> Capability:
    return Capability("x", {f"stub/{name}": ""}, frozenset({"read_only"}), float("inf"))


def _events(record_path) -> list:
    return [json.loads(line) for line in record_path.read_text().splitlines()]


@pytest.mark.parametrize(
    ("schema", "instance", "expected"),
    [case[1:] for case in RULE_CASES],
    ids=[case[0] for case in RULE_CASES],
)
def test_client_text_and_event_detail_per_rule_on_both_paths(schema, instance, expected):
    in_proc = check_args(schema, instance)
    cp = bounded_validation.CheckProcess()
    try:
        child = check_args(schema, instance, checks=cp)
    finally:
        cp.close()
    for result in (in_proc, child):
        assert result.client_text() == "upstream_invalid_args: " + args_detail.to_wire(expected)
        assert result.client_text().startswith(ArgsRefusal.INVALID_ARGS.value)
        assert result.event_detail() == {"rule": expected.rule, "field": list(expected.field)}


def test_gateway_refusal_text_and_event_carry_rule_and_field(tmp_path):
    gateway, fake, record_path = _gateway(tmp_path, [_tool("planted", _PLANTED)])
    try:
        with pytest.raises(Refused) as caught:
            gateway.call(_capability("planted"), "stub/planted", _BREAKING_ARGS)
    finally:
        gateway.close()
    exc = caught.value
    assert exc.reason == "upstream_invalid_args"
    assert str(exc) == "upstream_invalid_args"
    assert exc.text == 'upstream_invalid_args: {"field":["obj"],"rule":"additionalProperties"}'
    events = _events(record_path)
    assert len(events) == 1
    assert events[0]["error_type"] == "upstream_invalid_args"
    assert events[0]["detail"] == {
        "tool": "stub/planted",
        "execution_id": "x",
        "rule": "additionalProperties",
        "field": ["obj"],
    }
    recorded = record_path.read_text()
    for planted in (_PLANTED_VALUE, _PLANTED_KEY):
        assert planted not in exc.text
        assert planted not in recorded
    assert fake.calls == []


def test_repeated_schema_breaking_call_is_identical(tmp_path):
    gateway, _fake, record_path = _gateway(tmp_path, [_tool("planted", _PLANTED)])
    texts = []
    try:
        for _ in range(3):
            with pytest.raises(Refused) as caught:
                gateway.call(_capability("planted"), "stub/planted", _BREAKING_ARGS)
            texts.append(caught.value.text)
    finally:
        gateway.close()
    assert len(set(texts)) == 1
    events = _events(record_path)
    assert len(events) == 3
    assert len({(e["detail"]["rule"], tuple(e["detail"]["field"])) for e in events}) == 1


def test_unevaluable_refusal_text_and_event_unchanged(tmp_path):
    schema = {
        "type": "object",
        "properties": {"n": {"$ref": "https://schemas.example.invalid/n.json"}},
    }
    gateway, fake, record_path = _gateway(tmp_path, [_tool("remote", schema)])
    try:
        with pytest.raises(Refused) as caught:
            gateway.call(_capability("remote"), "stub/remote", {"n": 1})
    finally:
        gateway.close()
    assert caught.value.text == caught.value.reason == "upstream_schema_unevaluable"
    events = _events(record_path)
    assert len(events) == 1
    assert events[0]["detail"] == {"tool": "stub/remote", "execution_id": "x"}
    assert fake.calls == []


def test_timeout_refusal_text_and_event_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bounded_validation.CheckProcess,
        "check",
        lambda self, schema, instance: (bounded_validation.Verdict.TIMED_OUT, None),
    )
    gateway, fake, record_path = _gateway(tmp_path, [_tool("planted", _PLANTED)])
    try:
        with pytest.raises(Refused) as caught:
            gateway.call(_capability("planted"), "stub/planted", {"n": 1})
    finally:
        gateway.close()
    assert caught.value.text == caught.value.reason == "upstream_args_check_timeout"
    events = _events(record_path)
    assert len(events) == 1
    assert events[0]["detail"] == {"tool": "stub/planted", "execution_id": "x"}
    assert fake.calls == []
