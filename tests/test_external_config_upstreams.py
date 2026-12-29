"""The named-upstreams shape of the external-server config: typed failures, external-only load.

Every call passes ``env=`` and a separate ``repo_root=`` so the host environment and
the real repository never leak in. No network, no subprocess. All values are synthetic.
"""

import json

import pytest

from ad_mcp import external_admission, pin_entries
from ad_mcp.external_config import (
    CONFIG_ENV,
    EXTERNAL_UPSTREAM_NAME,
    ConfigError,
    ConfigErrorReason,
    ExternalServerConfig,
    StdioCommand,
    Transport,
    load,
    load_upstreams,
)

SECRET = "synthetic-upstream-secret-4c9e"
HTTP_MIN = {"transport": "streamable_http", "url": "https://minimal.invalid/mcp"}
STDIO_MIN = {"transport": "stdio", "command": "synthetic-server"}

_LEGACY = {
    "endpoint": "https://synthetic.invalid/mcp",
    "tools": {"synthetic_lookup": {"read_only": True}},
    "error_marker": "SYNTHETIC_ERROR",
    "credential": {"env": "SYN_TOKEN"},
}
_ERROR_DETAIL = {
    "code": ["error", "code"],
    "status": ["error", "status"],
    "retryable": ["error", "retryable"],
}


def _write(tmp_path, data):
    folder = tmp_path / "cfg"
    folder.mkdir(exist_ok=True)
    path = folder / "external-server.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return repo


def _env(path):
    return {CONFIG_ENV: str(path), "SYN_TOKEN": SECRET}


def _upstreams(tmp_path, data):
    return load_upstreams(env=_env(_write(tmp_path, data)), repo_root=_repo(tmp_path))


def _load(tmp_path, data):
    return load(env=_env(_write(tmp_path, data)), repo_root=_repo(tmp_path))


def _refused(call, tmp_path, data):
    with pytest.raises(ConfigError) as info:
        call(tmp_path, data)
    return info.value


def test_two_named_upstreams_keep_their_transports(tmp_path):
    upstreams = _upstreams(
        tmp_path,
        {
            "servers": {
                "alpha": {
                    "transport": "streamable_http",
                    "url": "https://alpha.invalid/mcp",
                    "credential": {"env": "SYN_TOKEN"},
                },
                "beta": {"transport": "stdio", "command": "synthetic-server", "args": ["--flag"]},
            }
        },
    )
    assert set(upstreams) == {"alpha", "beta"}
    alpha, beta = upstreams["alpha"], upstreams["beta"]
    assert alpha.transport is Transport.STREAMABLE_HTTP
    assert alpha.url == "https://alpha.invalid/mcp"
    assert alpha.command is None
    assert beta.transport is Transport.STDIO
    assert beta.command == "synthetic-server"
    assert beta.args == ("--flag",)
    assert beta.url is None


def test_minimal_entries_resolve_optional_fields_to_none(tmp_path):
    upstreams = _upstreams(tmp_path, {"servers": {"h": HTTP_MIN, "s": STDIO_MIN}})
    for spec in upstreams.values():
        assert spec.tools is None
        assert spec.error_marker is None
        assert spec.credential_ref is None
        assert spec.credential is None
        assert spec.error_detail is None
    assert upstreams["s"].args == ()


@pytest.mark.parametrize("data", [_LEGACY, {**_LEGACY, "error_detail": _ERROR_DETAIL}])
def test_legacy_file_loads_as_one_external_upstream(tmp_path, data):
    upstreams = _upstreams(tmp_path, data)
    assert list(upstreams) == ["external"]
    spec = upstreams["external"]
    cfg = _load(tmp_path, data)
    assert spec.transport is Transport.STREAMABLE_HTTP
    assert spec.url == cfg.endpoint
    assert spec.tools == cfg.tools
    assert spec.error_marker == cfg.error_marker
    assert spec.credential_ref == cfg.credential_ref
    assert spec.error_detail == cfg.error_detail
    assert spec.credential.reveal() == cfg.credential.reveal()


@pytest.mark.parametrize("name", ["", "a b", "a.b", "a/b", "a:b", "été"])
def test_invalid_server_name_is_rejected_naming_it(tmp_path, name):
    exc = _refused(_upstreams, tmp_path, {"servers": {name: HTTP_MIN}})
    assert exc.reason is ConfigErrorReason.INVALID_SERVER_NAME
    assert exc.field == name


def test_ascii_letters_digits_dash_underscore_name_loads(tmp_path):
    assert list(_upstreams(tmp_path, {"servers": {"a-B_9": HTTP_MIN}})) == ["a-B_9"]


@pytest.mark.parametrize(
    ("entry", "field"),
    [({"transport": "stdio"}, "x.command"), ({"transport": "streamable_http"}, "x.url")],
)
def test_stdio_without_command_and_http_without_url_are_rejected(tmp_path, entry, field):
    exc = _refused(_upstreams, tmp_path, {"servers": {"x": entry}})
    assert exc.reason is ConfigErrorReason.MISSING_FIELD
    assert exc.field == field


