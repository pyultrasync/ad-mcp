"""serve-stdio with an external-server config recomputes the served list on every tools/list.

Hermetic: stdio spawns only ``sys.executable -I`` on the one stdio stub in mode
``serve_tools_controlled``, and every path is under tmp_path. The MCP client talks to the built
server in memory through a patched ``mcp_server._run_stdio``. Pins are recorded mid-session only
through ``upstream_startup.repin``.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
from mcp import Client

from ad_mcp import cli, external_config, mcp_server, record, upstream_session, upstream_startup
from ad_mcp.exposed_names import ExposedNameReason, build_sticky_names

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
PREFIX = "ad-mcp: serve-stdio"


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in (
        "AD_MCP_TOOL_PIN_PATH",
        "AD_MCP_RECORD_PATH",
        "AD_MCP_WRITES_ENABLED",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _tool(schema=SCHEMA):
    return {"inputSchema": schema, "annotations": {"readOnlyHint": True}}


class _Upstream:
    """One stub upstream's files: its tools file, calls log and control file."""

    def __init__(self, d: Path) -> None:
        self.tools_file = d / "tools.json"
        self.calls = d / "calls.log"
        self.control = d / "control"

    def set_tools(self, tools: dict) -> None:
        self.tools_file.write_text(json.dumps(tools))

    def add(self, name: str, fields=None) -> None:
        tools = json.loads(self.tools_file.read_text())
        tools[name] = fields or _tool()
        self.set_tools(tools)

    def remove(self, name: str) -> None:
        tools = json.loads(self.tools_file.read_text())
        del tools[name]
        self.set_tools(tools)

    def called(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []


def _configure(tmp_path, monkeypatch, upstreams: dict) -> dict[str, _Upstream]:
    """Each upstream maps tool name to its listed fields; the config declares each start-up
    tool read-only. Sets the pin path."""
    servers, handles = {}, {}
    for name, tools in upstreams.items():
        d = tmp_path / "stubs" / name
        d.mkdir(parents=True)
        handles[name] = handle = _Upstream(d)
        handle.set_tools(tools)
        (d / "results.json").write_text("{}")
        servers[name] = {
            "transport": "stdio",
            "command": sys.executable,
            "args": [
                "-I",
                str(STUB),
                str(d / "pid"),
                "serve_tools_controlled",
                str(handle.tools_file),
                str(d / "results.json"),
                str(handle.calls),
                str(handle.control),
            ],
            "tools": {t: {"read_only": True} for t in tools},
        }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    return handles


async def _repin(tmp_path, name: str) -> None:
    specs = external_config.load_upstreams()
    await asyncio.to_thread(upstream_startup.repin, specs, name, tmp_path / "pins.json")


def _through_cli(tmp_path, monkeypatch, scenario):
    out = []

    async def run(server):
        async with Client(server) as client:
            out.append(await scenario(client))

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    return out[0]


async def _names(client) -> list[str]:
    """The upstream tools listed, without the server's own kept-program lookup tools."""
    tools = (await client.list_tools()).tools
    return [t.name for t in tools if t.name not in mcp_server.KEPT_TOOLS]


async def _text(client, name: str, args=None) -> tuple[bool, str]:
    result = await client.call_tool(name, args or {})
    return result.is_error is True, result.content[0].text


def _err_lines(capsys) -> list[str]:
    return capsys.readouterr().err.splitlines()


def _kinds(tmp_path) -> set[str]:
    return {e["kind"] for e in record.read(tmp_path / "r.jsonl")}


def test_added_tool_served_after_pin_recorded(tmp_path, monkeypatch):
    """Fails if a newly listed tool is served before its pin is recorded, or not after."""
    ups = _configure(tmp_path, monkeypatch, {"up": {"alpha": _tool()}})

    async def scenario(client):
        assert await _names(client) == ["up__alpha"]
        ups["up"].add("beta")
        before = await _names(client)
        await _repin(tmp_path, "up")
        after = await _names(client)
        return before, after, await _text(client, "up__beta", {"n": 3})

    before, after, (is_error, text) = _through_cli(tmp_path, monkeypatch, scenario)
    assert before == ["up__alpha"]
    assert after == ["up__alpha", "up__beta"]
    assert not is_error and text == "beta"
    assert "beta" in ups["up"].called()


def test_unpinned_tool_never_served(tmp_path, monkeypatch):
    """Fails if a tool listed at start-up but never pinned is served on any list."""
    ups = _configure(tmp_path, monkeypatch, {"up": {"alpha": _tool()}})
    asyncio.run(_repin(tmp_path, "up"))
    ups["up"].add("beta")

    async def scenario(client):
        return await _names(client), await _names(client)

    first, second = _through_cli(tmp_path, monkeypatch, scenario)
    assert first == ["up__alpha"]
    assert second == ["up__alpha"]


def test_removed_tool(tmp_path, monkeypatch):
    """Fails if a removed tool stays listed, or a call to it is not refused by its typed reason."""
    ups = _configure(tmp_path, monkeypatch, {"up": {"alpha": _tool(), "beta": _tool()}})

    async def scenario(client):
        assert await _names(client) == ["up__alpha", "up__beta"]
        ups["up"].remove("beta")
        before = await _text(client, "up__beta")
        names = await _names(client)
        return before, names, await _text(client, "up__beta")

    before, names, after = _through_cli(tmp_path, monkeypatch, scenario)
    assert before == (True, "external_tool_not_listed")
    assert names == ["up__alpha"]
    assert after == (True, "tool_not_in_capability")


def test_pin_mismatch_tool_dropped(tmp_path, monkeypatch):
    """Fails if a tool whose listing no longer matches its pin stays served."""
    ups = _configure(tmp_path, monkeypatch, {"up": {"alpha": _tool(), "beta": _tool()}})
    changed = {"type": "object", "properties": {"m": {"type": "string"}}}

    async def scenario(client):
        assert await _names(client) == ["up__alpha", "up__beta"]
        ups["up"].add("alpha", _tool(changed))
        return await _names(client), await _text(client, "up__alpha")

    names, after = _through_cli(tmp_path, monkeypatch, scenario)
    assert names == ["up__beta"]
    assert after == (True, "tool_not_in_capability")


def test_served_name_never_repointed(tmp_path, monkeypatch, capsys):
    """Fails if a served name is re-pointed at another upstream's tool after a re-pin."""
    ups = _configure(tmp_path, monkeypatch, {"x": {"y__z": _tool()}, "x__y": {"w": _tool()}})

    async def scenario(client):
        assert await _names(client) == ["x__y__w", "x__y__z"]
        ups["x__y"].add("z")
        await _repin(tmp_path, "x__y")
        return await _names(client), await _text(client, "x__y__z", {"n": 1})

    names, (is_error, text) = _through_cli(tmp_path, monkeypatch, scenario)
    assert names == ["x__y__w", "x__y__z"]
    assert not is_error and text == "y__z"
    assert ups["x"].called() == ["y__z"]
    assert "z" not in ups["x__y"].called()
    assert f'{PREFIX}: exposed_name_refused: name_collision: "x__y__z"' in _err_lines(capsys)


def test_two_new_tools_sharing_a_name_both_left_out(tmp_path, monkeypatch, capsys):
    """Fails if either of two new tools under one unserved name is served."""
    ups = _configure(tmp_path, monkeypatch, {"a": {"k": _tool()}, "a__b": {"k": _tool()}})

    async def scenario(client):
        ups["a"].add("b__c")
        ups["a__b"].add("c")
        await _repin(tmp_path, "a")
        await _repin(tmp_path, "a__b")
        capsys.readouterr()
        names = await _names(client)
        lines = _err_lines(capsys)
        return names, lines, await _text(client, "a__b__c")

    names, lines, after = _through_cli(tmp_path, monkeypatch, scenario)
    assert names == ["a__b__k", "a__k"]
    line = f'{PREFIX}: exposed_name_refused: name_collision: "a__b__c"'
    assert lines.count(line) == 1
    assert after == (True, "tool_not_in_capability")


def test_new_name_too_long_left_out(tmp_path, monkeypatch, capsys):
    """Fails if a new name over 64 bytes is served, truncated or stops the server."""
    ups = _configure(tmp_path, monkeypatch, {"s": {"k": _tool()}})
    long_tool = "t" * 62

    async def scenario(client):
        ups["s"].add(long_tool)
        await _repin(tmp_path, "s")
        capsys.readouterr()
        names = await _names(client)
        lines = _err_lines(capsys)
        return names, lines, await _text(client, "s__" + long_tool)

    names, lines, after = _through_cli(tmp_path, monkeypatch, scenario)
    assert names == ["s__k"]
    assert f'{PREFIX}: exposed_name_refused: name_too_long: "s__{long_tool}"' in lines
    assert after == (True, "tool_not_in_capability")


def test_raising_upstream_isolated(tmp_path, monkeypatch, capsys):
    """Fails if one upstream's failed listing drops another's tools or stops the server."""
    ups = _configure(tmp_path, monkeypatch, {"p": {"alpha": _tool()}, "q": {"alpha": _tool()}})

    async def scenario(client):
        assert await _names(client) == ["p__alpha", "q__alpha"]
        ups["p"].control.write_text("list_raise")
        capsys.readouterr()
        names = await _names(client)
        lines = _err_lines(capsys)
        refused = await _text(client, "p__alpha")
        ups["p"].control.write_text("")
        return names, lines, refused, await _names(client)

    names, lines, refused, again = _through_cli(tmp_path, monkeypatch, scenario)
    assert names == ["q__alpha"]
    assert f"{PREFIX}: upstream_failed: p: stdio_protocol_error" in lines
    assert refused == (True, "tool_not_in_capability")
    assert again == ["p__alpha", "q__alpha"]


def test_hanging_upstream_bounded(tmp_path, monkeypatch, capsys):
    """Fails if a hung upstream listing holds a tools/list past its session read timeout."""
    monkeypatch.setattr(upstream_session, "_READ_TIMEOUT_S", 2.0)
    ups = _configure(tmp_path, monkeypatch, {"p": {"alpha": _tool()}, "q": {"alpha": _tool()}})

    async def scenario(client):
        assert await _names(client) == ["p__alpha", "q__alpha"]
        ups["p"].control.write_text("list_hang")
        capsys.readouterr()
        started = time.monotonic()
        names = await _names(client)
        return names, time.monotonic() - started, _err_lines(capsys)

    names, elapsed, lines = _through_cli(tmp_path, monkeypatch, scenario)
    assert elapsed < upstream_session._READ_TIMEOUT_S + 5.0
    assert names == ["q__alpha"]
    assert f"{PREFIX}: upstream_failed: p: stdio_timeout" in lines


def test_list_not_blocked_by_inflight_call(tmp_path, monkeypatch):
    """Fails if a tools/list waits for a call still in flight."""
    ups = _configure(tmp_path, monkeypatch, {"up": {"alpha": _tool(), "block": _tool()}})

    async def scenario(client):
        task = asyncio.create_task(client.call_tool("up__block", {}))
        deadline = time.monotonic() + 10.0
        while "block" not in ups["up"].called():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.02)
        names = await _names(client)
        pending = not task.done()
        ups["up"].control.write_text("release")
        result = await task
        return names, pending, result.is_error

    names, pending, is_error = _through_cli(tmp_path, monkeypatch, scenario)
    assert names == ["up__alpha", "up__block"]
    assert pending
    assert not is_error


