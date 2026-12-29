"""End-to-end: ``ad-mcp call-sheet`` against the stdio stub, and a run built from its sheet.

The upstream is the existing stdio stub (tests/fixtures/stdio_upstream_stub.py, mode
serve_tools). Hermetic: stdio pipes only, every path under tmp_path.
"""

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from test_e2e_serve_stdio_upstreams import BASELINE, STDIO_STUB, _tool
from test_run_operation import _argv, _exit_code, _write_op

from ad_mcp import (
    catalog,
    cli,
    external_config,
    mcp_server,
    runner,
    tool_pins,
    upstream_startup,
)
from ad_mcp.gateway import Gateway

_FETCH_DESCRIPTION = "synthetic fetch \x1b[31m red \x07 bell"
_FAILS_RESULT = {"content": [{"type": "text", "text": "boom"}], "isError": True}
_REFUSED_KEYS = {"tool", "admission", "refusal"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "AD_MCP_RETURN_SIZE_LIMIT_BYTES",
        "AD_MCP_TOOL_PIN_PATH",
        "AD_MCP_WRITES_ENABLED",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _setup(tmp_path: Path, monkeypatch) -> Path:
    """One upstream `alpha`; `unpinned` is listed only after the pins are written."""
    d = tmp_path / "stubs" / "alpha"
    d.mkdir(parents=True)
    hinted = _tool("synthetic hinted")
    tools = {
        "fetch": _tool(_FETCH_DESCRIPTION),
        "fails": _tool("synthetic fails"),
        "writer": _tool("synthetic writer"),
        "hinted": hinted,
    }
    (d / "tools.json").write_text(json.dumps(tools), encoding="utf-8")
    (d / "results.json").write_text(json.dumps({"fails": _FAILS_RESULT}), encoding="utf-8")
    args = ["-I", str(STDIO_STUB), str(d / "pid"), "serve_tools"]
    args += [str(d / "tools.json"), str(d / "results.json"), str(d / "calls.log")]
    entry = {
        "transport": "stdio",
        "command": sys.executable,
        "args": args,
        "tools": {
            "fetch": {"read_only": True},
            "fails": {"read_only": True},
            "writer": {"read_only": False},
            "unpinned": {"read_only": True},
        },
    }
    config = tmp_path / "external-server.json"
    config.write_text(json.dumps({"servers": {"alpha": entry}}), encoding="utf-8")
    monkeypatch.setenv(external_config.CONFIG_ENV, str(config))
    pin_path = tmp_path / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(pin_path))
    upstream_startup.repin(external_config.load_upstreams(), "alpha", pin_path)
    tools["unpinned"] = _tool("synthetic unpinned")
    (d / "tools.json").write_text(json.dumps(tools), encoding="utf-8")
    return pin_path


def _sheet(capsys) -> tuple[dict[str, Any], str]:
    cli.main(["call-sheet", "alpha"])
    captured = capsys.readouterr()
    assert captured.err == ""
    return json.loads(captured.out), captured.out


def _entry(sheet: dict[str, Any], name: str) -> dict[str, Any]:
    (found,) = [e for e in sheet["tools"] if e["tool"] == name]
    return found


