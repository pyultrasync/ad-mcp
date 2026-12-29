"""Hermetic checks that ``run-operation`` and ``pin-entries`` use only the upstream named
``external`` from a ``servers`` config, and refuse typed when it is absent.

Reuses the one transport seam (``pin_entries._default_transport``) and ``_Stub``,
``_write_op``, ``_argv``, ``_exit_code``, ``_events``, ``_URL``, ``_SECRET`` and
``_SECRET_ENV`` from tests/test_run_operation.py. ``http_transport.open_session`` is wrapped
by a spy that records each endpoint opened and delegates to the original. No socket;
Popen is not refused globally (Monty's worker needs it). Synthetic values only.
"""

import json
import socket
import subprocess
from typing import Any

import httpx2
import pytest
import test_run_operation as base

from ad_mcp import cli, http_transport, pin_entries
from ad_mcp.external_config import CONFIG_ENV

_REFUSAL = "invalid_config: missing_external_server: external"

_EXTERNAL = {
    "transport": "streamable_http",
    "url": base._URL,
    "tools": {"lookup": {"read_only": True}},
    "error_marker": "SYNTHETIC_ERROR",
    "credential": {"env": base._SECRET_ENV},
}
_OTHERS = {
    "other": {
        "transport": "streamable_http",
        "url": "https://other.invalid/mcp",
        "credential": {"env": "SYN_OTHER_UNSET"},
    },
    "local": {"transport": "stdio", "command": "synthetic-never-run"},
}


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch):
    attempts: list[str] = []

    def _refuse(name: str):
        def refuse(*args: Any, **kwargs: Any) -> None:
            attempts.append(name)
            raise AssertionError(f"hermetic test attempted {name}")

        return refuse

    monkeypatch.setattr(socket.socket, "connect", _refuse("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _refuse("socket.create_connection"))
    yield
    assert attempts == []


def _configure_servers(monkeypatch, tmp_path, servers: dict[str, Any]) -> list[str]:
    config_path = tmp_path / "external-server.json"
    config_path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setenv(CONFIG_ENV, str(config_path))
    monkeypatch.setenv(base._SECRET_ENV, base._SECRET)
    monkeypatch.delenv("SYN_OTHER_UNSET", raising=False)
    stub = base._Stub()
    monkeypatch.setattr(
        pin_entries, "_default_transport", lambda: httpx2.ASGITransport(app=stub.asgi)
    )
    opened: list[str] = []
    original = http_transport.open_session

    def spy(url, **kwargs):
        opened.append(url)
        return original(url, **kwargs)

    monkeypatch.setattr(http_transport, "open_session", spy)
    return opened


def test_run_operation_uses_only_external_among_several(tmp_path, monkeypatch, capsys):
    """Fails if run-operation reads or opens any upstream but `external` among several."""
    opened = _configure_servers(monkeypatch, tmp_path, {"external": _EXTERNAL, **_OTHERS})
    record_path = tmp_path / "record.jsonl"
    assert cli.main(base._argv(base._write_op(tmp_path), record_path, '--arg=key="k-1"')) is None
    assert json.loads(capsys.readouterr().out) == {"key": "k-1", "value": 7}
    assert opened == [base._URL]
    assert [e["tool"] for e in base._events(record_path, "tool_call")] == ["external/lookup"]


def test_pin_entries_uses_only_external_among_several(tmp_path, monkeypatch, capsys):
    """Fails if pin-entries reads, opens or launches any upstream but `external`."""
    opened = _configure_servers(monkeypatch, tmp_path, {"external": _EXTERNAL, **_OTHERS})
    launched: list[str] = []

    def refuse_popen(*args: Any, **kwargs: Any) -> None:
        launched.append("subprocess.Popen")
        raise AssertionError("hermetic test attempted subprocess.Popen")

    monkeypatch.setattr(subprocess, "Popen", refuse_popen)
    cli.main(["pin-entries"])
    report = json.loads(capsys.readouterr().out)
    assert report["server"] == "external"
    assert [d["tool"] for d in report["dependencies"]] == ["external/lookup"]
    assert opened == [base._URL]
    assert launched == []


def test_run_operation_without_external_refuses_typed(tmp_path, monkeypatch, capsys):
    """Fails if run-operation without an `external` upstream does anything but exit 2 typed."""
    opened = _configure_servers(monkeypatch, tmp_path, _OTHERS)
    record_path = tmp_path / "record.jsonl"
    argv = base._argv(base._write_op(tmp_path), record_path, '--arg=key="k-1"')
    assert base._exit_code(argv) == 2
    captured = capsys.readouterr()
    assert _REFUSAL in captured.err
    assert captured.out == ""
    assert opened == []
    assert not record_path.exists()


def test_pin_entries_without_external_refuses_typed(tmp_path, monkeypatch, capsys):
    """Fails if pin-entries without an `external` upstream does anything but exit 2 typed."""
    opened = _configure_servers(monkeypatch, tmp_path, _OTHERS)
    assert base._exit_code(["pin-entries"]) == 2
    captured = capsys.readouterr()
    assert _REFUSAL in captured.err
    assert captured.out == ""
    assert opened == []
