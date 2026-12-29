"""The opt-in stdio MCP transport: a real child server below the gateway.

Hermetic: only local child processes (python and ps), no network, no sleeps.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.types import Tool

from ad_mcp import catalog, cli, record, stdio_transport, synthetic_tools
from ad_mcp.gateway import Gateway, Refused, capability_for
from ad_mcp.stdio_transport import ListingRefusal, ListingRefused, open_session, verify_listing

EXAMPLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)
_PINS = {
    k: e.schema_sha256 for k, e in catalog.build_catalog().items() if k == "ledger/list_invoices"
}
_EXPECTED = {"customer_id": "c-001", "open_amount_cents": 134999}

# A stand-in server that lists only get_customer, so list_invoices is absent.
_STUB = """
import asyncio
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import ListToolsResult, Tool
from ad_mcp import synthetic_tools

async def _list_tools(ctx, params):
    t = synthetic_tools.TOOLS["get_customer"]
    return ListToolsResult(tools=[Tool(
        name=t["name"], input_schema=t["inputSchema"], output_schema=t["outputSchema"])])

async def _main():
    server = Server("ledger", on_list_tools=_list_tools)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())

asyncio.run(_main())
"""


def _tools(names):
    return [
        Tool(
            name=t["name"],
            description=t["description"],
            input_schema=t["inputSchema"],
            output_schema=t["outputSchema"],
        )
        for name, t in synthetic_tools.TOOLS.items()
        if name in names
    ]


def _server_alive(marker: str) -> bool:
    listing = subprocess.run(
        ["ps", "-A", "-ww", "-o", "args="], capture_output=True, text=True, check=True
    ).stdout
    return any(marker in line for line in listing.splitlines())


def _tool_calls(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for e in record.read(path) if e["kind"] == "tool_call")


def test_verify_listing_refuses_absent_tool_with_typed_reason():
    """Fails if a pinned tool missing from the listing is not refused as TOOL_NOT_LISTED."""
    listed = _tools(set(synthetic_tools.TOOLS) - {"list_invoices"})
    with pytest.raises(ListingRefused) as excinfo:
        verify_listing(listed, _PINS)
    assert excinfo.value.reason is ListingRefusal.TOOL_NOT_LISTED
    assert excinfo.value.tool == "ledger/list_invoices"


def test_verify_listing_refuses_schema_mismatch_with_typed_reason():
    """Fails if a listed schema whose hash differs from the pin is accepted."""
    with pytest.raises(ListingRefused) as excinfo:
        verify_listing(_tools(set(synthetic_tools.TOOLS)), {"ledger/list_invoices": "0" * 64})
    assert excinfo.value.reason is ListingRefusal.SCHEMA_MISMATCH
    assert excinfo.value.tool == "ledger/list_invoices"


def test_verify_listing_accepts_real_listing_and_pins():
    """Fails if the real ledger tools stop hashing equal to the ledger catalog pins."""
    pins = {
        k: e.schema_sha256
        for k, e in catalog.build_catalog().items()
        if k.startswith(f"{synthetic_tools.SERVER_NAME}/")
    }
    verify_listing(_tools(set(synthetic_tools.TOOLS)), pins)


def test_session_refuses_tool_absent_from_real_listing_before_any_call(tmp_path):
    """Fails if a session over a server that does not list a pinned tool opens at all."""
    entered = False
    with pytest.raises(ListingRefused) as excinfo:  # noqa: SIM117
        with open_session(
            _PINS, tmp_path / "server.jsonl", server_command=(sys.executable, "-c", _STUB)
        ):
            entered = True
    assert entered is False
    assert excinfo.value.reason is ListingRefusal.TOOL_NOT_LISTED


def test_session_refuses_listed_schema_mismatch_before_any_call(tmp_path):
    """Fails if a schema mismatch on the real server stops refusing before any call, or
    leaves the child running."""
    server_record = tmp_path / "server.jsonl"
    with pytest.raises(ListingRefused) as excinfo:  # noqa: SIM117
        with open_session({"ledger/list_invoices": "0" * 64}, server_record):
            pass
    assert excinfo.value.reason is ListingRefusal.SCHEMA_MISMATCH
    assert _tool_calls(server_record) == 0
    assert _server_alive(str(server_record)) is False


def test_child_stopped_after_clean_close(tmp_path):
    """Fails if a forwarded call stops matching the in-process tool, or the child outlives
    a clean close."""
    server_record = tmp_path / "server.jsonl"
    args = {"customer_id": "c-001"}
    with open_session(_PINS, server_record) as session:
        assert _server_alive(str(server_record)) is True
        assert session.call("list_invoices", args) == synthetic_tools.call("list_invoices", args)
    assert _server_alive(str(server_record)) is False


def test_child_stopped_after_raised_failure(tmp_path):
    """Fails if the child outlives an exception raised inside the session, or the
    exception is masked."""
    server_record = tmp_path / "server.jsonl"
    with pytest.raises(RuntimeError, match="inside"):  # noqa: SIM117
        with open_session(_PINS, server_record):
            raise RuntimeError("inside")
    assert _server_alive(str(server_record)) is False


def test_gateway_refuses_undeclared_tool_before_transport(tmp_path):
    """Fails if a tool outside the capability reaches the transport instead of being
    refused by the gateway."""
    operation = json.loads(EXAMPLE_PATH.read_text())
    record_path = tmp_path / "record.jsonl"
    server_record = tmp_path / "server.jsonl"
    with open_session(_PINS, server_record) as session:
        gateway = Gateway(
            catalog.build_catalog(),
            record_path,
            "session-1",
            "task-1",
            "local",
            tool_backend=session.call,
        )
        cap = capability_for(operation, 10.0)
        with pytest.raises(Refused) as excinfo:
            gateway.call(cap, "ledger/get_customer", {"customer_id": "c-001"})
    assert excinfo.value.reason == "tool_not_in_capability"
    assert [e["kind"] for e in record.read(record_path)] == ["refusal"]
    assert _tool_calls(server_record) == 0


def _run_opt_in(tmp_path: Path, capsys) -> tuple[Path, Path]:
    record_path = tmp_path / "record.jsonl"
    cli.main(["run-example", "--record", str(record_path), "--stdio-transport"])
    assert json.loads(capsys.readouterr().out) == _EXPECTED
    return record_path, tmp_path / "record.server.jsonl"


def test_cli_opt_in_runs_example_over_stdio_and_counts_once(tmp_path, capsys):
    """Fails if the opt-in stops answering over stdio, or a forwarded call is counted more
    than once in the run's record."""
    record_path, server_record = _run_opt_in(tmp_path, capsys)
    assert _tool_calls(record_path) == 1
    assert server_record.exists()
    assert server_record != record_path
    assert _tool_calls(server_record) == 1
    assert _server_alive(str(server_record)) is False


