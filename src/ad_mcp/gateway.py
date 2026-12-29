"""The tool gateway: tools are reached only through here, by design.

Every PEP (policy enforcement point) is one small function returning a
typed ``Decision``, so a later policy decision point can replace the body
without moving the call site (see docs/2026-10-22_authz-workstream/AUTHZ.md
PEP-3 and PEP-4). This module enforces that only against code that does
not try to bypass it: see AUTHZ.md boundary 0 and
docs/2026-10-22_architecture/ARCHITECTURE.md. There are no credentials for
the synthetic tools in this milestone; a real upstream connector's
credentials would live only here, never in the executor or in generated
code.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any

import jsonschema

from ad_mcp import (
    bounded_validation,
    consent_grant,
    customer_service_tools,
    data_flow_exit,
    error_detail,
    external_admission,
    record,
    result_masking,
    settings,
    spend_ledger,
)
from ad_mcp.account_scope import (
    RESPONSE_ATTRIBUTIONS,
    SCOPE_DECLARATIONS,
    WRITE_OWNERSHIP,
    AddressedByAccount,
    BindingRefusal,
    NoAccountResponse,
    RecordOwnership,
    ResponseAttribution,
    ResponseRefusal,
    ToolScope,
    data_flow_refusal,
)
from ad_mcp.catalog import SERVER_MODULES, CatalogEntry, tool_definition
from ad_mcp.external_config import Secret

_DEFAULT_MAX_RESULT_BYTES = 1_000_000
_DEFAULT_MAX_CALLS_PER_EXECUTION = 50

# The one reason a caller or running code sees for any withheld bound response; the
# typed ResponseRefusal goes only to the refusal event, so another account's record
# and a missing one look the same to them.
WITHHELD_REASON = "response_withheld"

# The refusal of a direct call whose result could not be masked; the result is never returned.
MASKING_FAILED = "result_masking_failed"

# Write tools whose consent grant may be issued only for a minted quote: exact catalog key ->
# the argument naming the quote id, looked up through the gateway's record_owner seam in
# customer_service_tools.QUOTE_COLLECTION.
QUOTE_BOUND_TOOLS: Mapping[str, str] = MappingProxyType(
    {"customer_service/redeem_refund_quote": "quote_id"}
)


@dataclass(frozen=True)
class Capability:
    """What one execution may do, issued once per run from the operation's
    declared dependencies."""

    execution_id: str
    allowed_tools: dict[str, str]  # "server/tool" -> pinned schema_sha256
    allowed_effects: frozenset[str]
    deadline: float  # a timestamp on the capability's own clock
    # Who made this call, named on each of its events; None: the caller the Gateway was built with.
    caller: str | None = None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""


class Refused(Exception):
    """A gateway call was refused; ``reason`` is also the recorded error_type.

    ``text`` is what an MCP client is sent: ``reason`` itself unless the refusal carries an
    argument-check detail (discovered_admission.ArgsCheck.client_text).
    """

    def __init__(self, reason: str, text: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.text = reason if text is None else text


class ResponseWithheld(Refused):
    """A bound run's tool response, result or error, was withheld whole.

    Carries only WITHHELD_REASON, the same for every withheld response, so another
    account's record and a missing record reach the caller and running code
    identically. The typed ResponseRefusal is kept only in the refusal event.
    """

    def __init__(self) -> None:
        super().__init__(WITHHELD_REASON)


def pep_execute(capability: Capability, now: float) -> Decision:
    """PEP-3: may this execution still run at all, right now."""
    if now > capability.deadline:
        return Decision(False, "deadline_passed")
    return Decision(True)


def pep_tool_call(
    capability: Capability,
    tool: str,
    catalog: dict[str, CatalogEntry],
    now: float,
) -> Decision:
    """PEP-4: may this execution call this tool, right now."""
    if now > capability.deadline:
        return Decision(False, "deadline_passed")
    if tool not in capability.allowed_tools:
        return Decision(False, "tool_not_in_capability")
    entry = catalog.get(tool)
    if entry is None:
        return Decision(False, "tool_unknown_in_catalog")
    if entry.effect_class not in capability.allowed_effects:
        return Decision(False, "effect_class_not_allowed")
    if entry.schema_sha256 != capability.allowed_tools[tool]:
        return Decision(False, "schema_hash_mismatch")
    return Decision(True)


def capability_for(operation: dict[str, Any], timeout_s: float) -> Capability:
    """Build the one-execution ``Capability`` a fresh run of ``operation`` gets.

    Drawn only from the operation's own declared ``dependencies``: every
    tool it depends on, pinned to the ``schema_sha256`` it declared, and
    the allowed effect classes are its own ``effect_class`` plus each
    dependency's. Shared by the CLI (``cli.py``) and the behavioural
    contract check (``contract.validate_behaviour``) so the two do not
    drift apart on how a capability is derived from an operation.
    """
    allowed_tools = {d["tool"]: d["schema_sha256"] for d in operation["dependencies"]}
    allowed_effects = frozenset(
        {operation["effect_class"]} | {d["effect_class"] for d in operation["dependencies"]}
    )
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools=allowed_tools,
        allowed_effects=allowed_effects,
        deadline=time.monotonic() + timeout_s,
    )


def _call_within_deadline(
    time_left_s: float,
    call: Callable[[str, dict[str, Any]], Any],
    bare: str,
    args: dict[str, Any],
) -> Any:
    """Forward one upstream call with the run's time left set for its session to bound it by."""
    token = external_admission.CALL_TIME_LEFT_S.set(time_left_s)
    try:
        return call(bare, args)
    finally:
        external_admission.CALL_TIME_LEFT_S.reset(token)


def discovered_result(raw: Any) -> dict[str, Any]:
    """One discovered upstream call's result; a program gets it through ``program_result``.

    {"content": raw.content, "structuredContent": raw.structured_content}, plus "isError": True
    only when raw.is_error is True. Shared with call_sheet so the sheet cannot drift from what a
    run returns.
    """
    result: dict[str, Any] = {"content": raw.content, "structuredContent": raw.structured_content}
    if raw.is_error is True:
        result["isError"] = True
    return result


# What ``structuredContent`` holds in the result a program receives (``program_result``), in the
# words the call sheet and the Code Mode arm's instructions both give.
PROGRAM_STRUCTURED_CONTENT = (
    "the tool's structured result when it gives one; otherwise, when a successful call returns "
    "exactly one content item and its text is valid JSON, the parsed value of that text (of any "
    "JSON type); otherwise None"
)