@pytest.mark.parametrize(
    ("entry", "reason", "field"),
    [
        ({"url": "https://x.invalid/mcp"}, ConfigErrorReason.MISSING_FIELD, "x.transport"),
        (
            {"transport": "sse", "url": "https://x.invalid/mcp"},
            ConfigErrorReason.INVALID_TRANSPORT,
            "x.transport",
        ),
        (
            {**STDIO_MIN, "url": "https://x.invalid/mcp"},
            ConfigErrorReason.UNKNOWN_FIELD,
            "x.url",
        ),
        ({**STDIO_MIN, "args": [1]}, ConfigErrorReason.INVALID_COMMAND, "x.args"),
    ],
)
def test_bad_transport_is_typed(tmp_path, entry, reason, field):
    exc = _refused(_upstreams, tmp_path, {"servers": {"x": entry}})
    assert exc.reason is reason
    assert exc.field == field


@pytest.mark.parametrize(
    ("data", "reason", "field"),
    [
        (
            {"servers": {"x": HTTP_MIN}, "endpoint": "https://x.invalid/mcp"},
            ConfigErrorReason.MIXED_SHAPE,
            "config",
        ),
        ({"servers": {}}, ConfigErrorReason.INVALID_SERVERS, "servers"),
        ({"servers": []}, ConfigErrorReason.INVALID_SERVERS, "servers"),
    ],
)
def test_servers_with_legacy_keys_is_mixed_shape(tmp_path, data, reason, field):
    exc = _refused(_upstreams, tmp_path, data)
    assert exc.reason is reason
    assert exc.field == field


def test_load_returns_only_external_among_several(tmp_path):
    cfg = _load(
        tmp_path,
        {
            "servers": {
                "external": {
                    "transport": "streamable_http",
                    "url": "https://external.invalid/mcp",
                    "tools": {"synthetic_lookup": {"read_only": True}},
                    "error_marker": "SYNTHETIC_ERROR",
                    "credential": {"env": "SYN_TOKEN"},
                },
                "other": {
                    "transport": "streamable_http",
                    "url": "https://other.invalid/mcp",
                    "credential": {"env": "SYN_OTHER_UNSET"},
                },
                "broken": {"transport": "stdio"},
            }
        },
    )
    assert isinstance(cfg, ExternalServerConfig)
    assert cfg.endpoint == "https://external.invalid/mcp"


def test_load_without_external_refuses_typed(tmp_path):
    exc = _refused(_load, tmp_path, {"servers": {"other": HTTP_MIN}})
    assert exc.reason is ConfigErrorReason.MISSING_EXTERNAL_SERVER
    assert exc.field == "external"
    assert "external" in str(exc)


@pytest.mark.parametrize(
    ("entry", "reason", "field"),
    [
        (STDIO_MIN, ConfigErrorReason.MISSING_FIELD, "external.credential"),
        (
            {
                **HTTP_MIN,
                "tools": {"synthetic_lookup": {"read_only": True}},
                "error_marker": "SYNTHETIC_ERROR",
            },
            ConfigErrorReason.MISSING_FIELD,
            "external.credential",
        ),
    ],
)
def test_load_external_stdio_or_incomplete_is_typed(tmp_path, entry, reason, field):
    exc = _refused(_load, tmp_path, {"servers": {"external": entry}})
    assert exc.reason is reason
    assert exc.field == field


def test_external_name_matches_consumers():
    assert EXTERNAL_UPSTREAM_NAME == external_admission.SERVER_NAME
    assert EXTERNAL_UPSTREAM_NAME == pin_entries.EXTERNAL_SERVER_NAME


def test_upstream_repr_hides_credential(tmp_path):
    upstreams = _upstreams(
        tmp_path, {"servers": {"alpha": {**HTTP_MIN, "credential": {"env": "SYN_TOKEN"}}}}
    )
    spec = upstreams["alpha"]
    assert spec.credential.reveal() == SECRET
    assert SECRET not in repr(spec)


def test_stdio_env_names_load(tmp_path):
    upstreams = _upstreams(
        tmp_path,
        {
            "servers": {
                "x": {**STDIO_MIN, "args": ["-v"], "env": ["SYN_A", "SYN_B"]},
                "y": HTTP_MIN,
            }
        },
    )
    assert upstreams["x"].env == ("SYN_A", "SYN_B")
    assert upstreams["y"].env == ()


