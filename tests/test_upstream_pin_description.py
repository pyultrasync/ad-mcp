"""Tool pins cover each tool's description: a changed or unpinned description is withheld.

Hermetic: the only subprocess is ``sys.executable -I`` on the one stdio stub in mode
``serve_tools``, every path is under tmp_path, and serve-stdio's client is in memory.
"""

import dataclasses
import json
import sys
from pathlib import Path

import pytest
import test_run_operation as base
from mcp import Client

from ad_mcp import cli, external_config, http_transport, mcp_server, settings, tool_pins
from ad_mcp.discovered_admission import DiscoveredRefusal, decide_all
from ad_mcp.tool_pins import ChangeReason, PinChange, PinRefusal, PinStoreError

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
_SCHEMA = {"type": "object", "properties": {}}
_KEYS = {"input_schema", "output_schema", "annotations", "description"}


def _tool(name, description, schema=_SCHEMA):
    return http_transport.ListedTool(
        name, schema, "unused", description=description, annotations={"readOnlyHint": True}
    )


def _refusals(tools, recorded):
    return {d.tool: d.refusal for d in decide_all("external", tools, recorded, {})}


def _write_file(tmp_path, tools):
    path = tmp_path / "out" / "pins.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"format_version": 1, "upstreams": {"external": tools}}))
    return path


def test_pin_entry_records_description_and_round_trips(tmp_path):
    pins = tool_pins.pins_of([_tool("a", "synthetic a"), _tool("b", None)])
    assert all(set(entry) == _KEYS for entry in pins.values())
    path = tmp_path / "out" / "pins.json"
    path.parent.mkdir()
    tool_pins.write_pins(path, "external", pins, repo_root=tmp_path / "repo")
    assert tool_pins.read_pins(path, "external", repo_root=tmp_path / "repo") == pins


def test_reason_is_distinct():
    assert ChangeReason.DESCRIPTION_CHANGED.value == "description_changed"
    assert ChangeReason.DESCRIPTION_CHANGED not in {
        ChangeReason.INPUT_SCHEMA_CHANGED,
        ChangeReason.OUTPUT_SCHEMA_CHANGED,
        ChangeReason.ANNOTATIONS_CHANGED,
    }
    assert DiscoveredRefusal.DESCRIPTION_CHANGED is not DiscoveredRefusal.PIN_MISMATCH


def test_only_description_changed():
    a_v1, a_v2, b = _tool("a", "synthetic a v1"), _tool("a", "synthetic a v2"), _tool("b", "b")
    pinned = tool_pins.pins_of([a_v1, b])
    assert tool_pins.diff(pinned, [a_v2, b]) == (
        PinChange("a", (ChangeReason.DESCRIPTION_CHANGED,)),
    )
    assert _refusals([a_v2, b], pinned) == {"a": DiscoveredRefusal.DESCRIPTION_CHANGED, "b": None}


def test_legacy_entry_reads_and_counts_as_changed(tmp_path):
    t = _tool("t", "synthetic t")
    legacy = {"t": tool_pins.fingerprint(t)}  # the three keys pinned before descriptions
    path = _write_file(tmp_path, legacy)
    recorded = tool_pins.read_pins(path, "external", repo_root=tmp_path / "repo")
    assert recorded == legacy
    assert tool_pins.diff(recorded, [t]) == (PinChange("t", (ChangeReason.DESCRIPTION_CHANGED,)),)
    assert _refusals([t], recorded) == {"t": DiscoveredRefusal.DESCRIPTION_CHANGED}
    changed = _tool("t", "synthetic t", schema={"type": "object", "properties": {"x": {}}})
    assert _refusals([changed], recorded) == {"t": DiscoveredRefusal.PIN_MISMATCH}
    (change,) = tool_pins.diff(recorded, [changed])
    assert change.reasons == (ChangeReason.INPUT_SCHEMA_CHANGED, ChangeReason.DESCRIPTION_CHANGED)


def test_pinned_without_description_is_changed_even_if_none_upstream():
    t = _tool("t", None)
    unpinned = {"t": tool_pins.fingerprint(t)}
    assert _refusals([t], unpinned) == {"t": DiscoveredRefusal.DESCRIPTION_CHANGED}
    assert _refusals([t], tool_pins.pins_of([t])) == {"t": None}


