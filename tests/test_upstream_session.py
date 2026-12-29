"""The stdio upstream session and the single upstream factory.

Hermetic: spawns only ``sys.executable`` on tests/fixtures/stdio_upstream_stub.py. No
network, no sleeps except the bounded liveness poll. All values are synthetic.
"""

import contextlib
import json
import os
import sys
import time
from pathlib import Path

import mcp.client.stdio
import pytest

from ad_mcp import cli, external_config, http_transport, pin_entries, upstream_session
from ad_mcp.external_admission import ExternalCallError, TransportKind
from ad_mcp.external_config import (
    CONFIG_ENV,
    CredentialRef,
    ExternalServerConfig,
    Secret,
    StdioCommand,
    ToolDeclaration,
)
from ad_mcp.http_transport import HttpTransportError, ListedTool, input_schema_sha256
from ad_mcp.upstream_session import (
    StdioFailureKind,
    StdioUpstreamSession,
    open_stdio_session,
    open_upstream,
)

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
NAMES = ("alpha", "beta", "gamma", "env_keys", "crash")
# PEP 538 locale coercion and macOS CoreFoundation add these at interpreter start.
_INTERPRETER_ADDED = frozenset({"LC_CTYPE", "__CF_USER_TEXT_ENCODING"})


def _stdio(tmp_path, mode, env=()):
    return StdioCommand(
        command=sys.executable, args=("-I", str(STUB), str(tmp_path / "pid"), mode), env=env
    )


def _pid(tmp_path):
    return int((tmp_path / "pid").read_text(encoding="utf-8"))


def _gone(pid):
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _listed(name):
    return ListedTool(name, SCHEMA, input_schema_sha256(SCHEMA))


def _never_called():
    raise AssertionError("transport_factory reached for a stdio upstream")


def test_listing_is_every_page_in_order(tmp_path):
    with open_stdio_session(_stdio(tmp_path, "serve")) as session:
        listed = session.list_tools()
    assert listed == tuple(_listed(n) for n in NAMES)
    assert all(type(t) is http_transport.ListedTool for t in listed)


def test_call_returns_http_raw_result_shape(tmp_path):
    with open_stdio_session(_stdio(tmp_path, "serve")) as session:
        raw = session.call("alpha", {"n": 2})
    assert raw == http_transport.RawCallResult([{"type": "text", "text": "alpha"}], {"n": 2}, False)
    assert type(raw) is http_transport.RawCallResult


def test_child_env_is_default_plus_named_only(tmp_path, monkeypatch):
    monkeypatch.setenv("AD_MCP_STUB_NAMED", "named-value")
    monkeypatch.setenv("AD_MCP_STUB_SENTINEL", "sentinel-value")
    monkeypatch.delenv("AD_MCP_STUB_ABSENT", raising=False)
    stdio = _stdio(tmp_path, "serve", env=("AD_MCP_STUB_NAMED", "AD_MCP_STUB_ABSENT"))
    with open_stdio_session(stdio) as session:
        keys = set(session.call("env_keys", {}).structured_content["keys"])
    expected = set(mcp.client.stdio.get_default_environment()) | {"AD_MCP_STUB_NAMED"}
    assert keys - _INTERPRETER_ADDED == expected
    assert "AD_MCP_STUB_SENTINEL" not in keys


def _close_normally(session):
    session.list_tools()


def _raise_after_list(session):
    session.list_tools()
    raise RuntimeError("caller")


def _raise_after_call(session):
    session.call("alpha", {"n": 1})
    raise RuntimeError("caller")


def _crash(session):
    with pytest.raises(ExternalCallError) as info:
        session.call("crash", {})
    assert info.value.kind is TransportKind.CONNECTION_CLOSED


def _cancel(session):
    session._drive_future.cancel()


@pytest.mark.parametrize(
    ("body", "raises"),
    [
        (_close_normally, False),
        (_raise_after_list, True),
        (_raise_after_call, True),
        (_crash, False),
        (_cancel, False),
    ],
)
def test_child_gone_after_every_exit(tmp_path, body, raises):
    pid = None
    caught = None
    try:
        with open_stdio_session(_stdio(tmp_path, "serve")) as session:
            pid = _pid(tmp_path)
            body(session)
    except RuntimeError as exc:
        caught = exc
    if raises:
        assert type(caught) is RuntimeError
        assert caught.args == ("caller",)
    else:
        assert caught is None
    assert _gone(pid)


