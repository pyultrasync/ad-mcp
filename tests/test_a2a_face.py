"""Hermetic tests for the local, default-off A2A JSON-RPC face (src/ad_mcp/a2a_face.py).

Nothing here binds a port or touches the network: requests go straight to
``handle_request``, the HTTP handler class is driven with a fake socket object, and the
server class is replaced through the ``_HTTP_SERVER`` seam. Expected method names and
error codes are parsed from the committed A2A v1.0.1 specification excerpt.
"""

from __future__ import annotations

import importlib
import io
import json
import re
import socket
import sys
import threading
from pathlib import Path

import pytest

import ad_mcp
from ad_mcp import a2a_face, cli

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests/fixtures/a2a/v1.0.1"
EXCERPT = FIX / "specification-excerpt-methods-and-errors.md"

TOKEN = "t0k"
PORT = 4321
GOOD = {"Host": f"127.0.0.1:{PORT}", "Authorization": f"Bearer {TOKEN}", "A2A-Version": "1.0"}

# Test-owned assignment of an error type to each JSON-RPC method (section 3.3.4 for the
# capabilities the card declares false; 3.3.2 UnsupportedOperationError for the rest).
EXPECTED_ERROR = {
    "CreateTaskPushNotificationConfig": "PushNotificationNotSupportedError",
    "GetTaskPushNotificationConfig": "PushNotificationNotSupportedError",
    "ListTaskPushNotificationConfigs": "PushNotificationNotSupportedError",
    "DeleteTaskPushNotificationConfig": "PushNotificationNotSupportedError",
    "SendStreamingMessage": "UnsupportedOperationError",
    "SubscribeToTask": "UnsupportedOperationError",
    "GetExtendedAgentCard": "UnsupportedOperationError",
    "SendMessage": "UnsupportedOperationError",
    "GetTask": "UnsupportedOperationError",
    "ListTasks": "UnsupportedOperationError",
    "CancelTask": "UnsupportedOperationError",
}


def _section(start: str, end: str) -> list[str]:
    lines = EXCERPT.read_text(encoding="utf-8").splitlines()
    begin = next(i for i, line in enumerate(lines) if line.startswith(start))
    stop = next(i for i, line in enumerate(lines) if i > begin and line.startswith(end))
    return lines[begin + 1 : stop]


def _table_cells(lines: list[str]) -> list[list[str]]:
    """Body rows of the markdown tables in ``lines``, header and separator rows skipped."""
    rows = []
    for line in lines:
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells[0].startswith(":") or not any(cell.startswith("`") for cell in cells):
            continue
        rows.append(cells)
    return rows


def _unquote(cell: str) -> str:
    return cell.strip("`")


def _method_table() -> list[str]:
    return [_unquote(cells[1]) for cells in _table_cells(_section("### 5.3", "### 5.4"))]


def _error_codes() -> dict[str, int]:
    codes = {
        _unquote(cells[0]): int(_unquote(cells[1]))
        for cells in _table_cells(_section("### 5.4", "**Custom Binding"))
    }
    standard = _section("### 9.5", "**A2A-Specific Error Codes")
    for cells in _table_cells(standard):
        codes[_unquote(cells[1])] = int(_unquote(cells[0]))
    return codes


def _call(verb="POST", path="/", headers=None, body=b""):
    return a2a_face.handle_request(
        verb, path, GOOD if headers is None else headers, body, token=TOKEN, port=PORT
    )


def _post(payload, headers=None, path="/"):
    return _call("POST", path, headers, json.dumps(payload).encode())


def _envelope(method, request_id=7):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {}}


def _without(name):
    return {k: v for k, v in GOOD.items() if k != name}


def _raiser(*_args, **_kwargs):
    raise AssertionError("the HTTP server must not be constructed")


