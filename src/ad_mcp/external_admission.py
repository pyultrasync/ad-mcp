"""Admission and result interpretation for calls to the external server.

Reached only through ``gateway.Gateway.call``, for ``external/`` tool names when the
gateway was given an ``ExternalServer``. Its one builder is ``ad-mcp run-operation``,
from the config and the server's listing. This module deliberately does not import
``http_transport`` or the MCP SDK: the two protocols below stand in for its listing and raw call result.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from ad_mcp import bounded_validation, schema_evaluability, synthetic_tools
from ad_mcp.external_config import ErrorDetailLocations, Secret

# The reserved server name in ``server/tool`` identifiers; distinct from
# ``synthetic_tools.SERVER_NAME``.
SERVER_NAME = "external"
TOOL_PREFIX = f"{SERVER_NAME}/"


class AdmissionReason(str, Enum):
    TOOL_NOT_LISTED = "external_tool_not_listed"
    NOT_DECLARED_READ_ONLY = "external_tool_not_read_only"
    PIN_MISSING = "external_pin_missing"
    PIN_MISMATCH = "external_pin_mismatch"
    UNEVALUABLE_SCHEMA = "external_unevaluable_schema"
    INVALID_ARGS = "external_invalid_args"
    ARGS_CHECK_TIMEOUT = "external_args_check_timeout"


_ADMISSION_BY_VERDICT = {
    bounded_validation.Verdict.VALID: None,
    bounded_validation.Verdict.MISMATCH: AdmissionReason.INVALID_ARGS,
    bounded_validation.Verdict.UNRESOLVABLE: AdmissionReason.UNEVALUABLE_SCHEMA,
    bounded_validation.Verdict.TIMED_OUT: AdmissionReason.ARGS_CHECK_TIMEOUT,
}


class ResultReason(str, Enum):
    SERVER_FLAGGED_ERROR = "server_flagged_error"
    NON_JSON_TEXT = "non_json_text"
    JSON_TEXT_NOT_OBJECT = "json_text_not_object"
    NO_USABLE_CONTENT = "no_usable_content"
    ERROR_MARKER_PRESENT = "error_marker_present"


RESULT_CONTAINS_CREDENTIAL = "result_contains_credential"


class TransportKind(str, Enum):
    """Why a forwarded external call failed in transport; a fixed set, never server text."""

    CONNECTION_CLOSED = "transport_connection_closed"
    HTTP_ERROR = "transport_http_error"
    UNPARSEABLE_RESPONSE = "transport_unparseable_response"
    UNKNOWN = "transport_unknown"
    # The server answered HTTP 401: a missing, wrong or expired credential alike.
    CREDENTIAL_REJECTED = "credential_rejected"
    # A request got no answer within the client's read timeout, or within the run's time left
    # before its deadline (stdio and HTTP upstream calls).
    TIMEOUT = "transport_timeout"
    # The upstream answered a tool call with the protocol's HEADER_MISMATCH error (-32020);
    # the call ends here, never re-listed or resent.
    HEADER_MISMATCH = "transport_header_mismatch"
    # The upstream answered a tool call input_required (with input requests or state only);
    # ad-mcp supplies no input, so the call ends here (http_transport.INPUT_REQUIRED_MAX_REQUESTS).
    INPUT_REQUIRED = "transport_input_required"
    # The upstream's result failed the tool's declared output schema in the SDK's own check:
    # no structured content, or structured content the schema rejects. The call ends here.
    OUTPUT_SCHEMA_MISMATCH = "transport_output_schema_mismatch"
    # The server answered HTTP 403 with a WWW-Authenticate challenge whose error auth-param is
    # exactly insufficient_scope: the credential lacks scope. Never the challenge's own text.
    INSUFFICIENT_SCOPE = "credential_insufficient_scope"
    # The upstream answered a tool call with a success (2xx, not 202) status and a content type
    # the HTTP transport does not allow (neither application/json nor text/event-stream).
    UNEXPECTED_CONTENT_TYPE = "transport_unexpected_content_type"


class ExternalCallError(Exception):
    """A forwarded call that failed in transport; the message is only the kind."""

    def __init__(self, kind: TransportKind) -> None:
        # Never the SDK's or the server's own text: this message may be logged or recorded.
        super().__init__(kind.value)
        self.kind = kind


# The run's seconds left before its capability deadline, set by the gateway around one forwarded
# upstream call only; None outside such a call. A stdio or HTTP session bounds its call by it.
CALL_TIME_LEFT_S: ContextVar[float | None] = ContextVar("ad_mcp_call_time_left_s", default=None)


class ExternalResultError(Exception):
    """A raw result that is not a usable object; the message is only the reason."""

    def __init__(self, reason: ResultReason) -> None:
        # Never the server's own text: this message may be logged or recorded.
        super().__init__(reason.value)
        self.reason = reason


class _Listed(Protocol):
    """Structural stand-in for ``http_transport.ListedTool``."""

    input_schema: dict[str, Any]


class _RawResult(Protocol):
    """Structural stand-in for ``http_transport.RawCallResult``."""

    content: list[dict[str, Any]]
    structured_content: dict[str, Any] | None
    is_error: bool


@dataclass(frozen=True)
class ExternalServer:
    """What the gateway needs to admit, forward and check one external call."""

    listed: Mapping[str, _Listed]  # bare name -> the server's own listing
    read_only: frozenset[str]  # bare names the config declares read_only true
    call: Callable[[str, dict[str, Any]], _RawResult]
    credential: Secret = field(repr=False)
    error_marker: str | None = None  # a top-level key that marks a JSON object result as an error; None never reclassifies
    error_detail: ErrorDetailLocations | None = None  # where code, status and retryable sit in a marked result; None extracts nothing


def listed_schema_sha256(input_schema: dict[str, Any]) -> str:
    """The contract's hash rule with the output schema absent, as pins record it."""
    return synthetic_tools.schema_sha256({"inputSchema": input_schema, "outputSchema": None})


