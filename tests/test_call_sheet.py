"""Unit tests for ``call_sheet``: in-memory tools only, no session, no file, no setting load."""

import json
from types import SimpleNamespace

import pytest

from ad_mcp import call_sheet, cli, external_admission, gateway, settings, tool_pins

SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
OUTPUT = {"type": "object", "properties": {"n": {"type": "integer"}}}
REFUSED_KEYS = {"tool", "admission", "refusal"}


@pytest.fixture(autouse=True)
def _no_limit_setting(monkeypatch):
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", raising=False)


def _tool(name, description="a synthetic tool", annotations=None):
    return SimpleNamespace(
        name=name,
        description=description,
        input_schema=SCHEMA,
        output_schema=OUTPUT,
        annotations=annotations,
    )


def _entry(sheet, name):
    (found,) = [e for e in sheet["tools"] if e["tool"] == name]
    return found


def _limits():
    return {
        "timeout_s": 1.0,
        "return_size_limit_bytes": 1,
        "max_calls_per_execution": 1,
        "max_result_bytes": 1,
    }


def test_admitted_pinned_config_read_only_tool():
    """Fails if an admitted entry's fingerprint, dependency hash or call name differs from the
    pin, the listing hash and the run's call name."""
    tool = _tool("fetch")
    recorded = tool_pins.pins_of([tool])
    sheet = call_sheet.build_call_sheet("up", [tool], recorded, {"fetch": True}, _limits())
    entry = _entry(sheet, "fetch")
    assert entry["admission"] == "admitted"
    pin = recorded["fetch"]
    assert entry["fingerprint"] == tool_pins.fingerprint(tool)
    assert entry["fingerprint"] == {k: pin[k] for k in entry["fingerprint"]}
    assert sorted(entry["fingerprint"]) == ["annotations", "input_schema", "output_schema"]
    assert entry["dependency"] == {
        "tool": "up/fetch",
        "schema_sha256": external_admission.listed_schema_sha256(SCHEMA),
        "effect_class": "read_only",
    }
    assert entry["call_name"] == "up/fetch"
    assert entry["calling_convention"] == call_sheet.CALLING_CONVENTION
    assert sheet["call_sheet_version"] == call_sheet.SHEET_VERSION
    assert sheet["upstream"] == "up"


def test_refused_entries_carry_only_name_and_typed_reason():
    """Fails if a write, annotation-only or unpinned tool is admitted, or a refused entry
    carries anything beyond name, admission and the typed refusal."""
    writer = _tool("writer")
    hinted = _tool("hinted", annotations={"readOnlyHint": True})
    unpinned = _tool("unpinned")
    recorded = tool_pins.pins_of([writer, hinted])
    overrides = {"writer": False, "unpinned": True}
    sheet = call_sheet.build_call_sheet(
        "up", [writer, unpinned, hinted], recorded, overrides, _limits()
    )
    assert [e["tool"] for e in sheet["tools"]] == ["hinted", "unpinned", "writer"]
    expected = {
        "writer": "discovered_write_tool",
        "hinted": "discovered_read_only_by_annotation_only",
        "unpinned": "discovered_not_pinned",
    }
    for name, reason in expected.items():
        entry = _entry(sheet, name)
        assert set(entry) == REFUSED_KEYS
        assert entry == {"tool": name, "admission": "refused", "refusal": reason}


def test_limits_come_from_run_limits(monkeypatch):
    """Fails if the sheet's limits differ from the named-upstream run's, unset or set."""
    sheet = call_sheet.build_call_sheet("up", [], {}, {}, cli.run_limits())
    assert sheet["limits"] == {
        "timeout_s": cli._RUN_TIMEOUT_S,
        "return_size_limit_bytes": cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES,
        "max_calls_per_execution": 50,
        "max_result_bytes": 1000000,
    }
    monkeypatch.setenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", "4096")
    sheet = call_sheet.build_call_sheet("up", [], {}, {}, cli.run_limits())
    assert sheet["limits"]["return_size_limit_bytes"] == 4096


def test_result_shapes_match_discovered_result():
    """Fails if the sheet's result keys drift from gateway.discovered_result."""
    tool = _tool("fetch")
    sheet = call_sheet.build_call_sheet(
        "up", [tool], tool_pins.pins_of([tool]), {"fetch": True}, _limits()
    )
    shapes = _entry(sheet, "fetch")["result_shapes"]
    ok = gateway.discovered_result(
        SimpleNamespace(content=[], structured_content=None, is_error=False)
    )
    assert shapes["success"]["keys"] == ["content", "structuredContent"] == sorted(ok)
    assert shapes["server_flagged_error"]["keys"] == ["content", "isError", "structuredContent"]
    assert shapes["server_flagged_error"]["isError"] is True


def test_to_json_escapes_control_and_non_ascii():
    """Fails if any raw control or non-ASCII character of server text survives in the output."""
    description = "\x1b[31m\x07\x7f\u202e\x9b"
    tool = _tool("fetch", description=description)
    sheet = call_sheet.build_call_sheet(
        "up", [tool], tool_pins.pins_of([tool]), {"fetch": True}, _limits()
    )
    out = call_sheet.to_json(sheet)
    for raw in ("\x1b", "\x07", "\x7f", "\u202e", "\x9b"):
        assert raw not in out
    assert all(0x20 <= ord(c) <= 0x7E for c in out)
    assert _entry(json.loads(out), "fetch")["description"] == description


def test_build_is_pure(monkeypatch):
    """Fails if building a sheet loads settings or touches anything but the given tools."""

    def _refuse(*a, **k):
        raise AssertionError("load_settings called")

    monkeypatch.setattr(settings, "load_settings", _refuse)

    class _NoSession(SimpleNamespace):
        def __getattr__(self, name):
            raise AssertionError(f"session use: {name}")

    tool = _tool("fetch")
    sheet = call_sheet.build_call_sheet(
        "up", [tool], tool_pins.pins_of([tool]), {"fetch": True}, _limits()
    )
    assert _entry(sheet, "fetch")["admission"] == "admitted"
    # A tool object that is not a plain listed tool is never asked for anything else.
    probe = _NoSession(
        name="p", description=None, input_schema=SCHEMA, output_schema=None, annotations=None
    )
    sheet = call_sheet.build_call_sheet("up", [probe], {}, {"p": True}, _limits())
    assert _entry(sheet, "p")["refusal"] == "discovered_not_pinned"


@pytest.mark.parametrize(("is_error", "has_key"), [(True, True), (False, False), (None, False)])
def test_discovered_result(is_error, has_key):
    """Fails if isError is added for anything but is_error True, or dropped for True."""
    raw = SimpleNamespace(
        content=[{"type": "text", "text": "x"}], structured_content={"n": 1}, is_error=is_error
    )
    result = gateway.discovered_result(raw)
    assert result["content"] == raw.content
    assert result["structuredContent"] == raw.structured_content
    assert ("isError" in result) is has_key
    if has_key:
        assert result["isError"] is True
