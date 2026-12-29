"""Model-written code is refused before its sandbox starts when its gateway is upstream-joined.

Hermetic: no network, no sleep, no live Monty. On every refusal path monty_executor.run is
patched to raise AssertionError, and every upstream stand-in raises on any request, so a
refusal that let a call through fails loudly. Configs are written to tmp_path and loaded with
``external_config.load_upstreams``, which opens no connection.
"""

from __future__ import annotations

import importlib
import json
import sys
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    contract,
    external_admission,
    external_config,
    gateway,
    http_transport,
    monty_executor,
    record,
    runner,
    stdio_transport,
    synthetic_tools,
    upstream_session,
)
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway
from ad_mcp.settings import load_settings

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
REFUSAL = gateway.ModelCodeRefusal.UPSTREAM_JOINED.value
SECRET = "synthetic-upstream-secret-7d21"

_NOOP_CODE = "def run(tools, args):\n    return {'ok': True}\n"
_GENERATED = {
    "name": "fixtures.noop",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _NOOP_CODE,
    "code_sha256": contract.code_sha256(_NOOP_CODE),
    "inputs": {"type": "object"},
    "outputs": {"type": "object"},
    "trust_tier": "generated_unreviewed",
}

_LEGACY = {
    "endpoint": "https://synthetic.invalid/mcp",
    "tools": {"synthetic_lookup": {"read_only": True}},
    "error_marker": "SYNTHETIC_ERROR",
    "credential": {"env": "SYN_TOKEN"},
}
_SERVERS = {
    "servers": {
        "alpha": {"transport": "streamable_http", "url": "https://alpha.invalid/mcp"},
    }
}


class CountingUpstream:
    """An upstream stand-in that counts every request and refuses to answer any."""

    def __init__(self) -> None:
        self.requests: list[tuple] = []

    def call(self, bare_name, args):
        self.requests.append(("call", bare_name, args))
        raise AssertionError("no upstream call may be made")

    def list_tools(self):
        self.requests.append(("list_tools",))
        raise AssertionError("no upstream listing may be made")


def _capability() -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _gateway(record_path: Path, **kwargs) -> Gateway:
    return Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local", **kwargs)


def _monty_raises(monkeypatch) -> None:
    def _raise(*args, **kwargs):
        raise AssertionError("the sandbox must not start")

    monkeypatch.setattr(monty_executor, "run", _raise)


def _run(record_path: Path, gw: Gateway, **flags):
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": _GENERATED["name"], "parameters": {}},
        operation=_GENERATED,
        args={},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=_capability(),
        timeout_s=5.0,
        **flags,
    )


def _write_config(tmp_path: Path, data: dict) -> Path:
    folder = tmp_path / "cfg"
    folder.mkdir(exist_ok=True)
    path = folder / external_config.CONFIG_FILENAME
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return repo


def _external(stub: CountingUpstream, credential) -> external_admission.ExternalServer:
    return external_admission.ExternalServer(
        listed={}, read_only=frozenset(), call=stub.call, credential=credential
    )


