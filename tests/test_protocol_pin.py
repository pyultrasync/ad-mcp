"""Hermetic pin of the MCP connect mode and negotiated protocol revision.

Covers ad-mcp's stdio server (``mcp_server._run_stdio`` over ``Server.run``) and its
three client sessions (``stdio_transport.StdioSession``,
``upstream_session.StdioUpstreamSession``, ``http_transport.HttpSession``). It uses no
socket, no subprocess and no env switch. An SDK bump that moves any value fails here
and must be acknowledged by editing a literal.
"""

import asyncio
import socket
import subprocess
import time
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.shared.memory import create_client_server_memory_streams

from ad_mcp import (
    catalog,
    http_transport,
    mcp_server,
    stdio_transport,
    synthetic_tools,
    upstream_session,
)
from ad_mcp.external_config import StdioCommand
from ad_mcp.gateway import Gateway

EXPECTED_CONNECT_MODE = "auto"
EXPECTED_MODERN_REVISION = "2026-07-28"
EXPECTED_HANDSHAKE_REVISION = "2025-11-25"


@pytest.fixture(autouse=True)
def _no_socket_no_subprocess(monkeypatch):
    attempts: list[str] = []

    def _refuse(name: str):
        def refuse(*args: Any, **kwargs: Any) -> None:
            attempts.append(name)
            raise AssertionError(f"hermetic test attempted {name}")

        return refuse

    monkeypatch.setattr(socket.socket, "connect", _refuse("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _refuse("socket.create_connection"))
    monkeypatch.setattr(subprocess, "Popen", _refuse("subprocess.Popen"))
    yield
    assert attempts == []


def _server(tmp_path):
    tool_catalog = catalog.build_catalog()
    return mcp_server.build_server(
        Gateway(tool_catalog, tmp_path / "server-record.jsonl", "s", "t", "local"),
        mcp_server.capability_minter(
            tool_catalog, mcp_server.DEFAULT_ALLOWED_TOOLS, 10.0, time.monotonic
        ),
    )


def _paired_stdio(monkeypatch, tmp_path):
    """A stand-in for ``stdio_client`` wired to the real ``_run_stdio`` over memory streams."""

    @asynccontextmanager
    async def paired():
        async with create_client_server_memory_streams() as (client_streams, server_streams):

            @asynccontextmanager
            async def fake_stdio_server():
                yield server_streams

            monkeypatch.setattr(mcp_server, "stdio_server", fake_stdio_server)
            async with anyio.create_task_group() as tg:
                tg.start_soon(mcp_server._run_stdio, _server(tmp_path))
                try:
                    yield client_streams
                finally:
                    tg.cancel_scope.cancel()

    def fake(params=None, errlog=None):
        return paired()

    return fake


def test_stdio_server_modern_era_revision(monkeypatch, tmp_path):
    fake = _paired_stdio(monkeypatch, tmp_path)

    async def scenario() -> None:
        async with Client(fake(), mode="auto", cache=None) as client:
            assert client.protocol_version == EXPECTED_MODERN_REVISION
            assert client.session.discover_result.supported_versions == [EXPECTED_MODERN_REVISION]
            assert client.session.initialize_result is None

    asyncio.run(scenario())


def test_stdio_server_handshake_era_revision(monkeypatch, tmp_path):
    fake = _paired_stdio(monkeypatch, tmp_path)

    async def scenario() -> None:
        async with Client(fake(), mode="legacy", cache=None) as client:
            assert client.protocol_version == EXPECTED_HANDSHAKE_REVISION
            assert client.session.initialize_result.protocol_version == EXPECTED_HANDSHAKE_REVISION

    asyncio.run(scenario())


def test_stdio_transport_session_pins_mode_and_revision(monkeypatch, tmp_path):
    monkeypatch.setattr(stdio_transport, "stdio_client", _paired_stdio(monkeypatch, tmp_path))
    tool_catalog = catalog.build_catalog()
    pins = {t: tool_catalog[t].schema_sha256 for t in mcp_server.DEFAULT_ALLOWED_TOOLS}
    with stdio_transport.open_session(pins, tmp_path / "srv.jsonl") as s:
        assert s._client.mode == EXPECTED_CONNECT_MODE
        assert s._client.protocol_version == EXPECTED_MODERN_REVISION
        args = {"customer_id": "c-001"}
        assert s.call("list_invoices", args) == synthetic_tools.call("list_invoices", args)


def test_upstream_stdio_session_pins_mode_and_revision(monkeypatch, tmp_path):
    monkeypatch.setattr(upstream_session, "stdio_client", _paired_stdio(monkeypatch, tmp_path))
    command = StdioCommand(command="unused", args=(), env=())
    with upstream_session.open_stdio_session(command, parent_env={}) as s:
        assert s._client.mode == EXPECTED_CONNECT_MODE
        assert s._client.protocol_version == EXPECTED_MODERN_REVISION
        assert {t.name for t in s.list_tools()} == {
            "list_invoices",
            "get_customer",
            *mcp_server.KEPT_TOOLS,
        }


def test_http_session_pins_mode_and_revision(tmp_path):
    async def asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        srv = _server(tmp_path)
        app = srv.streamable_http_app(json_response=True, stateless_http=True)
        async with srv.session_manager.run():
            await app(scope, receive, send)

    # The host:port form is required by the SDK's localhost DNS-rebinding check.
    url = "http://127.0.0.1:8000/mcp"
    with http_transport.open_session(url, transport=httpx2.ASGITransport(app=asgi)) as h:
        assert h._client.mode == EXPECTED_CONNECT_MODE
        assert h._client.protocol_version == EXPECTED_MODERN_REVISION
        assert len(h.list_tools()) == 2 + len(mcp_server.KEPT_TOOLS)
