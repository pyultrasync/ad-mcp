"""The shared drift mutator table for the drift battery.

Hermetic: the upstream is the stdio stub written under tmp_path, the pin file is under
tmp_path, and writes are off (AD_MCP_WRITES_ENABLED is deleted by ``baseline``).

The product names its reasons in ``tool_pins.ChangeReason`` and ``attended_reuse.MissReason``,
and the table's keys are those members, never strings. "Missing or rewritten" is ONE product
code, ``MissReason.PIN_REWRITTEN``: the cache's lookup compares ``recorded_pins.get(...)``
against its snapshot with ``!=``, so a missing pin also reads PIN_REWRITTEN. "Annotations or
description" is TWO product codes, ``ChangeReason.ANNOTATIONS_CHANGED`` and
``ChangeReason.DESCRIPTION_CHANGED``.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from test_e2e_serve_stdio_upstreams import OUTPUT, _tool
from test_run_operation_named_upstreams import _repin, _setup

from ad_mcp import external_config, list_upstream_tools, tool_pins
from ad_mcp.attended_reuse import MissReason
from ad_mcp.tool_pins import ChangeReason

UPSTREAM = "alpha"
TOOL = "fetch"
DERIVED = ("alpha/fetch",)
# The reuse paths the battery covers, in battery order: CLI rerun of reviewed operations, session
# cache, rerun by name of kept model-written programs.
PATHS = ("cli_rerun", "session_cache", "kept_rerun")


def pins_path(tmp_path) -> Path:
    """The pin file ``_setup`` names as AD_MCP_TOOL_PIN_PATH."""
    return tmp_path / "pins.json"


def baseline(tmp_path, monkeypatch, entries=None) -> Path:
    """Write the stubs and config, pin the upstream as listed, writes off; return the stubs root."""
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    root = _setup(tmp_path, monkeypatch, entries)
    _repin(tmp_path, UPSTREAM)
    return root


def _write_tool(root: Path, **fields: Any) -> None:
    tool = {**_tool("synthetic alpha fetch"), **fields}
    (root / UPSTREAM / "tools.json").write_text(json.dumps({TOOL: tool}), encoding="utf-8")


def tool_removed(root: Path, pins: Path) -> None:
    (root / UPSTREAM / "tools.json").write_text(json.dumps({}), encoding="utf-8")


def input_schema_changed(root: Path, pins: Path) -> None:
    _write_tool(
        root,
        inputSchema={
            "type": "object",
            "properties": {"n": {"type": "integer"}, "m": {"type": "string"}},
        },
    )


def output_schema_changed(root: Path, pins: Path) -> None:
    _write_tool(
        root,
        outputSchema={**OUTPUT, "properties": {**OUTPUT["properties"], "m": {"type": "string"}}},
    )


def annotations_changed(root: Path, pins: Path) -> None:
    _write_tool(root, annotations={"readOnlyHint": True, "openWorldHint": True})


def description_changed(root: Path, pins: Path) -> None:
    _write_tool(root, description="a changed alpha fetch")


def pin_rewritten(root: Path, pins: Path) -> None:
    p = tool_pins.read_pins(pins, UPSTREAM)
    p[TOOL] = {k: "0" * 64 for k in p[TOOL]}
    tool_pins.write_pins(pins, UPSTREAM, p)


def identity_changed(root: Path, pins: Path) -> None:
    tool_pins.write_pins(pins, UPSTREAM, tool_pins.read_pins(pins, UPSTREAM), identity="0" * 64)


MUTATORS: dict[ChangeReason | MissReason, Callable[[Path, Path], None]] = {
    ChangeReason.TOOL_REMOVED: tool_removed,
    ChangeReason.INPUT_SCHEMA_CHANGED: input_schema_changed,
    ChangeReason.OUTPUT_SCHEMA_CHANGED: output_schema_changed,
    ChangeReason.ANNOTATIONS_CHANGED: annotations_changed,
    ChangeReason.DESCRIPTION_CHANGED: description_changed,
    MissReason.PIN_REWRITTEN: pin_rewritten,
    MissReason.IDENTITY_CHANGED: identity_changed,
}

EXCLUDED: dict[ChangeReason | MissReason, str] = {
    ChangeReason.TOOL_ADDED: "a new tool is not a used tool's drift",
    MissReason.NOT_RECORDED: "no kept entry, not a drift",
    MissReason.LISTING_DRIFTED: "the cache's umbrella for every ChangeReason listing drift",
}


def expected_miss(reason: ChangeReason | MissReason) -> MissReason:
    """The cache miss a drift reason must produce."""
    return reason if isinstance(reason, MissReason) else MissReason.LISTING_DRIFTED


def listing() -> dict[str, dict[str, Any]]:
    """The upstream's current listing, keyed by upstream then tool name."""
    spec = external_config.load_upstreams()[UPSTREAM]
    with list_upstream_tools.open_spec(spec) as s:
        return {UPSTREAM: {t.name: t for t in s.list_tools()}}


def snapshot(pins: Path) -> tuple[dict, dict]:
    """The recorded pins and identity, as the session cache records and looks them up."""
    return (
        tool_pins.recorded_pins(str(pins), [UPSTREAM]),
        {UPSTREAM: tool_pins.read_identity(pins, UPSTREAM)},
    )
