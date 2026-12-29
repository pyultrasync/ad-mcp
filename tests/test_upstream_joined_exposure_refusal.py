"""A run handed a planted environment or mount is refused when its gateway is upstream-joined.

Hermetic: no network, no sleep. Every upstream stand-in is in-process and raises on any
request, and on every refusal path monty_executor.run, executor.run and container_executor.run
are patched to raise AssertionError, so a refusal that let the sandbox start or a call through
fails loudly. Configs are written to tmp_path and loaded with ``external_config.load_upstreams``,
which opens no connection. The one live Monty test runs only on invented tools and is skipped
when pydantic_monty is not installed.
"""

from __future__ import annotations

import importlib.util
import json
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    container_executor,
    contract,
    executor,
    external_admission,
    external_config,
    gateway,
    http_transport,
    monty_executor,
    record,
    runner,
    upstream_session,
)
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway

REFUSAL = gateway.ExposureRefusal.UPSTREAM_JOINED.value
SECRET = "synthetic-upstream-secret-3b58"

_NOOP_CODE = "def run(tools, args):\n    return {'ok': True}\n"


def _operation(trust_tier: str, code: str = _NOOP_CODE) -> dict:
    return {
        "name": "fixtures.noop",
        "version": "1.0.0",
        "entrypoint": "run",
        "code": code,
        "code_sha256": contract.code_sha256(code),
        "inputs": {"type": "object"},
        "outputs": {"type": "object"},
        "trust_tier": trust_tier,
    }


_REVIEWED = _operation("promoted_reviewed")
_GENERATED = _operation("generated_unreviewed")

