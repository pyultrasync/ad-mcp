"""Reach the synthetic tools through a real MCP client over stdio, below the gateway.

Starts the synthetic server (``ad-mcp serve-stdio``) as a stdio child allowed exactly
the declared tools, opens a real ``mcp.Client`` over stdio, checks the listing against
the pinned schema hashes before any call, forwards calls, and always stops the child.
The server writes its own record to a path the caller gives, apart from the run's
record, so a forwarded call is counted once in the run's record.

Known limit, stated plainly: the server lists every synthetic tool, and ``--allow``
restricts calls only.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from enum import Enum
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters, stdio_client
from mcp.types import Tool

from ad_mcp import synthetic_tools

# Passed to the Client; it bounds initialize, list_tools and call_tool.
_READ_TIMEOUT_S = 30.0
_SRC_DIR = Path(__file__).resolve().parents[1]


class ListingRefusal(str, Enum):
    TOOL_NOT_LISTED = "tool_not_listed"
    SCHEMA_MISMATCH = "listed_schema_mismatch"


class ListingRefused(Exception):
    """The server's listing does not match a pinned tool; no call was made."""

    def __init__(self, reason: ListingRefusal, tool: str) -> None:
        super().__init__(f"{reason.value}: {tool}")
        self.reason = reason
        self.tool = tool


class TransportToolError(Exception):
    """A forwarded call came back ``is_error``, or with no structured content.

    The message is the server's text.
    """


def verify_listing(listed: Sequence[Tool], pins: dict[str, str]) -> None:
    """Refuse unless every pinned tool is listed with exactly its pinned schema hash."""
    by_name = {f"{synthetic_tools.SERVER_NAME}/{t.name}": t for t in listed}
    for tool in sorted(pins):
        if tool not in by_name:
            raise ListingRefused(ListingRefusal.TOOL_NOT_LISTED, tool)
        listed_tool = by_name[tool]
        digest = synthetic_tools.schema_sha256(
            {"inputSchema": listed_tool.input_schema, "outputSchema": listed_tool.output_schema}
        )
        if digest != pins[tool]:
            raise ListingRefused(ListingRefusal.SCHEMA_MISMATCH, tool)


def _server_params(
    pins: dict[str, str], server_record: Path, server_command: Sequence[str] | None
) -> StdioServerParameters:
    argv = server_command or (
        sys.executable,
        "-m",
        "ad_mcp.cli",
        "serve-stdio",
        "--record",
        str(server_record),
        *[a for t in sorted(pins) for a in ("--allow", t)],
    )
    # Nothing from the parent's environment beyond the SDK's own safe defaults (rule 2).
    return StdioServerParameters(
        command=argv[0], args=list(argv[1:]), env={"PYTHONPATH": str(_SRC_DIR)}
    )


class StdioSession:
    """One stdio child and its client, driven from a private event loop thread."""

    def __init__(
        self,
        pins: dict[str, str],
        server_record: Path,
        server_command: Sequence[str] | None = None,
    ) -> None:
        self._pins = pins
        self._params = _server_params(pins, server_record, server_command)
        # The child's stderr; never sys.stderr, which capsys replaces with no fileno.
        self._errlog = tempfile.TemporaryFile("w+")  # noqa: SIM115 closed in _close
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._stop = asyncio.Event()
        self._ready: concurrent.futures.Future[None] = concurrent.futures.Future()
        self._client: Client | None = None

    async def _drive(self) -> None:
        # The child is entered and exited in this one task only.
        async with Client(
            stdio_client(self._params, errlog=self._errlog),
            read_timeout_seconds=_READ_TIMEOUT_S,
            cache=None,
        ) as client:
            listed = await client.list_tools()
            # Kept and raised after the client exits: raised inside it, the SDK's task
            # group would wrap it in an ExceptionGroup and lose the typed refusal.
            try:
                verify_listing(listed.tools, self._pins)
            except ListingRefused as refused:
                refusal = refused
            else:
                refusal = None
                self._client = client
                self._ready.set_result(None)
                await self._stop.wait()
        if refusal is not None:
            raise refusal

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
            raise error

    def call(self, bare_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Forward one call; return its structured content or raise TransportToolError."""
        result = asyncio.run_coroutine_threadsafe(
            self._client.call_tool(bare_name, args), self._loop
        ).result()
        if result.is_error:
            raise TransportToolError(result.content[0].text)
        if result.structured_content is None:
            raise TransportToolError("no_structured_content")
        return result.structured_content

    def _close(self) -> None:
        if not self._drive_future.done():
            self._loop.call_soon_threadsafe(self._stop.set)
        # The caller's own exception must not be masked, and the SDK's bounded
        # shutdown has already stopped the child.
        with suppress(BaseException):
            self._drive_future.result()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()
        self._errlog.close()


@contextmanager
def open_session(
    pins: dict[str, str],
    server_record: Path,
    *,
    server_command: Sequence[str] | None = None,
) -> Iterator[StdioSession]:
    """Open a verified stdio session for ``pins``; the child is stopped on every exit."""
    session = StdioSession(pins, server_record, server_command)
    session._start()
    try:
        yield session
    finally:
        session._close()
