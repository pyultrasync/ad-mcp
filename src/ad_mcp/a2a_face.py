"""A local, default-off A2A JSON-RPC face that refuses every operation and runs nothing.

``ad-mcp serve-a2a`` starts it only while ``AD_MCP_A2A_FACE`` is on, and only on
``127.0.0.1``. Each request must name a local Host and carry the credential minted at
start; it is then answered with the agent card or with a typed JSON-RPC error. No tool,
gateway, executor or execution record is reached from here unless a2a_tasks.TaskService is
passed (ad-mcp serve-a2a --record): then SendMessage and GetTask go to it, and every other
method is refused as before.

Importing this module has no side effects: nothing binds, no thread starts and no socket
opens until :func:`serve` is called.
"""

from __future__ import annotations

import hmac
import http.server
import json
import secrets
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import TextIO
from urllib.parse import parse_qs, urlsplit

from ad_mcp import a2a_tasks

SUPPORTED_VERSION = "1.0"
ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1"})

CARD_PATH = "/.well-known/agent-card.json"
RPC_PATH = "/"
_MAX_BODY_BYTES = 1_048_576

# Sections 5.4 and 9.5 of
# tests/fixtures/a2a/v1.0.1/specification-excerpt-methods-and-errors.md.
ERROR_CODES: dict[str, int] = {
    "JSONParseError": -32700,
    "InvalidRequestError": -32600,
    "MethodNotFoundError": -32601,
    "PushNotificationNotSupportedError": -32003,
    "UnsupportedOperationError": -32004,
    "VersionNotSupportedError": -32009,
    "TaskNotFoundError": -32001,
    "ContentTypeNotSupportedError": -32005,
    "InvalidParamsError": -32602,
}

_STANDARD_MESSAGES = {
    "JSONParseError": "Invalid JSON payload",
    "InvalidRequestError": "Request payload validation error",
    "MethodNotFoundError": "Method not found",
    "InvalidParamsError": "Invalid parameters",
}

METHOD_ERRORS: dict[str, str] = {
    # 3.3.4: the card declares pushNotifications false.
    "CreateTaskPushNotificationConfig": "PushNotificationNotSupportedError",
    "GetTaskPushNotificationConfig": "PushNotificationNotSupportedError",
    "ListTaskPushNotificationConfigs": "PushNotificationNotSupportedError",
    "DeleteTaskPushNotificationConfig": "PushNotificationNotSupportedError",
    # 3.3.4: the card declares streaming false.
    "SendStreamingMessage": "UnsupportedOperationError",
    "SubscribeToTask": "UnsupportedOperationError",
    # 3.3.4: the card declares extendedAgentCard false.
    "GetExtendedAgentCard": "UnsupportedOperationError",
    # 3.3.2: not supported by this implementation.
    "SendMessage": "UnsupportedOperationError",
    "GetTask": "UnsupportedOperationError",
    "ListTasks": "UnsupportedOperationError",
    "CancelTask": "UnsupportedOperationError",
}


class A2AFaceRefusal(str, Enum):
    """Why the face refused to start."""

    FACE_OFF = "a2a_face_off"
    BIND_HOST_NOT_ALLOWED = "bind_host_not_loopback"


