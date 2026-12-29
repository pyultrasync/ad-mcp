"""Typed loader for the local, uncommitted external-server configuration.

The file is named by the environment variable ``AD_MCP_EXTERNAL_SERVER_CONFIG``
and must sit outside the repository. Loading it opens no network connection and
no MCP session; its callers are ``ad-mcp pin-entries`` and ``ad-mcp run-operation``, each
of which stops when it is unset. The credential is resolved from the reference the file
names and held only in a redacted ``Secret``: it never appears in an error message, a repr or ``dump()``.
The file is either the single-server shape (loaded as upstream ``external``) or a ``servers`` map
of named upstreams; run-operation and pin-entries get only ``external``.
"""

from __future__ import annotations

import json
import os
import string
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from urllib.parse import urlsplit

CONFIG_ENV = "AD_MCP_EXTERNAL_SERVER_CONFIG"
CONFIG_FILENAME = "external-server.json"

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FIELDS = frozenset({"endpoint", "tools", "error_marker", "credential"})
# Optional: absent loads exactly as before and extracts nothing.
_CODE_RUNS_KEY = "code_runs_allowed"
_OPTIONAL_FIELDS = frozenset({"error_detail", _CODE_RUNS_KEY})
_ERROR_DETAIL_NAMES = frozenset({"code", "status", "retryable"})
ERROR_DETAIL_MAX_DEPTH = 8
_SCHEMES = frozenset({"http", "https"})
# Plain http only to these exact hosts, compared on the parsed host, never the raw string.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CREDENTIAL_KINDS = frozenset({"env", "file"})
# The one upstream run-operation and pin-entries use; equals external_admission.SERVER_NAME (not imported: external_admission imports this module).
EXTERNAL_UPSTREAM_NAME = "external"
_SERVERS_KEY = "servers"
# Top-level in either shape; its presence alone makes serve-http check provider tokens.
_IDENTITY_PROVIDER_KEY = "identity_provider"
_IDENTITY_PROVIDER_FIELDS = frozenset({"issuer", "resource"})
# Top-level entry naming the host gateway whose signed claim names the caller.
_HOST_GATEWAY_KEY = "host_gateway"
_HOST_GATEWAY_FIELDS = frozenset({"audience", "secret"})
_HOST_GATEWAY_OPTIONAL_FIELDS = frozenset({"claim_header", "claim_meta", "caller_field"})
# Claim fields that never name a caller.
_NOT_CALLER_FIELDS = frozenset({"exp", "nbf", "iat", "aud", "iss", "jti"})
# Exact character set for an upstream name; no regex, no str.isalnum (accepts non-ASCII).
_SERVER_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "_-")
# The characters HTTP allows in a header name.
_HEADER_NAME_CHARS = _SERVER_NAME_CHARS | frozenset("!#$%&'*+.^`|~")
_UPSTREAM_OPTIONAL_FIELDS = frozenset(
    {"credential", "tools", "error_marker", "error_detail", _CODE_RUNS_KEY, "code_call_bound"}
)
# Stands in for the value of a key a JSON object names more than once; never a valid value,
# so every field check refuses it, and _tools refuses it as DUPLICATE_TOOL naming the tool.
_DUPLICATE_KEY = object()


