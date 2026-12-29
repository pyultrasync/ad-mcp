"""serve-stdio opens every configured upstream: typed failures, pins on first connect.

Hermetic: stdio spawns only ``sys.executable`` on the one stdio stub, and every path is
under tmp_path.
"""

import json
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

from ad_mcp import cli, external_config, mcp_server, tool_pins, upstream_session, upstream_startup

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_FAILED = "ad-mcp: serve-stdio: upstream_failed: broken: "


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)


def _configure(tmp_path: Path, monkeypatch, upstreams: dict, mode: dict) -> None:
    """Each upstream maps to its tool names; ``mode`` replaces a stub's serving mode."""
    servers = {}
    for name, tools in upstreams.items():
        d = tmp_path / "stubs" / name
        d.mkdir(parents=True)
        (d / "schemas.json").write_text(json.dumps({t: _SCHEMA for t in tools}))
        tail = mode.get(name, ["serve_schemas", str(d / "schemas.json")])
        servers[name] = {
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-I", str(STUB), str(d / "pid"), *tail],
            "tools": {t: {"read_only": True} for t in tools},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": "SYN_STARTUP_TOKEN"},
        }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("SYN_STARTUP_TOKEN", "synthetic-token")


def _good_and_broken(tmp_path: Path, monkeypatch) -> None:
    upstreams = {"good": ["fetch"], "broken": ["lookup"]}
    _configure(tmp_path, monkeypatch, upstreams, {"broken": ["exit_before_init"]})


def _assert_one_failure_line(err: str) -> None:
    failed = [ln for ln in err.splitlines() if ln.startswith(_FAILED)]
    assert len(failed) == 1
    assert failed[0][len(_FAILED) :] in {k.value for k in upstream_session.StdioFailureKind}


def _serve_argv(tmp_path: Path) -> list[str]:
    return ["serve-stdio", "--record", str(tmp_path / "r.jsonl")]


def test_not_configured_serves_as_before(tmp_path, monkeypatch, capsys):
    """Fails if an unconfigured serve-stdio changes the serve call or writes to stderr."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    calls = []
    monkeypatch.setattr(mcp_server, "serve", lambda *args: calls.append(args))
    capsys.readouterr()
    cli.main(_serve_argv(tmp_path))
    expected = (
        tmp_path / "r.jsonl",
        mcp_server.DEFAULT_ALLOWED_TOOLS,
        mcp_server.DEFAULT_LIFETIME_S,
    )
    assert calls == [expected]
    assert capsys.readouterr().err == ""


def test_invalid_config_exits_2_before_serving(tmp_path, monkeypatch, capsys):
    """Fails if an invalid config is served, or is not refused typed with exit 2."""
    entry = {"transport": "carrier_pigeon", "url": "https://bad.invalid/mcp"}
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": {"bad": entry}}))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    calls = []
    monkeypatch.setattr(mcp_server, "serve", lambda *args: calls.append(args))
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(_serve_argv(tmp_path))
    assert exc.value.code == 2
    expected = "ad-mcp: serve-stdio: invalid_config: invalid_transport: bad.transport\n"
    assert capsys.readouterr().err == expected
    assert calls == []


def test_one_failing_upstream_others_connected(tmp_path, monkeypatch, capsys):
    """Fails if one failing upstream hides another or its failure line is not typed."""
    _good_and_broken(tmp_path, monkeypatch)
    capsys.readouterr()
    with ExitStack() as stack:
        connected = upstream_startup.open_all(external_config.load_upstreams(), stack)
        assert [u.name for u in connected] == ["good"]
        assert [t.name for t in connected[0].tools] == ["fetch"]
    _assert_one_failure_line(capsys.readouterr().err)


def test_tools_pinned_on_first_connect(tmp_path, monkeypatch):
    """Fails if a connected upstream is not pinned, or a failed one is."""
    path = tmp_path / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(path))
    _good_and_broken(tmp_path, monkeypatch)
    with ExitStack() as stack:
        connected = upstream_startup.open_all(external_config.load_upstreams(), stack)
    assert tool_pins.read_pins(path, "good") == tool_pins.pins_of(connected[0].tools)
    assert tool_pins.read_pins(path, "broken") is None


def test_serve_stdio_opens_upstreams_before_serving(tmp_path, monkeypatch, capsys):
    """Fails if serve-stdio serves before opening the upstreams or does not serve once."""
    _good_and_broken(tmp_path, monkeypatch)
    pid = tmp_path / "stubs" / "good" / "pid"
    seen = []
    monkeypatch.setattr(mcp_server, "serve", lambda *args: seen.append(pid.exists()))
    capsys.readouterr()
    cli.main(_serve_argv(tmp_path))
    assert seen == [True]
    _assert_one_failure_line(capsys.readouterr().err)


_COUNT = "ad-mcp: serve-stdio: annotation_only_read_only: "


def _serve_tools_entry(d: Path, tools: dict, configured: list) -> dict:
    """A serve_tools entry; ``tools`` maps a name to whether it is annotated read-only."""
    d.mkdir()
    hint = {"annotations": {"readOnlyHint": True}}
    listed = {n: {"inputSchema": _SCHEMA, **(hint if ann else {})} for n, ann in tools.items()}
    (d / "tools.json").write_text(json.dumps(listed))
    return {
        "transport": "stdio",
        "command": sys.executable,
        "args": ["-I", str(STUB), str(d / "pid"), "serve_tools", str(d / "tools.json")],
        "tools": {n: {"read_only": True} for n in configured},
    }


def test_one_annotation_only_count_line_per_connected_upstream(tmp_path, monkeypatch, capsys):
    """Fails if a connected upstream's count line is missing, wrong, repeated or names a tool,
    or a failed upstream gets one."""
    a_tools = {"cfg_agree": True, "ann1": True, "ann2": True, "writer": False}
    broken = _serve_tools_entry(tmp_path / "broken", {"lookup": True}, ["lookup"])
    broken["args"] = [*broken["args"][:3], "exit_before_init"]
    servers = {
        "a": _serve_tools_entry(tmp_path / "a", a_tools, ["cfg_agree"]),
        "b": _serve_tools_entry(tmp_path / "b", {"cfg_only": False}, ["cfg_only"]),
        "broken": broken,
    }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    capsys.readouterr()
    with ExitStack() as stack:
        upstream_startup.open_all(external_config.load_upstreams(), stack)
    lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith(_COUNT)]
    assert lines == [_COUNT + "a: 2", _COUNT + "b: 0"]
    for tool in (*a_tools, "cfg_only"):
        assert all(tool not in ln for ln in lines)


def test_no_config_prints_no_count_line(tmp_path, monkeypatch, capsys):
    """Fails if a start with no upstream writes a count line or anything else to stderr."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    monkeypatch.setattr(mcp_server, "serve", lambda *args: None)
    capsys.readouterr()
    cli.main(_serve_argv(tmp_path))
    with ExitStack() as stack:
        assert upstream_startup.open_all({}, stack) == ()
    assert capsys.readouterr().err == ""
