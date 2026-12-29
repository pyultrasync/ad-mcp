"""Serve the synthetic ``ledger`` tools, or a configured upstream's admitted tools, to a standard MCP client over stdio.

Uses the official SDK ``mcp`` 2.3.0 (SHORTLIST.md S1). Every ``tools/call`` of a
synthetic tool goes to ``Gateway.call`` and nothing else. A call of one of the two
kept-program tools (``KEPT_TOOLS``) reads the kept store through ``kept_programs.search`` or
``kept_programs.describe``; a search may also list the tools of the configured upstreams its
approved matches name. It still never reaches the gateway, calls a tool or a model, mints a
capability or writes an event. The SDK's low-level ``Server`` does
not validate arguments against ``inputSchema``, so every refusal comes from
the gateway. A refusal comes back as an ``isError`` result whose text is
``Refused.text``: ``Refused.reason`` verbatim, followed for a discovered tool's
``upstream_invalid_args`` with a detail by ``": "`` and its canonical rule and field.

Each ``tools/call`` gets its own freshly minted ``Capability`` (new
execution_id, deadline = the clock's now + lifetime), so neither the gateway's
per-execution call cap (50 by default) nor the lifetime ends a session. The
lifetime bounds one call's capability: its deadline is checked when that call
is admitted. Every per-call check in ``Gateway.call`` still runs on every call.
After each call the server releases that execution's gateway bookkeeping, so it
does not grow with the number of calls.

Each ``tools/call`` runs in a worker thread (``asyncio.to_thread``), so a slow
tool call does not block the event loop. One ``threading.Lock`` per server,
taken only inside that worker thread, covers minting the call's capability,
``Gateway.call`` with every record event it writes, and
``Gateway.release_execution``. Calls therefore stay serialized and their events
are never interleaved. The lock is never taken on the event loop thread.

With an external-server config loaded, ``serve`` lists only the connected upstreams' tools
that ``discovered_admission.decide_all`` admits at startup, each named ``<server>__<tool>``
(``exposed_names``) with its description, input schema, output schema and annotations as the
upstream listed them; the synthetic tools are hidden. Each call goes through ``Gateway.call``
with a capability holding only the mapped tool, so the gateway admits, gates writes, counts
and records it; a name outside the mapping gets a capability holding nothing and is refused
``tool_not_in_capability``. Each result passes ``Gateway.call_direct``, which masks personal data
before the client sees it. The detector is loaded once in the background from the face's start;
every call waits for it before anything is forwarded, and a failed load refuses every call
``result_masking_failed``.

Every ``tools/list`` re-lists each connected upstream (``ServedList.recompute``), re-reads the
recorded pins and serves the admitted result; it writes no pin. An upstream whose listing fails
or exceeds its session read timeout is left out and reported with ``open_all``'s
``upstream_failed`` line; a name too long, or one that would collide, is left out and reported
``exposed_name_refused``; a served name is never re-pointed at another tool. Each call is gated
on the most recently served list. A list never takes the per-call lock.

The two kept-program lookup tools (``KEPT_TOOLS``) are listed last, with or without such a
declaration, and answered by ``_call_kept``.

When a configured upstream is declared allowed for code runs, ``KEPT_RUN_TOOL`` is listed after
the upstream tools. It takes a name, a version and optional inputs and runs a reviewed kept program
through ``kept_programs.run_reviewed`` under the per-call lock: every code-run condition holds,
writes are judged off whatever ``AD_MCP_WRITES_ENABLED`` says, print output never reaches stdout, and
an unreviewed program is refused before any upstream is opened. The value it returns has personal
data masked (``kept_programs.mask_served_value``) in both its text and its structured form.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from mcp.server import Server, ServerRequestContext
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
    ToolAnnotations,
)

from ad_mcp import catalog, exposed_names, result_masking, settings, synthetic_tools
from ad_mcp.catalog import CatalogEntry
from ad_mcp.external_admission import ExternalCallError, TransportKind
from ad_mcp.gateway import MASKING_FAILED, Capability, Gateway, Refused

# The tools the server allows when no allow list is given: every synthetic tool.
DEFAULT_ALLOWED_TOOLS: tuple[str, ...] = ("ledger/list_invoices", "ledger/get_customer")
# How long each call's own capability stays valid, in seconds, from when the call arrives.
DEFAULT_LIFETIME_S = 3600.0
# The only effect class the server's capability permits.
ALLOWED_EFFECTS = frozenset({"read_only"})
# Session id written on every event this server's gateway records.
_SESSION_ID = "mcp-stdio"
# Task id written on every event this server's gateway records.
_TASK_ID = "mcp-stdio"
# The caller named on the events of a call with no signed-in caller.
_CALLER = "local"

# The model-free kept-program tools every served face lists beside its other tools; their calls
# never reach the gateway (_call_kept).
KEPT_SEARCH_TOOL = "search_kept_programs"
KEPT_DESCRIBE_TOOL = "describe_kept_program"
# The client text of a kept-tool call whose arguments are not exactly the schema's strings.
KEPT_INVALID_ARGS = "kept_invalid_args"
KEPT_TOOLS: dict[str, dict[str, Any]] = {
    KEPT_SEARCH_TOOL: {
        "description": (
            "Find kept model-written programs whose name or stated need holds a word of the "
            "query. Programs run_kept_program would start now come first, marked runnable; "
            "every other match follows with the reason it is not runnable. Each group lists the "
            "most words shared with the query first. Returns name, version, trust tier, called "
            "tools, need, shared_word_count and that verdict; never code. Runs no program."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"word": {"type": "string"}},
            "required": ["word"],
            "additionalProperties": False,
        },
    },
    KEPT_DESCRIBE_TOOL: {
        "description": (
            "Describe one kept model-written program by name and version: name, version, "
            "trust tier, called tools, need and the input names its code reads (input_names: a "
            "list, empty when it reads none, or null with input_names_determined false when they "
            "cannot be determined from the code); never code. Runs nothing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "version": {"type": "string"}},
            "required": ["name", "version"],
            "additionalProperties": False,
        },
    },
}
_KEPT_ANNOTATIONS = ToolAnnotations(read_only_hint=True, open_world_hint=False)

# The served tool that runs one reviewed kept program by name and version through
# kept_programs.run_reviewed; build_upstream_server lists it only when a configured upstream is
# declared allowed for code runs. It takes no code.
KEPT_RUN_TOOL = "run_kept_program"
# The client text of a run whose runner result is not ok and carries no error type.
KEPT_RUN_FAILED = "kept_run_failed"
# The text answered to a call whose HTTP client had gone before it was forwarded; nobody reads it
# and no event is written.
CLIENT_DISCONNECTED = "client_disconnected"
KEPT_RUN_SPEC: dict[str, Any] = {
    "description": (
        "Run one reviewed kept program by name and version under every code-run condition; "
        "writes are refused. inputs optionally maps input names the program reads to JSON "
        "values; a name it does not read is refused, and any input is refused when the names "
        "it reads cannot be determined. Takes no code."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "version": {"type": "string"},
            "inputs": {"type": "object"},
        },
        "required": ["name", "version"],
        "additionalProperties": False,
    },
}
_KEPT_RUN_ANNOTATIONS = ToolAnnotations(read_only_hint=True, open_world_hint=True)


def _run_kept(
    arguments: dict[str, Any], specs: Mapping[str, Any], record_path: Path, caller: str
) -> CallToolResult:
    """Run one reviewed kept program through kept_programs.run_reviewed. Arguments must be
    name and version, each a str, plus an optional inputs object, else KEPT_INVALID_ARGS; a
    KeptRunRefused is its reason; a not-ok result is its error_type (else KEPT_RUN_FAILED); ok is
    {"value": value} with personal data masked (kept_programs.mask_served_value)."""
    # Function-level, matching the module's cycle handling.
    from ad_mcp import kept_programs

    if (
        set(arguments) - {"inputs"} != {"name", "version"}
        or any(type(arguments[k]) is not str for k in ("name", "version"))
        or type(arguments.get("inputs", {})) is not dict
    ):
        return _error(KEPT_INVALID_ARGS)
    try:
        kept_programs.require_detector(
            record_path, arguments["name"], arguments["version"], caller=caller
        )
        result = kept_programs.run_reviewed(
            record_path,
            arguments["name"],
            arguments["version"],
            dict(specs),
            inputs=arguments.get("inputs"),
            caller=caller,
        )
        if not result.ok:
            return _error(result.error_type or KEPT_RUN_FAILED)
        value = kept_programs.mask_served_value(
            record_path,
            arguments["name"],
            arguments["version"],
            f"{UPSTREAM_SERVER_NAME}/{KEPT_RUN_TOOL}",
            result.value,
            caller=caller,
        )
    except kept_programs.KeptRunRefused as exc:
        return _error(exc.reason)
    except Exception as error:  # noqa: BLE001
        return _error(f"tool_error: {type(error).__name__}")
    payload = {"value": value}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, sort_keys=True))],
        structured_content=payload,
    )


class ServeConfigError(ValueError):
    """Raised before serving starts when the allow list or the lifetime is invalid."""


def build_capability(
    tool_catalog: dict[str, CatalogEntry],
    allowed_tools: tuple[str, ...],
    lifetime_s: float,
    now: float,
) -> Capability:
    """Build the server's one capability from an explicit allow list and lifetime."""
    if lifetime_s <= 0:
        raise ServeConfigError(f"lifetime must be positive: {lifetime_s}")
    unknown = [t for t in allowed_tools if t not in tool_catalog]
    if unknown:
        raise ServeConfigError("unknown tool in allow list: " + ", ".join(unknown))
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={t: tool_catalog[t].schema_sha256 for t in allowed_tools},
        allowed_effects=ALLOWED_EFFECTS,
        deadline=now + lifetime_s,
    )