class ConfigErrorReason(str, Enum):
    UNREADABLE = "unreadable"
    NOT_JSON = "not_json"
    INSIDE_REPOSITORY = "inside_repository"
    NOT_AN_OBJECT = "not_an_object"
    MISSING_FIELD = "missing_field"
    UNKNOWN_FIELD = "unknown_field"
    INVALID_ENDPOINT = "invalid_endpoint"
    INVALID_TOOLS = "invalid_tools"
    INVALID_ERROR_MARKER = "invalid_error_marker"
    INVALID_ERROR_DETAIL = "invalid_error_detail"
    INVALID_CREDENTIAL_REF = "invalid_credential_ref"
    CREDENTIAL_UNRESOLVED = "credential_unresolved"
    INVALID_SERVERS = "invalid_servers"
    INVALID_SERVER_NAME = "invalid_server_name"
    MIXED_SHAPE = "mixed_shape"
    INVALID_TRANSPORT = "invalid_transport"
    INVALID_COMMAND = "invalid_command"
    INVALID_ENV = "invalid_env"
    MISSING_EXTERNAL_SERVER = "missing_external_server"
    UNSUPPORTED_TRANSPORT = "unsupported_transport"
    DUPLICATE_TOOL = "duplicate_tool"
    INVALID_CODE_RUNS_ALLOWED = "invalid_code_runs_allowed"
    CODE_RUN_CREDENTIAL_ENV = "code_run_credential_env"
    INVALID_CODE_CALL_BOUND = "invalid_code_call_bound"
    INVALID_IDENTITY_PROVIDER = "invalid_identity_provider"
    RESOURCE_NOT_THIS_FACE = "resource_not_this_face"
    INVALID_HOST_GATEWAY = "invalid_host_gateway"
    HOST_GATEWAY_WITH_IDENTITY_PROVIDER = "host_gateway_with_identity_provider"


class ConfigError(Exception):
    """A malformed or unusable config; the message names only reason and field."""

    def __init__(self, reason: ConfigErrorReason, field: str) -> None:
        # Never the file's contents or the credential: this text may be logged.
        super().__init__(f"{reason.value}: {field}")
        self.reason = reason
        self.field = field


class Secret:
    """Holds a credential; only ``reveal()`` returns it."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(<redacted>)"

    def __str__(self) -> str:
        return "Secret(<redacted>)"


@dataclass(frozen=True)
class NotConfigured:
    """The location variable is unset or blank."""


@dataclass(frozen=True)
class ToolDeclaration:
    name: str
    read_only: bool


@dataclass(frozen=True)
class CredentialRef:
    kind: str
    target: str


@dataclass(frozen=True)
class ErrorDetailLocations:
    """Where code, status and retryable sit in an error-marked result: key paths from its top level."""

    code: tuple[str, ...]
    status: tuple[str, ...]
    retryable: tuple[str, ...]


@dataclass(frozen=True)
class StdioCommand:
    """A stdio upstream's child: argv, plus the names of parent variables it may receive."""

    command: str
    args: tuple[str, ...]
    env: tuple[str, ...]


@dataclass(frozen=True)
class ExternalServerConfig:
    endpoint: str | None
    tools: tuple[ToolDeclaration, ...]
    error_marker: str
    credential_ref: CredentialRef
    credential: Secret = field(repr=False, compare=False)
    error_detail: ErrorDetailLocations | None = None
    # Set only for a stdio upstream; None opens Streamable HTTP at endpoint.
    stdio: StdioCommand | None = None

    def dump(self) -> dict:
        """Every field except the credential itself."""
        dumped = {
            "endpoint": self.endpoint,
            "tools": {tool.name: {"read_only": tool.read_only} for tool in self.tools},
            "error_marker": self.error_marker,
            "credential_ref": {
                "kind": self.credential_ref.kind,
                "target": self.credential_ref.target,
            },
        }
        if self.error_detail is not None:
            dumped["error_detail"] = {
                "code": list(self.error_detail.code),
                "status": list(self.error_detail.status),
                "retryable": list(self.error_detail.retryable),
            }
        if self.stdio is not None:
            dumped["stdio"] = {
                "command": self.stdio.command,
                "args": list(self.stdio.args),
                "env": list(self.stdio.env),
            }
        return dumped


class Transport(str, Enum):
    STREAMABLE_HTTP = "streamable_http"
    STDIO = "stdio"


_TRANSPORTS = {t.value: t for t in Transport}


