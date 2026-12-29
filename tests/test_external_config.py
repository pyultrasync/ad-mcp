"""The external-server config loader: inert by default, typed failures, redacted credential.

Every call passes ``env=`` and a separate ``repo_root=`` so the host environment and
the real repository never leak in. All values are synthetic.
"""

import dataclasses
import json
import os
from pathlib import Path

import pytest

from ad_mcp.external_config import (
    CONFIG_ENV,
    CONFIG_FILENAME,
    ConfigError,
    ConfigErrorReason,
    CredentialRef,
    NotConfigured,
    load,
)

ROOT = Path(__file__).resolve().parents[1]

ENDPOINT = "https://synthetic.invalid/mcp"
MARKER = "SYNTHETIC_ERROR"
CREDENTIAL = "synthetic-credential-7f3a"
MISSING_FILE = "/nonexistent-synthetic-dir/credential.txt"


def _valid():
    return {
        "endpoint": ENDPOINT,
        "tools": {
            "synthetic_lookup": {"read_only": True},
            "synthetic_list": {"read_only": False},
        },
        "error_marker": MARKER,
        "credential": {"env": "SYN_TOKEN"},
    }


def _write(tmp_path, data):
    folder = tmp_path / "cfg"
    folder.mkdir(exist_ok=True)
    path = folder / "external-server.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return repo


def _env(path, **extra):
    return {CONFIG_ENV: str(path), "SYN_TOKEN": CREDENTIAL, **extra}


def test_unset_location_is_not_configured(tmp_path):
    assert load(env={}, repo_root=_repo(tmp_path)) == NotConfigured()
    assert load(env={CONFIG_ENV: "  "}, repo_root=_repo(tmp_path)) == NotConfigured()


def test_valid_config_parses_every_field(tmp_path):
    cfg = load(env=_env(_write(tmp_path, _valid())), repo_root=_repo(tmp_path))
    assert cfg.endpoint == ENDPOINT
    assert [(tool.name, tool.read_only) for tool in cfg.tools] == [
        ("synthetic_list", False),
        ("synthetic_lookup", True),
    ]
    assert isinstance(cfg.tools, tuple)
    assert cfg.error_marker == MARKER
    assert cfg.credential_ref == CredentialRef("env", "SYN_TOKEN")


def test_credential_from_env_and_file_resolve(tmp_path):
    repo = _repo(tmp_path)
    from_env = load(env=_env(_write(tmp_path, _valid())), repo_root=repo)
    assert from_env.credential.reveal() == CREDENTIAL

    secret_file = tmp_path / "secret.txt"
    secret_file.write_text(CREDENTIAL + "\n", encoding="utf-8")
    data = _valid()
    data["credential"] = {"file": str(secret_file)}
    from_file = load(env={CONFIG_ENV: str(_write(tmp_path, data))}, repo_root=repo)
    assert from_file.credential_ref == CredentialRef("file", str(secret_file))
    assert from_file.credential.reveal() == CREDENTIAL


def test_planted_credential_absent_from_repr_and_dump(tmp_path):
    cfg = load(env=_env(_write(tmp_path, _valid())), repo_root=_repo(tmp_path))
    assert CREDENTIAL not in repr(cfg)
    assert CREDENTIAL not in str(cfg)
    assert CREDENTIAL not in json.dumps(cfg.dump())
    assert CREDENTIAL not in repr(dataclasses.asdict(cfg))
    assert "credential" not in cfg.dump()


def _with(key, value):
    data = _valid()
    data[key] = value
    return data


def _without(key):
    data = _valid()
    del data[key]
    return data