def test_import_opens_no_socket_and_starts_no_thread(monkeypatch):
    """Fails if importing the face module opens a socket or starts a thread."""
    monkeypatch.delitem(sys.modules, "ad_mcp.a2a_face", raising=False)
    monkeypatch.delattr(ad_mcp, "a2a_face", raising=False)
    monkeypatch.setattr(socket.socket, "__init__", _raiser)
    monkeypatch.setattr(threading.Thread, "start", _raiser)
    before = threading.active_count()
    module = importlib.import_module("ad_mcp.a2a_face")
    assert module.SUPPORTED_VERSION == "1.0"
    assert threading.active_count() == before


def test_command_refused_while_switch_off(monkeypatch, capsys):
    """Fails if serve-a2a starts, or exits other than 2, while AD_MCP_A2A_FACE is off."""
    monkeypatch.delenv("AD_MCP_A2A_FACE", raising=False)
    monkeypatch.setattr(a2a_face, "_HTTP_SERVER", _raiser)
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve-a2a"])
    assert exc.value.code == 2
    assert "a2a_face_off" in capsys.readouterr().err


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "localhost", "::1"])
def test_non_loopback_bind_host_refused(monkeypatch, capsys, host):
    """Fails if any bind host other than 127.0.0.1 reaches server construction."""
    monkeypatch.setenv("AD_MCP_A2A_FACE", "1")
    monkeypatch.setattr(a2a_face, "_HTTP_SERVER", _raiser)
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve-a2a", "--host", host])
    assert exc.value.code == 2
    assert "bind_host_not_loopback" in capsys.readouterr().err
    with pytest.raises(a2a_face.A2AFaceRefused) as refused:
        a2a_face.serve(host, 0, enabled=True)
    assert refused.value.reason is a2a_face.A2AFaceRefusal.BIND_HOST_NOT_ALLOWED


def test_serve_prints_url_and_minted_token(monkeypatch):
    """Fails if serve does not print the URL and a fresh credential, or leaves it open."""
    made = []

    class FakeServer:
        server_address = ("127.0.0.1", 5555)

        def __init__(self, address, handler):
            self.args = (address, handler)
            self.closed = False
            made.append(self)

        def serve_forever(self):
            return None

        def server_close(self):
            self.closed = True

    monkeypatch.setattr(a2a_face, "_HTTP_SERVER", FakeServer)
    tokens = []
    for _ in range(2):
        out = io.StringIO()
        a2a_face.serve("127.0.0.1", 0, enabled=True, out=out)
        fake = made[-1]
        printed = json.loads(out.getvalue())
        assert fake.args == (("127.0.0.1", 0), a2a_face._Handler)
        assert printed["url"] == "http://127.0.0.1:5555/"
        assert printed["token"]
        assert printed["token"] == fake.a2a_token
        assert fake.closed is True
        tokens.append(printed["token"])
    assert tokens[0] != tokens[1]


@pytest.mark.parametrize("host", ["evil.example:4321", "127.0.0.1:9999", ""])
def test_non_local_host_header_refused(host):
    """Fails if a request naming a non-local Host is answered with anything but 403."""
    reply = _post(_envelope("SendMessage"), headers={**GOOD, "Host": host})
    assert reply.status == 403
    assert reply.payload == {"refusal": "host_not_local"}
    assert "error" not in reply.payload


@pytest.mark.parametrize(
    "host",
    [
        "localhost.evil.example:4321",
        "127.0.0.1.evil.example:4321",
        "localhost:4321.evil.example",
        "LOCALHOST:4321.evil.example",
    ],
)
def test_lookalike_host_header_refused(host):
    """Fails if a DNS-rebinding lookalike of a local Host is accepted."""
    reply = _post(_envelope("SendMessage"), headers={**GOOD, "Host": host})
    assert reply.status == 403
    assert reply.payload == {"refusal": "host_not_local"}
    for local in (f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"LocalHost:{PORT}"):
        assert _post(_envelope("GetTask"), headers={**GOOD, "Host": local}).status == 200