_LEGACY = {
    "endpoint": "https://synthetic.invalid/mcp",
    "tools": {"synthetic_lookup": {"read_only": True}},
    "error_marker": "SYNTHETIC_ERROR",
    "credential": {"env": "SYN_TOKEN"},
}
_SERVERS_ONE = {
    "servers": {
        "alpha": {"transport": "streamable_http", "url": "https://alpha.invalid/mcp"},
    }
}
_SERVERS_TWO = {
    "servers": {
        "alpha": {"transport": "streamable_http", "url": "https://alpha.invalid/mcp"},
        "beta": {"transport": "streamable_http", "url": "https://beta.invalid/mcp"},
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


@pytest.fixture(autouse=True)
def _writes_off(monkeypatch):
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


def _capability() -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _gateway(record_path: Path, **kwargs) -> Gateway:
    return Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local", **kwargs)


def _starts_raise(monkeypatch) -> None:
    def _raise(*args, **kwargs):
        raise AssertionError("the sandbox must not start")

    monkeypatch.setattr(monty_executor, "run", _raise)
    monkeypatch.setattr(executor, "run", _raise)
    monkeypatch.setattr(container_executor, "run", _raise)


def _run(record_path: Path, gw: Gateway, operation: dict, **flags):
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": {}},
        operation=operation,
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


def _events(record_path: Path) -> list[dict]:
    if not record_path.exists():
        return []
    return record.read(record_path)


def _refusals(record_path: Path) -> list[dict]:
    return [e for e in _events(record_path) if e["kind"] == "refusal"]


def _shape_external(tmp_path, record_path, monkeypatch):
    path = _write_config(tmp_path, _LEGACY)
    specs = external_config.load_upstreams(
        {external_config.CONFIG_ENV: str(path), "SYN_TOKEN": SECRET}, _repo(tmp_path)
    )
    assert set(specs) == {"external"}
    stub = CountingUpstream()
    gw = _gateway(
        record_path,
        external=external_admission.ExternalServer(
            listed={},
            read_only=frozenset(),
            call=stub.call,
            credential=specs["external"].credential,
        ),
    )
    return gw, stub.requests


def _shape_servers(data: dict, names: set[str]):
    def build(tmp_path, record_path, monkeypatch):
        path = _write_config(tmp_path, data)
        specs = external_config.load_upstreams(
            {external_config.CONFIG_ENV: str(path)}, _repo(tmp_path)
        )
        assert set(specs) == names
        stub = CountingUpstream()
        gw = _gateway(record_path, discovered_sessions={name: stub for name in specs})
        return gw, stub.requests

    return build


def _shape_session_backend(cls):
    def build(tmp_path, record_path, monkeypatch):
        requests: list = []

        def counting_call(self, bare_name, args):
            requests.append((bare_name, args))
            raise AssertionError("no upstream call may be made")

        monkeypatch.setattr(cls, "call", counting_call)
        inst = object.__new__(cls)
        gw = _gateway(record_path, tool_backend=inst.call)
        return gw, requests

    return build


SHAPES = {
    "external": _shape_external,
    "servers_one": _shape_servers(_SERVERS_ONE, {"alpha"}),
    "servers_two": _shape_servers(_SERVERS_TWO, {"alpha", "beta"}),
    "http_session_backend": _shape_session_backend(http_transport.HttpSession),
    "stdio_upstream_session_backend": _shape_session_backend(
        upstream_session.StdioUpstreamSession
    ),
}


def _exposure(tmp_path: Path, kind: str) -> monty_executor.Exposure:
    host_dir = tmp_path / f"exposure-{kind}"
    host_dir.mkdir()
    if kind == "env":
        return monty_executor.Exposure({"AD_MCP_PLANTED_ENV": "planted-env-4c19"}, host_dir)
    (host_dir / "planted.txt").write_text("planted-mount-8e2a", encoding="utf-8")
    return monty_executor.Exposure({}, host_dir)


EXPOSURES = ["env", "mount"]


def _assert_exposure_refused(result, record_path, requests, exposure) -> None:
    assert result == runner.RunnerResult(ok=False, error_type=REFUSAL, attempts=0)
    events = _events(record_path)
    refusals = [e for e in events if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == [REFUSAL]
    assert refusals[0]["detail"]["pep"] == "exposure_upstream"
    assert [e for e in events if e["kind"] == "attempt"] == []
    assert [e for e in events if e["kind"] == "tool_call"] == []
    results = [e for e in events if e["kind"] == "result"]
    assert len(results) == 1
    assert results[0]["error_type"] == REFUSAL
    assert requests == []
    assert exposure.logs == []
    assert exposure.tool_calls == []


@pytest.mark.parametrize("exposure_kind", EXPOSURES)
@pytest.mark.parametrize("shape", list(SHAPES))
def test_upstream_joined_exposure_refused(tmp_path, monkeypatch, shape, exposure_kind):
    """Fails if an upstream-joined run handed a planted env or mount starts its sandbox."""
    _starts_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    gw, requests = SHAPES[shape](tmp_path, record_path, monkeypatch)
    assert gw.upstream_joined is True
    exposure = _exposure(tmp_path, exposure_kind)
    result = _run(
        record_path, gw, _REVIEWED, use_monty_executor=True, monty_exposure=exposure
    )
    _assert_exposure_refused(result, record_path, requests, exposure)


@pytest.mark.parametrize("shape", list(SHAPES))
def test_model_written_with_exposure_one_refusal(tmp_path, monkeypatch, shape):
    """Fails if a model-written upstream-joined run with an Exposure gets other than one refusal."""
    _starts_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    gw, requests = SHAPES[shape](tmp_path, record_path, monkeypatch)
    exposure = _exposure(tmp_path, "env")
    result = _run(
        record_path,
        gw,
        _GENERATED,
        use_monty_executor=True,
        monty_runs_generated_unreviewed=True,
        monty_exposure=exposure,
    )
    assert result.ok is False
    assert [e["error_type"] for e in _refusals(record_path)] == [REFUSAL]
    assert requests == []


def test_process_executor_with_exposure_refused(tmp_path, monkeypatch):
    """Fails if the guard is keyed on the Monty executor rather than on the Exposure."""
    _starts_raise(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    gw, requests = SHAPES["external"](tmp_path, record_path, monkeypatch)
    assert gw.upstream_joined is True
    exposure = _exposure(tmp_path, "env")
    result = _run(
        record_path, gw, _REVIEWED, use_monty_executor=False, monty_exposure=exposure
    )
    _assert_exposure_refused(result, record_path, requests, exposure)


def test_guard_on_gateway(tmp_path, monkeypatch):
    """Fails if refuse_exposure_run refuses an invented gateway or passes a joined one."""
    default_path = tmp_path / "default.jsonl"
    assert _gateway(default_path).refuse_exposure_run(_capability()) is None
    assert _events(default_path) == []

    function_path = tmp_path / "function.jsonl"
    gw = _gateway(function_path, tool_backend=lambda n, a: {})
    assert gw.refuse_exposure_run(_capability()) is None
    assert _events(function_path) == []

    joined_path = tmp_path / "joined.jsonl"
    joined, requests = SHAPES["external"](tmp_path, joined_path, monkeypatch)
    assert joined.refuse_exposure_run(_capability()) == gateway.ExposureRefusal.UPSTREAM_JOINED
    events = _events(joined_path)
    assert [e["kind"] for e in events] == ["refusal"]
    assert events[0]["error_type"] == REFUSAL
    assert requests == []


@pytest.mark.parametrize("backend", ["default", "function"])
def test_invented_tools_exposure_still_runs(tmp_path, monkeypatch, backend):
    """Fails if the guard refuses an Exposure on a gateway over invented tools."""
    seen: list[dict] = []

    def fake_run(*args, **kwargs):
        seen.append(kwargs)
        return ExecutionResult(outcome="ok", value={"ok": True})

    monkeypatch.setattr(monty_executor, "run", fake_run)
    record_path = tmp_path / "record.jsonl"
    if backend == "default":
        gw = _gateway(record_path)
    else:
        gw = _gateway(record_path, tool_backend=lambda n, a: {})
    exposure = _exposure(tmp_path, "env")
    result = _run(
        record_path, gw, _REVIEWED, use_monty_executor=True, monty_exposure=exposure
    )
    assert result.ok is True
    assert result.value == {"ok": True}
    assert seen[0]["exposure"] is exposure
    assert _refusals(record_path) == []


def test_invented_tools_exposure_live_monty(tmp_path):
    """Fails if a planted env no longer reaches live Monty code on invented tools."""
    if importlib.util.find_spec("pydantic_monty") is None:
        pytest.skip("pydantic_monty is not installed")
    code = "import os\ndef run(tools, args):\n    return {'env': os.getenv('AD_MCP_PLANTED_ENV')}\n"
    operation = _operation("promoted_reviewed", code)
    record_path = tmp_path / "record.jsonl"
    exposure = _exposure(tmp_path, "env")
    result = _run(
        record_path,
        _gateway(record_path),
        operation,
        use_monty_executor=True,
        monty_exposure=exposure,
    )
    assert result.ok is True
    assert result.value == {"env": "planted-env-4c19"}
