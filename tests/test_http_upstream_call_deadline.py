"""HTTP upstream calls are bounded by the run's time left before its capability deadline.

Hermetic: in-process ASGI stub, no socket, no subprocess but the argument-check worker.
"""

import socket
import subprocess
import sys
import time
from typing import Any
from uuid import uuid4

import anyio
import httpx2
import pytest
from mcp.server import Server
from mcp.shared.exceptions import MCPError
from mcp.types import REQUEST_TIMEOUT, CallToolResult, ListToolsResult, TextContent, Tool

from ad_mcp import bounded_validation, catalog, external_admission, http_transport, record
from ad_mcp.external_admission import ExternalCallError, ExternalServer, TransportKind
from ad_mcp.external_config import Secret
from ad_mcp.gateway import Capability, Gateway
from ad_mcp.http_transport import open_session

# The host:port form is required by the SDK's localhost DNS-rebinding check.
_URL = "http://127.0.0.1:8000/mcp"
_GRACE_S = 5.0  # a test assertion margin, not a setting
_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


class _Stub:
    """A real SDK server behind ASGI; each request runs its own stateless app."""

    def __init__(self, hang: bool = False) -> None:
        self.hang = hang

    async def _on_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        return ListToolsResult(tools=[Tool(name="alpha", input_schema=_SCHEMA)])

    async def _on_call_tool(self, ctx: Any, params: Any) -> CallToolResult:
        if self.hang:
            await anyio.sleep_forever()
        return CallToolResult(
            content=[TextContent(type="text", text=params.name)],
            structured_content={"n": (params.arguments or {}).get("n")},
            is_error=False,
        )

    async def asgi(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        replayed = False

        async def receive2() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        server = Server("stub", on_list_tools=self._on_list_tools, on_call_tool=self._on_call_tool)
        app = server.streamable_http_app(json_response=True, stateless_http=True)
        async with server.session_manager.run():
            await app(scope, receive2, send)


def _transport(stub: _Stub) -> httpx2.ASGITransport:
    return httpx2.ASGITransport(app=stub.asgi)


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
    real_popen = subprocess.Popen

    def popen(args: Any, *a: Any, **k: Any) -> Any:
        if list(args) == [sys.executable, "-I", str(bounded_validation._WORKER), "--loop"]:
            return real_popen(args, *a, **k)
        attempts.append("subprocess.Popen")
        raise AssertionError("hermetic test attempted subprocess.Popen")

    monkeypatch.setattr(subprocess, "Popen", popen)
    yield
    assert attempts == []


@pytest.mark.parametrize(
    ("time_left_s", "expected"),
    [
        (None, http_transport._READ_TIMEOUT_S),
        (float("inf"), http_transport._READ_TIMEOUT_S),
        (60.0, http_transport._READ_TIMEOUT_S),
        (0.3, 0.3),
        (0.0, 0.0),
        (-1.0, 0.0),
    ],
)
def test_call_read_timeout_is_time_left_capped(time_left_s, expected):
    assert http_transport._call_read_timeout_s(time_left_s) == expected


def test_request_timeout_maps_to_timeout_kind():
    error = MCPError(code=REQUEST_TIMEOUT, message="synthetic")
    assert http_transport._call_failure_kind(error) is TransportKind.TIMEOUT


def test_gateway_call_ends_at_deadline(tmp_path):
    with open_session(_URL, transport=_transport(_Stub(hang=True))) as session:
        listed = {t.name: t for t in session.list_tools()}
        server = ExternalServer(
            listed=listed,
            read_only=frozenset({"alpha"}),
            call=session.call,
            credential=Secret("syn-secret"),
        )
        gateway = Gateway(
            catalog.build_catalog(), tmp_path / "record.jsonl", "s1", "t1", "local", external=server
        )
        try:
            cap = Capability(
                str(uuid4()),
                {
                    "external/alpha": external_admission.listed_schema_sha256(
                        listed["alpha"].input_schema
                    )
                },
                frozenset({"read_only"}),
                time.monotonic() + 0.5,
            )
            start = time.monotonic()
            with pytest.raises(ExternalCallError) as info:
                gateway.call(cap, "external/alpha", {"n": 1})
            elapsed = time.monotonic() - start
            assert info.value.kind is TransportKind.TIMEOUT
            assert elapsed < 0.5 + _GRACE_S
            assert external_admission.CALL_TIME_LEFT_S.get() is None
            calls = [e for e in record.read(tmp_path / "record.jsonl") if e["kind"] == "tool_call"]
            assert len(calls) == 1
            assert calls[0]["error_type"] == TransportKind.TIMEOUT.value
        finally:
            gateway.close()


def test_time_left_above_fixed_timeout_keeps_fixed_bound(monkeypatch):
    with open_session(_URL, transport=_transport(_Stub(hang=True))) as session:
        # Patched only after the open, so the session's start-up keeps its own bound.
        monkeypatch.setattr(http_transport, "_READ_TIMEOUT_S", 0.3)
        token = external_admission.CALL_TIME_LEFT_S.set(60.0)
        try:
            start = time.monotonic()
            with pytest.raises(ExternalCallError) as info:
                session.call("alpha", {"n": 1})
            elapsed = time.monotonic() - start
        finally:
            external_admission.CALL_TIME_LEFT_S.reset(token)
    assert info.value.kind is TransportKind.TIMEOUT
    assert 0.25 <= elapsed < 0.3 + _GRACE_S


def test_ample_time_left_passes_fixed_read_timeout(monkeypatch):
    seen: list[float | None] = []
    original = http_transport.call_tool_once

    async def spy(
        client: Any, bare_name: str, args: dict[str, Any], *, read_timeout_s: float | None = None
    ) -> Any:
        seen.append(read_timeout_s)
        return await original(client, bare_name, args, read_timeout_s=read_timeout_s)

    monkeypatch.setattr(http_transport, "call_tool_once", spy)
    with open_session(_URL, transport=_transport(_Stub())) as session:
        token = external_admission.CALL_TIME_LEFT_S.set(60.0)
        try:
            session.call("alpha", {"n": 1})
        finally:
            external_admission.CALL_TIME_LEFT_S.reset(token)
        session.call("alpha", {"n": 1})
    assert seen == [http_transport._READ_TIMEOUT_S, http_transport._READ_TIMEOUT_S]
    assert http_transport._READ_TIMEOUT_S == 30.0


def test_call_with_time_left_returns_result():
    with open_session(_URL, transport=_transport(_Stub())) as session:
        token = external_admission.CALL_TIME_LEFT_S.set(60.0)
        try:
            result = session.call("alpha", {"n": 2})
        finally:
            external_admission.CALL_TIME_LEFT_S.reset(token)
    assert result == http_transport.RawCallResult(
        [{"type": "text", "text": "alpha"}], {"n": 2}, False
    )