def capability_minter(
    tool_catalog: dict[str, CatalogEntry],
    allowed_tools: tuple[str, ...],
    lifetime_s: float,
    clock: Callable[[], float],
) -> Callable[[], Capability]:
    """Validate the allow list and lifetime once, then mint a fresh capability per call."""
    build_capability(tool_catalog, allowed_tools, lifetime_s, clock())

    def mint() -> Capability:
        return build_capability(tool_catalog, allowed_tools, lifetime_s, clock())

    return mint


def build_server(gateway: Gateway, mint: Callable[[], Capability]) -> Server:
    """Build a low-level MCP server whose every tool call goes through ``gateway`` with a capability minted for that call."""

    async def _list_tools(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(
            tools=[
                Tool(
                    name=name,
                    description=tool["description"],
                    input_schema=tool["inputSchema"],
                    output_schema=tool["outputSchema"],
                )
                for name, tool in synthetic_tools.TOOLS.items()
            ]
            + [
                Tool(
                    name=name,
                    description=tool["description"],
                    input_schema=tool["inputSchema"],
                    annotations=_KEPT_ANNOTATIONS,
                )
                for name, tool in KEPT_TOOLS.items()
            ]
        )

    # One lock per server: held only in the worker thread, for the whole of each call.
    lock = threading.Lock()

    def _call_locked(tool: str, arguments: dict[str, Any]) -> CallToolResult:
        with lock:
            capability = mint()
            try:
                try:
                    result = gateway.call(capability, tool, arguments)
                except Refused as refused:
                    return _error(refused.reason)
                except Exception as error:  # noqa: BLE001
                    # The tool's own failure, already recorded by the gateway as a
                    # tool_call with outcome error, reaches the client as data.
                    return _error(f"tool_error: {type(error).__name__}")
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(result, sort_keys=True))],
                    structured_content=result,
                )
            finally:
                gateway.release_execution(capability.execution_id)

    async def _call_tool(
        ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        if params.name in KEPT_TOOLS:
            # Never the gateway, the per-call lock or a minted capability.
            return await asyncio.to_thread(
                _call_kept, params.name, dict(params.arguments or {}), {}
            )
        tool = f"{synthetic_tools.SERVER_NAME}/{params.name}"
        return await asyncio.to_thread(_call_locked, tool, dict(params.arguments or {}))

    return Server(synthetic_tools.SERVER_NAME, on_list_tools=_list_tools, on_call_tool=_call_tool)


def _error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _call_kept(
    name: str, arguments: dict[str, Any], specs: Mapping[str, Any]
) -> CallToolResult:
    """Answer one kept-program tool from the kept store; a search may also list the tools of the
    configured upstreams its approved matches name. Still never the gateway, a tool call or a
    model, and no event. Arguments must be exactly the schema's keys, each a str, else
    KEPT_INVALID_ARGS; an unloadable describe is its KeptLoadError reason value."""
    # Function-level, matching the module's cycle handling.
    from ad_mcp import kept_programs

    root = kept_programs.store_root()
    if name == KEPT_SEARCH_TOOL:
        if set(arguments) != {"word"} or type(arguments["word"]) is not str:
            return _error(KEPT_INVALID_ARGS)
        payload: dict[str, Any] = {"programs": kept_programs.search(root, arguments["word"], specs)}
    else:
        if set(arguments) != {"name", "version"} or any(
            type(arguments[k]) is not str for k in ("name", "version")
        ):
            return _error(KEPT_INVALID_ARGS)
        try:
            entry = kept_programs.describe(root, arguments["name"], arguments["version"])
        except kept_programs.KeptLoadError as exc:
            return _error(exc.reason.value)
        payload = {"program": entry}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, sort_keys=True))],
        structured_content=payload,
    )


