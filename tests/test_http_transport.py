"""Hermetic: in-process ASGI stub, no socket, no subprocess, no sleeps."""

import ast
import hashlib
import inspect
import json
import socket
import subprocess
import threading
import traceback
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.server import Server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from ad_mcp import cli, http_transport
from ad_mcp.external_config import CONFIG_ENV
from ad_mcp.http_transport import (
    HttpTransportError,
    ListedTool,
    RawCallResult,
    input_schema_sha256,
    open_session,
)

_SECRET = "planted-credential-7f3a"
# The host:port form is required by the SDK's localhost DNS-rebinding check.
_URL = "http://127.0.0.1:8000/mcp"

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


def _tool(name: str, schema: dict[str, Any] | None = None) -> Tool:
    return Tool(name=name, input_schema=schema if schema is not None else _SCHEMA)


def _ok_result() -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text="ok")])


class _Stub:
    """A real SDK server behind ASGI; each request runs its own stateless app."""

    def __init__(
        self,
        pages: dict[str | None, tuple[list[Tool], str | None]],
        call_result: CallToolResult | None = None,
        fail_all: bool = False,
    ) -> None:
        self.pages = pages
        self.call_result = call_result if call_result is not None else _ok_result()
        self.fail_all = fail_all
        self.seen: list[tuple[str, str, dict[str, str], bytes]] = []
        self.list_cursors: list[str | None] = []

    async def _on_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        cursor = params.cursor if params else None
        self.list_cursors.append(cursor)
        tools, next_cursor = self.pages[cursor]
        return ListToolsResult(tools=tools, next_cursor=next_cursor)

    async def _on_call_tool(self, ctx: Any, params: Any) -> CallToolResult:
        return self.call_result

    async def asgi(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        url = scope["path"] + (
            "?" + scope["query_string"].decode() if scope["query_string"] else ""
        )
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        self.seen.append((scope["method"], url, headers, body))
        if self.fail_all:
            await send({"type": "http.response.start", "status": 500, "headers": []})
            await send({"type": "http.response.body", "body": b"stub failure"})
            return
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


class _CountingTransport(httpx2.ASGITransport):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1
        await super().aclose()


def _transport(stub: _Stub) -> _CountingTransport:
    return _CountingTransport(app=stub.asgi)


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


def _three_page_stub() -> _Stub:
    return _Stub(
        {
            None: ([_tool("a1"), _tool("a2")], "p2"),
            "p2": ([_tool("b1"), _tool("b2")], "p3"),
            "p3": ([_tool("c1"), _tool("c2")], None),
        }
    )


def test_listing_follows_cursor_across_three_pages():
    """Fails if list_tools() stops before the last page or does not pass the cursor on."""
    stub = _three_page_stub()
    with open_session(_URL, transport=_transport(stub)) as session:
        listed = session.list_tools()
    names = [t.name for t in listed]
    assert names == ["a1", "a2", "b1", "b2", "c1", "c2"]
    assert len(set(names)) == 6
    assert stub.list_cursors == [None, "p2", "p3"]


def test_listing_without_output_schema_or_annotations_is_accepted():
    """Fails if a tool listing only a name and an input schema is rejected or altered."""
    stub = _Stub({None: ([_tool("only")], None)})
    with open_session(_URL, transport=_transport(stub)) as session:
        listed = session.list_tools()
    assert listed == (ListedTool("only", _SCHEMA, input_schema_sha256(_SCHEMA)),)


def test_input_schema_hash_equal_for_reordered_schema():
    """Fails if the input schema hash depends on key insertion order."""
    first = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    second = {"required": ["n"], "properties": {"n": {"type": "integer"}}, "type": "object"}
    assert list(first) != list(second)
    assert input_schema_sha256(first) == input_schema_sha256(second)
    digests = []
    for schema in (first, second):
        stub = _Stub({None: ([_tool("t", schema)], None)})
        with open_session(_URL, transport=_transport(stub)) as session:
            digests.append(session.list_tools()[0].input_schema_sha256)
    assert digests[0] == digests[1] == input_schema_sha256(first)


def test_input_schema_hash_changes_when_schema_changes():
    """Fails if two different input schemas hash the same."""
    changed = {**_SCHEMA, "required": []}
    assert input_schema_sha256(_SCHEMA) != input_schema_sha256(changed)


def test_input_schema_hash_is_canonical_sha256():
    """Fails if the hash is not sha256 over the canonical sorted, compact JSON form."""
    schema = {"type": "object", "properties": {"név": {"type": "string"}}}
    canonical = json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert input_schema_sha256(schema) == hashlib.sha256(canonical.encode()).hexdigest()


def test_call_returns_raw_error_result_uninterpreted():
    """Fails if an is_error result is raised, dropped or altered instead of returned raw."""
    error = CallToolResult(
        content=[TextContent(type="text", text="boom")],
        structured_content={"x": 1},
        is_error=True,
    )
    stub = _Stub({None: ([_tool("t")], None)}, call_result=error)
    with open_session(_URL, transport=_transport(stub)) as session:
        result = session.call("t", {"n": 1})
    assert result == RawCallResult(
        content=[{"type": "text", "text": "boom"}], structured_content={"x": 1}, is_error=True
    )


def test_call_returns_raw_success_result():
    """Fails if a successful result is not returned as its raw content and structure."""
    success = CallToolResult(
        content=[TextContent(type="text", text="fine")], structured_content={"total": 3}
    )
    stub = _Stub({None: ([_tool("t")], None)}, call_result=success)
    with open_session(_URL, transport=_transport(stub)) as session:
        result = session.call("t", {"n": 1})
    assert result == RawCallResult(
        content=[{"type": "text", "text": "fine"}], structured_content={"total": 3}, is_error=False
    )


def test_credential_reaches_stub_only_as_authorization_header():
    """Fails if the credential is missing from, or leaks beyond, the Authorization header."""
    stub = _three_page_stub()
    with open_session(_URL, transport=_transport(stub), credential=_SECRET) as session:
        listed = session.list_tools()
        result = session.call("a1", {"n": 1})
    assert stub.seen
    for _method, url, headers, body in stub.seen:
        assert headers["authorization"] == f"Bearer {_SECRET}"
        assert _SECRET not in url
        assert _SECRET.encode() not in body
        others = [v for k, v in headers.items() if k != "authorization"]
        assert all(_SECRET not in v for v in others)
    assert _SECRET not in repr(listed)
    assert _SECRET not in repr(result)


def test_no_credential_sends_no_authorization_header():
    """Fails if an Authorization header is sent when no credential was given."""
    stub = _three_page_stub()
    with open_session(_URL, transport=_transport(stub)) as session:
        session.list_tools()
        session.call("a1", {"n": 1})
    assert stub.seen
    assert all("authorization" not in headers for _m, _u, headers, _b in stub.seen)


def _failing_stub() -> _Stub:
    return _Stub({None: ([_tool("t")], None)}, fail_all=True)


def test_credential_absent_from_exception_text_on_start_failure():
    """Fails if a start failure's exception text carries the credential."""
    stub = _failing_stub()
    with (
        pytest.raises(HttpTransportError) as caught,
        open_session(_URL, transport=_transport(stub), credential=_SECRET),
    ):
        pass
    exc = caught.value
    assert stub.seen
    assert _SECRET not in str(exc)
    assert _SECRET not in repr(exc)
    assert _SECRET not in "".join(traceback.format_exception(exc))


def test_cursor_repeated_raises_typed_error():
    """Fails if a cursor that points back to an earlier page is followed forever or allowed."""
    stub = _Stub({None: ([_tool("a")], "p2"), "p2": ([], "p2")})
    with (
        open_session(_URL, transport=_transport(stub)) as session,
        pytest.raises(HttpTransportError) as caught,
    ):
        session.list_tools()
    assert caught.value.kind == "cursor_repeated"


def test_duplicate_tool_across_pages_raises_typed_error():
    """Fails if the same tool name listed on two pages is accepted."""
    stub = _Stub({None: ([_tool("a")], "p2"), "p2": ([_tool("a")], None)})
    with (
        open_session(_URL, transport=_transport(stub)) as session,
        pytest.raises(HttpTransportError) as caught,
    ):
        session.list_tools()
    assert caught.value.kind == "duplicate_tool"


def test_close_leaves_no_thread_and_closes_transport():
    """Fails if closing a session leaves its thread running or its transport open."""
    transport = _transport(_three_page_stub())
    before = threading.enumerate()
    with open_session(_URL, transport=transport) as session:
        session.list_tools()
    assert threading.enumerate() == before
    assert transport.closed == 1


def test_start_failure_leaves_no_thread_and_closes_transport():
    """Fails if a failed start leaves its thread running or its transport open."""
    transport = _transport(_failing_stub())
    before = threading.enumerate()
    with pytest.raises(HttpTransportError), open_session(_URL, transport=transport):
        pass
    assert threading.enumerate() == before
    assert transport.closed == 1


def test_body_exception_propagates_and_cleans_up():
    """Fails if an exception in the with block is masked or skips the cleanup."""
    transport = _transport(_three_page_stub())
    before = threading.enumerate()
    with (
        pytest.raises(ValueError, match="from the body"),
        open_session(_URL, transport=transport),
    ):
        raise ValueError("from the body")
    assert threading.enumerate() == before
    assert transport.closed == 1


def _imports_http_transport(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = [module, *(f"{module}.{a.name}" for a in node.names)]
            names += [a.name for a in node.names]
        else:
            continue
        if any(n in ("http_transport", "ad_mcp.http_transport") for n in names):
            return True
    return False


def test_inert_without_configuration(monkeypatch, capsys):
    """Fails if pin-entries without a config constructs an HTTP session, if open_session gains a default transport, or if http_transport is imported outside pin_entries, upstream_session, upstream_startup, list_upstream_tools, rerun_operation's lazy upstream rerun and cli's lazy handlers."""
    transport = inspect.signature(open_session).parameters["transport"]
    assert transport.default is inspect.Parameter.empty

    monkeypatch.delenv(CONFIG_ENV, raising=False)
    opened: list[str] = []

    def _recorder(name: str):
        def record(*args: object, **kwargs: object) -> None:
            opened.append(name)
            raise AssertionError(f"{name} reached without a config")

        return record

    monkeypatch.setattr(http_transport, "open_session", _recorder("open_session"))
    monkeypatch.setattr(http_transport, "HttpSession", _recorder("HttpSession"))
    with pytest.raises(SystemExit) as caught:
        cli.main(["pin-entries"])
    assert caught.value.code == 2
    assert "not_configured" in capsys.readouterr().err
    assert opened == []

    src = Path(__file__).resolve().parents[1] / "src" / "ad_mcp"
    importers = [
        path.name
        for path in sorted(src.glob("*.py"))
        if path.name != "http_transport.py" and _imports_http_transport(ast.parse(path.read_text()))
    ]
    assert importers == [
        "cli.py",
        "list_upstream_tools.py",
        "pin_entries.py",
        "rerun_operation.py",
        "upstream_session.py",
        "upstream_startup.py",
    ]
    cli_tree = ast.parse((src / "cli.py").read_text())
    # Only top-level import statements: the lazy import inside _pin_entries is intended.
    assert not any(
        _imports_http_transport(node)
        for node in cli_tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
    )
    assert _imports_http_transport(ast.parse("from ad_mcp import http_transport"))
    assert _imports_http_transport(ast.parse("from . import http_transport"))
    assert _imports_http_transport(ast.parse("import ad_mcp.http_transport"))
