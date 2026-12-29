"""ad-mcp list-upstream-tools: list every configured upstream's tools and print one line per
tool. Writes nothing: no pin file, no config, no record, and makes no call except the tool
listing."""

from __future__ import annotations

import json
import string
from collections.abc import Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from ad_mcp import (
    discovered_admission,
    exposed_names,
    http_transport,
    pin_entries,
    tool_pins,
    upstream_code_run_gate,
    upstream_session,
)
from ad_mcp.discovered_admission import DiscoveredRefusal
from ad_mcp.external_config import StdioCommand, Transport, UpstreamSpec
from ad_mcp.gateway import ModelCodeRefusal

_SAFE_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "_-./:")


def _shown(name: str) -> str:
    """The name bare when every character is safe, else as an ASCII JSON string."""
    if name != "" and set(name) <= _SAFE_NAME_CHARS:
        return name
    return json.dumps(name, ensure_ascii=True)


def open_spec(spec: UpstreamSpec) -> AbstractContextManager[Any]:
    """Open one upstream's session over its configured transport."""
    if spec.transport is Transport.STDIO:
        return upstream_session.open_stdio_session(
            StdioCommand(spec.command, spec.args, spec.env)
        )
    return http_transport.open_session(
        spec.url,
        transport=pin_entries._default_transport(),
        credential=spec.credential.reveal() if spec.credential is not None else None,
    )


def tool_lines(
    upstream: str,
    listed,
    recorded: Mapping[str, Mapping[str, str]],
    overrides: Mapping[str, bool],
) -> list[str]:
    """One line per listed tool, in decide_all's order. A tool unevaluable_tools marks ends with
    unevaluable_schema=<reason>, whatever its pin state."""
    by_name = {t.name: t for t in listed}
    marks = dict(discovered_admission.unevaluable_tools(listed))
    lines = []
    for decision in discovered_admission.decide_all(upstream, listed, recorded, overrides):
        read_only = decision.refusal is not DiscoveredRefusal.NOT_READ_ONLY
        fp = tool_pins.fingerprint(by_name[decision.tool])
        admission = "admitted" if decision.refusal is None else decision.refusal.value
        source = discovered_admission.read_only_source(by_name[decision.tool], overrides)
        shown_source = "" if source is None else f" read_only_source={source.value}"
        mark = marks.get(decision.tool)
        shown_mark = "" if mark is None else f" unevaluable_schema={mark.value}"
        lines.append(
            f"{_shown(upstream)} {_shown(decision.tool)} "
            f"read_only={'true' if read_only else 'false'}{shown_source} admission={admission} "
            f"input_schema={fp['input_schema']} output_schema={fp['output_schema']} "
            f"annotations={fp['annotations']} "
            f"description={tool_pins.description_digest(by_name[decision.tool])}{shown_mark}"
        )
    return lines


def report(
    specs: Mapping[str, UpstreamSpec], pin_path: Path | None
) -> tuple[list[str], list[str]]:
    """The stdout and stderr lines for every upstream. Every upstream's pins are read before
    any session opens, and a PinStoreError propagates. The admitted tools' exposed names are
    checked by `exposed_names.build_exposed_names`; a refusal is one typed stderr line (so the
    command exits 1)."""
    recorded = {
        name: (tool_pins.read_pins(pin_path, name) or {}) if pin_path is not None else {}
        for name in sorted(specs)
    }
    out: list[str] = []
    err: list[str] = []
    admitted: list[tuple[str, str]] = []
    for name in sorted(specs):
        try:
            with open_spec(specs[name]) as session:
                listed = session.list_tools()
        except http_transport.HttpTransportError as exc:
            err.append(f"ad-mcp: list-upstream-tools: transport_failed: {name}: {exc.kind}")
            continue
        out.extend(tool_lines(name, listed, recorded[name], specs[name].read_only_overrides))
        admitted.extend(
            (name, d.tool)
            for d in discovered_admission.decide_all(
                name, listed, recorded[name], specs[name].read_only_overrides
            )
            if d.refusal is None
        )
    try:
        exposed_names.build_exposed_names(admitted)
    except exposed_names.ExposedNameError as exc:
        err.append(
            f"ad-mcp: list-upstream-tools: exposed_name_refused: {exc.reason.value}: "
            f"{_shown(exc.name)}"
        )
    return out, err


def code_run_lines(specs: Mapping[str, UpstreamSpec]) -> list[str]:
    """Three stderr lines per configured upstream, in name order: its code-run declaration,
    whether `ad-mcp run-attended-code` may run code on it, and that every other entry is refused
    model_code_upstream_joined; then, when any upstream is configured, three closing lines: what
    the per-call gate checks, what stays refused on every path and what is not checked. Opens
    nothing and calls nothing."""
    gate = upstream_code_run_gate
    head = "ad-mcp: list-upstream-tools: code_runs_"
    joined = ModelCodeRefusal.UPSTREAM_JOINED.value
    lines = []
    for name in sorted(specs):
        shown = _shown(name)
        if specs[name].code_runs_allowed is True:
            lines.append(f"{head}declared: {shown}: allowed")
            lines.append(f"{head}admissible: {shown}: run-attended-code")
        else:
            lines.append(f"{head}declared: {shown}: not_declared")
            lines.append(
                f"{head}refused: {shown}: run-attended-code: "
                f"{gate.GateRefusal.UPSTREAM_NOT_DECLARED.value}"
            )
        lines.append(f"{head}refused: {shown}: other_entries: {joined}")
    if lines:
        lines.append(
            f"{head}checked: declaration derived_list operator_read_only pin_match "
            f"writes_judged_off cross_run_call_bound call_limit={gate.CALL_LIMIT} "
            "value_free_record"
        )
        lines.append(f"{head}still_refused: write delete publish")
        lines.append(
            f"{head}unchecked: containment_gate_recorded "
            "read_only_declaration_true server_identity sandbox_os_bound"
        )
    return lines