def program_result(result: dict[str, Any]) -> dict[str, Any]:
    """``discovered_result`` as a program receives it: see ``PROGRAM_STRUCTURED_CONTENT``.

    ``content`` always keeps the server's own text. A server-flagged error, several content
    blocks, and text that is not valid JSON are returned unchanged.
    """
    content = result["content"]
    if result["structuredContent"] is not None or "isError" in result or len(content) != 1:
        return result
    if content[0].get("type") != "text":
        return result
    try:
        parsed = json.loads(content[0]["text"])
        # Python's parser also takes NaN, Infinity and lone surrogates; a program gets none.
        json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        return result
    return {**result, "structuredContent": parsed}


def _validate_args(tool: str, args: dict[str, Any]) -> str | None:
    definition = tool_definition(tool)
    validator = jsonschema.Draft202012Validator(definition["inputSchema"])
    errors = sorted(validator.iter_errors(args), key=str)
    if errors:
        return "; ".join(str(error.message) for error in errors)
    return None


def pep_account_binding(
    binding: str, tool: str, args: Any, scopes: Mapping[str, ToolScope]
) -> Decision:
    """PEP-4, resource part: may this call touch this account under the run's binding.

    A tool with no scope declaration is refused; an explicitly unscoped tool is allowed;
    an account-scoped tool is allowed only when its declared account argument equals the
    binding exactly. Arguments are never rewritten.
    """
    scope = scopes.get(tool)
    if scope is None:
        return Decision(False, BindingRefusal.TOOL_UNDECLARED.value)
    if scope.account_argument is None:
        return Decision(True)
    if not isinstance(args, dict) or args.get(scope.account_argument) != binding:
        return Decision(False, BindingRefusal.ACCOUNT_MISMATCH.value)
    return Decision(True)


def pep_record_ownership(
    binding: str,
    tool: str,
    args: Any,
    ownerships: Mapping[str, RecordOwnership | AddressedByAccount],
    record_owner: Callable[[str, str, str], str | None],
) -> Decision:
    """PEP-4, record part: does the record a bound write addresses belong to the binding.

    Ownership comes only from record_owner's read of backend state, never from the caller's
    args beyond the record id, earlier calls or the write's result. A write tool with no
    declaration is refused as tool_undeclared; AddressedByAccount is allowed (its account
    argument already passed pep_account_binding). A missing record is unattributable; a record
    owned by another account is foreign.
    """
    declared = ownerships.get(tool)
    if declared is None:
        return Decision(False, BindingRefusal.TOOL_UNDECLARED.value)
    if isinstance(declared, AddressedByAccount):
        return Decision(True)
    record_id = args.get(declared.record_argument) if isinstance(args, dict) else None
    owner = (
        record_owner(declared.collection, declared.id_field, record_id)
        if isinstance(record_id, str)
        else None
    )
    if owner is None:
        return Decision(False, ResponseRefusal.UNATTRIBUTABLE.value)
    if owner != binding:
        return Decision(False, ResponseRefusal.FOREIGN_ACCOUNT.value)
    return Decision(True)


def pep_response_attribution(
    binding: str,
    tool: str,
    response: Any,
    attributions: Mapping[str, ResponseAttribution | NoAccountResponse],
) -> Decision:
    """PEP-4, response part: is this whole response attributed to the run's binding.

    A raised error, a tool with no attribution, or a response that is not a dict whose
    key set is exactly {container} is unattributable. Each record's account_field must
    be a str; any str other than the binding makes the response foreign (checked before
    unattributable). An empty list holds no record and is attributed. A tool declared
    NoAccountResponse is attributed when its response is a dict and unattributable otherwise
    (a raised error included); it skips the account-field check only.
    """
    unattributable = Decision(False, ResponseRefusal.UNATTRIBUTABLE.value)
    attribution = attributions.get(tool)
    if isinstance(attribution, NoAccountResponse):
        return Decision(True) if isinstance(response, dict) else unattributable
    if (
        attribution is None
        or not isinstance(response, dict)
        or set(response) != {attribution.container}
    ):
        return unattributable
    held = response[attribution.container]
    if attribution.many and not isinstance(held, list):
        return unattributable
    items = held if attribution.many else [held]
    accounts = [
        item.get(attribution.account_field) if isinstance(item, dict) else None for item in items
    ]
    if any(isinstance(a, str) and a != binding for a in accounts):
        return Decision(False, ResponseRefusal.FOREIGN_ACCOUNT.value)
    if any(not isinstance(a, str) for a in accounts):
        return unattributable
    return Decision(True)


def _unscoped_empty_list(
    tool: str,
    response: Any,
    scopes: Mapping[str, ToolScope],
    attributions: Mapping[str, ResponseAttribution | NoAccountResponse],
) -> bool:
    """True when an explicitly unscoped tool whose declared rows name an owner returned [].

    Unscoped means ToolScope.account_argument is None; the response is an empty list under the
    declared container.
    """
    scope = scopes.get(tool)
    attribution = attributions.get(tool)
    return (
        scope is not None
        and scope.account_argument is None
        and isinstance(attribution, ResponseAttribution)
        and attribution.many
        and isinstance(response, dict)
        and isinstance(response.get(attribution.container), list)
        and len(response[attribution.container]) == 0
    )


class WriteRefusal(str, Enum):
    """Why the write setting refused a call; the value is the refusal's error_type."""

    WRITES_DISABLED = "writes_disabled"


class SettingsRefusal(str, Enum):
    """Why the gateway's per-call settings read refused a call; the value is the refusal's error_type."""

    RETIRED_SETTING = "retired_setting"


class ModelCodeRefusal(str, Enum):
    """Why a run of model-written code was refused before its sandbox started; the value is the refusal's error_type."""

    UPSTREAM_JOINED = "model_code_upstream_joined"


class ExposureRefusal(str, Enum):
    """Why a run handed a planted environment or mount (a monty_executor.Exposure) was refused before any executor was selected; the value is the refusal's error_type."""

    UPSTREAM_JOINED = "exposure_upstream_joined"


# (module, qualname) of the session classes built from the operator's upstream config, compared
# exactly; not imported here so importing gateway never loads the MCP SDK.
_UPSTREAM_SESSION_TYPES = frozenset(
    {("ad_mcp.http_transport", "HttpSession"), ("ad_mcp.upstream_session", "StdioUpstreamSession")}
)