# The server name a client sees when the upstream tools are served.
UPSTREAM_SERVER_NAME = "ad-mcp"


def _admitted_pairs(
    listings: Iterable[tuple[str, Sequence[Any]]],
    specs: Mapping[str, Any],
    pin_path: Path | None,
    writes_enabled: bool,
) -> dict[tuple[str, str], Any]:
    """(upstream, tool name) -> listed tool, for each listed tool that
    discovered_admission.decide_all admits against the recorded pins. Never writes a pin."""
    # Function-level: gateway -> tool_pins -> store -> contract -> gateway is a cycle.
    from ad_mcp import discovered_admission, tool_pins

    admitted: dict[tuple[str, str], Any] = {}
    for name, tools in listings:
        recorded: Mapping[str, Mapping[str, str]] = {}
        if pin_path is not None:
            try:
                recorded = tool_pins.read_pins(pin_path, name) or {}
            except tool_pins.PinStoreError:
                recorded = {}
        by_name = {t.name: t for t in tools}
        decisions = discovered_admission.decide_all(
            name,
            tools,
            recorded,
            specs[name].read_only_overrides,
            writes_enabled=writes_enabled,
        )
        for decision in decisions:
            if decision.refusal is None:
                admitted[(name, decision.tool)] = by_name[decision.tool]
    return admitted


