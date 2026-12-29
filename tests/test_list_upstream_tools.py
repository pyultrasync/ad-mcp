"""ad-mcp list-upstream-tools: one line per tool of every configured upstream, writing nothing.

Hermetic: HTTP goes through the in-process ASGI seam (``pin_entries._default_transport``),
stdio spawns only ``sys.executable`` on the one stdio stub, and every path is under tmp_path.
"""

import json
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest
import test_run_operation as base
from test_repin_tools import _serve

from ad_mcp import (
    cli,
    discovered_admission,
    external_config,
    http_transport,
    list_upstream_tools,
    tool_pins,
    upstream_session,
    upstream_startup,
)
from ad_mcp.discovered_admission import DiscoveredRefusal

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_FIELDS = ("read_only=", "admission=", "input_schema=", "output_schema=", "annotations=")


@pytest.fixture(autouse=True)
def _no_pin_path(monkeypatch):
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)


def _write_config(tmp_path: Path, upstreams: dict, mode: dict | None = None) -> Path:
    """Each upstream maps to (schemas listed, configured {tool: read_only})."""
    servers = {}
    for name, (schemas, flags) in upstreams.items():
        d = tmp_path / "stubs" / name
        d.mkdir(parents=True)
        (d / "schemas.json").write_text(json.dumps(schemas))
        tail = (mode or {}).get(name, ["serve_schemas", str(d / "schemas.json")])
        servers[name] = {
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-I", str(STUB), str(d / "pid"), *tail],
            "tools": {t: {"read_only": ro} for t, ro in flags.items()},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": "SYN_LIST_TOKEN"},
        }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}))
    return path


@pytest.fixture
def configure(tmp_path, monkeypatch):
    def apply(upstreams: dict, mode: dict | None = None) -> Path:
        path = _write_config(tmp_path, upstreams, mode)
        monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
        monkeypatch.setenv("SYN_LIST_TOKEN", "synthetic-token")
        return path

    return apply


def _lines(capsys) -> list[str]:
    capsys.readouterr()
    cli.main(["list-upstream-tools"])
    return capsys.readouterr().out.splitlines()


def _fields(line: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in line.split()[2:])


def _by_tool(lines: list[str], upstream: str) -> dict[str, dict[str, str]]:
    return {ln.split()[1]: _fields(ln) for ln in lines if ln.split()[0] == upstream}


def _pin_path(tmp_path, monkeypatch) -> Path:
    (tmp_path / "out").mkdir()
    path = tmp_path / "out" / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(path))
    return path


def test_stdio_upstreams_listed_one_line_per_tool(configure, capsys):
    """Fails if a listed tool is missing, repeated, out of order or lacks a field."""
    configure(
        {
            "external": ({"lookup": _SCHEMA, "drifting": _SCHEMA}, {"lookup": True}),
            "second": ({"fetch": _SCHEMA}, {"fetch": True}),
        }
    )
    lines = _lines(capsys)
    expected = [["external", "drifting"], ["external", "lookup"], ["second", "fetch"]]
    assert [ln.split()[0:2] for ln in lines] == expected
    for line in lines:
        assert all(field in line for field in _FIELDS)


def test_http_upstream_listed(tmp_path, monkeypatch, capsys):
    """Fails if a Streamable HTTP upstream's tools are not listed or the command exits nonzero."""
    d = tmp_path / "http"
    d.mkdir()
    base._configure(monkeypatch, d, {"lookup": True, "other": True})
    lines = _lines(capsys)
    assert [ln.split()[0:2] for ln in lines] == [["external", "lookup"], ["external", "other"]]


@pytest.mark.parametrize("transport", ["streamable_http", "stdio"])
def test_printed_digests_equal_repin_pins(transport, tmp_path, monkeypatch, capsys):
    """Fails if a printed digest differs from the pin repin-tools stored for the same tool."""
    path = _pin_path(tmp_path, monkeypatch)
    _serve(transport, base._SCHEMAS, tmp_path / "a", monkeypatch)
    cli.main(["repin-tools"])
    capsys.readouterr()
    pins = tool_pins.read_pins(path, "external")
    shown = _by_tool(_lines(capsys), "external")
    assert set(pins) == {"lookup", "other"}
    for tool, pin in pins.items():
        assert {k: shown[tool][k] for k in pin} == pin
        assert shown[tool]["admission"] == "admitted"


def test_read_only_class_follows_override_and_decide_all(configure, capsys):
    """Fails if the printed read-only class departs from the override or from decide_all."""
    schemas = {"lookup": _SCHEMA, "writes": _SCHEMA, "unannotated": _SCHEMA}
    configure({"external": (schemas, {"lookup": True, "writes": False})})
    shown = _by_tool(_lines(capsys), "external")
    assert {t: f["read_only"] for t, f in shown.items()} == {
        "lookup": "true",
        "writes": "false",
        "unannotated": "false",
    }
    spec = external_config.load_upstreams()["external"]
    with list_upstream_tools.open_spec(spec) as session:
        listed = session.list_tools()
    decisions = discovered_admission.decide_all("external", listed, {}, spec.read_only_overrides)
    for decision in decisions:
        expected = decision.refusal is not DiscoveredRefusal.NOT_READ_ONLY
        assert shown[decision.tool]["read_only"] == ("true" if expected else "false")


def test_refused_tools_still_listed_with_reason(configure, capsys):
    """Fails if a refused tool is hidden or its line does not name its refusal."""
    configure({"external": ({"lookup": _SCHEMA, "writes": _SCHEMA}, {"lookup": True})})
    shown = _by_tool(_lines(capsys), "external")
    assert shown["lookup"]["admission"] == "discovered_pin_mismatch"
    assert shown["writes"]["admission"] == "discovered_not_read_only"


