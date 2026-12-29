"""Opt-in capture of upstream tool calls (``AD_MCP_CAPTURE_FILE``).

Hermetic: the HTTP stub binds 127.0.0.1 only and the stdio stub is ``sys.executable`` on
tests/fixtures/stdio_upstream_stub.py. Every value is synthetic and every file written sits
under ``tmp_path``.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ad_mcp import http_transport, pin_entries, upstream_capture, upstream_session
from ad_mcp.external_admission import ExternalCallError
from ad_mcp.external_config import StdioCommand
from ad_mcp.settings import load_settings

REPO = Path(__file__).resolve().parents[1]
STUB = REPO / "tests" / "fixtures" / "stdio_upstream_stub.py"
HTTP_STUB = REPO / "tests" / "fixtures" / "http_upstream_stub.py"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
HTTP_TOOLS = {"lookup": {"inputSchema": SCHEMA}}
_SKIPPED = frozenset({".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"})


def _tree():
    found = set()
    for root, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in _SKIPPED]
        for name in files:
            found.add(str((Path(root) / name).relative_to(REPO)))
    return found


@pytest.fixture
def http_stub(tmp_path):
    folder = tmp_path / "http"
    folder.mkdir()
    tools_file = folder / "tools.json"
    tools_file.write_text(json.dumps(HTTP_TOOLS), encoding="utf-8")
    port_file = folder / "port"
    proc = subprocess.Popen(
        [sys.executable, "-I", str(HTTP_STUB), str(port_file), str(tools_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={},
    )
    try:
        deadline = time.monotonic() + 20
        while not port_file.exists():
            if time.monotonic() > deadline:
                pytest.fail("the HTTP stub wrote no port file within 20 s")
            time.sleep(0.05)
        port = port_file.read_text(encoding="utf-8")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _http(url):
    return http_transport.open_session(url, transport=pin_entries._default_transport())


def _stdio(tmp_path, mode, *extra):
    return upstream_session.open_stdio_session(
        StdioCommand(sys.executable, ("-I", str(STUB), str(tmp_path / "pid"), mode, *extra), ())
    )


def _cwd(tmp_path, monkeypatch):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return cwd


def _recorder(monkeypatch):
    calls = []

    def _open_append(path):
        calls.append(path)
        raise AssertionError("capture file opened while capture is off")

    monkeypatch.setattr(upstream_capture, "_open_append", _open_append)
    return calls


def _records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("value", [None, "   "], ids=["unset", "blank"])
def test_off_http_call_creates_no_file(tmp_path, monkeypatch, http_stub, value):
    """Fails if capture touches the filesystem while the setting is unset or blank."""
    if value is None:
        monkeypatch.delenv("AD_MCP_CAPTURE_FILE", raising=False)
    else:
        monkeypatch.setenv("AD_MCP_CAPTURE_FILE", value)
    calls = _recorder(monkeypatch)
    cwd = _cwd(tmp_path, monkeypatch)
    tree = _tree()
    entries = set(tmp_path.iterdir())
    with _http(http_stub) as session:
        raw = session.call("lookup", {"n": 515151})
    assert raw.structured_content == {"n": 515151}
    assert calls == []
    assert list(cwd.iterdir()) == []
    assert set(tmp_path.iterdir()) == entries
    assert _tree() == tree


def test_on_http_call_writes_one_record(tmp_path, monkeypatch, http_stub):
    """Fails if an HTTP call with capture on does not write exactly one owner-only line."""
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    cwd = _cwd(tmp_path, monkeypatch)
    tree = _tree()
    entries = set(tmp_path.iterdir())
    with _http(http_stub) as session:
        session.call("lookup", {"n": 515151})
    assert _records(capture) == [
        {
            "tool": "lookup",
            "arguments": {"n": 515151},
            "outcome": "ok",
            "result": {
                "content": [{"type": "text", "text": "lookup"}],
                "structuredContent": {"n": 515151},
                "isError": False,
            },
        }
    ]
    assert capture.stat().st_mode & 0o777 == 0o600
    assert set(tmp_path.iterdir()) - entries == {capture}
    assert list(cwd.iterdir()) == []
    assert _tree() == tree


@pytest.mark.parametrize("case", ["absolute", "relative", "dir_symlink", "file_symlink"])
def test_refused_inside_repository(tmp_path, monkeypatch, case):
    """Fails if a location resolving inside the repository is not refused at session open."""
    probe = REPO / "capture-probe.jsonl"
    if case == "relative":
        monkeypatch.chdir(REPO)
    else:
        _cwd(tmp_path, monkeypatch)
    if case == "absolute":
        value = str(probe)
    elif case == "relative":
        value = "docs/../capture-probe.jsonl"
    elif case == "dir_symlink":
        link = tmp_path / "link"
        link.symlink_to(REPO, target_is_directory=True)
        value = str(link / "capture-probe.jsonl")
    else:
        link = tmp_path / "file-link.jsonl"
        link.symlink_to(probe)
        value = str(link)
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", value)
    tree = _tree()
    with pytest.raises(upstream_capture.CaptureRefused) as info:
        upstream_capture.capture_path()
    assert info.value.setting == "AD_MCP_CAPTURE_FILE"
    assert info.value.reason is upstream_capture.CaptureRefusal.INSIDE_REPOSITORY
    assert "AD_MCP_CAPTURE_FILE" in str(info.value)
    with pytest.raises(upstream_capture.CaptureRefused), _http("http://127.0.0.1:9/mcp"):
        pass
    with pytest.raises(upstream_capture.CaptureRefused), _stdio(tmp_path, "serve"):
        pass
    assert not probe.exists()
    assert _tree() == tree


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
def test_server_flagged_error_captured_only_when_on(tmp_path, monkeypatch, on):
    """Fails if a server-flagged error is not captured as an error, or captured while off."""
    schemas = tmp_path / "schemas.json"
    schemas.write_text(json.dumps({"fetch": SCHEMA}), encoding="utf-8")
    results = tmp_path / "results.json"
    scripted = {"fetch": {"content": [{"type": "text", "text": "bad"}], "isError": True}}
    results.write_text(json.dumps(scripted), encoding="utf-8")
    capture = tmp_path / "capture.jsonl"
    calls = None
    if on:
        monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    else:
        calls = _recorder(monkeypatch)
    _cwd(tmp_path, monkeypatch)
    with _stdio(tmp_path, "serve_schemas", str(schemas), str(results)) as session:
        session.call("fetch", {"n": 1})
    if on:
        (record,) = _records(capture)
        assert record["outcome"] == "error"
        assert record["result"]["isError"] is True
        assert record["arguments"] == {"n": 1}
    else:
        assert not capture.exists()
        assert calls == []


def test_transport_failure_captured_as_error(tmp_path, monkeypatch):
    """Fails if a call the transport fails is not captured with its failure kind."""
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    _cwd(tmp_path, monkeypatch)
    with _stdio(tmp_path, "serve") as session, pytest.raises(ExternalCallError) as info:
        session.call("crash", {})
    assert _records(capture) == [
        {"tool": "crash", "arguments": {}, "outcome": "error", "error": info.value.kind.value}
    ]


def test_write_failure_leaves_call_unchanged(tmp_path, monkeypatch, capsys):
    """Fails if a failed capture write changes the call or prints more than one bare line."""
    capture = tmp_path / "missing" / "capture.jsonl"
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    _cwd(tmp_path, monkeypatch)
    with _stdio(tmp_path, "serve") as session:
        raw = session.call("alpha", {"n": 7})
    assert raw.structured_content == {"n": 7}
    assert (
        capsys.readouterr().err
        == "ad-mcp: upstream_capture_failed: write_failed: FileNotFoundError\n"
    )
    assert not capture.exists()


def test_unserialisable_value_written_with_repr(tmp_path, capsys):
    """Fails if a non-JSON value is not written by repr, or an unencodable one escapes."""
    target = tmp_path / "c.jsonl"
    upstream_capture.append(target, "t", {"b": b"\x00"}, error="x")
    (record,) = _records(target)
    assert record["arguments"] == {"b": repr(b"\x00")}
    before = set(tmp_path.iterdir())
    upstream_capture.append(None, "t", {}, error="x")
    assert set(tmp_path.iterdir()) == before
    assert len(target.read_text(encoding="utf-8").splitlines()) == 1
    capsys.readouterr()
    upstream_capture.append(tmp_path / "s.jsonl", "t", {"s": "\ud800"}, error="x")
    assert not (tmp_path / "s.jsonl").exists()
    assert capsys.readouterr().err == (
        "ad-mcp: upstream_capture_failed: unserialisable: UnicodeEncodeError\n"
    )


def test_setting_parsing_and_conftest_pin():
    """Fails if the conftest pin is missing or the setting is not trimmed and blank-is-off."""
    assert "AD_MCP_CAPTURE_FILE" not in os.environ
    assert load_settings({}).capture_file == ""
    assert load_settings({"AD_MCP_CAPTURE_FILE": "  /x  "}).capture_file == "/x"
    assert upstream_capture.capture_path({"AD_MCP_CAPTURE_FILE": "   "}) is None