def admitted_upstream_tools(
    connected: Sequence[Any],
    specs: Mapping[str, Any],
    pin_path: Path | None,
    writes_enabled: bool,
) -> dict[str, tuple[str, Any]]:
    """Exposed name -> (upstream, listed tool), sorted by name, for each tool of each connected
    upstream that discovered_admission.decide_all admits; raises exposed_names.ExposedNameError."""
    admitted = _admitted_pairs(
        ((u.name, u.tools) for u in connected), specs, pin_path, writes_enabled
    )
    names = exposed_names.build_exposed_names(admitted)
    return {n: (names[n][0], admitted[names[n]]) for n in sorted(names)}


# The stderr prefix upstream_startup.open_all writes at start-up.
_PREFIX = "ad-mcp: serve-stdio"


def _relist(
    connected: Sequence[Any], prefix: str = _PREFIX
) -> tuple[tuple[str, tuple[Any, ...]], ...]:
    """List every connected upstream concurrently, one thread each, each bounded only by its
    session's own read timeout. Returns (name, listed) in connected order for each that listed;
    one that raises HttpTransportError writes open_all's start-up line
    ``ad-mcp: serve-stdio: upstream_failed: NAME: KIND`` and is left out. Any other exception
    propagates."""
    # Function-level, and through upstream_startup (open_all's own failure type): the modules
    # that import http_transport are a fixed list (tests/test_http_transport.py), and
    # upstream_startup -> tool_pins -> store -> contract -> gateway is a cycle at import time.
    from ad_mcp import upstream_startup

    transport_error = upstream_startup.http_transport.HttpTransportError
    if not connected:
        return ()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(connected)) as pool:
        futures = [(u.name, pool.submit(u.session.list_tools)) for u in connected]
    listings: list[tuple[str, tuple[Any, ...]]] = []
    for name, future in futures:
        error = future.exception()
        if isinstance(error, transport_error):
            print(f"{prefix}: upstream_failed: {name}: {error.kind}", file=sys.stderr)
            continue
        if error is not None:
            raise error
        listings.append((name, tuple(future.result())))
    return tuple(listings)