@dataclass(frozen=True)
class UpstreamSpec:
    """One named upstream; an absent optional field is None."""

    name: str
    transport: Transport
    url: str | None
    command: str | None
    args: tuple[str, ...]
    tools: tuple[ToolDeclaration, ...] | None
    error_marker: str | None
    credential_ref: CredentialRef | None
    credential: Secret | None = field(repr=False, compare=False)
    error_detail: ErrorDetailLocations | None = None
    # Names of parent variables a stdio child receives; never values.
    env: tuple[str, ...] = ()
    # The operator's declaration that code runs are allowed on this upstream; absent is False.
    # No run reads it: every run of model-written code on an upstream is still refused.
    code_runs_allowed: bool = False
    # The operator's cross-run bound on model-written calls to this upstream; None (absent)
    # resolves to spend_ledger.DEFAULT_BOUND (500) in the gateway.
    code_call_bound: int | None = None

    @property
    def read_only_overrides(self) -> dict[str, bool]:
        """The operator's explicit read-only value per tool name; empty when no tools are configured."""
        return {tool.name: tool.read_only for tool in self.tools or ()}


@dataclass(frozen=True)
class IdentityProvider:
    """The provider whose access tokens serve-http accepts, and the audience they must name."""

    issuer: str
    resource: str


@dataclass(frozen=True)
class HostGateway:
    """The host gateway whose signed claim names the caller: its audience and shared secret,
    where the claim is, and which of its fields is the caller."""

    audience: str
    secret: Secret = field(repr=False, compare=False)
    # None means the face's own header.
    claim_header: str | None = None
    # The keys from params._meta down to the claim; empty means _meta is not read.
    claim_meta: tuple[str, ...] = ()
    caller_field: str = "sub"


def _read_config(source: Mapping[str, str], repo_root: Path) -> dict | NotConfigured:
    """The JSON object in the file named by ``CONFIG_ENV``; a repeated key holds
    ``_DUPLICATE_KEY``."""
    raw = source.get(CONFIG_ENV, "").strip()
    if raw == "":
        return NotConfigured()
    path = Path(raw)
    if path.resolve().is_relative_to(repo_root.resolve()):
        raise ConfigError(ConfigErrorReason.INSIDE_REPOSITORY, "config")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ConfigError(ConfigErrorReason.UNREADABLE, "config") from None

    def mark_duplicates(pairs: list[tuple[str, object]]) -> dict:
        # A repeated key keeps the sentinel instead of last-wins, so loading refuses it.
        obj: dict = {}
        for key, value in pairs:
            obj[key] = _DUPLICATE_KEY if key in obj else value
        return obj

    try:
        data = json.loads(text, object_pairs_hook=mark_duplicates)
    except ValueError:
        raise ConfigError(ConfigErrorReason.NOT_JSON, "config") from None
    if type(data) is not dict:
        raise ConfigError(ConfigErrorReason.NOT_AN_OBJECT, "config")
    return data


def _face_entry(
    data: dict,
    key: str,
    fields: frozenset[str],
    invalid: ConfigErrorReason,
    optional: frozenset[str] = frozenset(),
) -> dict:
    """``data[key]``, refused unless it is an object holding ``fields`` and at most ``optional``."""
    entry = data[key]
    if type(entry) is not dict:
        raise ConfigError(invalid, key)
    for reason, names in (
        (ConfigErrorReason.UNKNOWN_FIELD, set(entry) - fields - optional),
        (ConfigErrorReason.MISSING_FIELD, fields - set(entry)),
    ):
        if names:
            raise ConfigError(reason, f"{key}.{min(names)}")
    return entry


def load_identity_provider(
    env: Mapping[str, str] | None = None, repo_root: Path = _REPO_ROOT
) -> IdentityProvider | None:
    """The config's ``identity_provider`` entry, or None when no config or no entry exists.

    An entry that is present but blank, malformed or incomplete raises ``ConfigError``.
    """
    data = _read_config(env if env is not None else os.environ, repo_root)
    if isinstance(data, NotConfigured) or _IDENTITY_PROVIDER_KEY not in data:
        return None
    entry = _face_entry(
        data,
        _IDENTITY_PROVIDER_KEY,
        _IDENTITY_PROVIDER_FIELDS,
        ConfigErrorReason.INVALID_IDENTITY_PROVIDER,
    )
    for name, value in entry.items():
        try:
            parts = urlsplit(_endpoint(value))
        except ConfigError:
            parts = None
        if parts is None or value != value.strip() or "@" in parts.netloc or set(value) & {"?", "#"}:
            raise ConfigError(
                ConfigErrorReason.INVALID_IDENTITY_PROVIDER, f"{_IDENTITY_PROVIDER_KEY}.{name}"
            )
    return IdentityProvider(**entry)