def test_cli_opt_in_off_takes_in_process_path_unchanged(tmp_path, monkeypatch, capsys):
    """Fails if run-example without the flag opens a transport, or its events differ from
    the opt-in run's events in front of the transport."""
    opt_in_dir = tmp_path / "opt_in"
    opt_in_dir.mkdir()
    opt_in_record, _ = _run_opt_in(opt_in_dir, capsys)

    def _refuse(*args, **kwargs):
        raise AssertionError("open_session must not be called")

    monkeypatch.setattr(stdio_transport, "open_session", _refuse)
    record_path = tmp_path / "record.jsonl"
    cli.main(["run-example", "--record", str(record_path)])
    assert json.loads(capsys.readouterr().out) == _EXPECTED
    assert not (tmp_path / "record.server.jsonl").exists()
    kinds = [e["kind"] for e in record.read(record_path)]
    assert kinds == [e["kind"] for e in record.read(opt_in_record)]


def test_cli_stdio_listing_refusal_exits_one_with_typed_reason(tmp_path, monkeypatch, capsys):
    """Fails if a listing refusal stops exiting 1 with its typed reason, or a call is made."""

    def _mismatch(listed, pins):
        raise ListingRefused(ListingRefusal.SCHEMA_MISMATCH, "ledger/list_invoices")

    monkeypatch.setattr(stdio_transport, "verify_listing", _mismatch)
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["run-example", "--record", str(record_path), "--stdio-transport"])
    assert excinfo.value.code == 1
    assert ListingRefusal.SCHEMA_MISMATCH.value in capsys.readouterr().err
    assert _tool_calls(record_path) == 0
