"""Per-call admission for model-written code run by ``ad-mcp run-attended-code`` or
``run_kept_program``.

Pure: no I/O, and it reads no setting and no environment variable. Every call the code
attempts is judged by ``decide_call`` before it reaches ``gateway.Gateway.call``; a refused call
is never forwarded. Writes are judged as if they were off (``writes_enabled=False`` literally),
whatever ``AD_MCP_WRITES_ENABLED`` says, and the synthetic opt-in setting
(``AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED``) is not an input. Nothing but the runner's attended
path (``runner.run_task`` given a ``CodeRunScope``) calls it, reached from
``ad-mcp run-attended-code`` (a code file, ``--need`` or ``--kept``) and from the served
``run_kept_program`` tool through ``kept_programs.run_reviewed``.

The checks run in a fixed order and the first hit wins: the call limit, the derived tool list,
the upstream configured, the upstream declared allowed for code runs, the tool listed, the
tool declared read-only by the operator config, and the tool's recorded pin.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ad_mcp import discovered_admission

CALL_LIMIT = 50
PEP = "upstream_code_run_gate"


class GateRefusal(str, Enum):
    UPSTREAM_NOT_CONFIGURED = "code_run_upstream_not_configured"
    UPSTREAM_NOT_DECLARED = "code_run_upstream_not_declared"
    TOOL_NOT_DERIVED = "code_run_tool_not_derived"
    TOOL_NOT_READ_ONLY = "code_run_tool_not_read_only"
    PIN_MISMATCH = "code_run_pin_mismatch"
    WRITE_ATTEMPTED = "code_run_write_attempted"
    CALL_LIMIT_EXCEEDED = "code_run_call_limit_exceeded"


@dataclass(frozen=True)
class CodeRunScope:
    """What one attended run may reach.

    ``derived_tools``: the tools the code names literally (code_wrap.derive_tool_names).
    ``specs``: upstream name to external_config.UpstreamSpec, from load_upstreams (either shape).
    ``listed``: upstream to bare tool name to its listed tool, for the opened upstreams only.
    ``recorded_pins``: upstream to bare tool name to its recorded pin.
    """

    derived_tools: frozenset[str]
    specs: Mapping[str, Any]
    listed: Mapping[str, Mapping[str, Any]]
    recorded_pins: Mapping[str, Mapping[str, Mapping[str, str]]]


@dataclass(frozen=True)
class GateDecision:
    """One call's decision; value-free: the tool name, its upstream and the refusal only."""

    tool: str
    upstream: str
    refusal: GateRefusal | None

    @property
    def admitted(self) -> bool:
        return self.refusal is None


def decide_call(scope: CodeRunScope, tool: object, call_number: int) -> GateDecision:
    """Decide one call, numbered from 1 among every call the code attempts."""
    name = tool if type(tool) is str else ""
    upstream = name.partition("/")[0]
    if call_number > CALL_LIMIT:
        return GateDecision(name, upstream, GateRefusal.CALL_LIMIT_EXCEEDED)
    if type(tool) is not str or tool not in scope.derived_tools:
        return GateDecision(name, upstream, GateRefusal.TOOL_NOT_DERIVED)
    upstream, _, bare = tool.partition("/")
    if upstream not in scope.specs:
        return GateDecision(tool, upstream, GateRefusal.UPSTREAM_NOT_CONFIGURED)
    spec = scope.specs[upstream]
    if spec.code_runs_allowed is not True:
        return GateDecision(tool, upstream, GateRefusal.UPSTREAM_NOT_DECLARED)
    found = scope.listed.get(upstream, {}).get(bare)
    if found is None:
        return GateDecision(tool, upstream, GateRefusal.PIN_MISMATCH)
    read_only = discovered_admission.operation_read_only_refusal(
        found, spec.read_only_overrides
    )
    if read_only is discovered_admission.DiscoveredRefusal.WRITE_TOOL:
        return GateDecision(tool, upstream, GateRefusal.WRITE_ATTEMPTED)
    if read_only is discovered_admission.DiscoveredRefusal.READ_ONLY_BY_ANNOTATION_ONLY:
        return GateDecision(tool, upstream, GateRefusal.TOOL_NOT_READ_ONLY)
    (pinned,) = discovered_admission.decide_all(
        upstream,
        [found],
        scope.recorded_pins.get(upstream, {}),
        spec.read_only_overrides,
        writes_enabled=False,
        check_schema=False,
    )
    if pinned.refusal is not None:
        return GateDecision(tool, upstream, GateRefusal.PIN_MISMATCH)
    return GateDecision(tool, upstream, None)