class ServedList:
    """The upstream tool list the client was last served, recomputed on every tools/list.

    ``recompute`` re-lists every connected upstream (``_relist``), re-reads the recorded pins and
    admits (``_admitted_pairs``, never pins), and names through
    ``exposed_names.build_sticky_names``, so a name once served keeps its (server, tool) for the
    session. Each left-out name writes
    ``ad-mcp: serve-stdio: exposed_name_refused: REASON: "NAME"``. No lock is held while
    listing, only while swapping the list and the bound names."""

    def __init__(
        self,
        exposed: Mapping[str, tuple[str, Any]],
        connected: Sequence[Any],
        specs: Mapping[str, Any],
        pin_path: Path | None,
        writes_enabled: bool,
        prefix: str = _PREFIX,
    ) -> None:
        self._lock = threading.Lock()
        self._current: Mapping[str, tuple[str, Any]] = dict(exposed)
        self._bound: dict[str, tuple[str, str]] = {
            n: (server, tool.name) for n, (server, tool) in exposed.items()
        }
        self._connected = tuple(connected)
        self._specs = specs
        self._pin_path = pin_path
        self._writes_enabled = writes_enabled
        self._prefix = prefix

    def current(self) -> Mapping[str, tuple[str, Any]]:
        """The list last served."""
        with self._lock:
            return self._current

    def recompute(self) -> Mapping[str, tuple[str, Any]]:
        """Re-list, re-admit and re-name; becomes and returns the list now served."""
        admitted = _admitted_pairs(
            _relist(self._connected, self._prefix), self._specs, self._pin_path, self._writes_enabled
        )
        with self._lock:
            names, refused = exposed_names.build_sticky_names(admitted, self._bound)
            self._bound.update(names)
            self._current = {n: (names[n][0], admitted[names[n]]) for n in sorted(names)}
            current = self._current
        for error in refused:
            print(
                f"{self._prefix}: exposed_name_refused: {error.reason.value}: "
                f"{json.dumps(error.name, ensure_ascii=True)}",
                file=sys.stderr,
            )
        return current


