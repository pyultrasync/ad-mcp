"""A slow stdio tool call leaves the event loop free, and calls stay serialized."""

import asyncio
import threading
import time

from mcp import Client

from ad_mcp import catalog, mcp_server, record, synthetic_tools
from ad_mcp.gateway import Gateway

_ALLOWED = ("ledger/list_invoices",)
_ARGS = {"customer_id": "c-001"}


class _SlowBackend:
    """Holds its first invocation until released; counts calls in flight."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.order = []
        self.in_flight = 0
        self.peak = 0
        self._invocations = 0
        self._lock = threading.Lock()

    def __call__(self, name, args):
        with self._lock:
            self._invocations += 1
            first = self._invocations == 1
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        try:
            if first:
                self.entered.set()
                if not self.release.wait(timeout=10):
                    raise TimeoutError("event loop blocked")
                self.order.append("first_returned")
            return synthetic_tools.call(name, args)
        finally:
            with self._lock:
                self.in_flight -= 1

    async def ticker(self):
        await asyncio.to_thread(self.entered.wait, 10)
        self.order.append("tick")
        self.release.set()


def _setup(tmp_path):
    backend = _SlowBackend()
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(
        tool_catalog, tmp_path / "record.jsonl", "s", "t", "local", tool_backend=backend
    )
    server = mcp_server.build_server(
        gateway,
        mcp_server.capability_minter(
            tool_catalog, _ALLOWED, mcp_server.DEFAULT_LIFETIME_S, time.monotonic
        ),
    )
    return backend, gateway, server


def _gather(server, *calls):
    async def main():
        async with Client(server) as client:
            return await asyncio.gather(*(call(client) for call in calls))

    return asyncio.run(main())


def test_slow_call_leaves_event_loop_free_and_records_two_clean_events(tmp_path):
    backend, gateway, server = _setup(tmp_path)

    first, second, _ = _gather(
        server,
        lambda client: client.call_tool("list_invoices", dict(_ARGS)),
        lambda client: client.call_tool("list_invoices", dict(_ARGS)),
        lambda client: backend.ticker(),
    )

    assert not first.is_error
    assert not second.is_error
    assert backend.order == ["tick", "first_returned"]
    assert backend.peak == 1

    events = record.read(tmp_path / "record.jsonl")
    assert len(events) == 2
    for event in events:
        record.validate_event(event)
        assert event["kind"] == "tool_call"
        assert event["tool"] == "ledger/list_invoices"
        assert event["outcome"] == "ok"
        execution_id = event["detail"]["execution_id"]
        assert event["provenance_ref"] == f"execution:{execution_id}"
    assert events[0]["detail"]["execution_id"] != events[1]["detail"]["execution_id"]

    assert gateway._call_counts == {}
    assert gateway._retired_setting_refused == set()


def test_refused_call_overlapping_slow_call_records_one_refusal(tmp_path):
    backend, _, server = _setup(tmp_path)

    listed, refused, _ = _gather(
        server,
        lambda client: client.call_tool("list_invoices", dict(_ARGS)),
        lambda client: client.call_tool("get_customer", dict(_ARGS)),
        lambda client: backend.ticker(),
    )

    assert not listed.is_error
    assert refused.is_error is True
    assert backend.order == ["tick", "first_returned"]
    assert backend.peak == 1

    events = record.read(tmp_path / "record.jsonl")
    assert sorted(event["kind"] for event in events) == ["refusal", "tool_call"]
    for event in events:
        record.validate_event(event)
    refusal = next(event for event in events if event["kind"] == "refusal")
    assert refusal["error_type"] == refused.content[0].text
    assert events[0]["detail"]["execution_id"] != events[1]["detail"]["execution_id"]
