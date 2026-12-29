"""The read-only view behind ``ad-mcp show-kept-program NAME VERSION``: one kept program's code,
each tool it calls with the pin stored when it was kept and the current one, and its run count.

Writes nothing to the kept store, the pin file or any record, and runs no program. The only
upstream traffic is a tool listing of the upstreams the program names; an upstream whose
recorded identity changed is not opened. A pin here is the stored dependency ``schema_sha256``,
external_admission.listed_schema_sha256 of the tool's input schema; the pin file's digests use
another form and are not compared. With AD_MCP_TOOL_LISTING_RECORD_PATH set, a listing over HTTP
is observed there, as every listing is. ``render_page`` renders the same entry and pins, plus the
approval verdict, as the static page of ``ad-mcp write-kept-program-page``, with no run count.
"""

from __future__ import annotations

import html
import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import external_config, kept_approval, record, settings, tool_pins

NOT_COUNTED = "not counted: no record files read"
COVERAGE = (
    "runs recorded elsewhere or already erased are not counted, so this is not a lifetime total"
)
PIN_SCOPE = (
    "sha256 of the input schema only; a changed output schema, annotations or description "
    "is not shown"
)


class PinStatus(str, Enum):
    UNCHANGED = "unchanged"
    CHANGED = "changed"
    NOT_LISTED = "not_listed"
    NOT_RECORDED = "not_recorded"
    NOT_CHECKED = "not_checked"


class FileProblem(str, Enum):
    MISSING = "missing"
    NOT_A_REGULAR_FILE = "not_a_regular_file"
    UNREADABLE = "unreadable"
    NOT_A_RECORD = "not_an_execution_record"


@dataclass(frozen=True)
class ToolPin:
    """One tool's kept and current pin; ``reason`` says why the current one was not checked."""

    tool: str
    kept: str | None
    current: str | None
    status: PinStatus
    reason: str | None = None


@dataclass(frozen=True)
class RunCount:
    """Matching attempt events; ``runs`` is None when no record file was read."""

    runs: int | None
    files_read: int
    lines_unreadable: int
    problems: tuple[tuple[Path, FileProblem], ...]


def _kept_pins(entry: dict[str, Any]) -> dict[str, str | None]:
    """Each tool the program calls, sorted, with the pin stored at keep time or None."""
    pins: dict[str, str | None] = dict.fromkeys(entry["called_tools"])
    dependencies = entry["operation"].get("dependencies")
    for dependency in dependencies if type(dependencies) is list else ():
        if type(dependency) is dict and type(dependency.get("tool")) is str:
            pin = dependency.get("schema_sha256")
            pins[dependency["tool"]] = pin if type(pin) is str else None
    return dict(sorted(pins.items()))


def _current_pins(upstream: str) -> dict[str, str] | str:
    """The upstream's live listing as tool to pin, or the value-free reason it was not checked."""
    try:
        specs = external_config.load_upstreams(only=upstream)
    except external_config.ConfigError as exc:
        return f"invalid_config:{exc.reason.value}"
    if isinstance(specs, external_config.NotConfigured):
        return "not_configured"
    if upstream not in specs:
        return "unknown_upstream"
    # Imported only once a config is loaded, so the unconfigured path loads no MCP SDK.
    from ad_mcp import (
        discovered_admission,
        external_admission,
        list_upstream_tools,
        upstream_capture,
    )

    location = settings.load_settings().tool_pin_path
    pin_path = Path(location) if location != "" else None
    if tool_pins.identity_changed(pin_path, upstream, specs[upstream]):
        return discovered_admission.DiscoveredRefusal.IDENTITY_CHANGED.value
    try:
        with list_upstream_tools.open_spec(specs[upstream]) as session:
            listed = session.list_tools()
    # Reached through list_upstream_tools: tests/test_http_transport.py holds the closed list
    # of the modules that import http_transport.
    except list_upstream_tools.http_transport.HttpTransportError as exc:
        return f"transport_failed:{exc.kind}"
    except upstream_capture.CaptureRefused as exc:
        return f"capture_refused:{exc.reason.value}"
    return {t.name: external_admission.listed_schema_sha256(t.input_schema) for t in listed}