def load_host_gateway(
    env: Mapping[str, str] | None = None, repo_root: Path = _REPO_ROOT
) -> HostGateway | None:
    """The config's ``host_gateway`` entry, or None when no config or no entry exists.

    A bad entry raises ``ConfigError``.
    """
    source = env if env is not None else os.environ
    data = _read_config(source, repo_root)
    if isinstance(data, NotConfigured) or _HOST_GATEWAY_KEY not in data:
        return None
    if _IDENTITY_PROVIDER_KEY in data:
        raise ConfigError(ConfigErrorReason.HOST_GATEWAY_WITH_IDENTITY_PROVIDER, _HOST_GATEWAY_KEY)
    entry = _face_entry(
        data,
        _HOST_GATEWAY_KEY,
        _HOST_GATEWAY_FIELDS,
        ConfigErrorReason.INVALID_HOST_GATEWAY,
        optional=_HOST_GATEWAY_OPTIONAL_FIELDS,
    )
    texts = {name: value for name, value in entry.items() if name != "secret"}
    for name, value in texts.items():
        if (
            type(value) is not str
            or value == ""
            or value != value.strip()
            or (name == "claim_header" and not set(value) <= _HEADER_NAME_CHARS)
            or (name == "claim_meta" and (value[0] != "/" or "" in value[1:].split("/")))
            or (name == "caller_field" and value in _NOT_CALLER_FIELDS)
        ):
            raise ConfigError(ConfigErrorReason.INVALID_HOST_GATEWAY, f"{_HOST_GATEWAY_KEY}.{name}")
    if "claim_meta" in texts:
        # A JSON Pointer (RFC 6901): only "/" separates keys, dots never do, and "~1" is a "/"
        # inside a key.
        texts["claim_meta"] = tuple(
            key.replace("~1", "/").replace("~0", "~") for key in texts["claim_meta"][1:].split("/")
        )
    try:
        _, secret = _credential(entry["secret"], source, repo_root)
    except ConfigError as exc:
        raise ConfigError(exc.reason, "host_gateway.secret") from None
    return HostGateway(secret=secret, **texts)


def load_upstreams(
    env: Mapping[str, str] | None = None,
    repo_root: Path = _REPO_ROOT,
    *,
    only: str | None = None,
) -> dict[str, UpstreamSpec] | NotConfigured:
    """Read every named upstream from the file named by ``CONFIG_ENV`` in ``env``.

    A single-server file loads as one upstream named ``EXTERNAL_UPSTREAM_NAME``. With
    ``only``, every other entry of a ``servers`` map is skipped after the name check: it is
    not parsed and its credential is not read. Opens no connection.
    """
    source = env if env is not None else os.environ
    data = _read_config(source, repo_root)
    if isinstance(data, NotConfigured):
        return data
    # Only serve-http uses these two entries (load_identity_provider, load_host_gateway);
    # no upstream is read from them.
    data.pop(_IDENTITY_PROVIDER_KEY, None)
    data.pop(_HOST_GATEWAY_KEY, None)
    if _SERVERS_KEY not in data:
        return {EXTERNAL_UPSTREAM_NAME: _legacy(data, source, repo_root)}
    if set(data) != {_SERVERS_KEY}:
        raise ConfigError(ConfigErrorReason.MIXED_SHAPE, "config")
    servers = data[_SERVERS_KEY]
    if type(servers) is not dict or len(servers) == 0:
        raise ConfigError(ConfigErrorReason.INVALID_SERVERS, "servers")
    # Every name is checked before any entry is parsed.
    for name in servers:
        if name == "" or not set(name) <= _SERVER_NAME_CHARS:
            raise ConfigError(ConfigErrorReason.INVALID_SERVER_NAME, name)
    result = {}
    for name, entry in servers.items():
        if only is not None and name != only:
            continue
        try:
            result[name] = _upstream(name, entry, source, repo_root)
        except ConfigError as exc:
            raise ConfigError(exc.reason, f"{name}.{exc.field}") from None
    return result


