"""Rerun one stored promoted_reviewed operation by exact name@version.

The rerun makes no model call. Five gates are checked in a fixed order (tier, then upstream,
then drift, then identity, then admission); the first that fails decides the typed refusal,
recorded as one ``refusal`` event with nothing run. A rerun that passes every gate and the
static contract check writes exactly one ``reuse_hit`` event and then runs the operation once.

Upstream dependencies are judged by ``tool_pins.identity_changed`` and
``discovered_admission.admit_operation_dependencies``, the rule ``ad-mcp run-operation`` uses,
before any tool call. An upstream rerun runs on Monty only, with no argument or result values
recorded. A rerun with no upstream dependency is unchanged: it runs on the invented tools only.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import (
    catalog,
    contract,
    lookup_drift,
    promotion_events,
    record,
    runner,
    store,
    tool_pins,
)
from ad_mcp.gateway import Gateway, capability_for

_REVIEWED_TIER = "promoted_reviewed"
_TASK_ID = "rerun-task"
_CALLER = "local"
_UNKNOWN_REF = "unknown"
_TIMEOUT_S = 10.0


class RerunRefusal(str, Enum):
    """The typed reason a rerun is refused."""

    NOT_REVIEWED = "not_reviewed"
    UPSTREAM_TOOL = "upstream_tool"
    TOOL_DRIFTED = "tool_drifted"
    TRANSPORT_FAILED = "transport_failed"


@dataclass(frozen=True)
class RerunRefused:
    """A rerun refused by a gate; ``tool`` names the offending tool when there is one.

    ``reason`` is a str-valued enum: a ``RerunRefusal``, or the shared rule's typed reason
    carried verbatim (``discovered_admission.DiscoveredRefusal``,
    ``external_admission.AdmissionReason`` or ``BindingRefusal``). ``upstream`` names the
    upstream for an identity or transport refusal.
    """

    reason: Enum
    tool: str | None = None
    upstream: str | None = None


@dataclass(frozen=True)
class RerunCompleted:
    """A rerun that passed every gate and ran once."""

    result: runner.RunnerResult


def _upstream_tool(operation: dict[str, Any]) -> str | None:
    """Return the first dependency whose server is not an invented server, else None."""
    dependencies = operation.get("dependencies")
    if type(dependencies) is not list:
        return None
    for dependency in dependencies:
        if not isinstance(dependency, dict):
            continue
        tool = dependency.get("tool")
        if type(tool) is not str or tool.startswith(contract._OPERATION_DEPENDENCY_PREFIX):
            continue
        server, sep, _ = tool.partition("/")
        if sep == "/" and server not in catalog.SERVER_MODULES:
            return tool
    return None


def _provenance_ref(operation: dict[str, Any]) -> str:
    provenance = operation.get("provenance")
    if isinstance(provenance, dict):
        ref = provenance.get("author_ref")
        if isinstance(ref, str) and ref:
            return ref
    return _UNKNOWN_REF


def _record_refusal(
    record_path: Path,
    session_id: str,
    provenance_ref: str,
    name: str,
    version: str,
    refused: RerunRefused,
) -> RerunRefused:
    """Record ``refused`` as the rerun's one ``refusal`` event and return it."""
    detail: dict[str, Any] = {"pep": "rerun", "name": name, "version": version}
    if refused.tool is not None:
        detail["tool"] = refused.tool
    if refused.upstream is not None:
        detail["upstream"] = refused.upstream
    record.append(
        record_path,
        record.make_event(
            kind="refusal",
            session_id=session_id,
            task_id=_TASK_ID,
            caller=_CALLER,
            provenance_ref=provenance_ref,
            outcome="refused",
            error_type=refused.reason.value,
            detail=detail,
        ),
    )
    return refused


def _rerun_with_upstreams(
    operation: dict[str, Any],
    specs: dict[str, Any],
    current: dict[str, catalog.CatalogEntry],
    record_path: Path,
    session_id: str,
    provenance_ref: str,
    name: str,
    version: str,
    args: dict[str, Any],
    *,
    timeout_s: float,
    return_size_limit_bytes: int | None,
    data_flow_check: bool,
    tool_pin_location: str,
) -> RerunCompleted | RerunRefused:
    """Open the named upstreams, admit every upstream dependency, then run once on Monty.

    Admission is discovered_admission.admit_operation_dependencies, the rule
    ``ad-mcp run-operation`` uses, judged on the listing before any tool call; the first
    refusal records one ``refusal`` event and nothing is sent. Writes no pin and records no
    argument or result value.
    """
    from contextlib import ExitStack

    from ad_mcp import discovered_admission, http_transport, list_upstream_tools

    listed: dict[str, dict[str, Any]] = {}
    sessions: dict[str, Any] = {}
    with ExitStack() as stack:
        for upstream_name, spec in specs.items():
            try:
                session = stack.enter_context(list_upstream_tools.open_spec(spec))
                listed[upstream_name] = {tool.name: tool for tool in session.list_tools()}
            except http_transport.HttpTransportError:
                refused = RerunRefused(RerunRefusal.TRANSPORT_FAILED, upstream=upstream_name)
                return _record_refusal(
                    record_path, session_id, provenance_ref, name, version, refused
                )
            sessions[upstream_name] = session
        overrides = {n: s.read_only_overrides for n, s in specs.items()}
        judged = discovered_admission.admit_operation_dependencies(
            operation, listed, tool_pins.recorded_pins(tool_pin_location, specs), overrides
        )
        if isinstance(judged, discovered_admission.DependencyRefusal):
            refused = RerunRefused(judged.reason, judged.tool)
            return _record_refusal(record_path, session_id, provenance_ref, name, version, refused)
        upstream_catalog = dict(current)
        for tool, declared in judged.items():
            upstream_catalog[tool] = catalog.CatalogEntry(
                tool=tool, schema_sha256=declared, effect_class="read_only"
            )
        contract.validate(operation, upstream_catalog)

        record.append(
            record_path,
            record.make_event(
                kind="reuse_hit",
                session_id=session_id,
                task_id=_TASK_ID,
                caller=_CALLER,
                provenance_ref=provenance_ref,
                operation={k: operation[k] for k in ("name", "version", "code_sha256")},
            ),
        )

        gateway = Gateway(
            upstream_catalog,
            record_path,
            session_id,
            _TASK_ID,
            _CALLER,
            discovered_sessions=sessions,
            discovered_overrides=overrides,
            tool_pin_path=None if tool_pin_location == "" else Path(tool_pin_location),
            discovered_credentials=tuple(s.credential for s in specs.values()),
            discovered_identities={n: tool_pins.identity_digest(s) for n, s in specs.items()},
        )
        try:
            result = runner.run_task(
                task_id=_TASK_ID,
                intent_key={"family": name, "parameters": args},
                operation=operation,
                args=args,
                session_id=session_id,
                max_attempts=1,
                caller=_CALLER,
                record_path=record_path,
                provenance_ref=provenance_ref,
                gateway=gateway,
                capability=capability_for(operation, timeout_s),
                timeout_s=timeout_s,
                use_container_executor=False,
                use_monty_executor=True,
                monty_runs_generated_unreviewed=False,
                record_values=False,
                return_size_limit_bytes=return_size_limit_bytes,
                data_flow_check=data_flow_check,
            )
        finally:
            gateway.close()
    return RerunCompleted(result)