def test_child_gone_after_failed_initialize(tmp_path):
    with pytest.raises(HttpTransportError), open_stdio_session(_stdio(tmp_path, "init_error")):
        pass
    assert _gone(_pid(tmp_path))


def test_child_gone_after_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(upstream_session, "_READ_TIMEOUT_S", 0.5)
    with open_stdio_session(_stdio(tmp_path, "hang_on_list")) as session:
        pid = _pid(tmp_path)
        with pytest.raises(HttpTransportError) as info:
            session.list_tools()
    assert info.value.kind == "stdio_timeout"
    assert _gone(pid)


def _missing_command(tmp_path):
    return StdioCommand(command="/nonexistent/ad-mcp-stub-command", args=(), env=())


@pytest.mark.parametrize(
    ("make", "kind", "phase"),
    [
        (_missing_command, StdioFailureKind.SPAWN_FAILED, "open"),
        (lambda p: _stdio(p, "exit_before_init"), StdioFailureKind.CHILD_EXITED, "open"),
        (lambda p: _stdio(p, "exit_during_init"), StdioFailureKind.CHILD_EXITED, "open"),
        (lambda p: _stdio(p, "init_error"), StdioFailureKind.PROTOCOL_ERROR, "open"),
        (lambda p: _stdio(p, "hang_on_list"), StdioFailureKind.TIMEOUT, "list"),
    ],
)
def test_failure_kinds_are_typed(tmp_path, monkeypatch, make, kind, phase):
    monkeypatch.setattr(upstream_session, "_READ_TIMEOUT_S", 0.5)
    stdio = make(tmp_path)
    with pytest.raises(HttpTransportError) as info, open_stdio_session(stdio) as session:
        assert phase == "list"
        session.list_tools()
    exc = info.value
    assert type(exc) is http_transport.HttpTransportError
    assert exc.kind == kind.value
    assert exc.__cause__ is None


def _config(**kwargs):
    return ExternalServerConfig(
        tools=(ToolDeclaration("alpha", True),),
        error_marker="SYNTHETIC_ERROR",
        credential_ref=CredentialRef("env", "AD_MCP_STUB_TOKEN"),
        credential=Secret("syn-secret"),
        **kwargs,
    )


def test_open_upstream_dispatches(tmp_path, monkeypatch):
    config = _config(endpoint=None, stdio=_stdio(tmp_path, "serve"))
    with open_upstream(config, transport_factory=_never_called) as session:
        assert isinstance(session, StdioUpstreamSession)

    sentinel = object()
    seen = []

    def spy(*args, **kwargs):
        seen.append((args, kwargs))
        return contextlib.nullcontext("http")

    monkeypatch.setattr(http_transport, "open_session", spy)
    config = _config(endpoint="https://x.invalid/mcp")
    assert config.stdio is None
    with open_upstream(config, transport_factory=lambda: sentinel) as session:
        assert session == "http"
    assert seen == [(("https://x.invalid/mcp",), {"transport": sentinel, "credential": "syn-secret"})]


def test_stdio_external_through_entry_points(tmp_path, monkeypatch, capsys):
    pid_file = tmp_path / "pid"
    config_path = tmp_path / "cfg" / "external-server.json"
    config_path.parent.mkdir()
    config_path.write_text(
        json.dumps(
            {
                "servers": {
                    "external": {
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": ["-I", str(STUB), str(pid_file), "serve"],
                        "tools": {"alpha": {"read_only": True}},
                        "error_marker": "SYNTHETIC_ERROR",
                        "credential": {"env": "AD_MCP_STUB_TOKEN"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(CONFIG_ENV, str(config_path))
    monkeypatch.setenv("AD_MCP_STUB_TOKEN", "syn-stub-token")

    cfg = external_config.load()
    with open_upstream(cfg, transport_factory=_never_called) as session:
        assert session.list_tools()[0] == _listed("alpha")
        assert type(session.call("alpha", {"n": 1})) is http_transport.RawCallResult
    assert _gone(_pid(tmp_path))

    cli.main(["pin-entries"])
    report = json.loads(capsys.readouterr().out)
    assert report["dependencies"] == [
        pin_entries.dependency_entry(ToolDeclaration("alpha", True), _listed("alpha"))
    ]
    assert report["unlisted"] == []
    assert _gone(_pid(tmp_path))