def compare_pins(entry: dict[str, Any]) -> list[ToolPin]:
    """Each tool of the kept entry with its kept pin, current pin and status, sorted by tool."""
    kept = _kept_pins(entry)
    current = {u: _current_pins(u) for u in sorted({tool.partition("/")[0] for tool in kept})}
    rows = []
    for tool, pin in kept.items():
        upstream, _, bare = tool.partition("/")
        found = current[upstream]
        if isinstance(found, str):
            rows.append(ToolPin(tool, pin, None, PinStatus.NOT_CHECKED, found))
            continue
        now = found.get(bare)
        if now is None:
            status = PinStatus.NOT_LISTED
        elif pin is None:
            status = PinStatus.NOT_RECORDED
        else:
            status = PinStatus.UNCHANGED if now == pin else PinStatus.CHANGED
        rows.append(ToolPin(tool, pin, now, status))
    return rows


def _is_event(value: object) -> bool:
    return (
        type(value) is dict and type(value.get("kind")) is str and type(value.get("ts")) is str
    )


def count_runs(code_sha256: str, folder: Path, named: Iterable[Path]) -> RunCount:
    """Count the ``attempt`` events of ``code_sha256`` in every file under ``folder`` and every
    ``named`` file, each resolved path read once. A missing ``folder`` is no problem and is never
    created. Reads only; directory symlinks are not followed."""
    problems: dict[Path, FileProblem] = {}
    paths: list[Path] = []

    def unwalkable(error: OSError) -> None:
        problems[Path(error.filename)] = FileProblem.UNREADABLE

    if folder.is_dir():
        for dirpath, dirnames, filenames in os.walk(folder, onerror=unwalkable):
            dirnames.sort()
            paths.extend(Path(dirpath) / name for name in sorted(filenames))
    paths.extend(named)
    seen: set[Path] = set()
    runs = files_read = lines_unreadable = 0
    for path in paths:
        try:
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            if not resolved.exists():
                problems[path] = FileProblem.MISSING
                continue
            if not resolved.is_file():
                problems[path] = FileProblem.NOT_A_REGULAR_FILE
                continue
            parsed, damaged = record.read_skipping_damaged(resolved)
        except (OSError, RuntimeError, ValueError):
            problems[path] = FileProblem.UNREADABLE
            continue
        events = [e for e in parsed if _is_event(e)]
        if not events:
            problems[path] = FileProblem.NOT_A_RECORD
            continue
        files_read += 1
        lines_unreadable += damaged + len(parsed) - len(events)
        runs += sum(
            1
            for e in events
            if e["kind"] == "attempt"
            and type(e.get("operation")) is dict
            and e["operation"].get("code_sha256") == code_sha256
        )
    return RunCount(
        runs if files_read else None, files_read, lines_unreadable, tuple(problems.items())
    )


def _shown(text: str) -> str:
    """The text bare when it is printable ASCII without spaces, else as an ASCII JSON string."""
    if text != "" and text.isascii() and text.isprintable() and " " not in text:
        return text
    return json.dumps(text, ensure_ascii=True)


def render(entry: dict[str, Any], pins: list[ToolPin], count: RunCount) -> str:
    """The whole report. The code comes last, exactly as stored, so it cannot imitate a line
    above it; code holding a character a terminal could act on or hide (anything not printable
    but newline and tab) is shown as one JSON string instead, under ``code_json:``."""
    need = "none" if entry["need"] is None else json.dumps(entry["need"], ensure_ascii=True)
    lines = [f"{k}: {_shown(entry[k])}" for k in ("name", "version", "code_origin", "code_sha256")]
    lines.append(f"trust_tier: {_shown(entry['trust_tier'])} (as stored; approval not checked)")
    lines.append(f"need: {need}")
    lines.append(f"tools: {len(pins)}")
    for p in pins:
        reason = "" if p.reason is None else f" reason={_shown(p.reason)}"
        missing = "not_checked" if p.status is PinStatus.NOT_CHECKED else "not_listed"
        lines.append(
            f"tool: {_shown(p.tool)} status={p.status.value} "
            f"kept_pin={'not_recorded' if p.kept is None else _shown(p.kept)} "
            f"current_pin={missing if p.current is None else p.current}{reason}"
        )
    lines.append(f"pin_scope: {PIN_SCOPE}")
    lines.append(f"runs: {NOT_COUNTED if count.runs is None else count.runs}")
    lines.append(f"record_files_read: {count.files_read}")
    lines.append(f"record_files_not_read: {len(count.problems)}")
    lines.append(f"record_lines_not_read: {count.lines_unreadable}")
    lines += [f"record_not_read: {_shown(str(p))}: {why.value}" for p, why in count.problems]
    lines.append(f"runs_coverage: {COVERAGE}")
    code = entry["operation"]["code"]
    if all(c in "\n\t" or c.isprintable() for c in code):
        lines += ["code:", code]
    else:
        lines += ["code_json:", json.dumps(code, ensure_ascii=True)]
    return "\n".join(lines)


