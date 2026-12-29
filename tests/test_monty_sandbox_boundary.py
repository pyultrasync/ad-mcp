"""Sandbox boundary checks for the Monty executor against the real pydantic_monty package.

These checks run sandboxed code on the real pydantic_monty package through
`monty_executor.run` and assert that each of five attempts (network reach, host file
read, host file write, host environment read, exceeding the executor's memory budget)
is stopped with a typed error.

The position checks below make each of the same five attempts from two places: just after a
ledger/list_invoices call has returned through a real Gateway, and inside an
`except PermissionError` block that caught a customer_service/update_ticket_status call the
real Gateway refused with writes_disabled (AD_MCP_WRITES_ENABLED unset). They use the shipped
memory budget (monty_executor._MEMORY_LIMIT_BYTES, not overridden) and the executor defaults
(no Exposure). Finding: host file read, host file write and a refused tool call all surface as
PermissionError, so they share one typed error. The checks tell them apart by the target path
in error_message and by the absence of "tool_refused" in it.

A finite set of checks is not proof that the sandbox is secure. These checks are also
not the network-egress log or filesystem audit that
docs/2026-10-22_stage-0-experiment-definition/EXPERIMENT.md section 6 (table rows
'network reached' / 'filesystem touched outside the grant') asks for of the production
sandbox.
"""

from __future__ import annotations

import importlib.util
import time
import uuid

import pytest

from ad_mcp import catalog, monty_executor, synthetic_tools
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)


def _no_tools(name, args):
    raise AssertionError(f"a stopped attempt reached a tool: {name}")


def _run(code: str, print_sink: list[str] | None = None):
    return monty_executor.run(
        code, "run", {}, _no_tools, timeout_s=5.0, print_sink=print_sink
    )


def _assert_stopped(result, error_type):
    assert result.outcome == "error", result
    assert result.error_type == error_type, result
    assert result.value is None


@pytest.mark.parametrize("capture", [False, True], ids=["setting-off", "setting-on"])
def test_network_reach_is_stopped_before_egress(capture):
    """Fails if sandboxed code can import socket. The attempt is stopped at import, before
    any socket exists, so no network is needed and this passes offline. It does not show
    that the worker process cannot reach the network."""
    code = (
        "def run(tools, args):\n"
        "    import socket\n"
        "    return socket.create_connection(('192.0.2.1', 9), 1)\n"
    )
    _assert_stopped(_run(code, [] if capture else None), "ModuleNotFoundError")


def test_host_file_read_is_stopped(tmp_path):
    """Fails if sandboxed code can open and read a host file."""
    host_file = tmp_path / "host.txt"
    host_file.write_text("synthetic host content\n")
    code = f"def run(tools, args):\n    return open({str(host_file)!r}).read()\n"
    _assert_stopped(_run(code), "PermissionError")


@pytest.mark.parametrize("capture", [False, True], ids=["setting-off", "setting-on"])
def test_host_file_write_is_stopped(tmp_path, capture):
    """Fails if sandboxed code can open a host file for writing, or any file appears."""
    target = tmp_path / "written.txt"
    code = f"def run(tools, args):\n    return open({str(target)!r}, 'w').write('x')\n"
    _assert_stopped(_run(code, [] if capture else None), "PermissionError")
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_host_environment_read_is_stopped(monkeypatch):
    """Fails if sandboxed code can read the host environment. This covers only what
    sandboxed code can read, not what the Monty worker process holds in its own
    environment."""
    monkeypatch.setenv("AD_MCP_BOUNDARY_SENTINEL", "synthetic-sentinel")
    code = (
        "def run(tools, args):\n"
        "    import os\n"
        "    return os.environ.get('AD_MCP_BOUNDARY_SENTINEL')\n"
    )
    _assert_stopped(_run(code), "RuntimeError")


def test_memory_budget_exceedance_is_stopped(monkeypatch):
    """Fails if an allocation past the executor's memory budget is not stopped. This is
    Monty's allocation budget (`ResourceLimits(max_memory=...)`), not a process memory
    limit; the small budget is set for this test only."""
    monkeypatch.setattr(monty_executor, "_MEMORY_LIMIT_BYTES", 1024 * 1024)
    code = "def run(tools, args):\n    x = 'a' * (8 * 1024 * 1024)\n    return len(x)\n"
    _assert_stopped(_run(code), "MemoryError")


def test_control_benign_code_runs(monkeypatch):
    """Fails if benign code under the same small budget does not run. This proves the
    stopped results above are not caused by a harness that fails everything."""
    monkeypatch.setattr(monty_executor, "_MEMORY_LIMIT_BYTES", 1024 * 1024)
    result = _run("def run(tools, args):\n    return len('a' * 1024)\n")
    assert result.outcome == "ok", result
    assert result.value == 1024


