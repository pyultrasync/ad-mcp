"""Hermetic checks that an HTTP 401 from the external server gives the typed reason
``credential_rejected``, and that other error statuses keep today's reasons.

Reuses the one transport seam (``pin_entries._default_transport``) and ``_Stub``,
``_configure``, ``_write_op``, ``_argv``, ``_exit_code``, ``_events`` and ``_SECRET`` from
tests/test_run_operation.py. A subclass of the stub answers one chosen JSON-RPC method with a
fixed status and a sentinel body, and the tests check the printed line, the record and that
neither the credential nor the body reaches either.
"""

import json
import socket
from pathlib import Path
from typing import Any

import pytest
import test_run_operation as base

from ad_mcp import external_admission, record
from ad_mcp.external_config import Secret

_BODY_SENTINEL = "srv-401-body-sentinel-4e2a"
_TOKEN = f"Bearer {base._SECRET}"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch):
    attempts: list[str] = []

    def _refuse(name: str):
        def refuse(*args: Any, **kwargs: Any) -> None:
            attempts.append(name)
            raise AssertionError(f"hermetic test attempted {name}")

        return refuse

    monkeypatch.setattr(socket.socket, "connect", _refuse("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _refuse("socket.create_connection"))
    yield
    assert attempts == []


class _RejectingStub(base._Stub):
    """The base stub, answering one JSON-RPC method with ``status`` and a sentinel body."""

    def __init__(self, status: int, method: str, challenges: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.status = status
        # Each sent as one WWW-Authenticate header on the rejected response.
        self.challenges = challenges
        self.rejected: list[str] = []
        # The SDK client's default mode first probes `server/discover` and sends `initialize`
        # only if that probe fails, so the `initialize` case rejects both session-start
        # requests; otherwise `initialize` is never sent.
        self.methods = {"server/discover", "initialize"} if method == "initialize" else {method}

    async def asgi(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        rpc = json.loads(body).get("method") if body else None
        if rpc in self.methods:
            self.seen.append({k.decode().lower(): v.decode() for k, v in scope["headers"]})
            self.rejected.append(rpc)
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status,
                    "headers": [(b"content-type", b"text/plain")]
                    + [(b"www-authenticate", c.encode()) for c in self.challenges],
                }
            )
            await send({"type": "http.response.body", "body": _BODY_SENTINEL.encode()})
            return
        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await super().asgi(scope, replay, send)


def _reason() -> str:
    reason = external_admission.TransportKind.CREDENTIAL_REJECTED.value
    assert reason == "credential_rejected"
    return reason


def _assert_rejected(stub: _RejectingStub, method: str) -> None:
    if method == "initialize":
        assert "initialize" in stub.rejected
    else:
        assert method in stub.rejected


def _assert_authorized(stub: _RejectingStub) -> None:
    # Positive control: the stub received the planted credential.
    assert stub.seen
    assert all(headers["authorization"] == _TOKEN for headers in stub.seen)


def _assert_no_leak(*texts: str) -> None:
    for text in texts:
        assert external_admission.credential_in(Secret(base._SECRET), text) is False
        assert _BODY_SENTINEL not in text


def _run(monkeypatch, directory: Path, status: int, method: str):
    stub = base._configure(monkeypatch, directory, {"lookup": True}, _RejectingStub(status, method))
    record_path = directory / "record.jsonl"
    argv = base._argv(base._write_op(directory), record_path, '--arg=key="k-1"')
    assert base._exit_code(argv) == 1
    return stub, record_path


@pytest.mark.parametrize("method", ["initialize", "tools/list", "tools/call"])
def test_run_operation_401_is_credential_rejected(tmp_path, monkeypatch, capsys, method):
    """Fails if an HTTP 401 at session start, listing or call does not give the reason
    credential_rejected in the failure line and the record, or leaks the credential or the
    response body."""
    reason = _reason()
    stub, record_path = _run(monkeypatch, tmp_path, 401, method)
    captured = capsys.readouterr()
    _assert_rejected(stub, method)
    assert captured.out == ""
    events = record.read(record_path)
    if method == "tools/call":
        assert captured.err == "ad-mcp: run-operation failed: credential_rejected\n"
        assert [e["kind"] for e in events] == ["demand", "tool_call", "attempt", "result"]
        for event in events:
            if event["kind"] in ("tool_call", "attempt", "result"):
                assert event["error_type"] == reason
    else:
        assert captured.err == "ad-mcp: run-operation: transport_failed: credential_rejected\n"
        assert len(events) == 1
        (event,) = events
        assert event["kind"] == "result"
        assert event["error_type"] == reason
        assert event["detail"] == {}
    _assert_authorized(stub)
    _assert_no_leak(captured.err, captured.out, record_path.read_text())


def _snapshot(root: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("method", ["initialize", "tools/list"])
def test_pin_entries_401_is_credential_rejected(tmp_path, monkeypatch, capsys, method):
    """Fails if an HTTP 401 during pin-entries does not print credential_rejected, writes any
    file, or leaks the credential or the response body."""
    _reason()
    stub = base._configure(monkeypatch, tmp_path, {"lookup": True}, _RejectingStub(401, method))
    before = _snapshot(tmp_path)
    assert base._exit_code(["pin-entries"]) == 1
    captured = capsys.readouterr()
    _assert_rejected(stub, method)
    assert captured.out == ""
    assert captured.err == "ad-mcp: pin-entries: transport_failed: credential_rejected\n"
    assert _snapshot(tmp_path) == before
    _assert_authorized(stub)
    _assert_no_leak(captured.err, captured.out)


# method -> (expected result error_type, expected err line or None where only checked).
_NON_401: dict[str, tuple[str, str | None]] = {
    "tools/call": ("transport_http_error", "ad-mcp: run-operation failed: transport_http_error\n"),
    "initialize": ("session_open_failed", None),
    "tools/list": ("tool_listing_failed", None),
}


@pytest.mark.parametrize("method", list(_NON_401))
def test_non_401_statuses_keep_their_reasons(tmp_path, monkeypatch, capsys, method):
    """Fails if a 403 or 500 is classified as credential_rejected, changes today's reason, or
    gives a different failure line from the other."""
    error_type, expected_err = _NON_401[method]
    errs: list[str] = []
    for status in (403, 500):
        directory = tmp_path / str(status)
        directory.mkdir()
        stub, record_path = _run(monkeypatch, directory, status, method)
        captured = capsys.readouterr()
        _assert_rejected(stub, method)
        assert "credential_rejected" not in captured.err
        results = base._events(record_path, "result")
        if method == "tools/call":
            assert captured.err == expected_err
            tool_calls = base._events(record_path, "tool_call")
            assert [e["error_type"] for e in tool_calls] == [error_type]
            assert [e["error_type"] for e in results] == [error_type]
        else:
            assert len(record.read(record_path)) == 1
            assert [e["error_type"] for e in results] == [error_type]
        errs.append(captured.err)
    assert errs[0] == errs[1]
