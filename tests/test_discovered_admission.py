"""The discovered-tool admission decision: one typed refusal per tool, no I/O."""

from ad_mcp import discovered_admission, external_admission, record, tool_pins
from ad_mcp.discovered_admission import DiscoveredDecision, DiscoveredRefusal, ReadOnlySource
from ad_mcp.http_transport import ListedTool

V = {"type": "object", "properties": {"key": {"type": "string"}}}


def _tool(name, annotations=None, schema=V):
    return ListedTool(name, schema, "unused", annotations=annotations)


def _refusals(tools, recorded=None, overrides=None):
    pins = tool_pins.pins_of(tools) if recorded is None else recorded
    decisions = discovered_admission.decide_all("external", tools, pins, overrides or {})
    return [d.refusal for d in decisions]


def test_override_true_admits_tool_annotated_not_read_only():
    tools = [_tool("a", {"readOnlyHint": False})]
    assert _refusals(tools, overrides={"a": True}) == [None]


def test_override_false_refuses_tool_annotated_read_only():
    tools = [_tool("a", {"readOnlyHint": True})]
    assert _refusals(tools, overrides={"a": False}) == [DiscoveredRefusal.NOT_READ_ONLY]


def test_missing_annotation_without_override_is_not_read_only():
    tools = [_tool("a", None), _tool("b", {})]
    assert _refusals(tools) == [DiscoveredRefusal.NOT_READ_ONLY] * 2


def test_annotation_read_only_without_override_admits():
    assert _refusals([_tool("a", {"readOnlyHint": True})]) == [None]


def test_pin_mismatch_refused_then_admitted_after_repin():
    tools = [_tool("a", {"readOnlyHint": True})]
    old = tool_pins.pins_of([_tool("a", {"readOnlyHint": True}, {"type": "object"})])
    assert _refusals(tools, recorded=old) == [DiscoveredRefusal.PIN_MISMATCH]
    assert _refusals(tools, recorded=tool_pins.pins_of(tools)) == [None]


def test_absent_recorded_pin_is_pin_mismatch():
    tools = [_tool("a", {"readOnlyHint": True})]
    assert _refusals(tools, recorded={}) == [DiscoveredRefusal.PIN_MISMATCH]


def test_unusable_schema_refused_valid_admitted():
    tools = [
        _tool("a", {"readOnlyHint": True}, {"type": 12}),
        _tool("b", {"readOnlyHint": True}),
    ]
    assert _refusals(tools) == [DiscoveredRefusal.SCHEMA_UNUSABLE, None]


def test_not_read_only_checked_before_pin():
    refusals = _refusals([_tool("a")], recorded={}, overrides={"a": False})
    assert refusals == [DiscoveredRefusal.NOT_READ_ONLY]


def test_each_tool_decided_independently():
    hint = {"readOnlyHint": True}
    tools = [
        _tool("d_bad_schema", hint, {"type": 12}),
        _tool("c_mispinned", hint),
        _tool("b_writes", {"readOnlyHint": False}),
        _tool("a_admitted", hint),
    ]
    recorded = tool_pins.pins_of(tools)
    recorded["c_mispinned"] = tool_pins.fingerprint(
        _tool("c_mispinned", hint, {"type": "object"})
    )
    assert discovered_admission.decide_all("external", tools, recorded, {}) == (
        DiscoveredDecision("external", "a_admitted", None),
        DiscoveredDecision("external", "b_writes", DiscoveredRefusal.NOT_READ_ONLY),
        DiscoveredDecision("external", "c_mispinned", DiscoveredRefusal.PIN_MISMATCH),
        DiscoveredDecision("external", "d_bad_schema", DiscoveredRefusal.SCHEMA_UNUSABLE),
    )


def test_writes_enabled_defaults_off():
    tools = [_tool("w", {"readOnlyHint": False})]
    decisions = discovered_admission.decide_all("external", tools, tool_pins.pins_of(tools), {})
    assert [d.refusal for d in decisions] == [DiscoveredRefusal.NOT_READ_ONLY]


def test_writes_enabled_lifts_only_the_read_only_refusal():
    tools = [
        _tool("w", {"readOnlyHint": False}),
        _tool("bad", {"readOnlyHint": False}, schema={"type": 12}),
    ]
    pinned = discovered_admission.decide_all(
        "external", tools, tool_pins.pins_of(tools), {}, writes_enabled=True
    )
    assert [d.refusal for d in pinned] == [DiscoveredRefusal.SCHEMA_UNUSABLE, None]
    unpinned = discovered_admission.decide_all("external", tools, {}, {}, writes_enabled=True)
    assert [d.refusal for d in unpinned] == [
        DiscoveredRefusal.PIN_MISMATCH,
        DiscoveredRefusal.PIN_MISMATCH,
    ]


def test_is_read_only_follows_override_then_annotation():
    is_read_only = discovered_admission.is_read_only
    assert is_read_only(_tool("a", {"readOnlyHint": True}), {}) is True
    assert is_read_only(_tool("a", {"readOnlyHint": True}), {"a": False}) is False
    assert is_read_only(_tool("b"), {}) is False
    assert is_read_only(_tool("b"), {"b": True}) is True
    assert is_read_only(_tool("b"), {"b": 1}) is False


def test_refusals_are_valid_refusal_events():
    values = {r.value for r in DiscoveredRefusal}
    assert values == {
        "discovered_not_read_only",
        "discovered_pin_mismatch",
        "discovered_description_changed",
        "discovered_schema_unusable",
        "discovered_listing_hash_mismatch",
        "discovered_not_pinned",
        "discovered_read_only_by_annotation_only",
        "discovered_write_tool",
        "discovered_identity_changed",
    }
    assert values.isdisjoint({a.value for a in external_admission.AdmissionReason})
    for refusal in DiscoveredRefusal:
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


def test_read_only_source_config_wins_then_annotation():
    source = discovered_admission.read_only_source
    hint = {"readOnlyHint": True}
    assert source(_tool("a", hint), {"a": True}) is ReadOnlySource.CONFIG
    assert source(_tool("b"), {"b": True}) is ReadOnlySource.CONFIG
    assert source(_tool("c", hint), {}) is ReadOnlySource.ANNOTATION
    assert source(_tool("d", hint), {"d": False}) is None
    assert source(_tool("e"), {}) is None
    assert source(_tool("f", {"readOnlyHint": "true"}), {}) is None
    assert source(_tool("g"), {"g": 1}) is None
    assert {s.value for s in ReadOnlySource} == {"config", "annotation"}
