"""The personal data detector loads once, in the background, from the start of either face that
serves upstream tools, and no call is forwarded before it is ready.

Hermetic: the load is held or failed by the test, the upstreams are the stdio stub, HTTP is an
ephemeral 127.0.0.1 port and every path is under tmp_path. Waits are on events and bounded joins.
"""

from __future__ import annotations

import asyncio
import functools
import threading
import time

import httpx2
import pytest
import test_http_face as face
import test_kept_program_served_run as kept_run
import test_mcp_server_upstream_tools as served
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from test_mcp_server_upstream_tools import (
    _no_settings,  # noqa: F401 - an autouse fixture, active in this module once imported
)

from ad_mcp import cli, mcp_server, record, result_masking
from ad_mcp.gateway import MASKING_FAILED

EMAIL = "jane.doe@example.com"
FACES = pytest.mark.parametrize("over", ["stdio", "http"])
# What a call may take once the detector is ready.
READY_CALL_S = 10.0
# Long enough for a call to reach the held load; the test then checks that it did.
CLIENT_TIMEOUT_S = 2.0


class _Held:
    """A detector load that stays open until ``release``; then it is the real one, or fails."""

    def __init__(self, real):
        self.release = threading.Event()
        self.waiting = threading.Event()
        self.fail = False
        self.loads = 0
        self.starts = 0
        self._real = real

    def load(self):
        self.loads += 1
        if not self.release.wait(face.WAIT_S) or self.fail:
            raise RuntimeError(f"could not load for {EMAIL}")
        return self._real


@pytest.fixture
def held(monkeypatch):
    result_masking.require_loaded()
    state = _Held(result_masking._analyzer())
    real_start = result_masking.start_load

    def start_load():
        done = real_start()
        state.starts += 1
        if state.starts == 2:  # the face's own start is the first, the first tool call the second
            state.waiting.set()
        return done

    monkeypatch.setattr(result_masking, "_load", None)
    monkeypatch.setattr(result_masking, "_analyzer", functools.lru_cache(maxsize=1)(state.load))
    monkeypatch.setattr(result_masking, "start_load", start_load)
    yield state
    state.release.set()
    if result_masking._load is not None:
        result_masking._load.result(face.WAIT_S)


def _upstream(tmp_path, monkeypatch):
    """One upstream whose tool answers the planted email; returns its calls log."""
    answer = {"content": [{"type": "text", "text": EMAIL}]}
    logs = served._configure(
        tmp_path,
        monkeypatch,
        {"alpha": {"fetch": served._tool(output=None)}},
        results={"alpha": {"fetch": answer}},
    )
    return logs["alpha"]


def _connect(line, scenario):
    """face._connect with a read timeout longer than the library's, which a held load may pass."""

    async def go():
        headers = face._bearer(line["token"])
        async with (
            httpx2.AsyncClient(headers=headers, timeout=face.WAIT_S) as http,
            Client(streamable_http_client(line["url"], http_client=http)) as client,
        ):
            return await scenario(client)

    async def bounded():
        return await asyncio.wait_for(go(), face.WAIT_S)

    return asyncio.run(bounded())


def _drive(over, tmp_path, monkeypatch, scenario):
    if over == "stdio":
        return served._through_cli(tmp_path, monkeypatch, scenario)[0]
    with face._face(monkeypatch, tmp_path / "r.jsonl") as line:
        return _connect(line, scenario)


def _record_text(tmp_path):
    path = tmp_path / "r.jsonl"
    return path.read_text(encoding="utf-8") if path.exists() else ""


async def _waits(held):
    assert await asyncio.to_thread(held.waiting.wait, face.WAIT_S), "no call awaits the load"


@FACES
def test_a_call_waits_for_the_load_and_listing_does_not(tmp_path, monkeypatch, held, over):
    """Fails if listing waits for the load, a call is forwarded before it, or it runs twice."""
    log = _upstream(tmp_path, monkeypatch)

    async def scenario(client):
        assert "alpha__fetch" in await face._names(client)
        call = asyncio.create_task(client.call_tool("alpha__fetch", {}))
        await _waits(held)
        assert "alpha__fetch" in await face._names(client)
        assert not call.done()
        assert not log.exists()
        assert _record_text(tmp_path) == ""
        held.release.set()
        first = await call
        start = time.monotonic()
        second = await client.call_tool("alpha__fetch", {})
        return first, second, time.monotonic() - start

    first, second, elapsed = _drive(over, tmp_path, monkeypatch, scenario)
    for result in (first, second):
        assert not result.is_error
        assert result.content[0].text == "<EMAIL_ADDRESS>"
        assert EMAIL not in result.model_dump_json()
    assert elapsed < READY_CALL_S
    assert held.loads == 1
    assert log.read_text() == "fetch\nfetch\n"
    assert EMAIL not in _record_text(tmp_path)


