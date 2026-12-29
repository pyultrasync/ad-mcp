"""The operator's per-upstream code-run declaration is loaded, and changes no run.

Hermetic: no network, no live Monty. Configs are written under tmp_path and loaded with
``external_config.load_upstreams``, which opens no connection. The standing refusal's helpers
are reused read-only from ``test_upstream_joined_model_code_refusal``.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import test_upstream_joined_model_code_refusal as standing

from ad_mcp import external_config
from ad_mcp.external_config import ConfigErrorReason
from ad_mcp.settings import load_settings

_SRC = Path(__file__).resolve().parents[1] / "src" / "ad_mcp"
_KEY = "code_runs_allowed"


def _load(tmp_path: Path, data: dict):
    path = standing._write_config(tmp_path, data)
    return external_config.load_upstreams(
        {external_config.CONFIG_ENV: str(path), "SYN_TOKEN": standing.SECRET},
        standing._repo(tmp_path),
    )


def _with_key(shape: str, value=None, *, present: bool = True) -> tuple[dict, str]:
    """A config of the given shape, its one upstream carrying ``value`` when present."""
    if shape == "legacy":
        data = copy.deepcopy(standing._LEGACY)
        entry, name = data, external_config.EXTERNAL_UPSTREAM_NAME
    else:
        data = copy.deepcopy(standing._SERVERS)
        entry, name = data["servers"]["alpha"], "alpha"
    if present:
        entry[_KEY] = value
    return data, name


def test_servers_shape_declared_allowed(tmp_path):
    """Fails if a servers-map declaration is not loaded or leaks to an undeclared upstream."""
    data = {
        "servers": {
            "alpha": {
                "transport": "streamable_http",
                "url": "https://alpha.invalid/mcp",
                _KEY: True,
            },
            "beta": {"transport": "streamable_http", "url": "https://beta.invalid/mcp"},
        }
    }
    specs = _load(tmp_path, data)
    assert specs["alpha"].code_runs_allowed is True
    assert specs["beta"].code_runs_allowed is False


def test_legacy_shape_declared_allowed(tmp_path):
    """Fails if a legacy declaration is not loaded or changes the single-server config dump."""
    declared, _ = _with_key("legacy", True)
    specs = _load(tmp_path, declared)
    assert specs["external"].code_runs_allowed is True

    repo = standing._repo(tmp_path)
    path = standing._write_config(tmp_path, declared)
    env = {external_config.CONFIG_ENV: str(path), "SYN_TOKEN": standing.SECRET}
    loaded = external_config.load(env, repo)
    assert isinstance(loaded, external_config.ExternalServerConfig)

    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    plain = standing._write_config(plain_dir, copy.deepcopy(standing._LEGACY))
    baseline = external_config.load(
        {external_config.CONFIG_ENV: str(plain), "SYN_TOKEN": standing.SECRET}, repo
    )
    assert isinstance(baseline, external_config.ExternalServerConfig)
    assert set(loaded.dump()) == set(baseline.dump())


@pytest.mark.parametrize("shape", ["legacy", "servers"])
@pytest.mark.parametrize("state", ["absent", "false"])
def test_absent_or_false_not_allowed(tmp_path, shape, state):
    """Fails if an absent or false declaration loads as allowed."""
    data, name = _with_key(shape, False, present=state == "false")
    specs = _load(tmp_path, data)
    assert specs[name].code_runs_allowed is False


@pytest.mark.parametrize("shape", ["legacy", "servers"])
@pytest.mark.parametrize("value", ["true", 1, 0, None, [], {}], ids=repr)
def test_malformed_refused(tmp_path, shape, value):
    """Fails if a non-boolean declaration loads, or its refusal names the value."""
    data, name = _with_key(shape, value)
    with pytest.raises(external_config.ConfigError) as caught:
        _load(tmp_path, data)
    exc = caught.value
    assert exc.reason is ConfigErrorReason.INVALID_CODE_RUNS_ALLOWED
    assert exc.field == f"{name}.{_KEY}"
    assert str(exc) == f"invalid_code_runs_allowed: {exc.field}"


def test_repeated_key_refused(tmp_path):
    """Fails if a declaration named twice in one entry loads instead of being refused."""
    folder = tmp_path / "cfg"
    folder.mkdir()
    path = folder / external_config.CONFIG_FILENAME
    path.write_text(
        '{"servers": {"alpha": {"transport": "streamable_http", '
        '"url": "https://alpha.invalid/mcp", '
        '"code_runs_allowed": true, "code_runs_allowed": true}}}',
        encoding="utf-8",
    )
    with pytest.raises(external_config.ConfigError) as caught:
        external_config.load_upstreams(
            {external_config.CONFIG_ENV: str(path), "SYN_TOKEN": standing.SECRET},
            standing._repo(tmp_path),
        )
    assert caught.value.reason is ConfigErrorReason.INVALID_CODE_RUNS_ALLOWED
    assert caught.value.field == "alpha.code_runs_allowed"


@pytest.mark.parametrize("shape", ["legacy", "servers"])
def test_declared_upstream_still_refused(tmp_path, monkeypatch, shape):
    """Fails if a declared upstream lets model-written code start or reach the upstream."""
    standing._monty_raises(monkeypatch)
    for name in (
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_MONTY_EXECUTOR",
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
        "AD_MCP_DATA_FLOW_CHECK",
    ):
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv("AD_MCP_CONTAINER_EXECUTOR", "")
    data, name = _with_key(shape, True)
    specs = _load(tmp_path, data)
    spec = specs[name]
    assert spec.code_runs_allowed is True

    stub = standing.CountingUpstream()
    record_path = tmp_path / "record.jsonl"
    if shape == "legacy":
        gw = standing._gateway(record_path, external=standing._external(stub, spec.credential))
    else:
        gw = standing._gateway(
            record_path, discovered_sessions={upstream: stub for upstream in specs}
        )
    settings = load_settings()
    result = standing._run(
        record_path,
        gw,
        use_container_executor=settings.container_executor,
        use_monty_executor=settings.monty_executor,
        monty_runs_generated_unreviewed=settings.monty_runs_generated_unreviewed,
        data_flow_check=settings.data_flow_check,
    )
    standing._assert_refused(result, record_path, stub.requests)


def test_no_other_module_reads_declaration():
    """Fails if any module besides the loader, the listing, the per-call gate, the stdio
    server (which reads it only to list the reviewed kept-program tool) and the real-upstream
    task-file validator (which reads it only to refuse a task file and runs nothing) names the
    declaration."""
    readers = {
        path.name
        for path in _SRC.rglob("*.py")
        if "code_runs_allowed" in path.read_text(encoding="utf-8")
    }
    assert readers == {
        "external_config.py",
        "list_upstream_tools.py",
        "mcp_server.py",
        "real_upstream_tasks.py",
        "upstream_code_run_gate.py",
    }
    served = (_SRC / "mcp_server.py").read_text(encoding="utf-8")
    assert served.count("code_runs_allowed") == 1