def _snapshot(root: Path, config: Path) -> dict:
    snap = {
        str(p.relative_to(root)): (None if p.is_dir() else p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
    }
    snap["<config>"] = (config.read_bytes(), config.stat().st_mtime_ns)
    return snap


def test_writes_nothing(tmp_path, monkeypatch, configure, capsys):
    """Fails if the command writes, creates or touches any pin, record or config file."""
    path = _pin_path(tmp_path, monkeypatch)
    config = configure({"external": ({"lookup": _SCHEMA}, {"lookup": True})})
    cli.main(["repin-tools"])
    capsys.readouterr()
    assert path.exists()
    out = tmp_path / "out"
    monkeypatch.setenv("AD_MCP_RECORD_PATH", str(out / "state" / "record.jsonl"))
    monkeypatch.setenv("AD_MCP_TOOL_LISTING_RECORD_PATH", str(out / "state" / "listing.jsonl"))
    before = _snapshot(out, config)
    assert _lines(capsys)
    assert _snapshot(out, config) == before


def test_one_failing_upstream_others_still_listed(configure, capsys):
    """Fails if one failing upstream hides another's tools or the failure is not typed."""
    configure(
        {
            "broken": ({}, {"lookup": True}),
            "good": ({"fetch": _SCHEMA}, {"fetch": True}),
        },
        mode={"broken": ["exit_before_init"]},
    )
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(["list-upstream-tools"])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    prefix = "ad-mcp: list-upstream-tools: transport_failed: broken: "
    failed = [ln for ln in captured.err.splitlines() if ln.startswith(prefix)]
    assert len(failed) == 1
    assert failed[0][len(prefix) :] in {k.value for k in upstream_session.StdioFailureKind}
    assert [ln.split()[0:2] for ln in captured.out.splitlines()] == [["good", "fetch"]]


def test_not_configured_exits_2(monkeypatch, capsys):
    """Fails if an unconfigured run does not exit 2 naming not_configured."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    with pytest.raises(SystemExit) as exc:
        cli.main(["list-upstream-tools"])
    assert exc.value.code == 2
    assert "not_configured" in capsys.readouterr().err


def test_pin_path_inside_repository_refused_before_listing(
    tmp_path, monkeypatch, configure, capsys
):
    """Fails if a pin path inside the repository is not refused typed before any listing."""
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(tool_pins, "_REPO_ROOT", repo)
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(repo / "pins.json"))
    configure({"external": ({"lookup": _SCHEMA}, {"lookup": True})})

    def _refuse(*args, **kwargs):
        raise AssertionError("list-upstream-tools listed an upstream despite the refusal")

    monkeypatch.setattr(list_upstream_tools, "open_spec", _refuse)
    with pytest.raises(SystemExit) as exc:
        cli.main(["list-upstream-tools"])
    assert exc.value.code == 2
    err = capsys.readouterr().err.splitlines()
    assert "ad-mcp: list-upstream-tools: tool_pin_refused: inside_repository" in err
    assert list(repo.iterdir()) == []


def test_unsafe_tool_name_is_quoted():
    """Fails if a tool name with unsafe characters is printed raw or splits the line."""
    lines = list_upstream_tools.tool_lines(
        "u", [http_transport.ListedTool("a b\n", {}, "x")], {}, {}
    )
    assert len(lines) == 1
    assert lines[0].startswith("u " + json.dumps("a b\n") + " read_only=")
    assert "\n" not in lines[0]


def test_admitted_over_long_exposed_name_refused(tmp_path, monkeypatch, configure, capsys):
    """Fails if an admitted tool whose exposed name passes 64 bytes is not refused typed."""
    _pin_path(tmp_path, monkeypatch)
    tool = "t" * 60
    configure({"external": ({tool: _SCHEMA}, {tool: True})})
    cli.main(["repin-tools"])
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(["list-upstream-tools"])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    line = f"ad-mcp: list-upstream-tools: exposed_name_refused: name_too_long: external__{tool}"
    assert line in captured.err.splitlines()
    assert _by_tool(captured.out.splitlines(), "external")[tool]["admission"] == "admitted"


def test_read_only_source_same_before_and_after_first_pin(
    tmp_path, monkeypatch, configure, capsys
):
    """Fails if the printed read-only source is wrong or changes with the first pin."""
    hint = {"annotations": {"readOnlyHint": True}}
    tools_json = tmp_path / "tools.json"
    tools_json.write_text(
        json.dumps(
            {
                "cfg_agree": {"inputSchema": _SCHEMA, **hint},
                "cfg_only": {"inputSchema": _SCHEMA},
                "ann_only": {"inputSchema": _SCHEMA, **hint},
                "writer": {"inputSchema": _SCHEMA},
            }
        )
    )
    configure(
        {"external": ({}, {"cfg_agree": True, "cfg_only": True})},
        mode={"external": ["serve_tools", str(tools_json)]},
    )
    _pin_path(tmp_path, monkeypatch)
    expected = {
        "cfg_agree": "config",
        "cfg_only": "config",
        "ann_only": "annotation",
        "writer": None,
    }
    before = _by_tool(_lines(capsys), "external")
    assert {t: f.get("read_only_source") for t, f in before.items()} == expected
    assert "read_only_source" not in before["writer"]
    assert before["writer"]["read_only"] == "false"
    with ExitStack() as stack:
        upstream_startup.open_all(external_config.load_upstreams(), stack)
    after = _by_tool(_lines(capsys), "external")
    assert {t: f.get("read_only_source") for t, f in after.items()} == expected
    assert before["ann_only"]["admission"] == "discovered_pin_mismatch"
    assert after["ann_only"]["admission"] == "admitted"