@FACES
def test_a_failed_load_refuses_every_call(tmp_path, monkeypatch, capsys, held, over):
    """Fails if a call is forwarded after a failed load, the load is retried or its text leaks."""
    log = _upstream(tmp_path, monkeypatch)
    held.fail = True
    held.release.set()

    async def scenario(client):
        return [await client.call_tool("alpha__fetch", {}) for _ in range(2)]

    for result in _drive(over, tmp_path, monkeypatch, scenario):
        face._assert_refused(result, MASKING_FAILED)
        assert EMAIL not in result.model_dump_json()
    assert held.loads == 1
    assert not log.exists()
    events = record.read(tmp_path / "r.jsonl")
    assert [(e["kind"], e["error_type"]) for e in events] == [("refusal", MASKING_FAILED)] * 2
    assert EMAIL not in _record_text(tmp_path)
    assert EMAIL not in capsys.readouterr().err


def test_a_command_that_serves_no_face_loads_nothing(tmp_path, monkeypatch, held):
    """Fails if a command that masks nothing starts the load."""
    _upstream(tmp_path, monkeypatch)
    cli.main(["list-upstream-tools"])
    cli.main(["run-example", "--record", str(tmp_path / "example.jsonl")])
    assert held.loads == 0
    assert result_masking._load is None


def test_a_call_cancelled_over_stdio_during_the_load_is_not_forwarded(
    tmp_path, monkeypatch, held
):
    """Fails if a call cancelled while it waits for the load still reaches the upstream."""
    log = _upstream(tmp_path, monkeypatch)

    async def scenario(client):
        call = asyncio.create_task(client.call_tool("alpha__fetch", {}))
        await _waits(held)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await face._names(client)  # answered after the cancel notice has been read
        held.release.set()
        return await client.call_tool("alpha__fetch", {})

    assert not _drive("stdio", tmp_path, monkeypatch, scenario).is_error
    assert log.read_text() == "fetch\n"


@pytest.mark.parametrize("version", [None, "2025-06-18"])
def test_a_call_whose_http_client_left_during_the_load_is_not_forwarded(
    tmp_path, monkeypatch, held, version
):
    """Fails if a call whose client disconnected while it waited still reaches the upstream."""
    log = _upstream(tmp_path, monkeypatch)
    headers = {"Accept": "application/json, text/event-stream"}
    if version is not None:
        headers["MCP-Protocol-Version"] = version

    with face._face(monkeypatch, tmp_path / "r.jsonl") as line:

        def post(method, params, timeout):
            body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            with httpx2.Client(timeout=timeout, trust_env=False) as http:
                return http.post(
                    line["url"], json=body, headers={**headers, **face._bearer(line["token"])}
                )

        call = {"name": "alpha__fetch", "arguments": {}}
        with pytest.raises(httpx2.ReadTimeout):
            post("tools/call", call, CLIENT_TIMEOUT_S)
        assert held.waiting.is_set()
        # Answered after the server has read the first connection's end.
        assert post("tools/list", {}, face.WAIT_S).status_code == 200
        held.release.set()
        reply = post("tools/call", call, face.WAIT_S)
    assert reply.json()["result"]["content"][0]["text"] == "<EMAIL_ADDRESS>"
    assert log.read_text() == "fetch\n"


def test_a_failed_load_refuses_a_kept_run(tmp_path, monkeypatch, held):
    """Fails if a kept program reaches its upstream when its value could not be masked."""
    root = kept_run._ready(tmp_path, monkeypatch)
    name = kept_run._seed(tmp_path, kept_run._fetch_code(1))
    held.fail = True
    held.release.set()
    result = kept_run._serve(tmp_path, monkeypatch, kept_run._call_run(name))
    face._assert_refused(result, MASKING_FAILED)
    events = record.read(tmp_path / "r.jsonl")
    assert [(e["kind"], e["error_type"]) for e in events] == [("refusal", MASKING_FAILED)]
    assert kept_run._calls(root, "alpha") == ""


def test_a_failed_load_refuses_a_kept_search_over_http(tmp_path, monkeypatch, held):
    """Fails if a kept-program lookup is answered after a failed load."""
    _upstream(tmp_path, monkeypatch)
    held.fail = True
    held.release.set()

    async def scenario(client):
        return await client.call_tool(mcp_server.KEPT_SEARCH_TOOL, {"word": "customer"})

    face._assert_refused(_drive("http", tmp_path, monkeypatch, scenario), MASKING_FAILED)
