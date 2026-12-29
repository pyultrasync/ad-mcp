"""ad-mcp repin-tools NAME: accept one configured upstream's whole current listing.

Hermetic: stdio spawns only ``sys.executable`` on the one stdio stub in mode serve_tools, HTTP
goes through the in-process ASGI seam (``pin_entries._default_transport``), and every path is
under tmp_path. Synthetic tools only.
"""

import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path

import httpx2
import pytest
import test_run_operation as base
from test_repin_tools import _SchemaStub
from test_setup_doc import SETUP, _external_argv

from ad_mcp import (
    cli,
    external_config,
    list_upstream_tools,
    pin_entries,
    tool_pins,
    upstream_startup,
)

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_CHANGED_SCHEMA = {
    "type": "object",
    "properties": {"n": {"type": "integer"}, "m": {"type": "string"}},
}
_SEEDED = {
    "synthetic_tool": {
        "input_schema": "a" * 64,
        "output_schema": "b" * 64,
        "annotations": "c" * 64,
    }
}


def _pin_path(tmp_path: Path, monkeypatch) -> Path:
    out = tmp_path / "out"
    out.mkdir()
    path = out / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(path))
    return path


def _stdio_entry(d: Path, tools: dict, command: str = sys.executable) -> dict:
    """A stdio serve_tools entry with no tools section and no credential."""
    d.mkdir(exist_ok=True)
    _write_tools(d, tools)
    args = ["-I", str(STUB), str(d / "pid"), "serve_tools", str(d / "tools.json")]
    return {"transport": "stdio", "command": command, "args": args}


def _write_tools(d: Path, tools: dict) -> None:
    (d / "tools.json").write_text(json.dumps(tools))


def _configure(tmp_path: Path, monkeypatch, servers: dict) -> dict:
    config_path = tmp_path / "external-server.json"
    config_path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(config_path))
    specs = external_config.load_upstreams()
    assert isinstance(specs, dict)
    return specs


def _pin_first_start(specs: dict) -> None:
    with ExitStack() as stack:
        connected = upstream_startup.open_all(specs, stack)
    assert sorted(c.name for c in connected) == sorted(specs)


def _first_sight_pins(spec, name: str, fresh: Path) -> dict:
    """The pins check_listing writes to a fresh file for the upstream's current listing."""
    with list_upstream_tools.open_spec(spec) as session:
        listed = tuple(session.list_tools())
    assert tool_pins.check_listing(name, listed, env={"AD_MCP_TOOL_PIN_PATH": str(fresh)}) == ()
    return tool_pins.read_pins(fresh, name)


def _use_http_stub(monkeypatch, schemas: dict) -> None:
    stub = _SchemaStub(schemas)
    monkeypatch.setattr(
        pin_entries, "_default_transport", lambda: httpx2.ASGITransport(app=stub.asgi)
    )


def test_named_stdio_repin_equals_first_start_pins(tmp_path, monkeypatch, capsys):
    """Fails if repin-tools NAME does not accept a stdio upstream's whole current listing as
    the same pins its first start writes."""
    path = _pin_path(tmp_path, monkeypatch)
    d = tmp_path / "delta"
    specs = _configure(
        tmp_path, monkeypatch, {"delta": _stdio_entry(d, {"probe": {"inputSchema": _SCHEMA}})}
    )
    _pin_first_start(specs)
    _write_tools(d, {"probe": {"inputSchema": _CHANGED_SCHEMA}})

    capsys.readouterr()
    cli.main(["repin-tools", "delta"])
    assert json.loads(capsys.readouterr().out) == {
        "upstream": "delta",
        "accepted": [{"tool": "probe", "reasons": ["input_schema_changed"]}],
    }
    expected = _first_sight_pins(specs["delta"], "delta", tmp_path / "fresh.json")
    assert tool_pins.read_pins(path, "delta") == expected


def test_named_http_repin_equals_first_start_pins(tmp_path, monkeypatch, capsys):
    """Fails if repin-tools NAME does not accept a Streamable HTTP upstream's whole current
    listing as the same pins its first start writes."""
    path = _pin_path(tmp_path, monkeypatch)
    specs = _configure(
        tmp_path, monkeypatch, {"gamma": {"transport": "streamable_http", "url": base._URL}}
    )
    _use_http_stub(monkeypatch, {"lookup": _SCHEMA})
    _pin_first_start(specs)
    _use_http_stub(monkeypatch, {"lookup": _CHANGED_SCHEMA})

    capsys.readouterr()
    cli.main(["repin-tools", "gamma"])
    assert json.loads(capsys.readouterr().out) == {
        "upstream": "gamma",
        "accepted": [{"tool": "lookup", "reasons": ["input_schema_changed"]}],
    }
    expected = _first_sight_pins(specs["gamma"], "gamma", tmp_path / "fresh.json")
    assert tool_pins.read_pins(path, "gamma") == expected


