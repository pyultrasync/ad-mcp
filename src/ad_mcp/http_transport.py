"""Reach MCP tools through a real Streamable HTTP MCP client, below the gateway.

Opens a real ``mcp.Client`` over Streamable HTTP, lists every tool across all pages,
and forwards calls, returning their raw results. No policy lives here: no allowlist, no
read-only check, no schema validation and no interpretation of the error marker; those
belong to the gateway.

The HTTP transport is always supplied by the caller; there is no network default, so
this module never opens a socket by itself. Its callers in ``src`` are
``upstream_session.open_upstream`` (for ``pin_entries`` and cli's ``run-operation`` handler),
each reached only once an external-server config is loaded; ``upstream_session`` also reuses
``list_all_tools`` and ``raw_call_result`` for a stdio upstream. With AD_MCP_TOOL_LISTING_RECORD_PATH set, each listing is also handed to
tool_listing_record.observe, which never changes what list_tools returns. An HTTP 401 on any
response during session start, a listing or a call makes that failure the fixed kind
credential_rejected. An HTTP 403 whose WWW-Authenticate challenge has an error auth-param of
exactly insufficient_scope makes it credential_insufficient_scope; only that header of a 403
is read, to set a flag, and its text is never kept. A tool call answered with a 2xx (not 202)
status and a content type other than application/json or text/event-stream ends as
transport_unexpected_content_type; only that header is read. The body is never read. With
AD_MCP_CAPTURE_FILE set, each call's tool name, arguments and result or failure kind is appended
to that file by upstream_capture.append; a location inside the repository fails the session open
with upstream_capture.CaptureRefused.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any

import httpx2
import jsonschema
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CONNECTION_CLOSED,
    HEADER_MISMATCH,
    INTERNAL_ERROR,
    INVALID_REQUEST,
    PARSE_ERROR,
    REQUEST_TIMEOUT,
    InputRequiredResult,
)

from ad_mcp import tool_listing_record, upstream_capture
from ad_mcp.external_admission import CALL_TIME_LEFT_S, ExternalCallError, TransportKind

# Passed to the Client; it bounds initialize, list_tools and call_tool.
_READ_TIMEOUT_S = 30.0
# Passed to the httpx2 client; it bounds each HTTP request.
_HTTP_TIMEOUT_S = 30.0
_AUTH_HEADER = "Authorization"

# One RFC 9110 auth-param: a token name, '=', then a quoted string or a token. Matched left to
# right without overlap, so text inside one quoted value is never read as another param.
_AUTH_PARAM = re.compile(
    r"([!#$%&'*+.^_`|~0-9A-Za-z-]+)[ \t]*=[ \t]*"
    r'(?:"((?:[^"\\]|\\.)*)"|([^\s,"]*))'
)
_INSUFFICIENT_SCOPE_ERROR = "insufficient_scope"
# The content-type prefixes the SDK's streamable_http client accepts on a 2xx reply to a request
# (its _handle_post_request: lowercased header .startswith each); any other is refused by it
# with INVALID_REQUEST.
_ALLOWED_CONTENT_TYPES = ("application/json", "text/event-stream")


def _insufficient_scope(challenges: list[str]) -> bool:
    """True when any WWW-Authenticate value has an auth-param named error (any case) whose
    value, quoted or not, is exactly insufficient_scope. Returns only a bool; no text is kept."""
    for value in challenges:
        for match in _AUTH_PARAM.finditer(value):
            name, quoted, token = match.groups()
            if name.lower() != "error":
                continue
            found = re.sub(r"\\(.)", r"\1", quoted) if quoted is not None else token
            if found == _INSUFFICIENT_SCOPE_ERROR:
                return True
    return False


class HttpTransportError(Exception):
    """A typed transport failure; ``kind`` is a fixed string or a leaf exception class name.

    Never carries SDK or HTTP exception text, which could hold a request header.
    """

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def _sanitized(exc: BaseException) -> HttpTransportError:
    if isinstance(exc, HttpTransportError):
        return exc
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return HttpTransportError(type(exc).__name__)


# The SDK's own error code for each failure the stand-in server can produce; every other
# code, and every exception that is not an MCPError, is transport_unknown.
_CALL_FAILURE_KINDS = {
    CONNECTION_CLOSED: TransportKind.CONNECTION_CLOSED,
    INTERNAL_ERROR: TransportKind.HTTP_ERROR,
    PARSE_ERROR: TransportKind.UNPARSEABLE_RESPONSE,
    REQUEST_TIMEOUT: TransportKind.TIMEOUT,
    HEADER_MISMATCH: TransportKind.HEADER_MISMATCH,
}


def _call_failure_kind(exc: BaseException) -> TransportKind:
    """The fixed kind of a failed call, from the SDK error code only, never its text."""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    if isinstance(exc, ExternalCallError):
        return exc.kind
    if isinstance(exc, MCPError):
        return _CALL_FAILURE_KINDS.get(exc.code, TransportKind.UNKNOWN)
    return TransportKind.UNKNOWN


def _mcp_error_code(exc: BaseException) -> int | None:
    """The SDK error code of a failed call, read through exception groups; None when the
    failure is not an MCPError. Never its text."""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc.code if isinstance(exc, MCPError) else None


def _call_read_timeout_s(time_left_s: float | None) -> float:
    """One call's read timeout: the run's time left, never more than _READ_TIMEOUT_S nor below 0."""
    if time_left_s is None:
        return _READ_TIMEOUT_S
    return min(_READ_TIMEOUT_S, max(time_left_s, 0.0))


INPUT_REQUIRED_MAX_REQUESTS = 1
"""The most tools/call requests sent for one upstream call answered input_required.

