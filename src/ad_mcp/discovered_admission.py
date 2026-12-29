"""Decide, per discovered tool, whether the gateway may forward calls to it. No network I/O.

Read-only status is the caller's override for the tool when it is a bool, else the tool's own
``readOnlyHint`` annotation exactly ``True``; a missing annotation means not read-only. A tool
is refused, in this fixed order, when it is not read-only and ``writes_enabled`` is False
(the default), when its current ``tool_pins.fingerprint`` is not exactly equal to its recorded
pin (an absent recorded pin included), when its current ``tool_pins.description_digest`` is not
exactly equal to its recorded description digest (a pin recorded with none included), or when
its input schema is not a dict that passes Draft 2020-12 schema checking.
Each refusal is a ``refusal`` event reason (``error_type``) in ``schemas/event.schema.json``;
no event kind is added. ``gateway.Gateway.call`` decides each call to an upstream passed as
``discovered_sessions``; ``ad-mcp run-operation`` passes none and only reports the refusals on stderr.
``check_args`` decides a call's arguments against the tool's input schema with no network I/O; a schema
holding a non-'#' $ref, a '#' ref that is not a resolvable JSON pointer, or a nested $id is
unevaluable. Given the caller's ``bounded_validation.CheckProcess``, as ``gateway.Gateway`` always
gives it, every check runs in that one check process and is killed after the fixed
``bounded_validation.ARGS_CHECK_TIME_LIMIT_S``, whether or not the schema holds a regex keyword.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

import jsonschema

from ad_mcp import args_detail, bounded_validation, external_admission, tool_pins
from ad_mcp.account_scope import SCOPE_DECLARATIONS, BindingRefusal, ToolScope


class DiscoveredRefusal(str, Enum):
    NOT_READ_ONLY = "discovered_not_read_only"
    PIN_MISMATCH = "discovered_pin_mismatch"
    DESCRIPTION_CHANGED = "discovered_description_changed"
    SCHEMA_UNUSABLE = "discovered_schema_unusable"
    LISTING_HASH_MISMATCH = "discovered_listing_hash_mismatch"
    NOT_PINNED = "discovered_not_pinned"
    READ_ONLY_BY_ANNOTATION_ONLY = "discovered_read_only_by_annotation_only"
    WRITE_TOOL = "discovered_write_tool"
    IDENTITY_CHANGED = "discovered_identity_changed"


class ArgsOutcome(str, Enum):
    VALID = "valid"
    MISMATCH = "mismatch"
    UNEVALUABLE = "unevaluable"
    TIMED_OUT = "timed_out"


class ArgsRefusal(str, Enum):
    INVALID_ARGS = "upstream_invalid_args"
    SCHEMA_UNEVALUABLE = "upstream_schema_unevaluable"
    CHECK_TIMED_OUT = "upstream_args_check_timeout"


class UnevaluableReason(str, Enum):
    """Why check_args refuses a schema-checked input schema as unevaluable, decided from the
    schema alone."""

    NON_LOCAL_REF = "non_local_ref"
    UNRESOLVED_LOCAL_REF = "unresolved_local_ref"
    NESTED_ID = "nested_id"


@dataclass(frozen=True)
class ArgsCheck:
    outcome: ArgsOutcome
    refusal: ArgsRefusal | None  # None exactly when outcome is VALID
    detail: args_detail.ArgsDetail | None = None  # set only when outcome is MISMATCH

    def client_text(self) -> str:
        """The text a client is sent for this refusal: the refusal reason verbatim, then, only
        when a detail is set, ": " and args_detail.to_wire(detail). Call only when refusal is set."""
        reason = self.refusal.value
        if self.detail is None:
            return reason
        return f"{reason}: {args_detail.to_wire(self.detail)}"

    def event_detail(self) -> dict[str, Any]:
        """The refusal event's extra detail keys: {"rule", "field"} when a detail is set, else {}.
        field is the list of declared names and array indexes, or None."""
        if self.detail is None:
            return {}
        field = list(self.detail.field) if self.detail.field else None
        return {"rule": self.detail.rule, "field": field}


_VALID = ArgsCheck(ArgsOutcome.VALID, None)
_MISMATCH = ArgsCheck(ArgsOutcome.MISMATCH, ArgsRefusal.INVALID_ARGS)
_UNEVALUABLE = ArgsCheck(ArgsOutcome.UNEVALUABLE, ArgsRefusal.SCHEMA_UNEVALUABLE)
_TIMED_OUT = ArgsCheck(ArgsOutcome.TIMED_OUT, ArgsRefusal.CHECK_TIMED_OUT)
_BY_VERDICT = {
    bounded_validation.Verdict.VALID: _VALID,
    bounded_validation.Verdict.MISMATCH: _MISMATCH,
    bounded_validation.Verdict.UNRESOLVABLE: _UNEVALUABLE,
    bounded_validation.Verdict.TIMED_OUT: _TIMED_OUT,
}


@dataclass(frozen=True)
class DiscoveredDecision:
    upstream: str
    tool: str
    refusal: DiscoveredRefusal | None  # None: admitted


class ReadOnlySource(str, Enum):
    CONFIG = "config"
    ANNOTATION = "annotation"


def read_only_source(tool: Any, overrides: Mapping[str, bool]) -> ReadOnlySource | None:
    """Where a tool's read-only status comes from: CONFIG when the caller's override is exactly
    True, None when it is exactly False, else ANNOTATION when readOnlyHint is exactly True, else
    None."""
    override = overrides.get(tool.name)
    if type(override) is bool:
        return ReadOnlySource.CONFIG if override else None
    annotations = tool.annotations if type(tool.annotations) is dict else {}
    return ReadOnlySource.ANNOTATION if annotations.get("readOnlyHint") is True else None


def is_read_only(tool: Any, overrides: Mapping[str, bool]) -> bool:
    """The caller's bool override for the tool, else its own readOnlyHint exactly True."""
    return read_only_source(tool, overrides) is not None