def rerun(
    store_root: Path,
    record_path: Path,
    name: str,
    version: str,
    args: dict[str, Any],
    *,
    tool_catalog: dict[str, catalog.CatalogEntry] | None = None,
    timeout_s: float = _TIMEOUT_S,
    use_container_executor: bool = False,
    use_monty_executor: bool = False,
    return_size_limit_bytes: int | None = None,
    data_flow_check: bool = False,
    upstreams: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    tool_pin_location: str = "",
) -> RerunCompleted | RerunRefused:
    """Rerun ``name@version`` from the store, or return the typed refusal of the first gate.

    ``store.OperationNotFound``, ``store.InvalidOperationKey``, ``store.BadStoreFiles`` and
    ``contract.ContractError`` propagate unchanged; none of them writes a ``reuse_hit``.
    ``upstreams`` maps the operation to {upstream name: UpstreamSpec} in first-reference order;
    None keeps upstream dependencies refused as upstream_tool.
    """
    session_id = f"rerun-{uuid.uuid4()}"
    operation = store.get(store_root, name, version, session_id)
    current = catalog.build_catalog() if tool_catalog is None else tool_catalog
    provenance_ref = _provenance_ref(operation)

    refused: RerunRefused | None = None
    specs: dict[str, Any] = {}
    if operation.get("trust_tier") != _REVIEWED_TIER:
        refused = RerunRefused(RerunRefusal.NOT_REVIEWED)
    else:
        reason, _ = promotion_events.lookup(operation)
        if reason is not None:
            refused = RerunRefused(RerunRefusal.NOT_REVIEWED)
    if refused is None:
        tool = _upstream_tool(operation)
        if tool is not None:
            if upstreams is None:
                refused = RerunRefused(RerunRefusal.UPSTREAM_TOOL, tool)
            else:
                from ad_mcp import external_config

                try:
                    specs = upstreams(operation)
                except external_config.ConfigError:
                    refused = RerunRefused(RerunRefusal.UPSTREAM_TOOL, tool)
    if refused is None:
        found = lookup_drift.drift(operation, current)
        if found is not None:
            refused = RerunRefused(RerunRefusal.TOOL_DRIFTED, found[0])
    if refused is None:
        from ad_mcp import discovered_admission

        pin_path = None if tool_pin_location == "" else Path(tool_pin_location)
        for upstream_name, spec in specs.items():
            if tool_pins.identity_changed(pin_path, upstream_name, spec):
                refused = RerunRefused(
                    discovered_admission.DiscoveredRefusal.IDENTITY_CHANGED, upstream=upstream_name
                )
                break

    if refused is not None:
        return _record_refusal(record_path, session_id, provenance_ref, name, version, refused)

    if specs:
        return _rerun_with_upstreams(
            operation,
            specs,
            current,
            record_path,
            session_id,
            provenance_ref,
            name,
            version,
            args,
            timeout_s=timeout_s,
            return_size_limit_bytes=return_size_limit_bytes,
            data_flow_check=data_flow_check,
            tool_pin_location=tool_pin_location,
        )

    contract.validate(operation, current)

    record.append(
        record_path,
        record.make_event(
            kind="reuse_hit",
            session_id=session_id,
            task_id=_TASK_ID,
            caller=_CALLER,
            provenance_ref=provenance_ref,
            operation={k: operation[k] for k in ("name", "version", "code_sha256")},
        ),
    )

    gateway = Gateway(current, record_path, session_id, _TASK_ID, _CALLER)
    result = runner.run_task(
        task_id=_TASK_ID,
        intent_key={"family": name, "parameters": args},
        operation=operation,
        args=args,
        session_id=session_id,
        max_attempts=1,
        caller=_CALLER,
        record_path=record_path,
        provenance_ref=provenance_ref,
        gateway=gateway,
        capability=capability_for(operation, timeout_s),
        timeout_s=timeout_s,
        use_container_executor=use_container_executor,
        use_monty_executor=use_monty_executor,
        return_size_limit_bytes=return_size_limit_bytes,
        data_flow_check=data_flow_check,
    )
    return RerunCompleted(result)
