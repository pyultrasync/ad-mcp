"""The operator's call sheet for one configured upstream: one JSON document per run.

Pure: no I/O, no environment read, no setting load and no model call. The caller
(``ad-mcp call-sheet``) lists the upstream, reads its pins and resolves the run limits; this
module only shapes what it is given.

Each listed tool gets one entry, sorted by tool name. Admission is decided exactly as a
``run-operation`` run decides it: ``discovered_admission.admit_operation_tool`` with the
listing's own hash as the declared hash, then ``discovered_admission.schema_refusal``. A
refused entry carries only the tool's name and the typed refusal. An admitted entry carries
the call name, description, schemas, pin fingerprint, the dependency entry to declare, the
result shapes (from ``gateway.discovered_result``) and the calling convention.

``to_json`` escapes every control and non-ASCII character, so server text appears only
escaped inside one JSON document.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from types import SimpleNamespace
from typing import Any

from ad_mcp import discovered_admission, external_admission, gateway, tool_pins

SHEET_VERSION = 1
# The upstream-joined run convention: the runner forces record_values off and discards print
# output for a run whose gateway is joined to an upstream.
CALLING_CONVENTION: dict[str, Any] = {
    "entrypoint_signature": "<entrypoint>(tools, args)",
    "call": "tools.call(<call_name>, <arguments object>)",
    "executor": "monty",
    "dependency_effect_class": "read_only",
    "record_values": False,
    "print_output": "discarded",
}


def build_call_sheet(
    upstream: str,
    listed: Iterable[Any],
    recorded: Mapping[str, Mapping[str, str]],
    overrides: Mapping[str, bool],
    limits: Mapping[str, Any],
) -> dict[str, Any]:
    """One call sheet for ``upstream`` from its listing, its recorded pins, the config's
    read-only declarations and the run limits."""
    entries: list[dict[str, Any]] = []
    for tool in sorted(listed, key=lambda t: t.name):
        declared = external_admission.listed_schema_sha256(tool.input_schema)
        refusal = discovered_admission.admit_operation_tool(
            upstream, tool, declared, {upstream: recorded}, {upstream: overrides}
        )
        if refusal is None:
            refusal = discovered_admission.schema_refusal(tool.input_schema)
        if refusal is not None:
            entries.append({"tool": tool.name, "admission": "refused", "refusal": refusal.value})
            continue
        call_name = f"{upstream}/{tool.name}"
        entries.append(
            {
                "tool": tool.name,
                "admission": "admitted",
                "call_name": call_name,
                "description": tool.description,
                "input_schema": tool.input_schema,
                "output_schema": tool.output_schema,
                "fingerprint": tool_pins.fingerprint(tool),
                "dependency": {
                    "tool": call_name,
                    "schema_sha256": declared,
                    "effect_class": "read_only",
                },
                "result_shapes": _result_shapes(),
                "calling_convention": dict(CALLING_CONVENTION),
            }
        )
    return {
        "call_sheet_version": SHEET_VERSION,
        "upstream": upstream,
        "limits": dict(limits),
        "tools": entries,
    }


def _result_shapes() -> dict[str, Any]:
    """The keys operation code receives for a success and a server-flagged error."""
    ok = gateway.discovered_result(
        SimpleNamespace(content=[], structured_content=None, is_error=False)
    )
    err = gateway.discovered_result(
        SimpleNamespace(content=[], structured_content=None, is_error=True)
    )
    return {
        "success": {
            "keys": sorted(ok),
            "structuredContent": gateway.PROGRAM_STRUCTURED_CONTENT,
        },
        "server_flagged_error": {"keys": sorted(err), "isError": err["isError"]},
    }


def to_json(sheet: Mapping[str, Any]) -> str:
    """One line of JSON with every control and non-ASCII character escaped."""
    return json.dumps(sheet, ensure_ascii=True, sort_keys=True).replace("\x7f", "\\u007f")