def build_upstream_server(
    gateway: Gateway,
    served: ServedList,
    lifetime_s: float,
    clock: Callable[[], float],
    *,
    specs: Mapping[str, Any] | None = None,
    record_path: Path | None = None,
    kept_lookup: bool = False,
    host_caller: Callable[[Any, Mapping[str, Any]], str] | None = None,
) -> Server:
    """Build a low-level MCP server listing ``served`` recomputed on each tools/list, whose
    every call goes through ``gateway`` with a capability holding only the tool the most
    recently served list maps the name to, or none for an unmapped name. With specs and
    record_path given and an upstream declared allowed for code runs, KEPT_RUN_TOOL is also
    listed and answered by _run_kept under the same per-call lock.
    With kept_lookup, KEPT_TOOLS are also listed and answered by _call_kept, which runs
    nothing. With kept_lookup, specs lets the search judge what is runnable; specs without
    record_path never lists KEPT_RUN_TOOL. When set, host_caller names each tools/call's
    caller from that request's headers and ``_meta``, and its Refused ends the call with the
    reason."""
    run_listed = (
        specs is not None
        and record_path is not None
        and any(spec.code_runs_allowed is True for spec in specs.values())
    )

    async def _list_tools(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        # Off the event loop, and never under the per-call lock.
        exposed = await asyncio.to_thread(served.recompute)
        return ListToolsResult(
            tools=[
                Tool(
                    name=name,
                    description=tool.description,
                    input_schema=tool.input_schema,
                    output_schema=tool.output_schema,
                    annotations=tool.annotations,
                )
                for name, (_, tool) in exposed.items()
            ]
            + (
                [
                    Tool(
                        name=KEPT_RUN_TOOL,
                        description=KEPT_RUN_SPEC["description"],
                        input_schema=KEPT_RUN_SPEC["inputSchema"],
                        annotations=_KEPT_RUN_ANNOTATIONS,
                    )
                ]
                if run_listed
                else []
            )
            + [
                Tool(
                    name=name,
                    description=tool["description"],
                    input_schema=tool["inputSchema"],
                    annotations=_KEPT_ANNOTATIONS,
                )
                for name, tool in (KEPT_TOOLS if kept_lookup else {}).items()
            ]
        )

    # One lock per server: held only in the worker thread, for the whole of each call.
    lock = threading.Lock()

    def _call_kept_run(arguments: dict[str, Any], caller: str) -> CallToolResult:
        with lock:
            return _run_kept(arguments, specs, record_path, caller)

    def _call_locked(name: str, arguments: dict[str, Any], caller: str) -> CallToolResult:
        with lock:
            target = served.current().get(name)
            if target is None:
                tool, allowed = name, {}
            else:
                tool = f"{target[0]}/{target[1].name}"
                allowed = {tool: target[1].input_schema_sha256}
            capability = Capability(
                execution_id=str(uuid.uuid4()),
                allowed_tools=allowed,
                allowed_effects=ALLOWED_EFFECTS,
                deadline=clock() + lifetime_s,
                caller=caller,
            )
            try:
                try:
                    result = gateway.call_direct(capability, tool, arguments)
                except Refused as refused:
                    return _error(refused.text)
                except ExternalCallError as error:
                    # Already recorded by the gateway. Only the header-mismatch, input-required
                    # and output-schema ends reach the client by their typed reason; every other
                    # kind keeps the class-name text.
                    if error.kind in (
                        TransportKind.HEADER_MISMATCH,
                        TransportKind.INPUT_REQUIRED,
                        TransportKind.OUTPUT_SCHEMA_MISMATCH,
                    ):
                        return _error(error.kind.value)
                    return _error(f"tool_error: {type(error).__name__}")
                except Exception as error:  # noqa: BLE001
                    # Already recorded by the gateway as a tool_call with outcome error.
                    return _error(f"tool_error: {type(error).__name__}")
                payload: dict[str, Any] = {
                    "content": result["content"],
                    "isError": result.get("isError") is True,
                }
                if result["structuredContent"] is not None:
                    payload["structuredContent"] = result["structuredContent"]
                return CallToolResult.model_validate(payload)
            finally:
                gateway.release_execution(capability.execution_id)

    async def _call_tool(
        ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        # Set only by the network face's token check; None over stdio and with a start credential.
        # Passed on explicitly, so no later thread or call can name another caller.
        access = get_access_token()
        caller = _CALLER if access is None else access.subject
        if not caller:
            raise ValueError("the signed-in caller has no identifier")
        if host_caller is not None:
            try:
                caller = await asyncio.to_thread(host_caller, ctx.request.headers, params.meta or {})
            except Refused as refused:
                return _error(refused.reason)
        # Awaited on the event loop, holding no thread and no lock, so listings go on and a call
        # cancelled here is never forwarded.
        loaded = await asyncio.wrap_future(result_masking.start_load())
        # The SDK's JSON mode does not cancel a call whose HTTP client has gone.
        if ctx.request is not None and await ctx.request.is_disconnected():
            return _error(CLIENT_DISCONNECTED)
        # Every other call's own guard records and refuses a failed load.
        if not loaded and kept_lookup and params.name in KEPT_TOOLS:
            return _error(MASKING_FAILED)
        if run_listed and params.name == KEPT_RUN_TOOL:
            return await asyncio.to_thread(_call_kept_run, dict(params.arguments or {}), caller)
        if kept_lookup and params.name in KEPT_TOOLS:
            # Never the gateway, the per-call lock or a minted capability.
            return await asyncio.to_thread(
                _call_kept, params.name, dict(params.arguments or {}), specs or {}
            )
        return await asyncio.to_thread(
            _call_locked, params.name, dict(params.arguments or {}), caller
        )

    return Server(UPSTREAM_SERVER_NAME, on_list_tools=_list_tools, on_call_tool=_call_tool)


def open_upstream_gateway(
    record_path: Path,
    specs: Mapping[str, Any],
    connected: Sequence[Any],
    *,
    command: str = "serve-stdio",
    run_id: str = _SESSION_ID,
) -> tuple[Gateway, ServedList]:
    """Return the gateway over connected and the list first served.

    command starts each stderr line; run_id is the session and task id of every event. The
    caller closes the gateway. It starts the one background load of the personal data detector.
    Raises ServeConfigError.
    """
    # Function-level, matching the module's cycle handling.
    from ad_mcp import tool_pins

    loaded = settings.load_settings()
    pin_path = Path(loaded.tool_pin_path) if loaded.tool_pin_path else None
    try:
        exposed = admitted_upstream_tools(connected, specs, pin_path, loaded.writes_enabled)
    except exposed_names.ExposedNameError as exc:
        raise ServeConfigError(
            f"{command}: exposed_name_refused: {exc.reason.value}: "
            f"{json.dumps(exc.name, ensure_ascii=True)}"
        ) from exc
    try:
        gateway = Gateway(
            catalog.build_catalog(),
            record_path,
            run_id,
            run_id,
            _CALLER,
            discovered_sessions={u.name: u.session for u in connected},
            discovered_overrides={u.name: specs[u.name].read_only_overrides for u in connected},
            discovered_identities={
                u.name: tool_pins.identity_digest(specs[u.name]) for u in connected
            },
            tool_pin_path=pin_path,
            discovered_credentials=tuple(specs[n].credential for n in sorted(specs)),
        )
    except ValueError as exc:
        raise ServeConfigError(str(exc)) from exc
    # Both faces that serve upstream tools start here; the handshake and the listing do not wait.
    result_masking.start_load()
    return gateway, ServedList(
        exposed,
        connected,
        specs,
        pin_path,
        loaded.writes_enabled,
        prefix=f"ad-mcp: {command}",
    )


def serve(
    record_path: Path,
    allowed_tools: tuple[str, ...] = DEFAULT_ALLOWED_TOOLS,
    lifetime_s: float = DEFAULT_LIFETIME_S,
    specs: Mapping[str, Any] | None = None,
    connected: Sequence[Any] = (),
) -> None:
    """Serve over stdio until the client disconnects.

    Without specs: the synthetic tools, exactly as before. With specs (a loaded external
    config): connected's admitted tools, named <server>__<tool>, KEPT_TOOLS, and KEPT_RUN_TOOL
    when an upstream is declared allowed for code runs; the synthetic tools and allowed_tools
    are not used.
    """
    if specs is None:
        tool_catalog = catalog.build_catalog()
        # Validated before anything starts, so a bad allow list never opens stdio.
        mint = capability_minter(tool_catalog, allowed_tools, lifetime_s, time.monotonic)
        gateway = Gateway(tool_catalog, record_path, _SESSION_ID, _TASK_ID, _CALLER)
        try:
            asyncio.run(_run_stdio(build_server(gateway, mint)))
        finally:
            gateway.close()
        return
    if lifetime_s <= 0:
        raise ServeConfigError(f"lifetime must be positive: {lifetime_s}")
    gateway, served = open_upstream_gateway(record_path, specs, connected)
    try:
        asyncio.run(
            _run_stdio(
                build_upstream_server(
                    gateway,
                    served,
                    lifetime_s,
                    time.monotonic,
                    specs=specs,
                    record_path=record_path,
                    kept_lookup=True,
                )
            )
        )
    finally:
        gateway.close()


async def _run_stdio(server: Server) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