@pytest.mark.parametrize(
    ("entry", "reason", "field"),
    [
        ({**STDIO_MIN, "command": ""}, ConfigErrorReason.INVALID_COMMAND, "x.command"),
        ({**STDIO_MIN, "command": 7}, ConfigErrorReason.INVALID_COMMAND, "x.command"),
        ({**STDIO_MIN, "env": "SYN_A"}, ConfigErrorReason.INVALID_ENV, "x.env"),
        ({**STDIO_MIN, "env": [1]}, ConfigErrorReason.INVALID_ENV, "x.env"),
        ({**STDIO_MIN, "env": [""]}, ConfigErrorReason.INVALID_ENV, "x.env"),
        ({**STDIO_MIN, "env": ["A=B"]}, ConfigErrorReason.INVALID_ENV, "x.env"),
        ({**HTTP_MIN, "env": ["SYN_A"]}, ConfigErrorReason.UNKNOWN_FIELD, "x.env"),
    ],
)
def test_bad_stdio_command_or_env_is_typed(tmp_path, entry, reason, field):
    exc = _refused(_upstreams, tmp_path, {"servers": {"x": entry}})
    assert exc.reason is reason
    assert exc.field == field


def test_load_external_stdio_dispatches(tmp_path):
    external = {
        **STDIO_MIN,
        "args": ["a"],
        "env": ["SYN_A"],
        "tools": {"synthetic_lookup": {"read_only": True}},
        "error_marker": "SYNTHETIC_ERROR",
        "credential": {"env": "SYN_TOKEN"},
    }
    cfg = _load(tmp_path, {"servers": {"external": external}})
    assert cfg.endpoint is None
    assert cfg.stdio == StdioCommand(command="synthetic-server", args=("a",), env=("SYN_A",))
    assert cfg.dump()["stdio"] == {"command": "synthetic-server", "args": ["a"], "env": ["SYN_A"]}
    assert SECRET not in json.dumps(cfg.dump())
    assert _load(tmp_path, _LEGACY).stdio is None


def _refused_raw(tmp_path, text):
    folder = tmp_path / "cfg"
    folder.mkdir(exist_ok=True)
    path = folder / "external-server.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError) as info:
        load_upstreams(env=_env(path), repo_root=_repo(tmp_path))
    return info.value


def test_read_only_overrides_map_each_named_upstream(tmp_path):
    tools = {"lookup": {"read_only": True}, "apply": {"read_only": False}}
    upstreams = _upstreams(
        tmp_path, {"servers": {"alpha": {**HTTP_MIN, "tools": tools}, "beta": STDIO_MIN}}
    )
    assert upstreams["alpha"].read_only_overrides == {"lookup": True, "apply": False}
    assert upstreams["beta"].read_only_overrides == {}


def test_legacy_read_only_overrides(tmp_path):
    spec = _upstreams(tmp_path, _LEGACY)["external"]
    assert spec.read_only_overrides == {"synthetic_lookup": True}


def test_duplicate_tool_in_one_upstream_is_refused_naming_both(tmp_path):
    exc = _refused_raw(
        tmp_path,
        '{"servers": {"alpha": {"transport": "streamable_http", '
        '"url": "https://alpha.invalid/mcp", "tools": '
        '{"lookup": {"read_only": true}, "lookup": {"read_only": false}}}}}',
    )
    assert exc.reason is ConfigErrorReason.DUPLICATE_TOOL
    assert exc.field == "alpha.tools.lookup"
    assert "alpha" in str(exc)
    assert "lookup" in str(exc)


def test_duplicate_tool_in_legacy_file_is_refused(tmp_path):
    exc = _refused_raw(
        tmp_path,
        '{"endpoint": "https://synthetic.invalid/mcp", "tools": '
        '{"synthetic_lookup": {"read_only": true}, "synthetic_lookup": {"read_only": false}}, '
        '"error_marker": "SYNTHETIC_ERROR", "credential": {"env": "SYN_TOKEN"}}',
    )
    assert exc.reason is ConfigErrorReason.DUPLICATE_TOOL
    assert exc.field == "tools.synthetic_lookup"


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_non_boolean_read_only_override_is_refused(tmp_path, value):
    entry = {**HTTP_MIN, "tools": {"lookup": {"read_only": value}}}
    exc = _refused(_upstreams, tmp_path, {"servers": {"alpha": entry}})
    assert exc.reason is ConfigErrorReason.INVALID_TOOLS
    assert exc.field == "alpha.tools"


def test_repeated_read_only_key_is_refused(tmp_path):
    exc = _refused_raw(
        tmp_path,
        '{"servers": {"alpha": {"transport": "streamable_http", '
        '"url": "https://alpha.invalid/mcp", "tools": '
        '{"lookup": {"read_only": true, "read_only": true}}}}}',
    )
    assert exc.reason is ConfigErrorReason.INVALID_TOOLS
    assert exc.field == "alpha.tools"


def test_duplicate_server_name_is_refused(tmp_path):
    entry = json.dumps(HTTP_MIN)
    exc = _refused_raw(tmp_path, f'{{"servers": {{"alpha": {entry}, "alpha": {entry}}}}}')
    assert exc.reason is ConfigErrorReason.NOT_AN_OBJECT
    assert exc.field == "alpha.entry"