ad-mcp supplies no input (no elicitation, sampling or roots), so a call answered
input_required is sent once and never retried: below the SDK Client's default of ten retry
rounds (DEFAULT_INPUT_REQUIRED_MAX_ROUNDS). Fixed; no setting changes it.
"""


def _is_output_schema_failure(exc: BaseException) -> bool:
    """True when the SDK's own output-schema check (mcp.client.session's validate_tool_result)
    refused a result: no structured content, or content the schema rejects.

    Read from the exception's exact class, its cause's class and the raising function only,
    never its text, which holds the result's values. A schema that is itself invalid or
    unresolvable is not this failure.
    """
    if type(exc) is not RuntimeError or exc.__traceback__ is None:
        return False
    tb = exc.__traceback__
    while tb.tb_next is not None:
        tb = tb.tb_next
    frame = tb.tb_frame
    if frame.f_code.co_name != "validate_tool_result":
        return False
    if frame.f_globals.get("__name__") != "mcp.client.session":
        return False
    cause = exc.__cause__
    if cause is None:
        return exc.__context__ is None
    return isinstance(cause, jsonschema.exceptions.ValidationError)


async def call_tool_once(
    client: Client, bare_name: str, args: dict[str, Any], *, read_timeout_s: float | None = None
) -> Any:
    """Send a tools/call through the session, at most INPUT_REQUIRED_MAX_REQUESTS times.

    Never Client.call_tool (its driver retries up to ten rounds and re-lists on
    HEADER_MISMATCH). An input_required answer past the bound, with input requests or state
    only, ends as TransportKind.INPUT_REQUIRED; nothing the server sent is kept or raised.
    A result the SDK's output-schema check refuses ends as TransportKind.OUTPUT_SCHEMA_MISMATCH;
    neither the result nor the validator's text is kept or raised.
    read_timeout_s bounds this request; None keeps the client's own read timeout.
    """
    request_state: str | None = None
    for _ in range(INPUT_REQUIRED_MAX_REQUESTS):
        try:
            result = await client.session.call_tool(
                bare_name,
                args,
                read_timeout_seconds=read_timeout_s,
                request_state=request_state,
                allow_input_required=True,
            )
        except RuntimeError as err:
            if _is_output_schema_failure(err):
                raise ExternalCallError(TransportKind.OUTPUT_SCHEMA_MISMATCH) from None
            raise
        if not isinstance(result, InputRequiredResult):
            return result
        request_state = result.request_state
    raise ExternalCallError(TransportKind.INPUT_REQUIRED)


def input_schema_sha256(schema: dict[str, Any]) -> str:
    """Return the sha256 hex digest of the canonical JSON form of an input schema."""
    canonical = json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ListedTool:
    name: str
    input_schema: dict[str, Any]
    input_schema_sha256: str
    output_schema: dict[str, Any] | None = None
    description: str | None = None
    # The server's own annotations.readOnlyHint: advisory only; never decides admission.
    read_only_hint: bool | None = None
    # The server's own annotations, camelCase keys, unset hints left out; None when absent.
    annotations: dict[str, Any] | None = None


@dataclass(frozen=True)
class RawCallResult:
    """A call result as the server returned it, never interpreted."""

    content: list[dict[str, Any]]
    structured_content: dict[str, Any] | None
    is_error: bool


async def list_all_tools(client: Client) -> tuple[ListedTool, ...]:
    """Every tool across all pages, in order; shared by the HTTP and stdio sessions."""
    cursor: str | None = None
    seen_cursors: set[str] = set()
    by_name: dict[str, ListedTool] = {}
    while True:
        page = await client.list_tools(cursor=cursor)
        for t in page.tools:
            if t.name in by_name:
                raise HttpTransportError("duplicate_tool")
            schema = dict(t.input_schema)
            output = dict(t.output_schema) if t.output_schema is not None else None
            hint = t.annotations.read_only_hint if t.annotations is not None else None
            annotations = (
                t.annotations.model_dump(by_alias=True, exclude_none=True, mode="json")
                if t.annotations is not None
                else None
            )
            by_name[t.name] = ListedTool(
                t.name,
                schema,
                input_schema_sha256(schema),
                output,
                t.description,
                hint if type(hint) is bool else None,
                annotations,
            )
        cursor = page.next_cursor
        if cursor is None:
            return tuple(by_name.values())
        if cursor in seen_cursors:
            raise HttpTransportError("cursor_repeated")
        seen_cursors.add(cursor)


def raw_call_result(result: Any) -> RawCallResult:
    """The SDK call result as a RawCallResult, never interpreted; shared by HTTP and stdio."""
    return RawCallResult(
        [c.model_dump(mode="json", by_alias=True, exclude_none=True) for c in result.content],
        result.structured_content,
        bool(result.is_error),
    )


class HttpSession:
    """One Streamable HTTP client, driven from a private event loop thread."""

    def __init__(
        self, url: str, transport: httpx2.AsyncBaseTransport, credential: str | None
    ) -> None:
        # Resolved before anything starts: a refused location fails the session open.
        self._capture = upstream_capture.capture_path()
        self._url = url
        self._transport = transport
        # The credential is kept only here, as the request header.
        self._headers = {_AUTH_HEADER: f"Bearer {credential}"} if credential is not None else {}
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._stop = asyncio.Event()
        self._ready: concurrent.futures.Future[None] = concurrent.futures.Future()
        self._client: Client | None = None
        # Set by the response hook when any response is HTTP 401; only the status is read.
        self._credential_rejected = False
        # Set by the response hook on an HTTP 403 challenging insufficient_scope; a bool only.
        self._insufficient_scope = False
        # Set by the response hook on a 2xx (not 202) POST reply whose content type is not in
        # _ALLOWED_CONTENT_TYPES; only that header is read, to set a flag, never kept.
        self._unexpected_content_type = False

    async def _drive(self) -> None:
        async def observe(response: httpx2.Response) -> None:
            # Never the body; WWW-Authenticate only on a 403 and content-type only on a 2xx POST,
            # each only to set a flag, never kept.
            if response.status_code == httpx2.codes.UNAUTHORIZED:
                self._credential_rejected = True
            elif response.status_code == httpx2.codes.FORBIDDEN and _insufficient_scope(
                response.headers.get_list("www-authenticate")
            ):
                self._insufficient_scope = True
            if (
                response.request.method == "POST"
                and 200 <= response.status_code < 300
                and response.status_code != httpx2.codes.ACCEPTED
                and not response.headers.get("content-type", "")
                .lower()
                .startswith(_ALLOWED_CONTENT_TYPES)
            ):
                self._unexpected_content_type = True

        # The HTTP client and the MCP client are entered and exited in this one task only.
        async with (
            httpx2.AsyncClient(
                transport=self._transport,
                headers=self._headers,
                timeout=_HTTP_TIMEOUT_S,
                event_hooks={"response": [observe]},
            ) as http,
            Client(
                streamable_http_client(self._url, http_client=http),
                read_timeout_seconds=_READ_TIMEOUT_S,
                cache=None,
            ) as client,
        ):
            self._client = client
            self._ready.set_result(None)
            await self._stop.wait()

    def _start(self) -> None:
        self._thread.start()
        self._drive_future = asyncio.run_coroutine_threadsafe(self._drive(), self._loop)
        # No timeout here: the SDK's read timeout bounds the start-up requests.
        concurrent.futures.wait(
            [self._ready, self._drive_future], return_when=concurrent.futures.FIRST_COMPLETED
        )
        if not self._ready.done():
            error = self._drive_future.exception()
            self._close()
            raise self._transport_failure(error) from None

    def _transport_failure(self, exc: BaseException) -> HttpTransportError:
        """The typed failure: credential_rejected after an HTTP 401, credential_insufficient_scope
        after a 403 challenging insufficient_scope, else the sanitized kind."""
        if self._credential_rejected:
            return HttpTransportError(TransportKind.CREDENTIAL_REJECTED.value)
        if self._insufficient_scope:
            return HttpTransportError(TransportKind.INSUFFICIENT_SCOPE.value)
        return _sanitized(exc)

    def list_tools(self) -> tuple[ListedTool, ...]:
        """List every tool across all pages, following the cursor until it is absent."""
        self._credential_rejected = False
        self._insufficient_scope = False
        try:
            listed = asyncio.run_coroutine_threadsafe(
                list_all_tools(self._client), self._loop
            ).result()
        except Exception as err:  # noqa: BLE001 every failure leaves sanitized, never raw
            raise self._transport_failure(err) from None
        # Observation only, off by default: it never changes what this returns.
        tool_listing_record.observe(self._url, listed)
        return listed

    def call(self, bare_name: str, args: dict[str, Any]) -> RawCallResult:
        """Forward one call and return its raw result, whatever its error marker says."""
        self._credential_rejected = False
        self._insufficient_scope = False
        self._unexpected_content_type = False
        try:
            # The session's call, not Client.call_tool: on HEADER_MISMATCH the Client re-lists
            # tools and resends under a listing the gateway never pinned; call_tool_once does not.
            time_left_s = CALL_TIME_LEFT_S.get()
            result = asyncio.run_coroutine_threadsafe(
                call_tool_once(
                    self._client, bare_name, args, read_timeout_s=_call_read_timeout_s(time_left_s)
                ),
                self._loop,
            ).result()
        except Exception as err:  # noqa: BLE001 every failure leaves as a fixed kind, never raw
            if self._credential_rejected:
                kind = TransportKind.CREDENTIAL_REJECTED
            elif self._insufficient_scope:
                kind = TransportKind.INSUFFICIENT_SCOPE
            elif self._unexpected_content_type and _mcp_error_code(err) == INVALID_REQUEST:
                kind = TransportKind.UNEXPECTED_CONTENT_TYPE
            else:
                kind = _call_failure_kind(err)
            upstream_capture.append(self._capture, bare_name, args, error=kind.value)
            raise ExternalCallError(kind) from None
        raw = raw_call_result(result)
        upstream_capture.append(self._capture, bare_name, args, result=raw)
        return raw

    def _close(self) -> None:
        if not self._drive_future.done():
            self._loop.call_soon_threadsafe(self._stop.set)
        # The caller's own exception must not be masked.
        with suppress(BaseException):
            self._drive_future.result()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()


@contextmanager
def open_session(
    url: str,
    *,
    transport: httpx2.AsyncBaseTransport,
    credential: str | None = None,
) -> Iterator[HttpSession]:
    """Open a Streamable HTTP session over ``transport``; it is closed on every exit."""
    session = HttpSession(url, transport, credential)
    session._start()
    try:
        yield session
    finally:
        session._close()