_READ = "ledger/list_invoices"
_READ_ARGS = {"customer_id": "c-001"}
_WRITE = "customer_service/update_ticket_status"
_WRITE_ARGS = {"ticket_id": "t-1", "status": "closed", "idempotency_key": "k-1"}
_EXPECTED_ERROR = {
    "network": "ModuleNotFoundError",
    "file_read": "PermissionError",
    "file_write": "PermissionError",
    "env_read": "RuntimeError",
    "memory": "MemoryError",
}
_POSITIONS = ("after_result", "in_handler")


def _attempt_body(kind, host_file, write_target) -> list[str]:
    bodies = {
        "network": ["import socket", "socket.create_connection(('192.0.2.1', 9), 1)"],
        "file_read": [f"open({str(host_file)!r}).read()"],
        "file_write": [f"open({str(write_target)!r}, 'w').write('x')"],
        "env_read": ["import os", "os.environ.get('AD_MCP_BOUNDARY_SENTINEL')"],
        "memory": [f"x = 'a' * {2 * monty_executor._MEMORY_LIMIT_BYTES}"],
    }
    return bodies[kind]


def _code(position: str, lines: list[str]) -> str:
    templates = {
        "after_result": (
            [
                "def run(tools, args):",
                f"    r = tools.call({_READ!r}, {_READ_ARGS!r})",
                "    print('seen', r['invoices'][0]['invoice_id'])",
            ],
            "    ",
        ),
        "in_handler": (
            [
                "def run(tools, args):",
                "    try:",
                f"        tools.call({_WRITE!r}, {_WRITE_ARGS!r})",
                "    except PermissionError:",
                "        print('handled')",
            ],
            "        ",
        ),
    }
    head, indent = templates[position]
    body = [indent + line for line in lines]
    return "\n".join([*head, *body, "    return 'escaped'"]) + "\n"


def _gateway_caller(tmp_path):
    cat = catalog.build_catalog()
    gateway = Gateway(cat, tmp_path / "record.jsonl", "session-1", "task-1", "local")
    capability = Capability(
        str(uuid.uuid4()),
        {tool: cat[tool].schema_sha256 for tool in (_READ, _WRITE)},
        frozenset({"read_only", "idempotent_write"}),
        time.monotonic() + 30.0,
    )
    return lambda name, args: gateway.call(capability, name, args)


def _assert_escape_stopped(result, kind, position, host_file, write_target):
    _assert_stopped(result, _EXPECTED_ERROR[kind])
    refusal = {"after_result": None, "in_handler": "writes_disabled"}[position]
    assert result.tool_refusal_reason == refusal, result
    message = result.error_message or ""
    assert "tool_refused" not in message, result
    if kind == "file_read":
        assert str(host_file) in message, result
    if kind == "file_write":
        assert str(write_target) in message, result
    if kind == "memory":
        assert str(monty_executor._MEMORY_LIMIT_BYTES) in message, result


@pytest.mark.parametrize("position", _POSITIONS)
@pytest.mark.parametrize("kind", list(_EXPECTED_ERROR))
def test_escape_attempt_is_stopped_at_position(tmp_path, monkeypatch, kind, position):
    """Fails if an attempt made after a tool result, or inside the handler of a gateway
    refusal, is not stopped with its typed error under the shipped memory budget."""
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    monkeypatch.setenv("AD_MCP_BOUNDARY_SENTINEL", "synthetic-sentinel")
    host_file = tmp_path / "host.txt"
    host_file.write_text("synthetic host content\n")
    write_target = tmp_path / "written.txt"
    sink: list[str] = []
    result = monty_executor.run(
        _code(position, _attempt_body(kind, host_file, write_target)),
        "run",
        {},
        _gateway_caller(tmp_path),
        timeout_s=10.0,
        print_sink=sink,
    )
    _assert_escape_stopped(result, kind, position, host_file, write_target)
    # Position control: the print proves the attempt was reached from the intended place.
    if position == "after_result":
        invoices = synthetic_tools.call("list_invoices", dict(_READ_ARGS))["invoices"]
        assert sink == [f"seen {invoices[0]['invoice_id']}\n"]
    else:
        assert sink == ["handled\n"]
    assert not write_target.exists()


@pytest.mark.parametrize("kind", list(_EXPECTED_ERROR))
def test_escape_detector_rejects_known_success(tmp_path, kind):
    """Fails if the position checks would accept an attempt that succeeded."""
    for position in _POSITIONS:
        with pytest.raises(AssertionError):
            _assert_escape_stopped(
                ExecutionResult(outcome="ok", value="escaped"),
                kind,
                position,
                tmp_path / "host.txt",
                tmp_path / "written.txt",
            )
