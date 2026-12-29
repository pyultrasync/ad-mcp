"""serve-stdio with an external-server config: lists only admitted upstream tools named
``<server>__<tool>`` and forwards every call through ``Gateway.call``.

Hermetic: stdio spawns only ``sys.executable -I`` on the one stdio stub in mode
``serve_tools``, and every path is under tmp_path. The MCP client talks to the built server
in memory through a patched ``mcp_server._run_stdio``.
"""

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

import pytest
from mcp import Client

from ad_mcp import catalog, cli, external_config, mcp_server, record, synthetic_tools
from ad_mcp.gateway import Gateway

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
BASELINE = Path(__file__).parent / "fixtures" / "serve_stdio_no_config_tools.json"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
OUTPUT = {"type": "object", "properties": {"n": {"type": "integer"}}}


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in (
        "AD_MCP_TOOL_PIN_PATH",
        "AD_MCP_RECORD_PATH",
        "AD_MCP_WRITES_ENABLED",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _tool(description="a synthetic tool", annotations=None, output=OUTPUT, schema=SCHEMA):
    fields = {"inputSchema": schema, "description": description}
    if output is not None:
        fields["outputSchema"] = output
    if annotations is not None:
        fields["annotations"] = annotations
    return fields


def _configure(tmp_path, monkeypatch, upstreams, read_only=None, results=None):
    """Each upstream maps tool name to its listed fields; returns each upstream's calls log."""
    read_only = read_only or {}
    results = results or {}
    servers, logs = {}, {}
    for name, tools in upstreams.items():
        d = tmp_path / "stubs" / name
        d.mkdir(parents=True)
        (d / "tools.json").write_text(json.dumps(tools))
        (d / "results.json").write_text(json.dumps(results.get(name, {})))
        logs[name] = d / "calls.log"
        servers[name] = {
            "transport": "stdio",
            "command": sys.executable,
            "args": [
                "-I",
                str(STUB),
                str(d / "pid"),
                "serve_tools",
                str(d / "tools.json"),
                str(d / "results.json"),
                str(logs[name]),
            ],
            "tools": {t: {"read_only": read_only.get(name, {}).get(t, True)} for t in tools},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": "SYN_SERVE_TOKEN"},
        }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("SYN_SERVE_TOKEN", "synthetic-serve-token")
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    return logs


def _through_cli(tmp_path, monkeypatch, scenario):
    out = []

    async def run(server):
        async with Client(server) as client:
            out.append(await scenario(client))

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    return out


def _events(tmp_path):
    return record.read(tmp_path / "r.jsonl")


def _listed_names(tmp_path, monkeypatch):
    async def scenario(client):
        return [t.name for t in (await client.list_tools()).tools]

    return _through_cli(tmp_path, monkeypatch, scenario)[0]


def _aborts(tmp_path, monkeypatch, capsys):
    ran = []

    async def run(server):
        ran.append(server)

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    assert ran == []
    return exc.value.code, capsys.readouterr().err.splitlines()


def test_no_config_tools_list_equals_baseline():
    """Fails if the unconfigured tools/list differs from the one captured before this change."""
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(tool_catalog, Path(tempfile.mkdtemp()) / "r.jsonl", "s", "t", "local")
    mint = mcp_server.capability_minter(
        tool_catalog, mcp_server.DEFAULT_ALLOWED_TOOLS, 10.0, time.monotonic
    )
    server = mcp_server.build_server(gateway, mint)

    async def go():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    listed = [
        t.model_dump(by_alias=True, exclude_none=True, mode="json") for t in asyncio.run(go())
    ]
    assert listed == json.loads(BASELINE.read_text(encoding="utf-8"))


def _alpha_beta():
    return {
        "alpha": {
            "fetch": _tool(annotations={"readOnlyHint": True, "openWorldHint": False}),
            "flagged": _tool(output=None),
            "writer": _tool(),
            "bad": _tool(schema={"type": "object", "properties": {"n": {"type": 12}}}),
        },
        "beta": {"lookup": _tool()},
    }


def test_lists_only_admitted_tools_as_server__tool(tmp_path, monkeypatch):
    """Fails if a write tool (writes off) or an unusable schema is listed, or a synthetic tool is."""
    _configure(tmp_path, monkeypatch, _alpha_beta(), read_only={"alpha": {"writer": False}})
    names = _listed_names(tmp_path, monkeypatch)
    assert names == ["alpha__fetch", "alpha__flagged", "beta__lookup", *mcp_server.KEPT_TOOLS]
    assert set(names).isdisjoint(synthetic_tools.TOOLS)


def test_listed_metadata_equals_upstream(tmp_path, monkeypatch):
    """Fails if description, schemas or annotations are not passed through unchanged."""
    upstreams = _alpha_beta()
    _configure(tmp_path, monkeypatch, upstreams, read_only={"alpha": {"writer": False}})

    async def scenario(client):
        return {t.name: t for t in (await client.list_tools()).tools}

    (listed,) = _through_cli(tmp_path, monkeypatch, scenario)
    fetch = listed["alpha__fetch"]
    stub = upstreams["alpha"]["fetch"]
    assert fetch.description == stub["description"]
    assert fetch.input_schema == stub["inputSchema"]
    assert fetch.output_schema == stub["outputSchema"]
    annotations = fetch.annotations.model_dump(by_alias=True, exclude_none=True, mode="json")
    assert annotations == {"readOnlyHint": True, "openWorldHint": False}


def test_name_collision_aborts_startup(tmp_path, monkeypatch, capsys):
    """Fails if two pairs with one exposed name are served, or the abort is not typed."""
    _configure(tmp_path, monkeypatch, {"a": {"b__c": _tool()}, "a__b": {"c": _tool()}})
    code, lines = _aborts(tmp_path, monkeypatch, capsys)
    assert code == 2
    assert 'ad-mcp: serve-stdio: exposed_name_refused: name_collision: "a__b__c"' in lines


def test_too_long_name_aborts_startup(tmp_path, monkeypatch, capsys):
    """Fails if an exposed name over 64 bytes is served or truncated."""
    _configure(tmp_path, monkeypatch, {"s": {"t" * 62: _tool()}})
    code, lines = _aborts(tmp_path, monkeypatch, capsys)
    assert code == 2
    expected = 'ad-mcp: serve-stdio: exposed_name_refused: name_too_long: "s__' + "t" * 62 + '"'
    assert expected in lines


def test_call_reaches_upstream_with_args(tmp_path, monkeypatch):
    """Fails if a call does not reach the upstream through the gateway with its arguments."""
    logs = _configure(tmp_path, monkeypatch, {"alpha": {"fetch": _tool()}})

    async def scenario(client):
        return await client.call_tool("alpha__fetch", {"n": 424242})

    (result,) = _through_cli(tmp_path, monkeypatch, scenario)
    assert not result.is_error
    assert result.structured_content == {"n": 424242}
    assert result.content[0].text == "fetch"
    assert logs["alpha"].read_text() == "fetch\n"
    calls = [e for e in _events(tmp_path) if e["kind"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["tool"] == "alpha/fetch"
    assert calls[0]["outcome"] == "ok"
    assert "424242" not in (tmp_path / "r.jsonl").read_text()


def test_is_error_passthrough(tmp_path, monkeypatch):
    """Fails if a server-flagged error is not passed through and recorded as one error call."""
    flagged = {"content": [{"type": "text", "text": "synthetic failure 31337"}], "isError": True}
    _configure(
        tmp_path,
        monkeypatch,
        {"alpha": {"flagged": _tool(output=None)}},
        results={"alpha": {"flagged": flagged}},
    )

    async def scenario(client):
        return await client.call_tool("alpha__flagged", {})

    (result,) = _through_cli(tmp_path, monkeypatch, scenario)
    assert result.is_error is True
    assert result.content[0].text == "synthetic failure 31337"
    calls = [e for e in _events(tmp_path) if e["kind"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["outcome"] == "error"
    assert calls[0]["error_type"] == "server_flagged_error"
    # The phrase, not the digits: a random execution id in the record can contain "31337".
    assert "synthetic failure" not in (tmp_path / "r.jsonl").read_text()


def test_unknown_and_unadmitted_names_refused(tmp_path, monkeypatch):
    """Fails if a name outside the exposed mapping reaches any tool."""
    logs = _configure(
        tmp_path,
        monkeypatch,
        {"alpha": {"fetch": _tool(), "writer": _tool()}},
        read_only={"alpha": {"writer": False}},
    )
    names = ["alpha__writer", "nope__x", "alpha/fetch", "list_invoices"]

    async def scenario(client):
        return [await client.call_tool(n, {}) for n in names]

    (results,) = _through_cli(tmp_path, monkeypatch, scenario)
    for result in results:
        assert result.is_error is True
        assert result.content[0].text == "tool_not_in_capability"
    events = _events(tmp_path)
    assert [e["kind"] for e in events] == ["refusal"] * len(names)
    assert all(e["error_type"] == "tool_not_in_capability" for e in events)
    assert not logs["alpha"].exists()


def test_write_tool_forwarded_when_writes_on_then_refused_off(tmp_path, monkeypatch):
    """Fails if a write is not forwarded and recorded while writes are on, or still is once off."""
    logs = _configure(
        tmp_path, monkeypatch, {"alpha": {"writer": _tool()}}, read_only={"alpha": {"writer": False}}
    )
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")

    async def scenario(client):
        names = [t.name for t in (await client.list_tools()).tools]
        first = await client.call_tool("alpha__writer", {"n": 1})
        kinds_on = [e["kind"] for e in _events(tmp_path)]
        monkeypatch.delenv("AD_MCP_WRITES_ENABLED")
        second = await client.call_tool("alpha__writer", {"n": 2})
        return names, first, kinds_on, second

    ((names, first, kinds_on, second),) = _through_cli(tmp_path, monkeypatch, scenario)
    assert names == ["alpha__writer", *mcp_server.KEPT_TOOLS]
    assert not first.is_error
    assert kinds_on == ["upstream_write_forwarded", "tool_call"]
    assert second.is_error is True
    assert second.content[0].text == "discovered_not_read_only"
    new = _events(tmp_path)[len(kinds_on) :]
    assert [(e["kind"], e["error_type"]) for e in new] == [
        ("refusal", "discovered_not_read_only")
    ]
    assert logs["alpha"].read_text() == "writer\n"


def test_upstream_named_like_synthetic_server_exits_2(tmp_path, monkeypatch, capsys):
    """Fails if an upstream named like a synthetic server is served."""
    _configure(tmp_path, monkeypatch, {"ledger": {"fetch": _tool()}})
    code, lines = _aborts(tmp_path, monkeypatch, capsys)
    assert code == 2
    assert any("discovered upstream name collides with another server" in ln for ln in lines)
