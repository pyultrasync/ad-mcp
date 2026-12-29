"""Unit tests for discovered_admission.admit_operation_tool, the per-upstream operation check."""

import copy
import inspect

from ad_mcp import discovered_admission, external_admission, external_config, tool_pins
from ad_mcp.account_scope import BindingRefusal, ToolScope
from ad_mcp.discovered_admission import DiscoveredRefusal
from ad_mcp.http_transport import ListedTool

_SCHEMA = {"type": "object", "properties": {"key": {"type": "string"}}}
_OTHER_SCHEMA = {"type": "object", "properties": {"other": {"type": "integer"}}}


def _tool(name="a", schema=None, annotations=None):
    return ListedTool(
        name, _SCHEMA if schema is None else schema, "unused", annotations=annotations
    )


def _hash(tool):
    return external_admission.listed_schema_sha256(tool.input_schema)


def _admit(upstream, tool, recorded, overrides, declared=None, **kwargs):
    return discovered_admission.admit_operation_tool(
        upstream, tool, _hash(tool) if declared is None else declared, recorded, overrides, **kwargs
    )


def _admitted_setup(upstream="up", tool=None):
    tool = _tool() if tool is None else tool
    return tool, {upstream: tool_pins.pins_of([tool])}, {upstream: {tool.name: True}}


def test_admitted_when_config_read_only_pinned_and_hash_matches():
    tool, recorded, overrides = _admitted_setup()
    assert _admit("up", tool, recorded, overrides) is None


def test_listing_hash_mismatch():
    tool, recorded, overrides = _admitted_setup()
    refusal = _admit("up", tool, recorded, overrides, declared="f" * 64)
    assert refusal is DiscoveredRefusal.LISTING_HASH_MISMATCH


def test_no_recorded_pin_refused_and_pins_untouched(tmp_path):
    tool = _tool()
    overrides = {"up": {"a": True}}
    for recorded in ({"up": {}}, {}):
        before = copy.deepcopy(recorded)
        assert _admit("up", tool, recorded, overrides) is DiscoveredRefusal.NOT_PINNED
        assert recorded == before

    path = tmp_path / "pins.json"
    repo_root = tmp_path / "repo"
    tool_pins.write_pins(path, "other", tool_pins.pins_of([tool]), repo_root=repo_root)
    file_before = path.read_bytes()
    recorded = {"other": tool_pins.read_pins(path, "other", repo_root=repo_root)}
    before = copy.deepcopy(recorded)
    assert _admit("up", tool, recorded, overrides) is DiscoveredRefusal.NOT_PINNED
    assert recorded == before
    assert path.read_bytes() == file_before


def test_read_only_only_by_annotation_refused():
    tool = _tool(annotations={"readOnlyHint": True})
    recorded = {"up": tool_pins.pins_of([tool])}
    refusal = _admit("up", tool, recorded, {})
    assert refusal is DiscoveredRefusal.READ_ONLY_BY_ANNOTATION_ONLY


def test_write_tool_refused():
    annotated = _tool(annotations={"readOnlyHint": True})
    recorded = {"up": tool_pins.pins_of([annotated])}
    refusal = _admit("up", annotated, recorded, {"up": {"a": False}})
    assert refusal is DiscoveredRefusal.WRITE_TOOL

    bare = _tool()
    recorded = {"up": tool_pins.pins_of([bare])}
    assert _admit("up", bare, recorded, {}) is DiscoveredRefusal.WRITE_TOOL


def test_write_tool_refused_with_writes_enabled(monkeypatch):
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    tool = _tool()
    recorded = {"up": tool_pins.pins_of([tool])}
    assert _admit("up", tool, recorded, {"up": {"a": False}}) is DiscoveredRefusal.WRITE_TOOL
    parameters = inspect.signature(discovered_admission.admit_operation_tool).parameters
    assert "writes_enabled" not in parameters


def test_four_refusals_distinct():
    refusals = (
        DiscoveredRefusal.LISTING_HASH_MISMATCH,
        DiscoveredRefusal.NOT_PINNED,
        DiscoveredRefusal.READ_ONLY_BY_ANNOTATION_ONLY,
        DiscoveredRefusal.WRITE_TOOL,
    )
    assert all(isinstance(r, DiscoveredRefusal) for r in refusals)
    assert len({r.value for r in refusals}) == 4


def test_per_upstream_keying():
    tool = _tool()
    recorded = {"u1": tool_pins.pins_of([tool])}
    overrides = {"u1": {"a": True}}
    assert _admit("u1", tool, recorded, overrides) is None
    assert _admit("u2", tool, recorded, overrides) is DiscoveredRefusal.WRITE_TOOL

    overrides = {"u1": {"a": True}, "u2": {"a": True}}
    assert _admit("u2", tool, recorded, overrides) is DiscoveredRefusal.NOT_PINNED
    assert _admit("u1", tool, recorded, overrides) is None


def test_legacy_single_server_upstream():
    upstream = external_config.EXTERNAL_UPSTREAM_NAME
    tool, recorded, overrides = _admitted_setup(upstream)
    assert _admit(upstream, tool, recorded, overrides) is None


def test_bound_run_refuses_undeclared_tool():
    tool, recorded, overrides = _admitted_setup()
    refusal = _admit("up", tool, recorded, overrides, account_binding="acct-1", scopes={})
    assert refusal is BindingRefusal.TOOL_UNDECLARED
    assert refusal.value == "tool_undeclared"

    unscoped = {"up/a": ToolScope(account_argument=None)}
    assert (
        _admit("up", tool, recorded, overrides, account_binding="acct-1", scopes=unscoped) is None
    )
    scoped = {"up/a": ToolScope(account_argument="account_id")}
    assert _admit("up", tool, recorded, overrides, account_binding="acct-1", scopes=scoped) is None
    assert _admit("up", tool, recorded, overrides, scopes={}) is None


def test_pin_mismatch_and_description_changed_reuse_existing_reasons():
    tool = _tool()
    overrides = {"up": {"a": True}}
    changed = {"up": tool_pins.pins_of([_tool(schema=_OTHER_SCHEMA)])}
    assert _admit("up", tool, changed, overrides) is DiscoveredRefusal.PIN_MISMATCH

    entry = dict(tool_pins.pins_of([tool])["a"])
    del entry[tool_pins.DESCRIPTION]
    no_description = {"up": {"a": entry}}
    assert _admit("up", tool, no_description, overrides) is DiscoveredRefusal.DESCRIPTION_CHANGED