def _backend_from_upstream_config(tool_backend) -> bool:
    """True only when tool_backend is a bound method of an upstream session class. A caller-supplied backend of any other shape is assumed invented."""
    owner = getattr(tool_backend, "__self__", None)
    return owner is not None and (type(owner).__module__, type(owner).__qualname__) in _UPSTREAM_SESSION_TYPES


def pep_write_setting(
    tool: str, catalog: Mapping[str, CatalogEntry], writes_enabled: bool
) -> Decision:
    """PEP-4, write part: while writes are off, refuse a catalog tool that is not read_only.

    Read-only means exactly the catalog's own effect_class == "read_only"; a synthetic tool
    with no readOnlyHint is already classed external_effect by the catalog, so it is refused.
    A tool absent from the catalog is left to the checks that already refuse it
    (tool_not_in_capability, tool_unknown_in_catalog, external admission's read-only rule).
    With writes on, every call is allowed here and decided exactly as before.
    """
    if writes_enabled:
        return Decision(True)
    entry = catalog.get(tool)
    if entry is not None and entry.effect_class != "read_only":
        return Decision(False, WriteRefusal.WRITES_DISABLED.value)
    return Decision(True)


class Gateway:
    """Validates, calls and records every tool request from an executor."""

    def __init__(
        self,
        catalog: dict[str, CatalogEntry],
        record_path: Path,
        session_id: str,
        task_id: str,
        caller: str,
        clock: Callable[[], float] = time.monotonic,
        max_result_bytes: int = _DEFAULT_MAX_RESULT_BYTES,
        max_calls_per_execution: int = _DEFAULT_MAX_CALLS_PER_EXECUTION,
        tool_backend: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        external: external_admission.ExternalServer | None = None,
        *,
        account_binding: str | None = None,
        scope_declarations: Mapping[str, ToolScope] = SCOPE_DECLARATIONS,
        response_attributions: Mapping[
            str, ResponseAttribution | NoAccountResponse
        ] = RESPONSE_ATTRIBUTIONS,
        write_ownerships: Mapping[str, RecordOwnership | AddressedByAccount] = WRITE_OWNERSHIP,
        record_owner: Callable[[str, str, str], str | None] = customer_service_tools.record_owner,
        discovered_sessions: Mapping[str, Any] | None = None,
        discovered_overrides: Mapping[str, Mapping[str, bool]] | None = None,
        tool_pin_path: Path | None = None,
        discovered_credentials: Iterable[Secret | None] = (),
        code_call_bounds: Mapping[str, int | None] | None = None,
        discovered_identities: Mapping[str, str] | None = None,
    ) -> None:
        if account_binding is not None and (
            not isinstance(account_binding, str) or not account_binding
        ):
            raise ValueError("account_binding must be a non-empty string")
        self._catalog = catalog
        self._record_path = record_path
        self._session_id = session_id
        self._task_id = task_id
        self._caller = caller
        self._clock = clock
        self._max_result_bytes = max_result_bytes
        self._max_calls_per_execution = max_calls_per_execution
        # Who answers a forwarded call, by bare tool name; None means the in-process
        # synthetic tools, resolved at call time. Every check and record stays here.
        self._tool_backend = tool_backend
        # The external server answering ``external/`` tools; None means the external
        # path is never consulted and every call takes the synthetic path.
        self._external = external
        # The one account this run is bound to, set only here by whoever starts the run;
        # None (the default) means no binding and no scope check at all.
        self._account_binding = account_binding
        self._scope_declarations = scope_declarations
        self._response_attributions = response_attributions
        # Read only under a binding, for non-read_only tools: the write's record declaration and
        # the backend-state lookup that names the record's owner. The lookup is never forwarded,
        # counted or recorded as a tool_call.
        self._write_ownerships = write_ownerships
        self._record_owner = record_owner
        sessions = dict(discovered_sessions or {})
        overrides = dict(discovered_overrides or {})
        for name in sessions:
            if name in SERVER_MODULES or (
                external is not None and name == external_admission.SERVER_NAME
            ):
                raise ValueError("discovered upstream name collides with another server")
        if not set(overrides) <= set(sessions):
            raise ValueError("discovered_overrides names an upstream with no session")
        # Upstream name -> session; each discovered tool is listed and admitted per call.
        self._discovered = MappingProxyType(sessions)
        identities = dict(discovered_identities or {})
        if not set(identities) <= set(sessions):
            raise ValueError("discovered_identities names an upstream with no session")
        # Upstream name -> tool_pins.identity_digest of the config this Gateway was built from;
        # an upstream absent here is not identity-checked.
        self._discovered_identities = MappingProxyType(identities)
        # Upstream name -> that upstream's own overrides only; one upstream's never reach another.
        self._discovered_overrides = MappingProxyType(
            {n: dict(overrides.get(n, {})) for n in sessions}
        )
        # Set once from what this Gateway was built with; no setting or later call changes it.
        self._upstream_joined = (
            external is not None or bool(sessions) or _backend_from_upstream_config(tool_backend)
        )
        self._tool_pin_path = tool_pin_path
        # Every configured upstream credential; a discovered result echoing any one is refused.
        self._discovered_credentials = tuple(discovered_credentials)
        bounds = dict(code_call_bounds or {})
        if not set(bounds) <= set(sessions):
            raise ValueError("code_call_bounds names an upstream with no session")
        # Upstream name -> operator-configured cross-run bound on model-written calls; None or
        # absent resolves to spend_ledger.DEFAULT_BOUND at call time. Always on, no setting.
        self._code_call_bounds = MappingProxyType(bounds)
        # execution_id -> forwarded call count. Grows by one entry per execution and is
        # evicted only by release_execution; the stdio server (mcp_server) mints one
        # capability per call and releases it after the call, so its long-lived Gateway
        # stays bounded. Other callers build a Gateway fresh per task and never release.
        self._call_counts: dict[str, int] = {}
        # execution_ids whose retired-setting refusal is already recorded; a later call in the
        # same execution is refused again with no second event.
        self._retired_setting_refused: set[str] = set()
        # execution_ids whose tool calls come from operation code run by runner.run_task; only
        # begin_operation_code adds one. A discovered call under one of them passes the operation
        # rule (discovered_admission.operation_read_only_refusal) at call time.
        self._operation_executions: set[str] = set()
        # execution_id -> code origin given to begin_operation_code (only model_written today);
        # every tool_call event under that execution carries it. Absent: the event's code_origin
        # stays null.
        self._code_origins: dict[str, str] = {}
        self.calls: list[dict[str, Any]] = []  # in-memory record of successful calls
        # Typed detail carried from each error-marked external result; filled only when the
        # config names error_detail.
        self.error_details: list[dict[str, Any]] = []
        # Consent grants for non-read-only calls, issued only through issue_consent_grant by
        # whoever holds this Gateway; no argument, result, operation code or setting adds one.
        self._consent_grants = consent_grant.GrantBook()
        # The one argument-check process for this Gateway's lifetime, used for every argument
        # check whatever the schema holds, started on its first check and ended by close().
        self._checks = bounded_validation.CheckProcess()
        # Input-schema digest (tool_pins.fingerprint's input_schema, the value the pin
        # comparison checks) -> discovered_admission.schema_refusal's verdict, for this
        # Gateway's lifetime, in memory only. Read only after a call's pin comparison passed;
        # unbounded: one entry per distinct pinned schema content seen.
        self._schema_refusals: dict[str, Any] = {}

    @property
    def upstream_joined(self) -> bool:
        """True when this Gateway was built with an external server, any discovered upstream session, or a tool backend that is an upstream session; there is no setter."""
        return self._upstream_joined

    def refuse_model_code_run(self, capability: Capability) -> ModelCodeRefusal | None:
        """The guard every start of model-written code passes before its sandbox starts. Always on: it reads no setting. When this Gateway is upstream-joined it records exactly one refusal event (error_type model_code_upstream_joined, detail pep model_code_upstream) and returns the reason; it calls no tool and sends nothing upstream. Otherwise it returns None and records nothing."""
        if not self._upstream_joined:
            return None
        reason = ModelCodeRefusal.UPSTREAM_JOINED
        self._record_refusal(capability, "", reason.value, {"pep": "model_code_upstream"})
        return reason

    def refuse_exposure_run(self, capability: Capability) -> ExposureRefusal | None:
        """The guard every run handed a planted environment or mount passes before any executor is selected. Always on: it reads no setting. When this Gateway is upstream-joined it records exactly one refusal event (error_type exposure_upstream_joined, detail pep exposure_upstream) and returns the reason; it calls no tool and sends nothing upstream. Otherwise it returns None and records nothing."""
        if not self._upstream_joined:
            return None
        reason = ExposureRefusal.UPSTREAM_JOINED
        self._record_refusal(capability, "", reason.value, {"pep": "exposure_upstream"})
        return reason

    def begin_operation_code(self, execution_id: str, *, code_origin: str | None = None) -> None:
        """Mark execution_id as running operation code; called only by runner._one_attempt before the code starts. Always on, reads no setting. Every later discovered-upstream call under this execution_id is forwarded only when the operator config declares the tool read-only, whatever AD_MCP_WRITES_ENABLED says. code_origin, when given (runner passes model_written only for a model-written run), is stamped on every tool_call event recorded under execution_id."""
        self._operation_executions.add(execution_id)
        if code_origin is not None:
            self._code_origins[execution_id] = code_origin

    @property
    def account_binding(self) -> str | None:
        """The account this run is bound to, or None; there is no setter."""
        return self._account_binding

    def issue_consent_grant(self, tool: str, args: Mapping[str, Any], ttl_s: float) -> str:
        """Issue one single-use grant for one call: this tool, these args apart from the idempotency key, live until ttl_s past now on this gateway's clock. Returns the grant id. Only the run starter holding this Gateway calls it; no command or serving entry does.

        A tool in QUOTE_BOUND_TOOLS gets a grant only when its quote argument is a str for which this gateway's record_owner finds an owner in customer_service_tools.QUOTE_COLLECTION, i.e. a quote minted in the backend state the record_owner seam reads; otherwise ValueError and no grant is recorded. Like every grant, it matches only those args, so only that quote id.
        """
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or not ttl_s > 0:
            raise ValueError("ttl_s must be a positive number")
        quote_argument = QUOTE_BOUND_TOOLS.get(tool)
        if quote_argument is not None:
            quote_id = args.get(quote_argument) if isinstance(args, Mapping) else None
            if not isinstance(quote_id, str) or self._record_owner(
                customer_service_tools.QUOTE_COLLECTION, quote_argument, quote_id
            ) is None:
                raise ValueError("a consent grant for this tool needs a minted quote id")
        return self._consent_grants.issue(tool, args, self._clock() + ttl_s)

    def call(
        self,
        capability: Capability,
        tool: str,
        args: dict[str, Any],
        *,
        data_flow_check: bool = False,
        exit_tracker: data_flow_exit.RunValueTracker | None = None,
    ) -> dict[str, Any]:
        """Validate, call and record one tool request, or refuse it.

        Two caps apply beyond the capability itself: the tool-call count
        for this ``execution_id`` and the size of the tool's own result,
        each refusing with its own typed refusal event when exceeded.

        With an account binding set, the account-binding check on the request runs first,
        before either path, and refuses before anything is forwarded. With a binding set,
        every response, a returned result or a raised error, then passes
        pep_response_attribution and is withheld whole unless attributed: the caller gets
        ResponseWithheld carrying only WITHHELD_REASON, and the refusal event carries the
        typed ResponseRefusal. An explicitly unscoped tool whose declared rows name an owner and
        that returns an empty list is withheld as unattributable. With a binding set, a result
        past the size cap that the binding would withhold is withheld the same way, with its
        typed reason, instead of refused as result_too_large. Response timing is not made
        uniform.

        While AD_MCP_WRITES_ENABLED is off (the default), pep_write_setting runs first, before the binding check and either path, and refuses a catalog tool that is not read_only with WriteRefusal.WRITES_DISABLED, whatever the capability allows.

        With AD_MCP_WRITES_ENABLED on, a call to a catalog tool that is not read_only is forwarded only when a live consent grant issued through issue_consent_grant matches its tool and its args apart from idempotency_key; the check runs after the capability and argument checks and refuses with a typed consent_grant.ConsentRefusal. Forwarding spends the grant; a refused call does not.

        With AD_MCP_WRITES_ENABLED on, a non-read-only tool discovered from a configured upstream (discovered_sessions) is admitted without any consent grant and records one upstream_write_forwarded event per forwarded call; while off it is refused discovered_not_read_only as before. Synthetic catalog tools never take that path: a discovered upstream name may not collide with a synthetic server. A call under an execution registered through begin_operation_code (operation code run by runner.run_task) to a discovered tool is refused at call time, whatever AD_MCP_WRITES_ENABLED says, unless the operator config declares the tool read-only: discovered_write_tool, or discovered_read_only_by_annotation_only when only its own readOnlyHint says so (discovered_admission.operation_read_only_refusal); one refusal event with detail pep operation_call_time, nothing counted, forwarded or recorded as upstream_write_forwarded.

        With a binding set, a call to a catalog tool that is not read_only passes pep_record_ownership after the capability and argument checks and before the consent check: a tool absent from WRITE_OWNERSHIP is refused with tool_undeclared; a record the backend-state lookup cannot find, or finds owned by another account, is refused before forwarding with ResponseWithheld (the caller and running code see WITHHELD_REASON) and the refusal event keeps response_unattributable or response_foreign_account. No grant is spent and no call is counted. Unbound calls never reach this check.

        If a retired setting name (settings.RETIRED_SETTINGS) is set to a non-blank value when this call reads settings, the call is refused with SettingsRefusal.RETIRED_SETTING and never forwarded; one refusal event is recorded per execution_id, and a later call in the same execution is refused again without a second event.

        data_flow_check is passed True only by the runner for operation code on the Monty executor with AD_MCP_DATA_FLOW_CHECK on, always together with exit_tracker; it only changes a bound response that would be withheld as foreign or as an unscoped empty list, and it checks no exit.

        With exit_tracker given, a tool name that is not a str is refused first, before every other check, with data_flow_exit_tool_name_not_string and never forwarded; then the tool name and every string in args are checked, before every other check, and a bound response that is admitted is fed to the tracker.
        """
        if exit_tracker is not None:
            if not isinstance(tool, str):
                self._record_tool_name_refusal(capability)
                raise Refused(data_flow_exit.ExitRefusalReason.TOOL_NAME_NOT_STRING.value)
            exit_refusal = exit_tracker.check_call(tool, args)
            if exit_refusal is not None:
                self._record_exit_refusal(capability, exit_refusal)
                raise Refused(exit_refusal.reason)
        try:
            writes_enabled = settings.load_settings().writes_enabled
        except settings.RetiredSettingError as retired:
            raise self._retired_setting_refusal(capability, retired.name) from None
        write = pep_write_setting(tool, self._catalog, writes_enabled)
        if not write.allowed:
            self._record_refusal(capability, tool, write.reason)
            raise Refused(write.reason)
        if self._account_binding is None:
            return self._forward(capability, tool, args, writes_enabled=writes_enabled)
        bound = pep_account_binding(self._account_binding, tool, args, self._scope_declarations)
        if not bound.allowed:
            self._record_refusal(capability, tool, bound.reason)
            raise Refused(bound.reason)
        return self._call_bound(
            capability, tool, args, data_flow_check, exit_tracker, writes_enabled=writes_enabled
        )

    def call_direct(
        self, capability: Capability, tool: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        """``call`` for a discovered tool whose result goes straight to an agent, with personal
        data masked (result_masking) in a result and in a server-flagged error.

        Records one result_masked event per kind masked, naming the tool and the kind only. Any
        masking failure is refused MASKING_FAILED and nothing of the result is returned.
        Operation code never comes here: it receives ``call``'s result unmasked. The detector is
        ready before the call is admitted or forwarded; a failed load is refused MASKING_FAILED
        with no upstream call.
        """
        try:
            result_masking.require_loaded()
        except result_masking.DetectionIncomplete:
            self._record_refusal(capability, tool, MASKING_FAILED)
            raise Refused(MASKING_FAILED) from None
        result = self.call(capability, tool, args)
        try:
            masked, kinds = result_masking.mask_result(result)
        except Exception:  # noqa: BLE001 - fail closed whatever detection raised
            self._record_refusal(capability, tool, MASKING_FAILED)
            raise Refused(MASKING_FAILED) from None
        for kind in kinds:
            record.append(
                self._record_path,
                record.make_event(
                    kind="result_masked",
                    session_id=self._session_id,
                    task_id=self._task_id,
                    caller=capability.caller or self._caller,
                    provenance_ref=f"execution:{capability.execution_id}",
                    tool=tool,
                    detail={"masked_kind": kind},
                ),
            )
        return masked

    def _forward(
        self,
        capability: Capability,
        tool: str,
        args: dict[str, Any],
        *,
        carry_error_detail: bool = True,
        bound_decision: Callable[[Any], Decision] | None = None,
        writes_enabled: bool = False,
    ) -> dict[str, Any]:
        """Forward one admitted call on the external or synthetic path, unchanged from before the binding."""
        if isinstance(tool, str) and tool.partition("/")[0] in self._discovered:
            return self._call_discovered(
                capability, tool, args, bound_decision, writes_enabled=writes_enabled
            )
        if self._external is not None and tool.startswith(external_admission.TOOL_PREFIX):
            return self._call_external(capability, tool, args, carry_error_detail, bound_decision)
        now = self._clock()
        decision = pep_tool_call(capability, tool, self._catalog, now)
        if not decision.allowed:
            self._record_refusal(capability, tool, decision.reason)
            raise Refused(decision.reason)
        server, bare_name = tool.split("/", 1)
        arg_error = _validate_args(tool, args)
        if arg_error is not None:
            self._record_refusal(capability, tool, "invalid_args")
            raise Refused("invalid_args")
        grant_id = None
        if self._catalog[tool].effect_class != "read_only":
            if self._account_binding is not None:
                owned = pep_record_ownership(
                    self._account_binding, tool, args, self._write_ownerships, self._record_owner
                )
                if not owned.allowed:
                    self._record_refusal(capability, tool, owned.reason)
                    if owned.reason == BindingRefusal.TOOL_UNDECLARED.value:
                        raise Refused(owned.reason)
                    raise ResponseWithheld()
            consent = self._consent_grants.decide(tool, args, self._clock())
            if consent.refusal is not None:
                self._record_refusal(capability, tool, consent.refusal.value)
                raise Refused(consent.refusal.value)
            grant_id = consent.grant_id
        self._count_call(capability, tool)
        if grant_id is not None:
            self._consent_grants.spend(grant_id)
        start = self._clock()
        try:
            backend = self._tool_backend or SERVER_MODULES[server].call
            result = backend(bare_name, args)
        except Exception as error:
            # The tool itself raised: this is still a forwarded call, so it
            # still gets one tool_call event, with outcome "error" rather
            # than silently dropping the fact the call was ever made. The
            # exception is re-raised so executor.py's _reply_to_tool_call
            # can turn it into a tool_error reply to the child.
            latency_ms = (self._clock() - start) * 1000
            self._record_tool_call(
                capability,
                tool,
                latency_ms,
                outcome="error",
                error_type=type(error).__name__,
                consent_grant_id=grant_id,
            )
            raise
        latency_ms = (self._clock() - start) * 1000
        # The call itself reached the tool, so it is forwarded either way: one
        # tool_call event either way, and a refusal on top when the result is
        # too large to hand back (the call happened; only the hand-back did not).
        self._record_tool_call(capability, tool, latency_ms, consent_grant_id=grant_id)
        self._refuse_oversize(capability, tool, result, bound_decision)
        self.calls.append({"tool": tool, "args": args})
        return result

    def _call_bound(
        self,
        capability: Capability,
        tool: str,
        args: dict[str, Any],
        data_flow_check: bool = False,
        exit_tracker: data_flow_exit.RunValueTracker | None = None,
        *,
        writes_enabled: bool = False,
    ) -> dict[str, Any]:
        """Forward one bound call; withhold its whole response unless attributed."""

        def decide(response: Any) -> Decision:
            return self._bound_decision(tool, response, data_flow_check)

        try:
            result = self._forward(
                capability,
                tool,
                args,
                carry_error_detail=False,
                bound_decision=decide,
                writes_enabled=writes_enabled,
            )
        except Refused:
            raise
        except Exception as error:
            decision = pep_response_attribution(
                self._account_binding, tool, error, self._response_attributions
            )
            if decision.allowed:
                raise
        else:
            decision = decide(result)
            if decision.allowed:
                attribution = self._response_attributions[tool]
                if exit_tracker is not None and isinstance(attribution, ResponseAttribution):
                    exit_tracker.record_response(result, attribution)
                return result
        # Raised outside the except clause so the withheld error is never chained.
        self._record_refusal(capability, tool, decision.reason)
        raise ResponseWithheld()

    def _bound_decision(self, tool: str, response: Any, data_flow_check: bool) -> Decision:
        """Decide one returned bound response.

        Attribution first, then the unscoped empty-list rule, then data-flow admission.
        An explicitly unscoped tool whose declared rows name an owner and that returns an
        empty list is unattributable, so it looks like a withheld foreign list. With
        data_flow_check, a response withheld as foreign or as that empty list is admitted
        when data_flow_refusal admits it; a foreign one it refuses carries its
        DataFlowRefusal.
        """
        decision = pep_response_attribution(
            self._account_binding, tool, response, self._response_attributions
        )
        unscoped_empty = decision.allowed and _unscoped_empty_list(
            tool, response, self._scope_declarations, self._response_attributions
        )
        if unscoped_empty:
            decision = Decision(False, ResponseRefusal.UNATTRIBUTABLE.value)
        if data_flow_check and (
            unscoped_empty or decision.reason == ResponseRefusal.FOREIGN_ACCOUNT.value
        ):
            refusal = data_flow_refusal(
                self._account_binding, response, self._response_attributions.get(tool)
            )
            if refusal is None:
                return Decision(True)
            if not unscoped_empty:
                decision = Decision(False, refusal.value)
        return decision

    def _refuse_oversize(
        self,
        capability: Capability,
        tool: str,
        result: Any,
        bound_decision: Callable[[Any], Decision] | None,
    ) -> None:
        """Refuse a result past max_result_bytes as result_too_large.

        Under a binding, a result the binding would withhold is withheld whole instead,
        with its typed reason.
        """
        if len(json.dumps(result)) <= self._max_result_bytes:
            return
        if bound_decision is not None:
            decision = bound_decision(result)
            if not decision.allowed:
                self._record_refusal(capability, tool, decision.reason)
                raise ResponseWithheld()
        self._record_refusal(capability, tool, "result_too_large")
        raise Refused("result_too_large")

    def close(self) -> None:
        """End this Gateway's argument-check process, if one was started; idempotent."""
        self._checks.close()

    def release_execution(self, execution_id: str) -> None:
        """Forget one finished execution's call count and retired-setting mark.

        Called only by mcp_server after each per-call capability's one call, so neither
        grows with the number of calls in a long stdio session.
        """
        self._call_counts.pop(execution_id, None)
        self._retired_setting_refused.discard(execution_id)
        self._operation_executions.discard(execution_id)
        self._code_origins.pop(execution_id, None)

    def _count_call(self, capability: Capability, tool: str) -> None:
        """Count one forwarded call for this execution, or refuse past the cap."""
        calls_so_far = self._call_counts.get(capability.execution_id, 0)
        if calls_so_far >= self._max_calls_per_execution:
            self._record_refusal(capability, tool, "tool_call_count_exceeded")
            raise Refused("tool_call_count_exceeded")
        self._call_counts[capability.execution_id] = calls_so_far + 1

    def _call_external(
        self,
        capability: Capability,
        tool: str,
        args: dict[str, Any],
        carry_error_detail: bool = True,
        bound_decision: Callable[[Any], Decision] | None = None,
    ) -> dict[str, Any]:
        """Admit, forward, interpret and record one ``external/`` call, or refuse it.

        Admission replaces the catalog checks: the tool must be listed by the server,
        declared read-only by the config, pinned by the capability to its listed hash
        and called with valid args. The record never receives args, the result or the
        credential.
        """
        decision = pep_execute(capability, self._clock())
        if not decision.allowed:
            self._record_refusal(capability, tool, decision.reason)
            raise Refused(decision.reason)
        reason = external_admission.admit(
            self._external, capability.allowed_tools, tool, args, checks=self._checks
        )
        if reason is not None:
            self._record_refusal(capability, tool, reason.value)
            raise Refused(reason.value)
        self._count_call(capability, tool)
        start = self._clock()
        try:
            raw = _call_within_deadline(
                capability.deadline - start,
                self._external.call,
                tool[len(external_admission.TOOL_PREFIX) :],
                args,
            )
        except external_admission.ExternalCallError as error:
            latency_ms = (self._clock() - start) * 1000
            self._record_tool_call(
                capability, tool, latency_ms, outcome="error", error_type=error.kind.value
            )
            raise
        except Exception as error:
            # As on the synthetic path: the call was forwarded, so one tool_call event.
            latency_ms = (self._clock() - start) * 1000
            self._record_tool_call(
                capability, tool, latency_ms, outcome="error", error_type=type(error).__name__
            )
            raise
        latency_ms = (self._clock() - start) * 1000
        try:
            result = external_admission.interpret(raw, self._external.error_marker)
        except external_admission.ExternalResultError as error:
            carried = None
            if (
                error.reason is external_admission.ResultReason.ERROR_MARKER_PRESENT
                and self._external.error_detail is not None
                and carry_error_detail
            ):
                carried = error_detail.extract(
                    external_admission.result_object(raw),
                    self._external.error_detail,
                    self._external.credential,
                )
                self.error_details.append(carried)
            self._record_tool_call(
                capability,
                tool,
                latency_ms,
                outcome="error",
                error_type=error.reason.value,
                carried_detail=carried,
            )
            raise
        self._record_tool_call(capability, tool, latency_ms)
        self._refuse_oversize(capability, tool, result, bound_decision)
        if external_admission.contains_credential(self._external, result):
            self._record_refusal(capability, tool, external_admission.RESULT_CONTAINS_CREDENTIAL)
            raise Refused(external_admission.RESULT_CONTAINS_CREDENTIAL)
        self.calls.append({"tool": tool, "args": args})
        return result

    def _call_discovered(
        self,
        capability: Capability,
        tool: str,
        args: dict[str, Any],
        bound_decision: Callable[[Any], Decision] | None = None,
        *,
        writes_enabled: bool = False,
    ) -> dict[str, Any]:
        """Admit, forward, interpret and record one discovered upstream tool call, or refuse it.

        Admission is decided at call time through discovered_admission.decide_all. The listing
        and the recorded pins are read on every call, so a re-pin takes effect on this Gateway.
        A refusal fails only this call. A non-error result is returned as {"content": <the
        server's content blocks, in order>, "structuredContent": <its structured content, any JSON
        type, None when absent>}; a server-flagged error is returned the same way with
        "isError": True, after one tool_call event with outcome error and error_type
        server_flagged_error. Both pass the size cap and are refused result_contains_credential
        when they echo any discovered_credentials value. A call under an execution registered
        through begin_operation_code returns program_result of that result. An admitted call
        whose arguments break
        the tool's input schema is refused upstream_invalid_args, and one to a tool whose input
        schema cannot be evaluated without fetching is refused upstream_schema_unevaluable
        (discovered_admission.check_args); either writes one refusal event and sends nothing.
        An upstream_invalid_args refusal that carries a detail adds that detail's "rule" and
        "field" to the event's detail and raises Refused whose text is the reason, ": " and
        args_detail.to_wire of the detail; its reason and error_type are unchanged.

        With writes_enabled (AD_MCP_WRITES_ENABLED on, read once by call), a tool that
        discovered_admission.is_read_only reports not read-only is admitted with no consent grant
        (consent is the client's own approval prompt) and still passes the pin and schema checks.
        Once admitted and counted, and before it is sent, one upstream_write_forwarded event is
        written with tool and detail {upstream, tool_name} only. This happens whatever the call
        then returns: a result, a server-flagged error, a raised error or a refusal of the result.
        A refused call writes none.

        The input-schema verdict (unusable, unevaluable or usable) is decided once per distinct
        schema digest, after the pin comparison passes, and reused for later calls
        (self._schema_refusals); the listing, the pin comparison and the argument check still run
        on every call.

        A recorded identity that is not exactly equal to the Gateway's configured identity for the
        upstream refuses the call discovered_identity_changed before the upstream is listed or
        called; an absent recorded identity is not checked.

        A call under an execution whose code_origin is model_written is admitted against the
        fixed cross-run ledger (spend_ledger.admit) after every admission check and before it is
        sent; at the bound it writes one ledger refusal and one run-record refusal event (pep
        code_call_bound) and raises Refused(code_call_bound_reached); direct calls and
        operator-written operations (no code_origin) are neither counted nor bounded.
        """
        # Function-level: gateway -> tool_pins -> store -> contract -> gateway is a cycle.
        from ad_mcp import discovered_admission, tool_pins

        upstream, _, bare = tool.partition("/")
        decision = pep_execute(capability, self._clock())
        if not decision.allowed:
            self._record_refusal(capability, tool, decision.reason)
            raise Refused(decision.reason)
        if tool not in capability.allowed_tools:
            self._record_refusal(capability, tool, "tool_not_in_capability")
            raise Refused("tool_not_in_capability")
        if self._tool_pin_path is not None and upstream in self._discovered_identities:
            try:
                pinned = tool_pins.read_identity(self._tool_pin_path, upstream)
            except tool_pins.PinStoreError:
                pinned = None
            if pinned is not None and pinned != self._discovered_identities[upstream]:
                reason = discovered_admission.DiscoveredRefusal.IDENTITY_CHANGED.value
                self._record_refusal(capability, tool, reason)
                raise Refused(reason)
        listed = {t.name: t for t in self._discovered[upstream].list_tools()}
        found = listed.get(bare)
        if found is None:
            reason = external_admission.AdmissionReason.TOOL_NOT_LISTED.value
            self._record_refusal(capability, tool, reason)
            raise Refused(reason)
        if capability.execution_id in self._operation_executions:
            gate = discovered_admission.operation_read_only_refusal(
                found, self._discovered_overrides[upstream]
            )
            if gate is not None:
                self._record_refusal(
                    capability, tool, gate.value, {"pep": "operation_call_time"}
                )
                raise Refused(gate.value)
        recorded = {}
        if self._tool_pin_path is not None:
            try:
                recorded = tool_pins.read_pins(self._tool_pin_path, upstream) or {}
            except tool_pins.PinStoreError:
                recorded = {}
        (admission,) = discovered_admission.decide_all(
            upstream,
            [found],
            recorded,
            self._discovered_overrides[upstream],
            writes_enabled=writes_enabled,
            check_schema=False,
        )
        if admission.refusal is not None:
            self._record_refusal(capability, tool, admission.refusal.value)
            raise Refused(admission.refusal.value)
        # Only after the pin comparison passed: the key is the digest it just compared.
        key = tool_pins.fingerprint(found)["input_schema"]
        if key in self._schema_refusals:
            schema_refusal = self._schema_refusals[key]
        else:
            schema_refusal = discovered_admission.schema_refusal(found.input_schema)
            self._schema_refusals[key] = schema_refusal
        if schema_refusal is not None:
            self._record_refusal(capability, tool, schema_refusal.value)
            raise Refused(schema_refusal.value)
        checked = discovered_admission.check_args(
            found.input_schema, args, checks=self._checks, schema_checked=True
        )
        if checked.refusal is not None:
            self._record_refusal(
                capability, tool, checked.refusal.value, checked.event_detail()
            )
            raise Refused(checked.refusal.value, checked.client_text())
        self._count_call(capability, tool)
        if self._code_origins.get(capability.execution_id) == "model_written":
            configured = self._code_call_bounds.get(upstream)
            bound = spend_ledger.DEFAULT_BOUND if configured is None else configured
            entry: spend_ledger.CountedCall | spend_ledger.BoundRefusal = spend_ledger.admit(
                upstream, bound
            )
            if isinstance(entry, spend_ledger.BoundRefusal):
                self._record_refusal(
                    capability,
                    tool,
                    spend_ledger.REFUSAL_REASON,
                    {
                        "pep": "code_call_bound",
                        "upstream": upstream,
                        "bound": entry.bound,
                        "count": entry.count,
                    },
                )
                raise Refused(spend_ledger.REFUSAL_REASON)
        if not discovered_admission.is_read_only(found, self._discovered_overrides[upstream]):
            self._record_upstream_write(capability, tool, upstream, bare)
        start = self._clock()
        try:
            raw = _call_within_deadline(
                capability.deadline - start, self._discovered[upstream].call, bare, args
            )
        except external_admission.ExternalCallError as error:
            latency_ms = (self._clock() - start) * 1000
            self._record_tool_call(
                capability, tool, latency_ms, outcome="error", error_type=error.kind.value
            )
            raise
        except Exception as error:
            latency_ms = (self._clock() - start) * 1000
            self._record_tool_call(
                capability, tool, latency_ms, outcome="error", error_type=type(error).__name__
            )
            raise
        latency_ms = (self._clock() - start) * 1000
        # Passed through as the server sent it: every content block in order, and the
        # structured content whatever its JSON type (None when absent or null).
        result = discovered_result(raw)
        if raw.is_error is True:
            reason = external_admission.ResultReason.SERVER_FLAGGED_ERROR
            self._record_tool_call(
                capability, tool, latency_ms, outcome="error", error_type=reason.value
            )
        else:
            self._record_tool_call(capability, tool, latency_ms)
        self._refuse_oversize(capability, tool, result, bound_decision)
        if capability.execution_id in self._operation_executions:
            # Before the credential check, so that it also reads the parsed value.
            result = program_result(result)
        if external_admission.credentials_in(self._discovered_credentials, result):
            reason = external_admission.RESULT_CONTAINS_CREDENTIAL
            self._record_refusal(capability, tool, reason)
            raise Refused(reason)
        self.calls.append({"tool": tool, "args": args})
        return result

    def _record_upstream_write(
        self, capability: Capability, tool: str, upstream: str, tool_name: str
    ) -> None:
        """One upstream_write_forwarded event: the tool and its upstream only, never args or results."""
        record.append(
            self._record_path,
            record.make_event(
                kind="upstream_write_forwarded",
                session_id=self._session_id,
                task_id=self._task_id,
                caller=capability.caller or self._caller,
                provenance_ref=f"execution:{capability.execution_id}",
                tool=tool,
                detail={"upstream": upstream, "tool_name": tool_name},
            ),
        )

    def _record_refusal(
        self,
        capability: Capability,
        tool: str,
        reason: str,
        extra_detail: dict[str, Any] | None = None,
    ) -> None:
        record.append(
            self._record_path,
            record.make_event(
                kind="refusal",
                session_id=self._session_id,
                task_id=self._task_id,
                caller=capability.caller or self._caller,
                provenance_ref=f"execution:{capability.execution_id}",
                outcome="refused",
                error_type=reason,
                detail={
                    "tool": tool,
                    "execution_id": capability.execution_id,
                    **(extra_detail or {}),
                },
            ),
        )

    def _record_exit_refusal(
        self, capability: Capability, refusal: data_flow_exit.ExitRefusal
    ) -> None:
        """Record a data-flow exit refusal: no tool name and no args, either may be the value."""
        record.append(
            self._record_path,
            record.make_event(
                kind="refusal",
                session_id=self._session_id,
                task_id=self._task_id,
                caller=capability.caller or self._caller,
                provenance_ref=f"execution:{capability.execution_id}",
                outcome="refused",
                error_type=refusal.reason,
                detail={**refusal.detail(), "execution_id": capability.execution_id},
            ),
        )

    def _record_tool_name_refusal(self, capability: Capability) -> None:
        """Record a non-str tool name refusal: no tool name and no args, either may hold a value."""
        record.append(
            self._record_path,
            record.make_event(
                kind="refusal",
                session_id=self._session_id,
                task_id=self._task_id,
                caller=capability.caller or self._caller,
                provenance_ref=f"execution:{capability.execution_id}",
                outcome="refused",
                error_type=data_flow_exit.ExitRefusalReason.TOOL_NAME_NOT_STRING.value,
                detail={
                    "exit": data_flow_exit.ExitKind.TOOL_NAME.value,
                    "execution_id": capability.execution_id,
                },
            ),
        )

    def _retired_setting_refusal(self, capability: Capability, name: str) -> Refused:
        """Record the retired-setting refusal once per execution; return the Refused to raise."""
        reason = SettingsRefusal.RETIRED_SETTING.value
        if capability.execution_id not in self._retired_setting_refused:
            self._retired_setting_refused.add(capability.execution_id)
            record.append(
                self._record_path,
                record.make_event(
                    kind="refusal",
                    session_id=self._session_id,
                    task_id=self._task_id,
                    caller=capability.caller or self._caller,
                    provenance_ref=f"execution:{capability.execution_id}",
                    outcome="refused",
                    error_type=reason,
                    detail={"setting": name, "execution_id": capability.execution_id},
                ),
            )
        return Refused(reason)

    def _record_tool_call(
        self,
        capability: Capability,
        tool: str,
        latency_ms: float,
        *,
        outcome: str = "ok",
        error_type: str | None = None,
        carried_detail: dict[str, Any] | None = None,
        consent_grant_id: str | None = None,
    ) -> None:
        """EXPERIMENT.md section 6: one ``tool_call`` per forwarded call, ``ok`` or
        ``error`` (the tool itself raised)."""
        detail: dict[str, Any] = {"execution_id": capability.execution_id}
        if carried_detail is not None:
            detail["error_detail"] = carried_detail
        if consent_grant_id is not None:
            detail["consent_grant_id"] = consent_grant_id
        record.append(
            self._record_path,
            record.make_event(
                kind="tool_call",
                session_id=self._session_id,
                task_id=self._task_id,
                caller=capability.caller or self._caller,
                provenance_ref=f"execution:{capability.execution_id}",
                tool=tool,
                outcome=outcome,
                error_type=error_type,
                latency_ms=latency_ms,
                code_origin=self._code_origins.get(capability.execution_id),
                detail=detail,
            ),
        )
