"""serve-stdio opens upstreams concurrently: rendezvous, isolation, ordered output, pins.

Hermetic: every path is under tmp_path, and the only subprocess spawned is
``sys.executable -I`` on the rendezvous stdio stub.
"""

import json
import sys
import threading
from contextlib import ExitStack
from pathlib import Path

import pytest

from ad_mcp import cli, external_config, mcp_server, tool_pins, upstream_startup

STUB = Path(__file__).parent / "fixtures" / "rendezvous_upstream_stub.py"
_FAILED = "ad-mcp: serve-stdio: upstream_failed: "


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)


def _configure(tmp_path: Path, monkeypatch, entries: dict, run: str = "one") -> None:
    """Each name maps to (peer, wait_s); PEER == SELF means the stub does not wait."""
    markers = tmp_path / f"markers-{run}"
    markers.mkdir()
    servers = {
        name: {
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-I", str(STUB), str(markers), name, peer, str(wait_s)],
            "tools": {"probe": {"read_only": True}},
        }
        for name, (peer, wait_s) in entries.items()
    }
    path = tmp_path / f"external-server-{run}.json"
    path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))


def _open_all(capsys) -> tuple[tuple, str]:
    capsys.readouterr()
    with ExitStack() as stack:
        connected = upstream_startup.open_all(external_config.load_upstreams(), stack)
    return connected, capsys.readouterr().err


def _failed_lines(err: str) -> list[str]:
    return [ln for ln in err.splitlines() if ln.startswith(_FAILED)]


_PEERS = {"a": ("b", 10), "b": ("a", 10)}


def test_two_peers_that_wait_for_each_other_both_connect(tmp_path, monkeypatch, capsys):
    """Fails if upstreams are opened one after another instead of concurrently."""
    _configure(tmp_path, monkeypatch, _PEERS)
    connected, err = _open_all(capsys)
    assert [u.name for u in connected] == ["a", "b"]
    for u in connected:
        assert tuple(t.name for t in u.tools) == ("probe",)
    assert _failed_lines(err) == []


def test_serve_stdio_serves_both_rendezvous_peers(tmp_path, monkeypatch):
    """Fails if serve-stdio does not hand both concurrently opened peers to serve."""
    _configure(tmp_path, monkeypatch, _PEERS)
    calls = []
    monkeypatch.setattr(mcp_server, "serve", lambda *args: calls.append(args))
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    assert len(calls) == 1
    assert [u.name for u in calls[0][4]] == ["a", "b"]


def test_one_failing_upstream_isolated(tmp_path, monkeypatch, capsys):
    """Fails if one failing upstream stops a healthy one or is reported other than once."""
    _configure(tmp_path, monkeypatch, {"good": ("good", 0.1), "broken": ("never", 0.1)})
    connected, err = _open_all(capsys)
    assert [u.name for u in connected] == ["good"]
    assert _failed_lines(err) == [_FAILED + "broken: stdio_child_exited"]


def test_failure_lines_in_name_order_and_identical_across_runs(tmp_path, monkeypatch, capsys):
    """Fails if stderr follows completion order instead of name order."""
    entries = {"a": ("never", 1.2), "b": ("never", 0.6), "c": ("never", 0.1), "d": ("d", 0.1)}
    errs = []
    for run in ("one", "two"):
        _configure(tmp_path, monkeypatch, entries, run=run)
        connected, err = _open_all(capsys)
        assert _failed_lines(err) == [f"{_FAILED}{n}: stdio_child_exited" for n in "abc"]
        assert [u.name for u in connected] == ["d"]
        errs.append(err)
    assert errs[0] == errs[1]


def test_pins_written_for_every_healthy_upstream_in_name_order(tmp_path, monkeypatch, capsys):
    """Fails if pins are written off the calling thread, out of name order, or lost."""
    path = tmp_path / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(path))
    entries = {**_PEERS, "c": ("c", 0.1), "z_broken": ("never", 0.1)}
    _configure(tmp_path, monkeypatch, entries)
    seen = []
    original = tool_pins.check_listing

    def _recording(upstream, *args, **kwargs):
        seen.append((upstream, threading.current_thread() is threading.main_thread()))
        return original(upstream, *args, **kwargs)

    monkeypatch.setattr(tool_pins, "check_listing", _recording)
    connected, _ = _open_all(capsys)
    assert seen == [("a", True), ("b", True), ("c", True)]
    assert set(json.loads(path.read_text())["upstreams"]) == {"a", "b", "c"}
    for u in connected:
        assert tool_pins.read_pins(path, u.name) == tool_pins.pins_of(u.tools)
    assert tool_pins.read_pins(path, "z_broken") is None