_PAGE_STATUS: dict[PinStatus, str] = {
    PinStatus.UNCHANGED: "unchanged",
    PinStatus.CHANGED: "changed",
    PinStatus.NOT_LISTED: "not listed",
    PinStatus.NOT_CHECKED: "not checked",
    PinStatus.NOT_RECORDED: "not checked",
}


def _page_text(text: str) -> str:
    """The text escaped for HTML element text; text holding a character that is not printable,
    newline or tab becomes one ASCII JSON string first, as ``render`` does for code."""
    plain = all(c in "\n\t" or c.isprintable() for c in text)
    return html.escape(text if plain else json.dumps(text, ensure_ascii=True), quote=True)


def _page_row(pin: ToolPin) -> str:
    reason = "no stored fingerprint" if pin.status is PinStatus.NOT_RECORDED else pin.reason or ""
    cells = (
        pin.tool,
        "not recorded" if pin.kept is None else pin.kept,
        "not obtained" if pin.current is None else pin.current,
        _PAGE_STATUS[pin.status],
        reason,
    )
    return '<tr class="tool">' + "".join(f"<td>{_page_text(c)}</td>" for c in cells) + "</tr>"


def render_page(entry: dict[str, Any], pins: list[ToolPin], verdict: object) -> str:
    """One self-contained static HTML review page. ``verdict`` is what kept_approval.decide
    returned. Every stored or upstream value is escaped and placed only in element text."""
    if isinstance(verdict, kept_approval.Approved):
        approval = f"approved ({verdict.kind.value} key)"
    else:
        approval = f"not approved: {verdict.value}"
    need = "none" if entry["need"] is None else entry["need"]
    hash_head = f'<span id="hash-head">{_page_text(entry["code_sha256"][:-6])}</span>'
    hash_tail = f'<span id="hash-tail">{_page_text(entry["code_sha256"][-6:])}</span>'
    lines = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        "<title>Kept program review</title>",
        "<style>",
        "body { font-family: sans-serif; margin: 2em; }",
        "td, th { border: 1px solid #999; padding: 0.3em; text-align: left; }",
        "td, #hash { font-family: monospace; overflow-wrap: anywhere; }",
        "#need, #code { white-space: pre-wrap; overflow-wrap: anywhere; }",
        "#hash-tail { font-weight: bold; }",
        "</style>",
        "</head>",
        "<body>",
        "<h1>Kept program review</h1>",
        f"<p>Name: {_page_text(entry['name'])}</p>",
        f"<p>Version: {_page_text(entry['version'])}</p>",
        f"<p>Code origin: {_page_text(entry['code_origin'])}</p>",
        f"<p>Trust tier (as stored): {_page_text(entry['trust_tier'])}</p>",
        "<h2>Stated need</h2>",
        f'<p id="need">{_page_text(need)}</p>',
        "<h2>Approval</h2>",
        f'<p id="approval">{_page_text(approval)}</p>',
        "<h2>Code hash (sha256)</h2>",
        f'<p id="hash">{hash_head}{hash_tail}</p>',
        "<h2>Tools</h2>",
        "<table>",
        "<tr>",
        "<th>Tool</th><th>Stored fingerprint</th><th>Current fingerprint</th>",
        "<th>Status</th><th>Reason</th>",
        "</tr>",
        *(_page_row(p) for p in pins),
        "</table>",
        f"<p>Fingerprint: {_page_text(PIN_SCOPE)}.</p>",
        "<h2>Code</h2>",
        # An HTML parser drops the first newline after <pre>, so the code's own one survives.
        f'<pre id="code">\n{_page_text(entry["operation"]["code"])}</pre>',
        "<p>This page only informs; it approves nothing.</p>",
        "</body>",
        "</html>",
    ]
    return "\n".join(lines) + "\n"