@pytest.mark.parametrize("authorization", [None, "Bearer wrong", "bearer t0k"])
def test_missing_or_wrong_credential_refused(authorization):
    """Fails if a request without the exact bearer credential is not refused with 401."""
    headers = _without("Authorization")
    if authorization is not None:
        headers["Authorization"] = authorization
    reply = _post(_envelope("SendMessage"), headers=headers)
    assert reply.status == 401
    assert reply.payload == {"refusal": "credential_missing_or_wrong"}


def test_checks_run_in_the_fixed_order():
    """Fails if Host, credential, parse and version checks run out of their fixed order."""
    codes = _error_codes()
    bad_host = {"Host": "evil.example:4321"}
    assert _call(headers=bad_host, body=b"{").status == 403
    assert _call(headers=_without("Authorization"), body=b"{").status == 401
    parse = _call(headers=_without("A2A-Version"), body=b"{")
    assert parse.payload["error"]["code"] == codes["JSONParseError"]
    version = _post(_envelope("SendMessage"), headers=_without("A2A-Version"))
    assert version.payload["error"]["code"] == codes["VersionNotSupportedError"]
    assert version.payload["error"]["code"] != codes["UnsupportedOperationError"]


@pytest.mark.parametrize("method", _method_table())
def test_every_spec_method_gets_its_typed_error(method):
    """Fails if a section 5.3 method is not answered with its assigned typed error code."""
    assert set(_method_table()) == set(EXPECTED_ERROR) == set(a2a_face.METHOD_ERRORS)
    reply = _post(_envelope(method))
    assert reply.status == 200
    assert reply.payload["id"] == 7
    assert reply.payload["error"]["code"] == _error_codes()[EXPECTED_ERROR[method]]


@pytest.mark.parametrize("version", [None, "0.3", "2.0"])
def test_unsupported_version_refused(version):
    """Fails if a request without version 1.0 is not refused with VersionNotSupportedError."""
    headers = _without("A2A-Version")
    if version is not None:
        headers["A2A-Version"] = version
    reply = _post(_envelope("GetTask"), headers=headers)
    assert reply.payload["error"]["code"] == _error_codes()["VersionNotSupportedError"]


def test_version_query_parameter_is_honoured():
    """Fails if A2A-Version given only as a query parameter is not accepted."""
    reply = _post(_envelope("GetTask"), headers=_without("A2A-Version"), path="/?A2A-Version=1.0")
    assert reply.payload["error"]["code"] == _error_codes()[EXPECTED_ERROR["GetTask"]]


def test_unknown_method_and_bad_envelopes():
    """Fails if an unknown method or a malformed envelope gets the wrong standard code."""
    codes = _error_codes()
    unknown = _post(_envelope("Nope"))
    assert unknown.payload["error"]["code"] == codes["MethodNotFoundError"]
    not_object = _call(body=b"[]")
    assert not_object.payload["error"]["code"] == codes["InvalidRequestError"]
    old = _post({**_envelope("SendMessage"), "jsonrpc": "1.0"})
    assert old.payload["error"]["code"] == codes["InvalidRequestError"]


def test_response_id_echo():
    """Fails if the response id is not the request id, or not null for an unparseable request."""
    codes = _error_codes()
    parse = _call(body=b"{")
    assert parse.payload["id"] is None
    assert parse.payload["error"]["code"] == codes["JSONParseError"]
    assert parse.payload["jsonrpc"] == "2.0"
    not_object = _call(body=b"[]")
    assert not_object.payload["id"] is None
    assert _post(_envelope("GetTask", request_id="abc")).payload["id"] == "abc"
    bad_id = _post({**_envelope("GetTask"), "id": True})
    assert bad_id.payload["id"] is None
    assert bad_id.payload["error"]["code"] == codes["InvalidRequestError"]
    assert _post({**_envelope("SendMessage", request_id=9), "jsonrpc": "1.0"}).payload["id"] == 9


def test_module_error_codes_match_committed_tables():
    """Fails if a code in ERROR_CODES differs from the committed 5.4 and 9.5 tables."""
    committed = _error_codes()
    for name, code in a2a_face.ERROR_CODES.items():
        assert committed[name] == code