def _assert_refused(result, record_path: Path, stub_requests: list) -> None:
    assert result.ok is False
    assert result.error_type == REFUSAL
    assert result.attempts == 0
    events = record.read(record_path)
    refusals = [e for e in events if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == [REFUSAL]
    assert refusals[0]["detail"]["pep"] == "model_code_upstream"
    assert [e for e in events if e["kind"] == "tool_call"] == []
    assert [e for e in events if e["kind"] == "attempt"] == []
    assert stub_requests == []


def test_legacy_shape_refused(tmp_path, monkeypatch):
    """Fails if model-written code starts on a gateway joined to a single-server upstream."""
    _monty_raises(monkeypatch)
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    path = _write_config(tmp_path, _LEGACY)
    specs = external_config.load_upstreams(
        {external_config.CONFIG_ENV: str(path), "SYN_TOKEN": SECRET}, _repo(tmp_path)
    )
    assert set(specs) == {"external"}
    stub = CountingUpstream()
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(record_path, external=_external(stub, specs["external"].credential))
    assert gw.upstream_joined is True
    result = _run(
        record_path, gw, use_monty_executor=True, monty_runs_generated_unreviewed=True
    )
    _assert_refused(result, record_path, stub.requests)


def test_servers_shape_refused(tmp_path, monkeypatch):
    """Fails if model-written code starts on a gateway joined to a named discovered upstream."""
    _monty_raises(monkeypatch)
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    path = _write_config(tmp_path, _SERVERS)
    specs = external_config.load_upstreams(
        {external_config.CONFIG_ENV: str(path)}, _repo(tmp_path)
    )
    assert set(specs) == {"alpha"}
    stub = CountingUpstream()
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(record_path, discovered_sessions={name: stub for name in specs})
    assert gw.upstream_joined is True
    result = _run(
        record_path, gw, use_monty_executor=True, monty_runs_generated_unreviewed=True
    )
    _assert_refused(result, record_path, stub.requests)


@pytest.mark.parametrize(
    "cls",
    [http_transport.HttpSession, upstream_session.StdioUpstreamSession],
    ids=["http", "stdio_upstream"],
)
def test_upstream_session_backend_refused(tmp_path, monkeypatch, cls):
    """Fails if a tool backend that is an upstream session is treated as synthetic."""
    _monty_raises(monkeypatch)
    requests: list = []

    def counting_call(self, bare_name, args):
        requests.append((bare_name, args))
        raise AssertionError("no upstream call may be made")

    monkeypatch.setattr(cls, "call", counting_call)
    inst = object.__new__(cls)
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(record_path, tool_backend=inst.call)
    assert gw.upstream_joined is True
    result = _run(
        record_path, gw, use_monty_executor=True, monty_runs_generated_unreviewed=True
    )
    _assert_refused(result, record_path, requests)


def test_most_permissive_settings_still_refused(tmp_path, monkeypatch):
    """Fails if any combination of the shipped settings lets the guard be passed."""
    _monty_raises(monkeypatch)
    path = _write_config(tmp_path, _LEGACY)
    for name in (
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_MONTY_EXECUTOR",
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
        "AD_MCP_DATA_FLOW_CHECK",
    ):
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv("AD_MCP_CONTAINER_EXECUTOR", "")
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    monkeypatch.setenv("SYN_TOKEN", SECRET)
    settings = load_settings()
    assert settings.monty_executor and settings.monty_runs_generated_unreviewed
    specs = external_config.load_upstreams(repo_root=_repo(tmp_path))
    stub = CountingUpstream()
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(
        record_path,
        external=_external(stub, specs["external"].credential),
        tool_pin_path=Path(settings.tool_pin_path),
    )
    result = _run(
        record_path,
        gw,
        use_container_executor=settings.container_executor,
        use_monty_executor=settings.monty_executor,
        monty_runs_generated_unreviewed=settings.monty_runs_generated_unreviewed,
        data_flow_check=settings.data_flow_check,
    )
    _assert_refused(result, record_path, stub.requests)


def _plain_backend(bare_name, args):
    return {}


@pytest.mark.parametrize("backend", ["default", "function", "stdio_session"])
def test_synthetic_gateways_not_joined(tmp_path, backend):
    """Fails if a synthetic gateway is classed upstream-joined or records a refusal."""
    record_path = tmp_path / "record.jsonl"
    if backend == "default":
        gw = _gateway(record_path)
    elif backend == "function":
        gw = _gateway(record_path, tool_backend=_plain_backend)
    else:
        session = object.__new__(stdio_transport.StdioSession)
        gw = _gateway(record_path, tool_backend=session.call)
    assert gw.upstream_joined is False
    assert gw.refuse_model_code_run(_capability()) is None
    assert not record_path.exists() or record.read(record_path) == []


def test_synthetic_model_code_still_runs(tmp_path, monkeypatch):
    """Fails if the guard refuses model-written code on a synthetic gateway."""
    monkeypatch.setattr(
        monty_executor,
        "run",
        lambda *args, **kwargs: ExecutionResult(outcome="ok", value={"ok": True}),
    )
    record_path = tmp_path / "record.jsonl"
    result = _run(
        record_path,
        _gateway(record_path),
        use_monty_executor=True,
        monty_runs_generated_unreviewed=True,
    )
    assert result.ok is True
    assert result.value == {"ok": True}
    events = record.read(record_path)
    assert [e for e in events if e["kind"] == "refusal"] == []


@pytest.mark.parametrize(
    "cls",
    [http_transport.HttpSession, upstream_session.StdioUpstreamSession],
    ids=["http", "stdio_upstream"],
)
def test_session_type_names_match(cls):
    """Fails if an upstream session class is renamed or moved without updating the gateway."""
    assert (cls.__module__, cls.__qualname__) in gateway._UPSTREAM_SESSION_TYPES


@pytest.fixture
def poc(monkeypatch):
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in (
        "scale_harness",
        "scale_tasks",
        "harness",
        "condition_d",
        "lexical_retriever",
        "task_events",
    ):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("scale_harness")
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", module.scale_tasks.FIXTURE_PATH)
    return module


@pytest.mark.parametrize("path", ["execute_b", "execute_b_args"])
def test_harness_paths_refused(tmp_path, monkeypatch, poc, path):
    """Fails if either direct harness path starts model-written code on an upstream-joined gateway."""
    _monty_raises(monkeypatch)
    stub = CountingUpstream()
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(record_path, external=_external(stub, external_config.Secret(SECRET)))
    cap = _capability()
    if path == "execute_b":
        result = poc.harness.execute_b(_NOOP_CODE, gw, None, cap)
    else:
        result = poc.execute_b_args(_NOOP_CODE, gw, {}, cap)
    assert result.outcome == "error"
    assert result.error_type == result.tool_refusal_reason == "model_code_upstream_joined"
    events = record.read(record_path)
    refusals = [e for e in events if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == [REFUSAL]
    assert refusals[0]["detail"]["execution_id"] == cap.execution_id
    assert [e for e in events if e["kind"] == "tool_call"] == []
    assert stub.requests == []