def _legacy(data: dict, source: Mapping[str, str], repo_root: Path) -> UpstreamSpec:
    unknown = sorted(set(data) - _FIELDS - _OPTIONAL_FIELDS)
    if unknown:
        raise ConfigError(ConfigErrorReason.UNKNOWN_FIELD, unknown[0])
    missing = sorted(_FIELDS - set(data))
    if missing:
        raise ConfigError(ConfigErrorReason.MISSING_FIELD, missing[0])
    endpoint = _endpoint(data["endpoint"])
    tools = _tools(data["tools"])
    error_marker = _error_marker(data["error_marker"])
    credential_ref, credential = _credential(data["credential"], source, repo_root)
    error_detail = _error_detail(data["error_detail"]) if "error_detail" in data else None
    code_runs_allowed = (
        _code_runs_allowed(data[_CODE_RUNS_KEY], f"{EXTERNAL_UPSTREAM_NAME}.{_CODE_RUNS_KEY}")
        if _CODE_RUNS_KEY in data
        else False
    )
    return UpstreamSpec(
        name=EXTERNAL_UPSTREAM_NAME,
        transport=Transport.STREAMABLE_HTTP,
        url=endpoint,
        command=None,
        args=(),
        tools=tools,
        error_marker=error_marker,
        credential_ref=credential_ref,
        credential=credential,
        error_detail=error_detail,
        code_runs_allowed=code_runs_allowed,
    )


def _upstream(
    name: str, entry: object, source: Mapping[str, str], repo_root: Path
) -> UpstreamSpec:
    if type(entry) is not dict:
        raise ConfigError(ConfigErrorReason.NOT_AN_OBJECT, "entry")
    if "transport" not in entry:
        raise ConfigError(ConfigErrorReason.MISSING_FIELD, "transport")
    value = entry["transport"]
    if type(value) is not str or value not in _TRANSPORTS:
        raise ConfigError(ConfigErrorReason.INVALID_TRANSPORT, "transport")
    transport = _TRANSPORTS[value]
    own = {"url"} if transport is Transport.STREAMABLE_HTTP else {"command", "args", "env"}
    unknown = sorted(set(entry) - (_UPSTREAM_OPTIONAL_FIELDS | {"transport"} | own))
    if unknown:
        raise ConfigError(ConfigErrorReason.UNKNOWN_FIELD, unknown[0])
    url = None
    command = None
    args: tuple[str, ...] = ()
    env: tuple[str, ...] = ()
    if transport is Transport.STREAMABLE_HTTP:
        if "url" not in entry:
            raise ConfigError(ConfigErrorReason.MISSING_FIELD, "url")
        try:
            url = _endpoint(entry["url"])
        except ConfigError:
            raise ConfigError(ConfigErrorReason.INVALID_ENDPOINT, "url") from None
    else:
        if "command" not in entry:
            raise ConfigError(ConfigErrorReason.MISSING_FIELD, "command")
        command = entry["command"]
        if type(command) is not str or command == "":
            raise ConfigError(ConfigErrorReason.INVALID_COMMAND, "command")
        raw_args = entry.get("args", [])
        if type(raw_args) is not list or any(type(a) is not str for a in raw_args):
            raise ConfigError(ConfigErrorReason.INVALID_COMMAND, "args")
        args = tuple(raw_args)
        raw_env = entry.get("env", [])
        if type(raw_env) is not list or any(
            type(n) is not str or n == "" or "=" in n or "\x00" in n for n in raw_env
        ):
            raise ConfigError(ConfigErrorReason.INVALID_ENV, "env")
        env = tuple(raw_env)
    tools = _tools(entry["tools"]) if "tools" in entry else None
    error_marker = _error_marker(entry["error_marker"]) if "error_marker" in entry else None
    error_detail = _error_detail(entry["error_detail"]) if "error_detail" in entry else None
    code_runs_allowed = (
        _code_runs_allowed(entry[_CODE_RUNS_KEY], _CODE_RUNS_KEY)
        if _CODE_RUNS_KEY in entry
        else False
    )
    code_call_bound = entry.get("code_call_bound")
    if "code_call_bound" in entry and (type(code_call_bound) is not int or code_call_bound < 1):
        raise ConfigError(ConfigErrorReason.INVALID_CODE_CALL_BOUND, "code_call_bound")
    credential_ref, credential = (
        _credential(entry["credential"], source, repo_root)
        if "credential" in entry
        else (None, None)
    )
    # A code-run stdio upstream must not be handed the variable its own credential is read from.
    if (
        code_runs_allowed
        and transport is Transport.STDIO
        and credential_ref is not None
        and credential_ref.kind == "env"
        and credential_ref.target in env
    ):
        raise ConfigError(ConfigErrorReason.CODE_RUN_CREDENTIAL_ENV, "env")
    return UpstreamSpec(
        name=name,
        transport=transport,
        url=url,
        command=command,
        args=args,
        env=env,
        tools=tools,
        error_marker=error_marker,
        credential_ref=credential_ref,
        credential=credential,
        error_detail=error_detail,
        code_runs_allowed=code_runs_allowed,
        code_call_bound=code_call_bound,
    )