def _keys(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from _keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _keys(inner)


def _assert_same_shape(served, example):
    for key in served.keys() & example.keys():
        assert type(served[key]) is type(example[key]), key
        if isinstance(served[key], dict):
            _assert_same_shape(served[key], example[key])
        elif (
            isinstance(served[key], list)
            and served[key]
            and example[key]
            and isinstance(served[key][0], dict)
        ):
            _assert_same_shape(served[key][0], example[key][0])


def test_agent_card_matches_the_spec_shape():
    """Fails if the served card uses a field not in a2a.proto or differs in shape or claims."""
    reply = _call("GET", a2a_face.CARD_PATH)
    assert reply.status == 200
    card = reply.payload
    proto_text = (FIX / "a2a.proto").read_text(encoding="utf-8")
    for key in _keys(card):
        snake = re.sub("([A-Z])", r"_\1", key).lower()
        assert re.search(rf"\b{snake} = \d+", proto_text), key
    example = json.loads((FIX / "agent-card.json").read_text(encoding="utf-8"))
    _assert_same_shape(card, example)
    assert len(card["skills"]) == 1
    assert card["capabilities"] == {
        "streaming": False,
        "pushNotifications": False,
        "extendedAgentCard": False,
    }
    assert card["supportedInterfaces"] == [
        {"url": "http://127.0.0.1:4321/", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    ]


def test_supported_version_comes_from_committed_fixtures():
    """Fails if the declared protocol version is not the Major.Minor of the committed v1.0.1 fixtures."""
    manifest = json.loads((FIX / "manifest.json").read_text(encoding="utf-8"))
    major_minor = ".".join(manifest["source"]["spec_version"].lstrip("v").split(".")[:2])
    example = json.loads((FIX / "agent-card.json").read_text(encoding="utf-8"))
    jsonrpc = [
        i["protocolVersion"]
        for i in example["supportedInterfaces"]
        if i["protocolBinding"] == "JSONRPC"
    ]
    assert jsonrpc == [major_minor]
    assert a2a_face.SUPPORTED_VERSION == major_minor
    served = _call("GET", a2a_face.CARD_PATH).payload["supportedInterfaces"]
    assert [i["protocolVersion"] for i in served] == [major_minor]


@pytest.mark.parametrize("verb, path", [("GET", "/"), ("POST", a2a_face.CARD_PATH)])
def test_other_routes_are_not_found(verb, path):
    """Fails if a route other than GET card or POST / is answered with anything but 404."""
    reply = _call(verb, path, body=b"{}")
    assert reply.status == 404
    assert reply.payload == {"refusal": "not_found"}


class _FakeRequest:
    def __init__(self, raw: bytes):
        self.raw = raw
        self.written = io.BytesIO()

    def makefile(self, mode, *_args, **_kwargs):
        return io.BytesIO(self.raw) if "r" in mode else self.written

    def sendall(self, data):
        self.written.write(data)


class _FakeServer:
    a2a_token = TOKEN
    server_address = ("127.0.0.1", PORT)


@pytest.mark.parametrize(
    "length, body, status, refusal",
    [
        (b"2", b"{}", b"401", b"credential_missing_or_wrong"),
        (b"2000000", b"", b"413", b"body_too_large"),
    ],
)
def test_handler_class_routes_through_handle_request(length, body, status, refusal):
    """Fails if the HTTP handler does not route through handle_request or caps the body."""
    raw = b"POST / HTTP/1.1\r\nHost: 127.0.0.1:4321\r\nContent-Length: " + length
    request = _FakeRequest(raw + b"\r\n\r\n" + body)
    a2a_face._Handler(request, ("127.0.0.1", 1), _FakeServer())
    output = request.written.getvalue()
    assert output.startswith((b"HTTP/1.0 " + status, b"HTTP/1.1 " + status))
    assert refusal in output
