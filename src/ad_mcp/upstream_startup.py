"""Opens every upstream that ``external_config.load_upstreams`` returned when ``serve-stdio``
starts, and pins each listing on first connect through ``tool_pins.check_listing``.

Report only: pinning does nothing while ``AD_MCP_TOOL_PIN_PATH`` is unset. An upstream that
fails writes exactly one stderr line and is skipped. ``mcp_server.serve`` exposes the connected
upstreams' admitted tools to the client, every call through the gateway.
``repin`` re-pins one named upstream's whole listing for ``ad-mcp repin-tools NAME``.
Each connected upstream writes exactly one stderr line
``ad-mcp: serve-stdio: annotation_only_read_only: NAME: COUNT``, its count of listed tools
read-only only by their own annotation; a failed upstream writes none.
Each connected upstream also writes exactly one stderr line
``ad-mcp: serve-stdio: unevaluable_input_schema: NAME: COUNT``, its count of listed tools
``discovered_admission.unevaluable_tools`` marks; a failed upstream writes none.
Opening and listing run concurrently, one thread per upstream; pins and stderr lines are
written afterwards one upstream at a time in name order.
Before any upstream is opened, one whose recorded identity differs from identity_digest of its
config (tool_pins.identity_changed) writes exactly one stderr line
``ad-mcp: serve-stdio: upstream_skipped: NAME: discovered_identity_changed`` and is never
opened; the others still open.
"""

import concurrent.futures
import sys
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import discovered_admission, http_transport, list_upstream_tools, settings, tool_pins
from ad_mcp.external_config import UpstreamSpec

_PREFIX = "ad-mcp: serve-stdio"


@dataclass(frozen=True)
class ConnectedUpstream:
    """One upstream that opened and listed: its open session and the tools it listed."""

    name: str
    session: Any
    tools: tuple[http_transport.ListedTool, ...]


@dataclass(frozen=True)
class _Opened:
    """One upstream a worker opened and listed; ``own`` still holds its open session."""

    own: ExitStack
    session: Any
    listed: tuple[http_transport.ListedTool, ...]


def _open_one(spec: UpstreamSpec) -> _Opened | http_transport.HttpTransportError:
    """Open and list one upstream. No pin and no print: this runs on a worker thread."""
    own = ExitStack()
    try:
        session = own.enter_context(list_upstream_tools.open_spec(spec))
        listed = tuple(session.list_tools())
    except http_transport.HttpTransportError as exc:
        own.close()
        return exc
    except BaseException:
        own.close()
        raise
    return _Opened(own, session, listed)


def open_all(
    specs: Mapping[str, UpstreamSpec],
    stack: ExitStack,
    env: dict[str, str] | None = None,
    *,
    prefix: str = _PREFIX,
) -> tuple[ConnectedUpstream, ...]:
    """Open and list every upstream concurrently, then pin, report and keep each in name order.
    A connected one stays open until ``stack`` exits; a failed one is closed.
    ``prefix`` starts every stderr line: it names the serving command."""
    location = settings.load_settings(env).tool_pin_path
    pin_path = None if location == "" else Path(location)
    names: list[str] = []
    for name in sorted(specs):
        if tool_pins.identity_changed(pin_path, name, specs[name]):
            reason = discovered_admission.DiscoveredRefusal.IDENTITY_CHANGED.value
            print(f"{prefix}: upstream_skipped: {name}: {reason}", file=sys.stderr)
            continue
        names.append(name)
    if not names:
        return ()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(names)) as pool:
        futures = [pool.submit(_open_one, specs[name]) for name in names]
    errors = [error for error in (f.exception() for f in futures) if error is not None]
    if errors:
        for future in futures:
            if future.exception() is None and isinstance(future.result(), _Opened):
                future.result().own.close()
        raise errors[0]
    outcomes = [f.result() for f in futures]
    # Opened sessions not yet handed to ``stack`` or closed.
    pending = [o for o in outcomes if isinstance(o, _Opened)]
    connected: list[ConnectedUpstream] = []
    try:
        for name, outcome in zip(names, outcomes, strict=True):
            if isinstance(outcome, http_transport.HttpTransportError):
                print(f"{prefix}: upstream_failed: {name}: {outcome.kind}", file=sys.stderr)
                continue
            try:
                tool_pins.check_listing(
                    name, outcome.listed, env, identity=tool_pins.identity_digest(specs[name])
                )
            except tool_pins.PinStoreError as exc:
                pending.remove(outcome)
                outcome.own.close()
                print(f"{prefix}: tool_pin_refused: {name}: {exc.reason.value}", file=sys.stderr)
                continue
            stack.callback(outcome.own.close)
            pending.remove(outcome)
            connected.append(ConnectedUpstream(name, outcome.session, outcome.listed))
            overrides = specs[name].read_only_overrides
            count = sum(
                1
                for t in outcome.listed
                if discovered_admission.read_only_source(t, overrides)
                is discovered_admission.ReadOnlySource.ANNOTATION
            )
            print(f"{prefix}: annotation_only_read_only: {name}: {count}", file=sys.stderr)
            unevaluable = len(discovered_admission.unevaluable_tools(outcome.listed))
            print(f"{prefix}: unevaluable_input_schema: {name}: {unevaluable}", file=sys.stderr)
    except BaseException:
        for outcome in pending:
            outcome.own.close()
        raise
    return tuple(connected)


class RepinRefusal(str, Enum):
    UNKNOWN_UPSTREAM = "unknown_upstream"


class RepinRefused(Exception):
    """A typed refusal; the message is the reason's value, never the name given."""

    def __init__(self, reason: RepinRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


def repin(
    specs: Mapping[str, UpstreamSpec], name: str, path: Path, repo_root: Path | None = None
) -> tuple[tool_pins.PinChange, ...]:
    """Accept the named upstream's whole current listing, the set open_all pins on its first
    start (tool_pins.pins_of of every listed tool), and overwrite only its pins. An unknown
    name is refused before the pin file is opened or any session starts; a pin or transport
    failure writes nothing. It also records the upstream's identity digest from its current
    config."""
    if name not in specs:
        raise RepinRefused(RepinRefusal.UNKNOWN_UPSTREAM)
    stored = tool_pins.read_pins(path, name, repo_root)
    with list_upstream_tools.open_spec(specs[name]) as session:
        listed = tuple(session.list_tools())
    accepted = tool_pins.diff(stored or {}, listed)
    tool_pins.write_pins(
        path,
        name,
        tool_pins.pins_of(listed),
        repo_root,
        identity=tool_pins.identity_digest(specs[name]),
    )
    return accepted