def _operation(tmp_path: Path, sheet: dict[str, Any], tool: str) -> Path:
    code = f'def run(tools, args):\n    return tools.call("alpha/{tool}", {{"n": args["n"]}})\n'
    return _write_op(
        tmp_path,
        code,
        name=f"records.get_{tool}_result",
        summary=f"Call alpha/{tool} once.",
        docstring=f"Calls alpha/{tool} once with n and returns its result.",
        dependencies=[_entry(sheet, tool)["dependency"]],
        inputs={"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}},
        outputs={"type": "object"},
        errors=[{"type": "KeyError", "when": "args is missing n"}],
        preconditions=[f"alpha lists {tool}"],
        examples=[{"args": {"n": 5}, "expected": {}}],
    )


def test_sheet_is_one_escaped_json_document(tmp_path, monkeypatch, capsys):
    """Fails if stdout is not exactly one JSON line, or a raw control character of server text
    reaches it."""
    _setup(tmp_path, monkeypatch)
    sheet, out = _sheet(capsys)
    assert out.endswith("\n") and out.count("\n") == 1
    assert "\x1b" not in out and "\x07" not in out
    assert "\\u001b" in out
    assert _entry(sheet, "fetch")["description"] == _FETCH_DESCRIPTION
    assert [e["tool"] for e in sheet["tools"]] == sorted(e["tool"] for e in sheet["tools"])


def test_admitted_fingerprints_equal_recorded_pins(tmp_path, monkeypatch, capsys):
    """Fails if an admitted entry's fingerprint differs from its recorded pin."""
    pin_path = _setup(tmp_path, monkeypatch)
    sheet, _ = _sheet(capsys)
    pins = tool_pins.read_pins(pin_path, "alpha")
    admitted = [e for e in sheet["tools"] if e["admission"] == "admitted"]
    assert sorted(e["tool"] for e in admitted) == ["fails", "fetch"]
    for entry in admitted:
        expected = {k: v for k, v in pins[entry["tool"]].items() if k != tool_pins.DESCRIPTION}
        assert entry["fingerprint"] == expected


def test_refused_entries(tmp_path, monkeypatch, capsys):
    """Fails if a write, annotation-only or unpinned tool is not refused with only its typed
    reason."""
    _setup(tmp_path, monkeypatch)
    sheet, _ = _sheet(capsys)
    expected = {
        "writer": "discovered_write_tool",
        "hinted": "discovered_read_only_by_annotation_only",
        "unpinned": "discovered_not_pinned",
    }
    for name, reason in expected.items():
        entry = _entry(sheet, name)
        assert set(entry) == _REFUSED_KEYS
        assert entry["refusal"] == reason


def test_run_from_sheet_returns_its_result_shapes(tmp_path, monkeypatch, capsys):
    """Fails if a run whose dependency comes from the sheet returns keys other than the sheet's
    success or server-flagged-error shapes."""
    _setup(tmp_path, monkeypatch)
    sheet, _ = _sheet(capsys)
    shapes = _entry(sheet, "fetch")["result_shapes"]
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    cli.main(_argv(_operation(ok_dir, sheet, "fetch"), ok_dir / "r.jsonl", "--arg=n=5"))
    value = json.loads(capsys.readouterr().out)
    assert sorted(value) == shapes["success"]["keys"]
    err_dir = tmp_path / "err"
    err_dir.mkdir()
    cli.main(_argv(_operation(err_dir, sheet, "fails"), err_dir / "r.jsonl", "--arg=n=5"))
    value = json.loads(capsys.readouterr().out)
    assert sorted(value) == shapes["server_flagged_error"]["keys"]
    assert value["isError"] is True


@pytest.mark.parametrize("limit", [None, "4096"])
def test_sheet_limits_equal_the_run(tmp_path, monkeypatch, capsys, limit):
    """Fails if the sheet's limits differ from those the named-upstream run is given."""
    if limit is not None:
        monkeypatch.setenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", limit)
    _setup(tmp_path, monkeypatch)
    sheet, _ = _sheet(capsys)
    seen: dict[str, Any] = {}
    original = runner.run_task

    def _spy(**kwargs):
        seen.update(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(runner, "run_task", _spy)
    cli.main(_argv(_operation(tmp_path, sheet, "fetch"), tmp_path / "r.jsonl", "--arg=n=5"))
    capsys.readouterr()
    assert sheet["limits"] == {
        "timeout_s": seen["timeout_s"],
        "return_size_limit_bytes": seen["return_size_limit_bytes"],
        "max_calls_per_execution": seen["gateway"]._max_calls_per_execution,
        "max_result_bytes": seen["gateway"]._max_result_bytes,
    }
    if limit is not None:
        assert sheet["limits"]["return_size_limit_bytes"] == 4096


def test_unknown_upstream_is_refused(tmp_path, monkeypatch, capsys):
    """Fails if an unconfigured name prints a sheet or a reason other than unknown_upstream."""
    _setup(tmp_path, monkeypatch)
    assert _exit_code(["call-sheet", "nosuch"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == 'ad-mcp: call-sheet: unknown_upstream: "nosuch"\n'


def test_stdio_tool_surface_unchanged():
    """Fails if serve-stdio's unconfigured tool list changes or gains a call-sheet tool."""
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(tool_catalog, Path(tempfile.mkdtemp()) / "r.jsonl", "s", "t", "local")
    mint = mcp_server.capability_minter(
        tool_catalog, mcp_server.DEFAULT_ALLOWED_TOOLS, 10.0, time.monotonic
    )
    server = mcp_server.build_server(gateway, mint)

    async def go():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    names = [t.name for t in asyncio.run(go())]
    assert names == [t["name"] for t in json.loads(BASELINE.read_text(encoding="utf-8"))]
    assert "call-sheet" not in names and "call_sheet" not in names