def test_relist_writes_no_pins(tmp_path, monkeypatch):
    """Fails if a tools/list writes the pin file, whatever the upstream now lists."""
    ups = _configure(tmp_path, monkeypatch, {"up": {"alpha": _tool()}})
    pins = tmp_path / "pins.json"

    async def scenario(client):
        before = pins.read_bytes()
        await _names(client)
        ups["up"].add("beta")
        await _names(client)
        ups["up"].add("alpha", _tool({"type": "object"}))
        await _names(client)
        return before, pins.read_bytes()

    before, after = _through_cli(tmp_path, monkeypatch, scenario)
    assert before == after


def test_relist_records_no_new_event_kind(tmp_path, monkeypatch):
    """Fails if relisting writes an event of a kind a call does not already write."""
    ups = _configure(tmp_path, monkeypatch, {"up": {"alpha": _tool(), "beta": _tool()}})

    async def scenario(client):
        await _names(client)
        await _text(client, "up__alpha", {"n": 1})
        ups["up"].remove("beta")
        await _text(client, "up__beta")
        await _names(client)
        await _text(client, "up__beta")
        ups["up"].add("alpha", _tool({"type": "object"}))
        await _names(client)

    _through_cli(tmp_path, monkeypatch, scenario)
    kinds = _kinds(tmp_path)
    assert kinds <= {"refusal", "tool_call"}
    assert "refusal" in kinds and "tool_call" in kinds