def test_bad_description_value_is_malformed(tmp_path):
    t = _tool("t", "synthetic t")
    path = _write_file(tmp_path, {"t": {**tool_pins.fingerprint(t), "description": 3}})
    with pytest.raises(PinStoreError) as caught:
        tool_pins.read_pins(path, "external", repo_root=tmp_path / "repo")
    assert caught.value.reason is PinRefusal.MALFORMED


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in (
        "AD_MCP_TOOL_PIN_PATH",
        "AD_MCP_RECORD_PATH",
        "AD_MCP_WRITES_ENABLED",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _listed(other_description="synthetic other v1"):
    return {
        "lookup": {
            "inputSchema": base._KEY_SCHEMA,
            "description": "synthetic lookup",
            "annotations": {"readOnlyHint": True},
        },
        "other": {
            "inputSchema": {"type": "object", "properties": {}},
            "description": other_description,
            "annotations": {"readOnlyHint": True},
        },
    }


def _configure(tmp_path, monkeypatch):
    tools_json = tmp_path / "tools.json"
    tools_json.write_text(json.dumps(_listed()))
    (results_json := tmp_path / "results.json").write_text("{}")
    args = ["-I", str(STUB), str(tmp_path / "pid"), "serve_tools", str(tools_json)]
    args += [str(results_json), str(tmp_path / "calls.log")]
    server = {
        "transport": "stdio",
        "command": sys.executable,
        "args": args,
        "tools": {"lookup": {"read_only": True}, "other": {"read_only": True}},
        "error_marker": "SYNTHETIC_ERROR",
        "credential": {"env": base._SECRET_ENV},
    }
    config_path = tmp_path / "external-server.json"
    config_path.write_text(json.dumps({"servers": {"external": server}}))
    monkeypatch.setenv(base._SECRET_ENV, base._SECRET)
    monkeypatch.setenv(external_config.CONFIG_ENV, str(config_path))
    (tmp_path / "out").mkdir()
    pins = tmp_path / "out" / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(pins))
    return tools_json, pins


def _served(tmp_path, monkeypatch):
    out = []

    async def run(server):
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            out.append([t.name for t in tools if t.name not in mcp_server.KEPT_TOOLS])

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    return out[0]


def _admissions(capsys):
    capsys.readouterr()
    cli.main(["list-upstream-tools"])
    lines = capsys.readouterr().out.splitlines()
    return {name: next(ln for ln in lines if f" {name} " in ln) for name in ("lookup", "other")}


def _repin(capsys):
    capsys.readouterr()
    cli.main(["repin-tools"])
    return json.loads(capsys.readouterr().out)


def _entries(pins):
    return json.loads(pins.read_text())["upstreams"]["external"]


def test_description_change_withheld_reported_and_repinned(tmp_path, monkeypatch, capsys):
    tools_json, pins = _configure(tmp_path, monkeypatch)
    assert _served(tmp_path, monkeypatch) == ["external__lookup", "external__other"]
    assert all("description" in entry for entry in _entries(pins).values())
    tools_json.write_text(json.dumps(_listed("synthetic other v2")))
    assert _served(tmp_path, monkeypatch) == ["external__lookup"]
    lines = _admissions(capsys)
    assert "admission=discovered_description_changed" in lines["other"]
    assert "admission=admitted" in lines["lookup"]

    (d := tmp_path / "op").mkdir()
    op = base._write_op(d, code=base._LOOKUP_CODE)
    capsys.readouterr()
    try:  # its pin and admission checks report only; the run itself may end either way
        cli.main(base._argv(op, tmp_path / "op-record.jsonl", '--arg=key="k-1"'))
    except SystemExit:
        pass
    err = capsys.readouterr().err
    prefix = "ad-mcp: run-operation: "
    assert prefix + "tool_pin_changed: other: description_changed" in err.splitlines()
    refused = "discovered_tool_refused: other: discovered_description_changed"
    assert prefix + refused in err.splitlines()
    assert "tool_pin_refused" not in err

    assert _repin(capsys) == {
        "upstream": "external",
        "accepted": [{"tool": "other", "reasons": ["description_changed"]}],
    }
    assert _served(tmp_path, monkeypatch) == ["external__lookup", "external__other"]


def test_legacy_pin_file_withheld_until_repin(tmp_path, monkeypatch, capsys):
    _, pins = _configure(tmp_path, monkeypatch)
    _served(tmp_path, monkeypatch)
    document = json.loads(pins.read_text())
    for entry in document["upstreams"]["external"].values():
        del entry["description"]
    pins.write_text(json.dumps(document))
    capsys.readouterr()
    assert _served(tmp_path, monkeypatch) == []
    assert "tool_pin_refused" not in capsys.readouterr().err
    lines = _admissions(capsys)
    assert all("admission=discovered_description_changed" in ln for ln in lines.values())
    assert _repin(capsys)["accepted"] == [
        {"tool": "lookup", "reasons": ["description_changed"]},
        {"tool": "other", "reasons": ["description_changed"]},
    ]
    assert all("description" in entry for entry in _entries(pins).values())
    assert _served(tmp_path, monkeypatch) == ["external__lookup", "external__other"]


def test_no_new_setting():
    assert not [f.name for f in dataclasses.fields(settings.Settings) if "description" in f.name]
