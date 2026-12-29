"""Hermetic checks of ``transport_unexpected_content_type``: a tool call answered with a success
status and a disallowed content type. The other failures checked here keep their reasons.
"""

import json
from pathlib import Path
from typing import Any

import pytest
import test_run_operation as base
from test_external_credential_rejected import _no_socket  # noqa: F401

from ad_mcp import external_admission

_KIND = "transport_unexpected_content_type"
_BODY_SENTINEL = "ctype-body-sentinel-9b3d"
_RPC_INVALID_REQUEST = b"RPC_INVALID_REQUEST"


class _ContentTypeStub(base._Stub):
    """The base stub, answering ``tools/call`` with a fixed status, content type and body."""

    def __init__(self, status: int, content_type: bytes, body: bytes | None = None) -> None:
        super().__init__()
        self.status = status
        self.content_type = content_type
        self.body = body
        self.answered: list[str] = []

    async def asgi(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        request = json.loads(body) if body else {}
        if request.get("method") == "tools/call":
            self.answered.append(request["method"])
            reply = _BODY_SENTINEL.encode() if self.body is None else self.body
            if reply == _RPC_INVALID_REQUEST:
                error = {"code": -32600, "message": _BODY_SENTINEL}
                envelope = {"jsonrpc": "2.0", "id": request["id"], "error": error}
                reply = json.dumps(envelope).encode()
            headers = [(b"content-type", self.content_type)]
            await send({"type": "http.response.start", "status": self.status, "headers": headers})
            await send({"type": "http.response.body", "body": reply})
            return
        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await super().asgi(scope, replay, send)


def _run(monkeypatch, directory: Path, stub: _ContentTypeStub) -> Path:
    base._configure(monkeypatch, directory, {"lookup": True}, stub)
    record_path = directory / "record.jsonl"
    argv = base._argv(base._write_op(directory), record_path, '--arg=key="k-1"')
    assert base._exit_code(argv) == 1
    return record_path


def _assert_reason(record_path: Path, reason: str) -> None:
    for kind in ("tool_call", "result"):
        assert [e["error_type"] for e in base._events(record_path, kind)] == [reason]


def test_kind_value():
    """Fails if the kind's value, or the message of an error carrying it, changes."""
    kind = external_admission.TransportKind.UNEXPECTED_CONTENT_TYPE
    assert kind.value == _KIND
    assert str(external_admission.ExternalCallError(kind)) == _KIND


@pytest.mark.parametrize(
    "content_type", [b"text/html", b"text/html; charset=utf-8", b"text/plain"]
)
@pytest.mark.parametrize("status", [200, 201])
def test_success_status_disallowed_type_is_typed(
    tmp_path, monkeypatch, capsys, status, content_type
):
    """Fails if a success status with a disallowed content type does not end as the new kind,
    or if the response body reaches the failure line or the record."""
    stub = _ContentTypeStub(status, content_type)
    record_path = _run(monkeypatch, tmp_path, stub)
    captured = capsys.readouterr()
    assert stub.answered == ["tools/call"]
    assert captured.err == f"ad-mcp: run-operation failed: {_KIND}\n"
    assert captured.out == ""
    _assert_reason(record_path, _KIND)
    assert _BODY_SENTINEL not in captured.err
    assert _BODY_SENTINEL not in record_path.read_text()


@pytest.mark.parametrize("status", [500, 502])
def test_error_status_disallowed_type_keeps_reason(tmp_path, monkeypatch, capsys, status):
    """Fails if an error status with a disallowed content type gets the new kind."""
    record_path = _run(monkeypatch, tmp_path, _ContentTypeStub(status, b"text/html"))
    err = capsys.readouterr().err
    assert err == "ad-mcp: run-operation failed: transport_http_error\n"
    assert _KIND not in err
    _assert_reason(record_path, "transport_http_error")


def test_allowed_type_with_parameter_not_reclassified(tmp_path, monkeypatch):
    """Fails if application/json with a charset parameter and a non-JSON body is reclassified."""
    stub = _ContentTypeStub(200, b"application/json; charset=utf-8")
    record_path = _run(monkeypatch, tmp_path, stub)
    _assert_reason(record_path, "transport_unparseable_response")


def test_server_invalid_request_error_not_reclassified(tmp_path, monkeypatch, capsys):
    """Fails if a server's own -32600 at 200 application/json is given the new kind."""
    stub = _ContentTypeStub(200, b"application/json", _RPC_INVALID_REQUEST)
    record_path = _run(monkeypatch, tmp_path, stub)
    assert _KIND not in capsys.readouterr().err
    _assert_reason(record_path, "transport_unknown")
