"""The MCP stdio server: every tools/call goes through Gateway.call, refusals verbatim."""

import asyncio
import time

import pytest
from mcp import Client

from ad_mcp import catalog, cli, mcp_server, record, synthetic_tools
from ad_mcp.gateway import Gateway


def _kinds(path):
    return [e["kind"] for e in record.read(path)]


def _server(record_path, allowed_tools):
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    return mcp_server.build_server(gateway, mcp_server.capability_minter(tool_catalog, allowed_tools, 10.0, time.monotonic))


def _call(server, name, arguments):
    async def scenario():
        async with Client(server) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(scenario())


def test_in_memory_client_lists_calls_and_gets_gateway_refusal(tmp_path):
    """Fails if a call bypasses the gateway or a refusal is not passed through verbatim."""
    record_path = tmp_path / "record.jsonl"
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(tool_catalog, record_path, "session-1", "task-1", "local")
    server = mcp_server.build_server(
        gateway,
        mcp_server.capability_minter(tool_catalog, ("ledger/list_invoices",), 10.0, time.monotonic),
    )

    async def scenario():
        async with Client(server) as client:
            listed = await client.list_tools()
            assert {t.name for t in listed.tools} == set(synthetic_tools.TOOLS) | set(
                mcp_server.KEPT_TOOLS
            )

            ok = await client.call_tool("list_invoices", {"customer_id": "c-001"})
            assert not ok.is_error
            expected = synthetic_tools.call("list_invoices", {"customer_id": "c-001"})
            assert ok.structured_content == expected
            assert _kinds(record_path) == ["tool_call"]

            refused = await client.call_tool("get_customer", {"customer_id": "c-001"})
            assert refused.is_error is True
            assert refused.content[0].text == "tool_not_in_capability"
            assert _kinds(record_path) == ["tool_call", "refusal"]

    asyncio.run(scenario())
    assert record.read(record_path)[1]["error_type"] == "tool_not_in_capability"


def test_invalid_arguments_are_refused_by_the_gateway_not_the_sdk(tmp_path):
    """Fails if the SDK validates arguments before the gateway, or no refusal event is written."""
    record_path = tmp_path / "record.jsonl"
    server = _server(record_path, ("ledger/list_invoices",))

    result = _call(server, "list_invoices", {"customer_id": 1})

    assert result.is_error is True
    assert result.content[0].text == "invalid_args"
    assert _kinds(record_path) == ["refusal"]
    assert record.read(record_path)[0]["error_type"] == "invalid_args"


def test_tool_failure_becomes_tool_error_result(tmp_path):
    """Fails if a tool's own failure escapes the handler or is not recorded as a tool_call."""
    record_path = tmp_path / "record.jsonl"
    server = _server(record_path, ("ledger/get_customer",))

    result = _call(server, "get_customer", {"customer_id": "c-999"})

    assert result.is_error is True
    assert result.content[0].text == "tool_error: LookupError"
    events = record.read(record_path)
    assert [(e["kind"], e["outcome"]) for e in events] == [("tool_call", "error")]


def test_build_capability_states_allow_list_and_lifetime():
    """Fails if the capability's tools, deadline or effects drift from the explicit inputs."""
    cap = mcp_server.build_capability(
        catalog.build_catalog(), mcp_server.DEFAULT_ALLOWED_TOOLS, 5.0, 100.0
    )

    assert set(cap.allowed_tools) == set(mcp_server.DEFAULT_ALLOWED_TOOLS)
    assert cap.deadline == 105.0
    assert cap.allowed_effects == frozenset({"read_only"})


def test_build_capability_refuses_unknown_tool_and_non_positive_lifetime():
    """Fails if an unknown tool or a non-positive lifetime is accepted before serving."""
    tool_catalog = catalog.build_catalog()
    with pytest.raises(mcp_server.ServeConfigError):
        mcp_server.build_capability(tool_catalog, ("ledger/nope",), 5.0, 100.0)
    with pytest.raises(mcp_server.ServeConfigError):
        mcp_server.build_capability(tool_catalog, mcp_server.DEFAULT_ALLOWED_TOOLS, 0, 100.0)


def test_cli_serve_stdio_passes_defaults_to_serve(tmp_path, monkeypatch):
    """Fails if `serve-stdio` does not reach mcp_server.serve with the default allow list."""
    calls = []
    monkeypatch.setattr(mcp_server, "serve", lambda *args: calls.append(args))

    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])

    assert calls == [
        (tmp_path / "r.jsonl", mcp_server.DEFAULT_ALLOWED_TOOLS, mcp_server.DEFAULT_LIFETIME_S)
    ]


def test_cli_serve_stdio_unknown_tool_exits_two(tmp_path, capsys):
    """Fails if an unknown allowed tool does not exit 2 with a message before stdio starts."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl"), "--allow", "ledger/nope"])

    assert excinfo.value.code == 2
    assert "unknown tool" in capsys.readouterr().err