def test_named_repin_leaves_other_upstreams_byte_identical(tmp_path, monkeypatch, capsys):
    """Fails if repin-tools NAME changes any byte of another upstream's entries."""
    path = _pin_path(tmp_path, monkeypatch)
    tool_pins.write_pins(path, "aaa_upstream", _SEEDED)
    tool_pins.write_pins(path, "zeta_upstream", _SEEDED)
    d = tmp_path / "delta"
    specs = _configure(
        tmp_path,
        monkeypatch,
        {
            "alpha": _stdio_entry(tmp_path / "alpha", {"fetch": {"inputSchema": _SCHEMA}}),
            "delta": _stdio_entry(d, {"probe": {"inputSchema": _SCHEMA}}),
        },
    )
    _pin_first_start(specs)
    before = path.read_text()
    _write_tools(d, {"probe": {"inputSchema": _CHANGED_SCHEMA}})

    cli.main(["repin-tools", "delta"])
    after = path.read_text()

    before_doc = json.loads(before)["upstreams"]
    after_doc = json.loads(after)["upstreams"]
    for u in ("aaa_upstream", "alpha", "zeta_upstream"):
        assert json.dumps(before_doc[u], indent=2, sort_keys=True) == json.dumps(
            after_doc[u], indent=2, sort_keys=True
        )
    assert before[: before.index('"delta"')] == after[: after.index('"delta"')]
    zeta = '"zeta_upstream"'
    assert before[before.index(zeta) :] == after[after.index(zeta) :]
    assert after_doc["delta"] != before_doc["delta"]


def test_unknown_name_refused_typed_and_writes_nothing(tmp_path, monkeypatch, capsys):
    """Fails if an unknown name is not refused typed before the pin file is read or any
    upstream is listed, or if anything is written."""
    path = _pin_path(tmp_path, monkeypatch)
    tool_pins.write_pins(path, "delta", _SEEDED)
    _configure(
        tmp_path,
        monkeypatch,
        {"delta": _stdio_entry(tmp_path / "delta", {"probe": {"inputSchema": _SCHEMA}})},
    )

    def _refuse(*args, **kwargs):
        raise AssertionError("repin-tools touched the pins or an upstream for an unknown name")

    monkeypatch.setattr(list_upstream_tools, "open_spec", _refuse)
    monkeypatch.setattr(tool_pins, "read_pins", _refuse)
    before_bytes = path.read_bytes()
    before_mtime = os.stat(path).st_mtime_ns

    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(["repin-tools", "nope"])
    assert exc.value.code == 2
    assert "ad-mcp: repin-tools: repin_refused: unknown_upstream" in (
        capsys.readouterr().err.splitlines()
    )
    assert path.read_bytes() == before_bytes
    assert os.stat(path).st_mtime_ns == before_mtime

    absent = tmp_path / "out" / "absent.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(absent))
    with pytest.raises(SystemExit) as exc:
        cli.main(["repin-tools", "nope"])
    assert exc.value.code == 2
    assert "ad-mcp: repin-tools: repin_refused: unknown_upstream" in (
        capsys.readouterr().err.splitlines()
    )
    assert not absent.exists()

    with pytest.raises(upstream_startup.RepinRefused) as refused:
        upstream_startup.repin({}, "nope", path)
    assert refused.value.reason is upstream_startup.RepinRefusal.UNKNOWN_UPSTREAM


def test_named_transport_failure_writes_nothing(tmp_path, monkeypatch, capsys):
    """Fails if a transport failure is not reported typed with exit 1, or changes the pins."""
    path = _pin_path(tmp_path, monkeypatch)
    tool_pins.write_pins(path, "delta", _SEEDED)
    entry = _stdio_entry(
        tmp_path / "delta",
        {"probe": {"inputSchema": _SCHEMA}},
        command="/nonexistent/ad-mcp-repin-stub-command",
    )
    _configure(tmp_path, monkeypatch, {"delta": entry})
    before = path.read_bytes()

    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(["repin-tools", "delta"])
    assert exc.value.code == 1
    assert "ad-mcp: repin-tools: transport_failed: stdio_spawn_failed" in (
        capsys.readouterr().err.splitlines()
    )
    assert path.read_bytes() == before


def test_no_name_parses_to_none():
    """Fails if repin-tools with no name does not parse to upstream None."""
    assert cli._build_parser().parse_args(["repin-tools"]).upstream is None


def test_the_documented_named_repin_command_parses():
    """Fails if docs/SETUP.md's named repin command does not parse to repin-tools NAME."""
    args = cli._build_parser().parse_args(_external_argv(SETUP, "repin-named"))
    assert args.command == "repin-tools"
    assert args.upstream == "NAME"
