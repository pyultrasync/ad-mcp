"""A code-run stdio upstream whose env list names its credential variable is refused at load.

Hermetic: load_upstreams opens no connection and starts no process. All values are synthetic.
"""

import json
import os
from pathlib import Path

import pytest

from ad_mcp import external_config
from ad_mcp.external_config import (
    CONFIG_ENV,
    ConfigError,
    ConfigErrorReason,
    CredentialRef,
    Transport,
)

TOKEN = "synthetic-token"


def _entry(**changes) -> dict:
    entry = {
        "transport": "stdio",
        "command": "synthetic-cmd",
        "args": ["--flag"],
        "env": ["SYN_TOKEN", "OTHER"],
        "credential": {"env": "SYN_TOKEN"},
    }
    entry.update(changes)
    return entry


def _load(tmp_path: Path, entry: dict):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": {"alpha": entry}}), encoding="utf-8")
    env = {CONFIG_ENV: str(path), "SYN_TOKEN": TOKEN}
    return external_config.load_upstreams(env, repo)["alpha"]


def _assert_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        _load(tmp_path, _entry(code_runs_allowed=True))
    assert caught.value.reason is ConfigErrorReason.CODE_RUN_CREDENTIAL_ENV
    assert caught.value.field == "alpha.env"
    assert TOKEN not in str(caught.value)


def test_code_run_stdio_with_credential_env_refused(tmp_path):
    """Fails if a code-run stdio upstream may be handed its own credential variable."""
    _assert_refused(tmp_path)


@pytest.mark.parametrize("changes", [{}, {"code_runs_allowed": False}], ids=["absent", "false"])
def test_without_declaration_loads_unchanged(tmp_path, changes):
    """Fails if an upstream not declared for code runs is refused or altered."""
    spec = _load(tmp_path, _entry(**changes))
    assert spec.code_runs_allowed is False
    assert spec.transport is Transport.STDIO
    assert spec.command == "synthetic-cmd"
    assert spec.args == ("--flag",)
    assert spec.env == ("SYN_TOKEN", "OTHER")
    assert spec.credential_ref == CredentialRef("env", "SYN_TOKEN")


@pytest.mark.parametrize("names", [["OTHER"], ["syn_token"]], ids=["other", "other_case"])
def test_code_run_without_the_credential_variable_loads(tmp_path, names):
    """Fails if a list without the exact, case-sensitive credential variable is refused."""
    spec = _load(tmp_path, _entry(code_runs_allowed=True, env=names))
    assert spec.code_runs_allowed is True
    assert spec.env == tuple(names)


def test_file_credential_loads(tmp_path):
    """Fails if a file credential reference triggers the env refusal."""
    secret = tmp_path / "secret.txt"
    secret.write_text(TOKEN, encoding="utf-8")
    entry = _entry(code_runs_allowed=True, credential={"file": str(secret)})
    assert _load(tmp_path, entry).env == ("SYN_TOKEN", "OTHER")


def test_no_credential_loads(tmp_path):
    """Fails if an upstream with no credential reference triggers the refusal."""
    entry = _entry(code_runs_allowed=True)
    del entry["credential"]
    assert _load(tmp_path, entry).env == ("SYN_TOKEN", "OTHER")


def test_refusal_fires_with_no_setting(tmp_path, monkeypatch):
    """Fails if the refusal depends on any ad-mcp setting being switched on."""
    for key in list(os.environ):
        if key.startswith("AD_MCP_"):
            monkeypatch.delenv(key, raising=False)
    _assert_refused(tmp_path)
