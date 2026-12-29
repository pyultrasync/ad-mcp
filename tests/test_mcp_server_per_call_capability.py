"""The stdio server mints one capability per tool call: no session-wide call cap or lifetime."""

import asyncio
from pathlib import Path

import pytest
from mcp import Client

from ad_mcp import catalog, mcp_server, record
from ad_mcp.gateway import Gateway

ROOT = Path(__file__).resolve().parents[1]
_LIST = "ledger/list_invoices"
_ARGS = {"customer_id": "c-001"}


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _session(tmp_path, allowed, clock):
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(tool_catalog, tmp_path / "record.jsonl", "s", "t", "local", clock=clock)
    mint = mcp_server.capability_minter(
        tool_catalog, allowed, mcp_server.DEFAULT_LIFETIME_S, clock
    )
    return gateway, mcp_server.build_server(gateway, mint)


def _run(server, scenario):
    async def main():
        async with Client(server) as client:
            await scenario(client)

    asyncio.run(main())


async def _ok(client):
    result = await client.call_tool("list_invoices", dict(_ARGS))
    assert not result.is_error


def test_fifty_first_call_in_one_session_succeeds(tmp_path):
    """Fails if the 50-call cap applies to the whole stdio session."""
    _, server = _session(tmp_path, (_LIST,), _Clock())

    async def scenario(client):
        for _ in range(51):
            await _ok(client)

    _run(server, scenario)

    events = record.read(tmp_path / "record.jsonl")
    assert [e["kind"] for e in events] == ["tool_call"] * 51
    assert len({e["detail"]["execution_id"] for e in events}) == 51


def test_call_after_one_hour_succeeds(tmp_path):
    """Fails if the lifetime ends the whole stdio session."""
    clock = _Clock()
    _, server = _session(tmp_path, (_LIST,), clock)

    async def scenario(client):
        await _ok(client)
        clock.now += mcp_server.DEFAULT_LIFETIME_S + 1
        await _ok(client)

    _run(server, scenario)

    events = record.read(tmp_path / "record.jsonl")
    assert all(e["error_type"] != "deadline_passed" for e in events)


def test_per_call_refusals_still_fire_in_a_long_session(tmp_path):
    """Fails if a per-call refusal stops firing late in a long session."""
    clock = _Clock()
    record_path = tmp_path / "record.jsonl"
    _, server = _session(tmp_path, (_LIST,), clock)

    def last():
        event = record.read(record_path)[-1]
        return event["kind"], event["error_type"]

    async def scenario(client):
        for _ in range(60):
            clock.now += 61.0
            await _ok(client)
        refused = await client.call_tool("get_customer", dict(_ARGS))
        assert refused.is_error is True
        assert refused.content[0].text == "tool_not_in_capability"
        assert last() == ("refusal", "tool_not_in_capability")
        invalid = await client.call_tool("list_invoices", {"customer_id": 1})
        assert invalid.is_error is True
        assert invalid.content[0].text == "invalid_args"
        assert last() == ("refusal", "invalid_args")
        await _ok(client)

    _run(server, scenario)


def test_gateway_bookkeeping_stays_bounded(tmp_path):
    """Fails if per-execution gateway bookkeeping grows with the number of calls."""
    gateway, server = _session(tmp_path, (_LIST,), _Clock())

    async def scenario(client):
        for _ in range(300):
            await _ok(client)

    _run(server, scenario)

    assert len(gateway._call_counts) == 0
    assert len(gateway._retired_setting_refused) == 0
    events = record.read(tmp_path / "record.jsonl")
    assert all(e["kind"] != "refusal" for e in events)


def test_minter_mints_fresh_capability_per_call():
    """Fails if the minter reuses a capability or skips validation."""
    tool_catalog = catalog.build_catalog()
    clock = _Clock()
    clock.now = 100.0
    mint = mcp_server.capability_minter(tool_catalog, (_LIST,), 5.0, clock)
    first = mint()
    clock.now = 200.0
    second = mint()

    assert first.deadline == 105.0
    assert second.deadline == 205.0
    assert first.execution_id != second.execution_id
    with pytest.raises(mcp_server.ServeConfigError):
        mcp_server.capability_minter(tool_catalog, ("ledger/nope",), 5.0, clock)
    with pytest.raises(mcp_server.ServeConfigError):
        mcp_server.capability_minter(tool_catalog, (_LIST,), 0, clock)


def test_setup_doc_states_per_call_capability():
    """Fails if docs/SETUP.md stops stating the per-call capability behaviour."""
    text = (ROOT / "docs" / "SETUP.md").read_text(encoding="utf-8")
    heading = "## The stdio server renews its capability per call"
    assert heading in text
    section = text.split(heading, 1)[1].split("\n## ", 1)[0]
    assert str(int(mcp_server.DEFAULT_LIFETIME_S)) == "3600"
    for stated in ("50-call", "one-hour", "`--lifetime-s`", "`AD_MCP_WRITES_ENABLED`", "`3600`"):
        assert stated in section