def admit(
    server: ExternalServer,
    pins: Mapping[str, str],
    tool: str,
    args: dict[str, Any],
    checks: bounded_validation.CheckProcess | None = None,
) -> AdmissionReason | None:
    """The first failed admission check, in a fixed order, or None when admitted."""
    bare = tool[len(TOOL_PREFIX) :]
    listed = server.listed.get(bare)
    if listed is None:
        return AdmissionReason.TOOL_NOT_LISTED
    if bare not in server.read_only:
        return AdmissionReason.NOT_DECLARED_READ_ONLY
    if tool not in pins:
        return AdmissionReason.PIN_MISSING
    if pins[tool] != listed_schema_sha256(listed.input_schema):
        return AdmissionReason.PIN_MISMATCH
    if not schema_evaluability.evaluable(listed.input_schema):
        return AdmissionReason.UNEVALUABLE_SCHEMA
    return _ADMISSION_BY_VERDICT[
        bounded_validation.validate(listed.input_schema, args, checks)
    ]


def interpret(raw: _RawResult, error_marker: str | None = None) -> dict[str, Any]:
    """The result object of a raw call, or ``ExternalResultError`` naming why there is none or that it carries ``error_marker`` as a top-level key."""
    value = result_object(raw)
    if error_marker is not None and error_marker in value:
        raise ExternalResultError(ResultReason.ERROR_MARKER_PRESENT)
    return value


def result_object(raw: _RawResult) -> dict[str, Any]:
    """The result object of a raw call, or ``ExternalResultError`` naming why there is none."""
    if raw.is_error is True:
        raise ExternalResultError(ResultReason.SERVER_FLAGGED_ERROR)
    if raw.structured_content is not None:
        value = raw.structured_content
    elif len(raw.content) == 1 and raw.content[0].get("type") == "text":
        try:
            value = json.loads(raw.content[0]["text"])
        except ValueError:
            raise ExternalResultError(ResultReason.NON_JSON_TEXT) from None
        if type(value) is not dict:
            raise ExternalResultError(ResultReason.JSON_TEXT_NOT_OBJECT)
    else:
        raise ExternalResultError(ResultReason.NO_USABLE_CONTENT)
    return value


def credential_in(credential: Secret, value: Any) -> bool:
    """Whether the credential appears in the serialized value: raw, or as standard JSON
    string escaping writes it (either ``ensure_ascii`` form), in the text or inside a string.
    An empty credential never matches."""
    text = json.dumps(value, ensure_ascii=False)
    raw = credential.reveal()
    if raw == "":
        return False  # an empty credential matches nothing, never every value
    forms = {raw, json.dumps(raw, ensure_ascii=False)[1:-1], json.dumps(raw)[1:-1]}
    return any(
        form in text or json.dumps(form, ensure_ascii=False)[1:-1] in text for form in forms
    )


def credentials_in(credentials: Iterable[Secret | None], value: Any) -> bool:
    """Whether any one of the credentials appears in the value (see ``credential_in``).

    The value may be any JSON-serializable value, a plain error-text string included. None
    and empty credentials never match, so no credentials never refuses."""
    return any(c is not None and credential_in(c, value) for c in credentials)


def contains_credential(server: ExternalServer, value: Any) -> bool:
    """Whether the known credential appears in the serialized value (see ``credentials_in``)."""
    return credentials_in((server.credential,), value)