def test_build_sticky_names():
    """Fails if a bound name loses its owner, an unbound collision admits one side, a long name
    is kept, or refusals come out of order."""
    names, refused = build_sticky_names(
        [("x__y", "z"), ("x", "y__z"), ("s", "t" * 62), ("a", "b__c"), ("a__b", "c"), ("m", "n")],
        {"x__y__z": ("x", "y__z")},
    )
    assert names == {"x__y__z": ("x", "y__z"), "m__n": ("m", "n")}
    assert [(e.reason, e.name, e.sources) for e in refused] == [
        (ExposedNameReason.NAME_TOO_LONG, "s__" + "t" * 62, (("s", "t" * 62),)),
        (ExposedNameReason.NAME_COLLISION, "a__b__c", (("a", "b__c"), ("a__b", "c"))),
        (ExposedNameReason.NAME_COLLISION, "x__y__z", (("x", "y__z"), ("x__y", "z"))),
    ]
    # A bound name whose owner is gone leaves the newcomer out rather than re-pointing it.
    names, refused = build_sticky_names([("x__y", "z")], {"x__y__z": ("x", "y__z")})
    assert names == {}
    assert [(e.reason, e.sources) for e in refused] == [
        (ExposedNameReason.NAME_COLLISION, (("x", "y__z"), ("x__y", "z")))
    ]
    # Nothing bound and nothing shared: every pair is named.
    assert build_sticky_names([("b", "k"), ("a", "k")], {}) == (
        {"a__k": ("a", "k"), "b__k": ("b", "k")},
        (),
    )