MALFORMED = [
    (_with("endpoint", 5), ConfigErrorReason.INVALID_ENDPOINT, "endpoint"),
    (_with("endpoint", "ftp://h"), ConfigErrorReason.INVALID_ENDPOINT, "endpoint"),
    (_with("endpoint", "https://"), ConfigErrorReason.INVALID_ENDPOINT, "endpoint"),
    (_with("endpoint", "http://example.com/mcp"), ConfigErrorReason.INVALID_ENDPOINT, "endpoint"),
    (
        _with("endpoint", "http://synthetic.invalid/mcp"),
        ConfigErrorReason.INVALID_ENDPOINT,
        "endpoint",
    ),
    (
        _with("endpoint", "http://localhost.example.com/mcp"),
        ConfigErrorReason.INVALID_ENDPOINT,
        "endpoint",
    ),
    (
        _with("endpoint", "http://127.0.0.1.example.com/mcp"),
        ConfigErrorReason.INVALID_ENDPOINT,
        "endpoint",
    ),
    (
        _with("endpoint", "http://localhost@example.com/mcp"),
        ConfigErrorReason.INVALID_ENDPOINT,
        "endpoint",
    ),
    (
        _with("endpoint", "http://127.0.0.1@example.com/mcp"),
        ConfigErrorReason.INVALID_ENDPOINT,
        "endpoint",
    ),
    (_with("endpoint", "http://localhost./mcp"), ConfigErrorReason.INVALID_ENDPOINT, "endpoint"),
    (_with("endpoint", "http://127.0.0.2/mcp"), ConfigErrorReason.INVALID_ENDPOINT, "endpoint"),
    (_with("endpoint", "http://0.0.0.0/mcp"), ConfigErrorReason.INVALID_ENDPOINT, "endpoint"),
    (_with("endpoint", "http://:8000/mcp"), ConfigErrorReason.INVALID_ENDPOINT, "endpoint"),
    (_with("endpoint", "http://[::1"), ConfigErrorReason.INVALID_ENDPOINT, "endpoint"),
    (_with("tools", {}), ConfigErrorReason.INVALID_TOOLS, "tools"),
    (_with("tools", {"t": {"read_only": "yes"}}), ConfigErrorReason.INVALID_TOOLS, "tools"),
    (
        _with("tools", {"t": {"read_only": True, "x": 1}}),
        ConfigErrorReason.INVALID_TOOLS,
        "tools",
    ),
    (_with("tools", {"t": {"read_only": 1}}), ConfigErrorReason.INVALID_TOOLS, "tools"),
    (_with("error_marker", ""), ConfigErrorReason.INVALID_ERROR_MARKER, "error_marker"),
    (_with("error_marker", 5), ConfigErrorReason.INVALID_ERROR_MARKER, "error_marker"),
    (
        _with("credential", {"env": "A", "file": "/b"}),
        ConfigErrorReason.INVALID_CREDENTIAL_REF,
        "credential",
    ),
    (
        _with("credential", {"file": "relative.txt"}),
        ConfigErrorReason.INVALID_CREDENTIAL_REF,
        "credential",
    ),
    (_with("credential", {"env": ""}), ConfigErrorReason.INVALID_CREDENTIAL_REF, "credential"),
    (_with("credential", {"vault": "x"}), ConfigErrorReason.INVALID_CREDENTIAL_REF, "credential"),
    (
        _with("credential", {"env": "SYN_ABSENT"}),
        ConfigErrorReason.CREDENTIAL_UNRESOLVED,
        "credential",
    ),
    (
        _with("credential", {"file": MISSING_FILE}),
        ConfigErrorReason.CREDENTIAL_UNRESOLVED,
        "credential",
    ),
    (_without("error_marker"), ConfigErrorReason.MISSING_FIELD, "error_marker"),
    (_with("extra", 1), ConfigErrorReason.UNKNOWN_FIELD, "extra"),
    ([_valid()], ConfigErrorReason.NOT_AN_OBJECT, "config"),
    ("{not json", ConfigErrorReason.NOT_JSON, "config"),
]


@pytest.mark.parametrize(("data", "reason", "field"), MALFORMED)
def test_malformed_config_fails_with_typed_reason(tmp_path, data, reason, field):
    with pytest.raises(ConfigError) as caught:
        load(env=_env(_write(tmp_path, data)), repo_root=_repo(tmp_path))
    assert caught.value.reason is reason
    assert caught.value.field == field
    assert str(caught.value) == f"{reason.value}: {field}"


@pytest.mark.parametrize(
    "endpoint",
    [
        ENDPOINT,
        "http://127.0.0.1/mcp",
        "http://127.0.0.1:8000/mcp",
        "http://localhost/mcp",
        "http://localhost:8000/mcp",
        "http://LOCALHOST:8000/mcp",
        "http://[::1]/mcp",
        "http://[::1]:8000/mcp",
    ],
)
def test_https_or_loopback_http_endpoint_is_accepted(tmp_path, endpoint):
    """Fails if an https address or a plain http address to an exact loopback host is refused."""
    cfg = load(env=_env(_write(tmp_path, _with("endpoint", endpoint))), repo_root=_repo(tmp_path))
    assert cfg.endpoint == endpoint


def test_missing_config_file_is_unreadable(tmp_path):
    with pytest.raises(ConfigError) as caught:
        load(env=_env(tmp_path / "cfg" / "absent.json"), repo_root=_repo(tmp_path))
    assert caught.value.reason is ConfigErrorReason.UNREADABLE
    assert caught.value.field == "config"


def test_config_inside_repository_is_refused(tmp_path):
    repo = _repo(tmp_path)
    inside = repo / CONFIG_FILENAME
    inside.write_text(json.dumps(_valid()), encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        load(env=_env(inside), repo_root=repo)
    assert caught.value.reason is ConfigErrorReason.INSIDE_REPOSITORY
    assert caught.value.field == "config"

    secret_file = repo / "secret.txt"
    secret_file.write_text(CREDENTIAL, encoding="utf-8")
    data = _with("credential", {"file": str(secret_file)})
    with pytest.raises(ConfigError) as caught:
        load(env={CONFIG_ENV: str(_write(tmp_path, data))}, repo_root=repo)
    assert caught.value.reason is ConfigErrorReason.INSIDE_REPOSITORY
    assert caught.value.field == "credential"


def test_repository_holds_no_config_file():
    pruned = {".git", ".venv", ".pytest_cache", ".ruff_cache", "__pycache__"}
    found = []
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [name for name in dirs if name not in pruned]
        found.extend(Path(folder) / name for name in files if name == CONFIG_FILENAME)
    assert found == []


def test_config_filename_is_gitignored():
    assert CONFIG_FILENAME in (ROOT / ".gitignore").read_text().split()


def test_error_message_carries_no_file_contents(tmp_path):
    path = _write(tmp_path, '{"credential": "' + CREDENTIAL + '"')
    with pytest.raises(ConfigError) as caught:
        load(env={CONFIG_ENV: str(path)}, repo_root=_repo(tmp_path))
    assert caught.value.reason is ConfigErrorReason.NOT_JSON
    assert CREDENTIAL not in str(caught.value)
