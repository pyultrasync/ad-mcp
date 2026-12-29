"""The stdio upstream call is bounded by the run's time left before its capability deadline.

Hermetic: spawns only ``sys.executable`` on tests/fixtures/stdio_upstream_stub.py. No
network, no sleeps except the bounded liveness poll. All values are synthetic.
"""

import os
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

from ad_mcp import catalog, external_admission, http_transport, record, upstream_session
from ad_mcp.external_admission import ExternalCallError, ExternalServer, TransportKind
from ad_mcp.external_config import Secret, StdioCommand
from ad_mcp.gateway import Capability, Gateway
from ad_mcp.upstream_session import open_stdio_session

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
_GRACE_S = 5.0  # a test assertion margin, not a setting


def _stdio(tmp_path: Path, mode: str) -> StdioCommand:
    return StdioCommand(
        command=sys.executable, args=("-I", str(STUB), str(tmp_path / "pid"), mode), env=()
    )


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize(
    ("time_left_s", "expected"),
    [
        (None, upstream_session._READ_TIMEOUT_S),
        (float("inf"), upstream_session._READ_TIMEOUT_S),
        (60.0, upstream_session._READ_TIMEOUT_S),
        (0.3, 0.3),
        (0.0, 0.0),
        (-1.0, 0.0),
    ],
)
def test_call_read_timeout_is_time_left_capped(time_left_s, expected):
    assert upstream_session._call_read_timeout_s(time_left_s) == expected


def test_gateway_call_ends_at_deadline(tmp_path):
    with open_stdio_session(_stdio(tmp_path, "hang_on_call")) as session:
        listed = {t.name: t for t in session.list_tools()}
        server = ExternalServer(
            listed=listed,
            read_only=frozenset({"alpha"}),
            call=session.call,
            credential=Secret("syn-secret"),
        )
        gateway = Gateway(
            catalog.build_catalog(), tmp_path / "record.jsonl", "s1", "t1", "local", external=server
        )
        cap = Capability(
            str(uuid4()),
            {
                "external/alpha": external_admission.listed_schema_sha256(
                    listed["alpha"].input_schema
                )
            },
            frozenset({"read_only"}),
            time.monotonic() + 0.5,
        )
        start = time.monotonic()
        with pytest.raises(ExternalCallError) as info:
            gateway.call(cap, "external/alpha", {"n": 1})
        elapsed = time.monotonic() - start
        assert info.value.kind is TransportKind.TIMEOUT
        assert elapsed < 0.5 + _GRACE_S
        assert external_admission.CALL_TIME_LEFT_S.get() is None
        calls = [e for e in record.read(tmp_path / "record.jsonl") if e["kind"] == "tool_call"]
        assert len(calls) == 1
        assert calls[0]["error_type"] == TransportKind.TIMEOUT.value
    assert _gone(int((tmp_path / "pid").read_text(encoding="utf-8")))


def test_time_left_above_fixed_timeout_keeps_fixed_bound(tmp_path, monkeypatch):
    with open_stdio_session(_stdio(tmp_path, "hang_on_call")) as session:
        # Patched only after the open, so the child's start-up keeps its own bound.
        monkeypatch.setattr(upstream_session, "_READ_TIMEOUT_S", 0.3)
        token = external_admission.CALL_TIME_LEFT_S.set(60.0)
        try:
            start = time.monotonic()
            with pytest.raises(ExternalCallError) as info:
                session.call("alpha", {"n": 1})
            elapsed = time.monotonic() - start
        finally:
            external_admission.CALL_TIME_LEFT_S.reset(token)
    assert info.value.kind is TransportKind.TIMEOUT
    assert elapsed < 0.3 + _GRACE_S


def test_call_with_time_left_returns_result(tmp_path):
    with open_stdio_session(_stdio(tmp_path, "serve")) as session:
        token = external_admission.CALL_TIME_LEFT_S.set(60.0)
        try:
            result = session.call("alpha", {"n": 2})
        finally:
            external_admission.CALL_TIME_LEFT_S.reset(token)
    assert result == http_transport.RawCallResult(
        [{"type": "text", "text": "alpha"}], {"n": 2}, False
    )
