"""Open the one ``external`` upstream: Streamable HTTP by URL, or a stdio child by command.

``open_upstream`` is the single place ``ad-mcp run-operation`` and ``ad-mcp pin-entries``
open a session. The stdio child gets ``mcp.client.stdio``'s default safe environment plus
only the parent's values of the names the config lists: never the rest of ``os.environ``
and never the credential. Listing and raw call results are http_transport's ``ListedTool``
and ``RawCallResult``, built by ``http_transport.list_all_tools`` and
``http_transport.raw_call_result``. Start-up and listing failures are
``http_transport.HttpTransportError`` whose kind is a ``StdioFailureKind`` value; call
failures are ``external_admission.ExternalCallError``. The child is stopped on every exit:
the SDK's shielded, bounded shutdown runs in the drive task, and ``_close`` waits for that
task's ``finally``. Each call is offered to upstream_capture.append, which writes only while
AD_MCP_CAPTURE_FILE names a file outside the repository.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from enum import Enum
from typing import Any

import httpx2
from mcp import Client, StdioServerParameters, stdio_client
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, HEADER_MISMATCH, PARSE_ERROR, REQUEST_TIMEOUT

from ad_mcp import http_transport, upstream_capture
from ad_mcp.external_admission import CALL_TIME_LEFT_S, ExternalCallError, TransportKind
from ad_mcp.external_config import ExternalServerConfig, StdioCommand

# Passed to the Client; it bounds initialize, list_tools and call_tool.
_READ_TIMEOUT_S = 30.0
# Bound on waiting for the drive task; each SDK shutdown step is itself bounded.
_TEARDOWN_WAIT_S = 15.0


class StdioFailureKind(str, Enum):
    SPAWN_FAILED = "stdio_spawn_failed"
    CHILD_EXITED = "stdio_child_exited"
    PROTOCOL_ERROR = "stdio_protocol_error"
    TIMEOUT = "stdio_timeout"
    UNKNOWN = "stdio_unknown"


# The SDK's own error code for each start-up or listing failure; every other MCPError code
# is a protocol error.
_START_FAILURE_KINDS = {
    CONNECTION_CLOSED: StdioFailureKind.CHILD_EXITED,
    REQUEST_TIMEOUT: StdioFailureKind.TIMEOUT,
}
_CALL_FAILURE_KINDS = {
    CONNECTION_CLOSED: TransportKind.CONNECTION_CLOSED,
    PARSE_ERROR: TransportKind.UNPARSEABLE_RESPONSE,
    REQUEST_TIMEOUT: TransportKind.TIMEOUT,
    HEADER_MISMATCH: TransportKind.HEADER_MISMATCH,
}


def _leaf(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


def _start_failure(exc: BaseException) -> http_transport.HttpTransportError:
    """The typed start-up or listing failure, from the error code or class only."""
    exc = _leaf(exc)
    if isinstance(exc, http_transport.HttpTransportError):
        return exc
    if isinstance(exc, MCPError):
        kind = _START_FAILURE_KINDS.get(exc.code, StdioFailureKind.PROTOCOL_ERROR)
    elif isinstance(exc, OSError):
        kind = StdioFailureKind.SPAWN_FAILED
    else:
        kind = StdioFailureKind.UNKNOWN
    return http_transport.HttpTransportError(kind.value)


def _call_failure_kind(exc: BaseException) -> TransportKind:
    """The fixed kind of a failed call, from the SDK error code only, never its text."""
    exc = _leaf(exc)
    if isinstance(exc, ExternalCallError):
        return exc.kind
    if isinstance(exc, MCPError):
        return _CALL_FAILURE_KINDS.get(exc.code, TransportKind.UNKNOWN)
    return TransportKind.UNKNOWN


def _call_read_timeout_s(time_left_s: float | None) -> float:
    """One call's read timeout: the run's time left, never more than _READ_TIMEOUT_S nor below 0."""
    if time_left_s is None:
        return _READ_TIMEOUT_S
    return min(_READ_TIMEOUT_S, max(time_left_s, 0.0))


def _child_env(stdio: StdioCommand, parent: Mapping[str, str]) -> dict[str, str]:
    # The SDK merges these over get_default_environment(); a listed name absent from the
    # parent is not passed.
    return {name: parent[name] for name in stdio.env if name in parent}


class StdioUpstreamSession:
    """One stdio child and its client, driven from a private event loop thread."""

    def __init__(self, stdio: StdioCommand, parent_env: Mapping[str, str]) -> None:
        # Resolved before anything starts: a refused location fails the session open.
        self._capture = upstream_capture.capture_path()
        self._params = StdioServerParameters(
            command=stdio.command, args=list(stdio.args), env=_child_env(stdio, parent_env)
        )
        # The child's stderr goes here, never to the caller's terminal or a record.
        self._errlog = tempfile.TemporaryFile("w+")  # noqa: SIM115 closed in _close
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._stop = asyncio.Event()
        self._ready: concurrent.futures.Future[None] = concurrent.futures.Future()
        self._client: Client | None = None
        # Set only after the SDK's shutdown of the child has run.
        self._drive_done = threading.Event()

    async def _drive(self) -> None:
        try:
            # The client and the child are entered and exited in this one task only.
            async with Client(
                stdio_client(self._params, errlog=self._errlog),
                read_timeout_seconds=_READ_TIMEOUT_S,
                cache=None,
            ) as client:
                self._client = client
                self._ready.set_result(None)
                await self._stop.wait()
        finally:
            self._drive_done.set()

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
            raise _start_failure(error) from None

    def list_tools(self) -> tuple[http_transport.ListedTool, ...]:
        """List every tool across all pages, following the cursor until it is absent."""
        try:
            return asyncio.run_coroutine_threadsafe(
                http_transport.list_all_tools(self._client), self._loop
            ).result()
        except Exception as err:  # noqa: BLE001 every failure leaves typed, never raw
            raise _start_failure(err) from None

    def call(self, bare_name: str, args: dict[str, Any]) -> http_transport.RawCallResult:
        """Forward one call and return its raw result, whatever its error marker says."""
        try:
            time_left_s = CALL_TIME_LEFT_S.get()
            # The session's call, not Client.call_tool: on HEADER_MISMATCH the Client re-lists
            # tools and resends under a listing the gateway never pinned; call_tool_once does not.
            result = asyncio.run_coroutine_threadsafe(
                http_transport.call_tool_once(
                    self._client, bare_name, args, read_timeout_s=_call_read_timeout_s(time_left_s)
                ),
                self._loop,
            ).result()
        except Exception as err:  # noqa: BLE001 every failure leaves as a fixed kind, never raw
            kind = _call_failure_kind(err)
            upstream_capture.append(self._capture, bare_name, args, error=kind.value)
            raise ExternalCallError(kind) from None
        raw = http_transport.raw_call_result(result)
        upstream_capture.append(self._capture, bare_name, args, result=raw)
        return raw

    def _close(self) -> None:
        if not self._drive_future.done():
            self._loop.call_soon_threadsafe(self._stop.set)
        # A cancelled drive future is done before the child is shut down: wait for the task.
        self._drive_done.wait(_TEARDOWN_WAIT_S)
        # The caller's own exception must not be masked.
        with suppress(BaseException):
            self._drive_future.result()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()
        self._errlog.close()


@contextmanager
def open_stdio_session(
    stdio: StdioCommand, *, parent_env: Mapping[str, str] | None = None
) -> Iterator[StdioUpstreamSession]:
    """Open a stdio upstream session; the child is stopped on every exit."""
    session = StdioUpstreamSession(stdio, os.environ if parent_env is None else parent_env)
    session._start()
    try:
        yield session
    finally:
        session._close()


def open_upstream(
    config: ExternalServerConfig,
    *,
    transport_factory: Callable[[], httpx2.AsyncBaseTransport],
) -> AbstractContextManager[Any]:
    """The one place the external upstream's session is opened: stdio when the config names
    a command, else Streamable HTTP."""
    # A real ExternalServerConfig always has stdio; a duck-typed stand-in without it is HTTP.
    stdio = getattr(config, "stdio", None)
    if stdio is not None:
        return open_stdio_session(stdio)
    # Looked up at call time, so a replaced http_transport.open_session is honoured.
    return http_transport.open_session(
        config.endpoint, transport=transport_factory(), credential=config.credential.reveal()
    )