def operation_read_only_refusal(
    tool: Any, overrides: Mapping[str, bool]
) -> DiscoveredRefusal | None:
    """The operation rule on one listed tool. Pure: no I/O, reads no setting, so
    AD_MCP_WRITES_ENABLED never changes it. None only when read_only_source is
    ReadOnlySource.CONFIG (the operator config declares it read-only);
    DiscoveredRefusal.WRITE_TOOL when nothing makes it read-only;
    DiscoveredRefusal.READ_ONLY_BY_ANNOTATION_ONLY when only its own readOnlyHint does."""
    source = read_only_source(tool, overrides)
    if source is None:
        return DiscoveredRefusal.WRITE_TOOL
    if source is ReadOnlySource.ANNOTATION:
        return DiscoveredRefusal.READ_ONLY_BY_ANNOTATION_ONLY
    return None


def admit_operation_tool(
    upstream: str,
    tool: Any,
    declared_sha256: str,
    recorded_pins: Mapping[str, Mapping[str, Mapping[str, str]]],
    read_only_overrides: Mapping[str, Mapping[str, bool]],
    *,
    account_binding: str | None = None,
    scopes: Mapping[str, ToolScope] = SCOPE_DECLARATIONS,
) -> DiscoveredRefusal | BindingRefusal | None:
    """May an operation call this (upstream, tool): None when admitted, else one typed refusal.

    Pure: no I/O, writes no pin and reads no setting, so AD_MCP_WRITES_ENABLED never changes it.
    Pins and read-only declarations are looked up under upstream only; a single-server
    config is the upstream external_config.EXTERNAL_UPSTREAM_NAME. Checked in this fixed order:
    not read-only by the config (write tool), read-only only by its own annotation, no
    recorded pin, pin fingerprint changed, description changed, listing hash differs from
    declared_sha256. Under an account binding, a tool with no scope declaration is then refused
    with gateway.pep_account_binding's tool_undeclared; the account argument is a per-call check.
    """
    refusal = operation_read_only_refusal(tool, read_only_overrides.get(upstream, {}))
    if refusal is not None:
        return refusal
    pin = recorded_pins.get(upstream, {}).get(tool.name)
    if pin is None:
        return DiscoveredRefusal.NOT_PINNED
    if any(pin.get(part) != digest for part, digest in tool_pins.fingerprint(tool).items()):
        return DiscoveredRefusal.PIN_MISMATCH
    if pin.get(tool_pins.DESCRIPTION) != tool_pins.description_digest(tool):
        return DiscoveredRefusal.DESCRIPTION_CHANGED
    if external_admission.listed_schema_sha256(tool.input_schema) != declared_sha256:
        return DiscoveredRefusal.LISTING_HASH_MISMATCH
    if account_binding is not None:
        # Function-level: adds no top-level import edge from this module to gateway.
        from ad_mcp.gateway import pep_account_binding

        decision = pep_account_binding(account_binding, f"{upstream}/{tool.name}", None, scopes)
        if decision.reason == BindingRefusal.TOOL_UNDECLARED.value:
            return BindingRefusal.TOOL_UNDECLARED
    return None