def render_stdio_config(name: str, command: str, args: list[str], read_only_tool: str) -> str:
    """The text of a config declaring one stdio upstream: ``read_only_tool`` declared read-only
    and code runs allowed. ``load_upstreams`` reads it back."""
    entry = {
        "transport": Transport.STDIO.value,
        "command": command,
        "args": args,
        "tools": {read_only_tool: {"read_only": True}},
        _CODE_RUNS_KEY: True,
    }
    return json.dumps({_SERVERS_KEY: {name: entry}}, indent=2) + "\n"


def _as_external(spec: UpstreamSpec) -> ExternalServerConfig:
    for attr, value in (
        ("credential", spec.credential),
        ("error_marker", spec.error_marker),
        ("tools", spec.tools),
    ):
        if value is None:
            raise ConfigError(ConfigErrorReason.MISSING_FIELD, f"{EXTERNAL_UPSTREAM_NAME}.{attr}")
    return ExternalServerConfig(
        endpoint=spec.url,
        tools=spec.tools,
        error_marker=spec.error_marker,
        credential_ref=spec.credential_ref,
        credential=spec.credential,
        error_detail=spec.error_detail,
        stdio=(
            StdioCommand(command=spec.command, args=spec.args, env=spec.env)
            if spec.transport is Transport.STDIO
            else None
        ),
    )


def load(
    env: Mapping[str, str] | None = None, repo_root: Path = _REPO_ROOT
) -> ExternalServerConfig | NotConfigured:
    """Read the config named by ``CONFIG_ENV`` in ``env`` (default: ``os.environ``).

    Unset or blank gives ``NotConfigured``; every other failure raises
    ``ConfigError``. No field has a default. Only the upstream named ``external`` is ever
    returned, never another.
    """
    upstreams = load_upstreams(env, repo_root, only=EXTERNAL_UPSTREAM_NAME)
    if isinstance(upstreams, NotConfigured):
        return upstreams
    if EXTERNAL_UPSTREAM_NAME not in upstreams:
        raise ConfigError(ConfigErrorReason.MISSING_EXTERNAL_SERVER, EXTERNAL_UPSTREAM_NAME)
    return _as_external(upstreams[EXTERNAL_UPSTREAM_NAME])