class A2AFaceRefused(Exception):
    """The face refused to start, for a typed reason."""

    def __init__(self, reason: A2AFaceRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


class RequestRefusal(str, Enum):
    """Why a request was refused before any JSON-RPC handling."""

    HOST_NOT_LOCAL = "host_not_local"
    CREDENTIAL_MISSING_OR_WRONG = "credential_missing_or_wrong"
    NOT_FOUND = "not_found"
    BODY_TOO_LARGE = "body_too_large"
    BAD_CONTENT_LENGTH = "bad_content_length"


@dataclass(frozen=True)
class Reply:
    """An HTTP status and the JSON payload to send with it."""

    status: int
    payload: dict


def agent_card(port: int) -> dict:
    """Return the agent card served at CARD_PATH for a face bound to ``port``."""
    return {
        "name": "ad-mcp",
        "description": (
            "A local, default-off A2A face. Started with an execution record, a blocking "
            "SendMessage runs one submitted operation against synthetic tools and GetTask "
            "reads its task; every other operation is refused."
        ),
        "supportedInterfaces": [
            {
                "url": f"http://127.0.0.1:{port}/",
                "protocolBinding": "JSONRPC",
                "protocolVersion": SUPPORTED_VERSION,
            }
        ],
        "version": "0.0.1",
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "defaultInputModes": ["application/json"],
        "defaultOutputModes": ["application/json"],
        "skills": [
            {
                "id": "structured-operations",
                "name": "Structured operations",
                "description": (
                    "One submitted operation per blocking SendMessage, "
                    "synthetic read-only tools only."
                ),
                "tags": ["synthetic", "read-only"],
                "inputModes": ["application/json"],
                "outputModes": ["application/json"],
            }
        ],
    }


def check_bind_host(host: str) -> None:
    """Refuse any bind host outside ALLOWED_BIND_HOSTS."""
    if host not in ALLOWED_BIND_HOSTS:
        raise A2AFaceRefused(A2AFaceRefusal.BIND_HOST_NOT_ALLOWED)


def _rpc_error(
    request_id: str | int | None,
    error_type: str,
    *,
    message: str | None = None,
    data: list | None = None,
) -> Reply:
    error: dict = {
        "code": ERROR_CODES[error_type],
        "message": (
            message if message is not None else _STANDARD_MESSAGES.get(error_type, error_type)
        ),
    }
    if data is not None:
        error["data"] = data
    return Reply(200, {"jsonrpc": "2.0", "id": request_id, "error": error})


def _requested_version(lowered: dict, path: str) -> str:
    header = lowered.get("a2a-version", "").strip()
    if header:
        return header
    return parse_qs(urlsplit(path).query).get("A2A-Version", [""])[0].strip()


def mint_token() -> str:
    """Return a fresh random credential; one is minted per start and never written to a file."""
    return secrets.token_urlsafe(32)


def check_local_host(lowered: Mapping[str, str], *, port: int) -> Reply | None:
    """Refuse a request whose Host is not local; None when it is."""
    if lowered.get("host", "").lower() not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
        return Reply(403, {"refusal": RequestRefusal.HOST_NOT_LOCAL.value})
    return None


def check_local_request(lowered: Mapping[str, str], *, token: str, port: int) -> Reply | None:
    """Refuse a request whose Host is not local, then one without the exact bearer credential;
    None when both hold. ``lowered`` maps lower-case header names to values."""
    refused = check_local_host(lowered, port=port)
    if refused is not None:
        return refused
    if not hmac.compare_digest(
        lowered.get("authorization", "").encode(), f"Bearer {token}".encode()
    ):
        return Reply(401, {"refusal": RequestRefusal.CREDENTIAL_MISSING_OR_WRONG.value})
    return None


def handle_request(
    verb: str,
    path: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    token: str,
    port: int,
    tasks: a2a_tasks.TaskService | None = None,
) -> Reply:
    """Answer one request: Host, credential, route, parse, envelope, version, method."""
    lowered = {k.lower(): v for k, v in headers.items()}
    refused = check_local_request(lowered, token=token, port=port)
    if refused is not None:
        return refused
    route = urlsplit(path).path
    if verb == "GET" and route == CARD_PATH:
        return Reply(200, agent_card(port))
    if verb != "POST" or route != RPC_PATH:
        return Reply(404, {"refusal": RequestRefusal.NOT_FOUND.value})
    try:
        obj = json.loads(body)
    except ValueError:
        return _rpc_error(None, "JSONParseError")
    if not isinstance(obj, dict):
        return _rpc_error(None, "InvalidRequestError")
    request_id = obj.get("id")
    if not (
        request_id is None
        or isinstance(request_id, str)
        or (isinstance(request_id, int) and not isinstance(request_id, bool))
    ):
        return _rpc_error(None, "InvalidRequestError")
    method = obj.get("method")
    if obj.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return _rpc_error(request_id, "InvalidRequestError")
    if _requested_version(lowered, path) != SUPPORTED_VERSION:
        return _rpc_error(request_id, "VersionNotSupportedError")
    if tasks is not None and method in ("SendMessage", "GetTask"):
        call = tasks.send if method == "SendMessage" else tasks.get
        try:
            result = call(obj.get("params"))
        except a2a_tasks.TaskError as exc:
            return _rpc_error(request_id, exc.error_type, message=exc.message, data=exc.data)
        return Reply(200, {"jsonrpc": "2.0", "id": request_id, "result": result})
    if method in METHOD_ERRORS:
        return _rpc_error(request_id, METHOD_ERRORS[method])
    return _rpc_error(request_id, "MethodNotFoundError")


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self._respond("GET")

    def do_POST(self) -> None:
        self._respond("POST")

    def _respond(self, verb: str) -> None:
        raw = self.headers.get("Content-Length")
        try:
            length = 0 if raw is None else int(raw)
        except ValueError:
            length = -1
        if length < 0:
            reply = Reply(400, {"refusal": RequestRefusal.BAD_CONTENT_LENGTH.value})
        elif length > _MAX_BODY_BYTES:
            reply = Reply(413, {"refusal": RequestRefusal.BODY_TOO_LARGE.value})
        else:
            body = self.rfile.read(length)
            reply = handle_request(
                verb,
                self.path,
                dict(self.headers.items()),
                body,
                token=self.server.a2a_token,
                port=self.server.server_address[1],
                tasks=getattr(self.server, "a2a_tasks", None),
            )
        data = json.dumps(reply.payload).encode()
        self.send_response(reply.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        return None


_HTTP_SERVER = http.server.HTTPServer


def serve(
    host: str,
    port: int,
    *,
    enabled: bool,
    out: TextIO | None = None,
    tasks: a2a_tasks.TaskService | None = None,
) -> None:
    """Start the face on ``host``:``port`` and serve until stopped.

    Refused while ``enabled`` is false or ``host`` is not allowed, before any server is
    constructed. The credential is minted here, printed once and never written to a file.
    ``tasks``, when given, receives SendMessage and GetTask; None keeps them refused.
    """
    if not enabled:
        raise A2AFaceRefused(A2AFaceRefusal.FACE_OFF)
    check_bind_host(host)
    token = mint_token()
    server =_HTTP_SERVER((host, port), _Handler)
    server.a2a_token = token
    server.a2a_tasks = tasks
    bound = server.server_address[1]
    print(
        json.dumps(
            {
                "url": f"http://127.0.0.1:{bound}/",
                "agent_card_url": f"http://127.0.0.1:{bound}{CARD_PATH}",
                "token": token,
            }
        ),
        file=out or sys.stdout,
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