@dataclass(frozen=True)
class DependencyRefusal:
    tool: str  # the dependency's full '<server>/<tool>' name
    reason: DiscoveredRefusal | external_admission.AdmissionReason | BindingRefusal


def admit_operation_dependencies(
    operation: Mapping[str, Any],
    listed: Mapping[str, Mapping[str, Any]],
    recorded_pins: Mapping[str, Mapping[str, Mapping[str, str]]],
    read_only_overrides: Mapping[str, Mapping[str, bool]],
    *,
    account_binding: str | None = None,
) -> dict[str, str] | DependencyRefusal:
    """The operation rule over every dependency on an upstream in ``listed``, in dependency order.

    Pure: no I/O, writes no pin, reads no setting. A dependency that is not a dict with a str
    ``tool`` and a str ``schema_sha256``, or whose server part is not a key of ``listed``, is
    skipped and left to contract.validate. A tool its upstream does not list is refused
    external_admission.AdmissionReason.TOOL_NOT_LISTED; every other is judged by
    admit_operation_tool. Returns the first refusal, else each admitted tool mapped to its
    declared schema_sha256. ``ad-mcp run-operation`` and promotion.promote both call it.
    """
    admitted: dict[str, str] = {}
    dependencies = operation.get("dependencies")
    for dependency in dependencies if type(dependencies) is list else ():
        if type(dependency) is not dict:
            continue
        tool, declared = dependency.get("tool"), dependency.get("schema_sha256")
        if type(tool) is not str or type(declared) is not str:
            continue
        server, _, bare = tool.partition("/")
        if server not in listed:
            continue
        found = listed[server].get(bare)
        refusal = (
            external_admission.AdmissionReason.TOOL_NOT_LISTED
            if found is None
            else admit_operation_tool(
                server,
                found,
                declared,
                recorded_pins,
                read_only_overrides,
                account_binding=account_binding,
            )
        )
        if refusal is not None:
            return DependencyRefusal(tool, refusal)
        admitted[tool] = declared
    return admitted


def decide_all(
    upstream: str,
    tools: Iterable[Any],
    recorded_pins: Mapping[str, Mapping[str, str]],
    overrides: Mapping[str, bool],
    *,
    writes_enabled: bool = False,
    check_schema: bool = True,
) -> tuple[DiscoveredDecision, ...]:
    """One decision per tool, sorted by tool name; each depends on that tool alone.

    With check_schema False the schema-usability check is skipped; the caller decides it
    (schema_refusal).
    """
    decisions: list[DiscoveredDecision] = []
    for tool in tools:
        pin = recorded_pins.get(tool.name)
        refusal: DiscoveredRefusal | None = None
        if not writes_enabled and not is_read_only(tool, overrides):
            refusal = DiscoveredRefusal.NOT_READ_ONLY
        elif pin is None or any(
            pin.get(part) != digest for part, digest in tool_pins.fingerprint(tool).items()
        ):
            refusal = DiscoveredRefusal.PIN_MISMATCH
        elif pin.get(tool_pins.DESCRIPTION) != tool_pins.description_digest(tool):
            refusal = DiscoveredRefusal.DESCRIPTION_CHANGED
        elif check_schema and not _schema_checks(tool.input_schema):
            refusal = DiscoveredRefusal.SCHEMA_UNUSABLE
        decisions.append(DiscoveredDecision(upstream, tool.name, refusal))
    return tuple(sorted(decisions, key=lambda d: d.tool))


_REF_KEYS = ("$ref", "$dynamicRef")