def _endpoint(value: object) -> str:
    if type(value) is str:
        try:
            parts = urlsplit(value)
        except ValueError:
            raise ConfigError(ConfigErrorReason.INVALID_ENDPOINT, "endpoint") from None
        if (
            parts.scheme in _SCHEMES
            and parts.netloc != ""
            and (parts.scheme == "https" or parts.hostname in _LOOPBACK_HOSTS)
        ):
            return value
    raise ConfigError(ConfigErrorReason.INVALID_ENDPOINT, "endpoint")


def _tools(value: object) -> tuple[ToolDeclaration, ...]:
    if type(value) is not dict or len(value) == 0:
        raise ConfigError(ConfigErrorReason.INVALID_TOOLS, "tools")
    declarations = []
    for name, spec in value.items():
        if type(name) is not str or name == "":
            raise ConfigError(ConfigErrorReason.INVALID_TOOLS, "tools")
        if spec is _DUPLICATE_KEY:
            raise ConfigError(ConfigErrorReason.DUPLICATE_TOOL, f"tools.{name}")
        if type(spec) is not dict or set(spec) != {"read_only"}:
            raise ConfigError(ConfigErrorReason.INVALID_TOOLS, "tools")
        if type(spec["read_only"]) is not bool:
            raise ConfigError(ConfigErrorReason.INVALID_TOOLS, "tools")
        declarations.append(ToolDeclaration(name=name, read_only=spec["read_only"]))
    return tuple(sorted(declarations, key=lambda tool: tool.name))


def _code_runs_allowed(value: object, field: str) -> bool:
    """Exactly JSON true or false; anything else (a string, a number, null, a repeated key) is
    refused."""
    if type(value) is bool:
        return value
    raise ConfigError(ConfigErrorReason.INVALID_CODE_RUNS_ALLOWED, field)


def _error_marker(value: object) -> str:
    if type(value) is str and value != "":
        return value
    raise ConfigError(ConfigErrorReason.INVALID_ERROR_MARKER, "error_marker")


def _error_detail(value: object) -> ErrorDetailLocations:
    if (
        type(value) is dict
        and set(value) == _ERROR_DETAIL_NAMES
        and all(_is_location(value[name]) for name in _ERROR_DETAIL_NAMES)
    ):
        return ErrorDetailLocations(**{name: tuple(value[name]) for name in _ERROR_DETAIL_NAMES})
    raise ConfigError(ConfigErrorReason.INVALID_ERROR_DETAIL, "error_detail")


def _is_location(path: object) -> bool:
    return (
        type(path) is list
        and 1 <= len(path) <= ERROR_DETAIL_MAX_DEPTH
        and all(type(key) is str and key != "" for key in path)
    )


def _credential(
    value: object, source: Mapping[str, str], repo_root: Path
) -> tuple[CredentialRef, Secret]:
    if type(value) is not dict or len(value) != 1:
        raise ConfigError(ConfigErrorReason.INVALID_CREDENTIAL_REF, "credential")
    ((kind, target),) = value.items()
    if kind not in _CREDENTIAL_KINDS or type(target) is not str or target == "":
        raise ConfigError(ConfigErrorReason.INVALID_CREDENTIAL_REF, "credential")
    if kind == "file":
        if not Path(target).is_absolute():
            raise ConfigError(ConfigErrorReason.INVALID_CREDENTIAL_REF, "credential")
        if Path(target).resolve().is_relative_to(repo_root.resolve()):
            raise ConfigError(ConfigErrorReason.INSIDE_REPOSITORY, "credential")
        try:
            resolved = Path(target).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            raise ConfigError(ConfigErrorReason.CREDENTIAL_UNRESOLVED, "credential") from None
    else:
        resolved = source.get(target, "").strip()
    if resolved == "":
        raise ConfigError(ConfigErrorReason.CREDENTIAL_UNRESOLVED, "credential")
    return CredentialRef(kind=kind, target=target), Secret(resolved)