def _pointer_resolves(root: Any, ref: str) -> bool:
    """Whether ref is '#' or a '#/...' JSON pointer whose every token resolves from root."""
    if not ref.startswith("#"):
        return False
    fragment = urllib.parse.unquote(ref[1:])
    if fragment == "":
        return True
    if not fragment.startswith("/"):
        return False  # anchors and plain names are not resolved
    node = root
    for raw in fragment[1:].split("/"):
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif (
            isinstance(node, list)
            and token.isascii()
            and token.isdigit()
            and (token == "0" or not token.startswith("0"))
            and len(token) <= len(str(len(node)))  # int() raises on very long digit strings
            and int(token) < len(node)
        ):
            node = node[int(token)]
        else:
            return False
    return True


def ref_fault(schema: dict) -> UnevaluableReason | None:
    """The first fault found walking schema, else None when every ref is a resolvable local
    pointer and no nested $id exists.

    NESTED_ID: a nested $id. NON_LOCAL_REF: a $ref or $dynamicRef value that is not a str
    starting with '#'. UNRESOLVED_LOCAL_REF: a '#' ref that _pointer_resolves rejects.
    """
    stack: list[Any] = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node is not schema and "$id" in node:
                return UnevaluableReason.NESTED_ID
            for key in _REF_KEYS:
                if key not in node:
                    continue
                value = node[key]
                if not isinstance(value, str) or not value.startswith("#"):
                    # remote, relative and absolute URIs alike; never fetched
                    return UnevaluableReason.NON_LOCAL_REF
                if not _pointer_resolves(schema, value):
                    return UnevaluableReason.UNRESOLVED_LOCAL_REF
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _schema_checks(input_schema: Any) -> bool:
    """Whether input_schema is a dict that passes Draft 2020-12 schema checking."""
    if type(input_schema) is not dict:
        return False
    try:
        jsonschema.Draft202012Validator.check_schema(input_schema)
    except (jsonschema.exceptions.SchemaError, RecursionError):
        return False
    return True


def unevaluable_tools(tools: Iterable[Any]) -> tuple[tuple[str, UnevaluableReason], ...]:
    """(tool name, reason) for each listed tool that check_args refuses unevaluable from the
    schema alone (ref_fault), sorted by tool name.

    A schema failing _schema_checks is not returned: decide_all refuses it
    discovered_schema_unusable before check_args runs. Pure: no I/O, ignores pins.
    """
    marks: list[tuple[str, UnevaluableReason]] = []
    for tool in tools:
        if _schema_checks(tool.input_schema):
            reason = ref_fault(tool.input_schema)
            if reason is not None:
                marks.append((tool.name, reason))
    return tuple(sorted(marks))


def schema_refusal(input_schema: Any) -> DiscoveredRefusal | ArgsRefusal | None:
    """The per-schema verdict from the schema alone: discovered_schema_unusable when
    _schema_checks fails, else upstream_schema_unevaluable when ref_fault finds a fault, else
    None. Depends on schema content only, so a caller may reuse it for identical content."""
    if not _schema_checks(input_schema):
        return DiscoveredRefusal.SCHEMA_UNUSABLE
    if ref_fault(input_schema) is not None:
        return ArgsRefusal.SCHEMA_UNEVALUABLE
    return None


def check_args(
    input_schema: Any,
    arguments: Mapping[str, Any],
    checks: bounded_validation.CheckProcess | None = None,
    *,
    schema_checked: bool = False,
) -> ArgsCheck:
    """Network-free: valid, mismatch, or a schema it cannot evaluate; never fetches a $ref.

    checks, when given, is the caller's long-lived check process, and every check runs in it
    whatever the schema holds; one that does not finish within
    ``bounded_validation.ARGS_CHECK_TIME_LIMIT_S`` returns timed_out
    (``upstream_args_check_timeout``), and its process is killed and replaced.

    schema_checked True means the caller already had schema_refusal return None for this schema
    content; the schema checks are then skipped and only the arguments are checked.
    """
    if not schema_checked and (
        not _schema_checks(input_schema) or ref_fault(input_schema) is not None
    ):
        return _UNEVALUABLE
    verdict, detail = bounded_validation.validate_detailed(input_schema, arguments, checks)
    if verdict is bounded_validation.Verdict.MISMATCH:
        return ArgsCheck(ArgsOutcome.MISMATCH, ArgsRefusal.INVALID_ARGS, detail)
    return _BY_VERDICT[verdict]
