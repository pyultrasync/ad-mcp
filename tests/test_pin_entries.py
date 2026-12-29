"""Hermetic: in-process ASGI stub, no socket, no subprocess, synthetic values only."""

import json
import socket
import subprocess
import traceback
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.server import Server
from mcp.types import ListToolsResult, Tool

from ad_mcp import cli, contract, http_transport, pin_entries, synthetic_tools
from ad_mcp.catalog import CatalogEntry
from ad_mcp.external_config import CONFIG_ENV

_SECRET = "planted-credential-pin-91c2"
# The host:port form is required by the SDK's localhost DNS-rebinding check.
_URL = "http://127.0.0.1:8000/mcp"
_EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)

_SCHEMAS = {
    "lookup": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
    "update": {
        "type": "object",
        "properties": {"key": {"type": "string"}, "value": {"type": "integer"}},
        "required": ["key", "value"],
    },
    "extra": {"type": "object", "properties": {}},
}


class _Stub:
    """A real SDK server behind ASGI listing ``lookup``, ``update`` and ``extra``."""

    def __init__(self, fail_all: bool = False) -> None:
        self.fail_all = fail_all
        self.seen: list[dict[str, str]] = []

    async def _on_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        tools = [Tool(name=name, input_schema=schema) for name, schema in _SCHEMAS.items()]
        return ListToolsResult(tools=tools, next_cursor=None)

    async def asgi(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        self.seen.append({k.decode().lower(): v.decode() for k, v in scope["headers"]})
        if self.fail_all:
            await send({"type": "http.response.start", "status": 500, "headers": []})
            await send({"type": "http.response.body", "body": b"stub failure"})
            return
        replayed = False

        async def receive2() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        server = Server("stub", on_list_tools=self._on_list_tools)
        app = server.streamable_http_app(json_response=True, stateless_http=True)
        async with server.session_manager.run():
            await app(scope, receive2, send)


@pytest.fixture(autouse=True)
def _no_socket_no_subprocess(monkeypatch):
    attempts: list[str] = []

    def _refuse(name: str):
        def refuse(*args: Any, **kwargs: Any) -> None:
            attempts.append(name)
            raise AssertionError(f"hermetic test attempted {name}")

        return refuse

    monkeypatch.setattr(socket.socket, "connect", _refuse("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _refuse("socket.create_connection"))
    monkeypatch.setattr(subprocess, "Popen", _refuse("subprocess.Popen"))
    yield
    assert attempts == []


def _configure(
    monkeypatch,
    tmp_path: Path,
    tools: dict[str, bool],
    credential_kind: str = "env",
    *,
    stub: _Stub | None = None,
    error_marker: str = "SYNTHETIC_ERROR",
) -> _Stub:
    stub = stub if stub is not None else _Stub()
    if credential_kind == "env":
        monkeypatch.setenv("SYN_PIN_TOKEN", _SECRET)
        credential = {"env": "SYN_PIN_TOKEN"}
    else:
        cred_path = tmp_path / "cred.txt"
        cred_path.write_text(_SECRET)
        credential = {"file": str(cred_path)}
    config = {
        "endpoint": _URL,
        "tools": {name: {"read_only": read_only} for name, read_only in tools.items()},
        "error_marker": error_marker,
        "credential": credential,
    }
    config_path = tmp_path / "external-server.json"
    config_path.write_text(json.dumps(config))
    monkeypatch.setenv(CONFIG_ENV, str(config_path))
    monkeypatch.setattr(
        pin_entries, "_default_transport", lambda: httpx2.ASGITransport(app=stub.asgi)
    )
    return stub


def _report(capsys) -> dict[str, Any]:
    cli.main(["pin-entries"])
    return json.loads(capsys.readouterr().out)


def _by_tool(report: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {entry["tool"]: entry for entry in report["dependencies"]}


def test_no_config_exits_typed(monkeypatch, capsys):
    """Fails if pin-entries without a config does anything but exit 2 with not_configured."""
    monkeypatch.delenv(CONFIG_ENV, raising=False)

    def _raiser() -> None:
        raise AssertionError("transport built without a config")

    monkeypatch.setattr(pin_entries, "_default_transport", _raiser)
    with pytest.raises(SystemExit) as caught:
        cli.main(["pin-entries"])
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert "not_configured" in captured.err
    assert CONFIG_ENV in captured.err
    assert captured.out == ""


def test_schema_hash_is_contract_rule_with_absent_output_schema(monkeypatch, tmp_path, capsys):
    """Fails if the pinned hash is not the contract's rule with the output schema absent."""
    _configure(monkeypatch, tmp_path, {"lookup": True, "update": False})
    entries = _by_tool(_report(capsys))
    assert set(entries) == {"external/lookup", "external/update"}
    for name in ("lookup", "update"):
        schema = _SCHEMAS[name]
        digest = entries[f"external/{name}"]["schema_sha256"]
        assert digest == synthetic_tools.schema_sha256(
            {"inputSchema": schema, "outputSchema": None}
        )
        assert digest != http_transport.input_schema_sha256(schema)


def test_reserved_server_name_distinct_and_identifier_accepted(monkeypatch, tmp_path, capsys):
    """Fails if the server name collides or contract.validate rejects a printed entry."""
    assert pin_entries.EXTERNAL_SERVER_NAME != synthetic_tools.SERVER_NAME
    assert "/" not in pin_entries.EXTERNAL_SERVER_NAME
    _configure(monkeypatch, tmp_path, {"lookup": True, "update": False})
    entries = _by_tool(_report(capsys))
    assert {entry["effect_class"] for entry in entries.values()} == {
        "read_only",
        "external_effect",
    }
    for bare in ("lookup", "update"):
        entry = entries[f"external/{bare}"]
        assert entry["tool"].split("/", 1) == [pin_entries.EXTERNAL_SERVER_NAME, bare]
        operation = json.loads(_EXAMPLE.read_text())
        operation["dependencies"] = [entry]
        operation["effect_class"] = entry["effect_class"]
        contract.validate(operation, {entry["tool"]: CatalogEntry(**entry)})


def test_effect_class_follows_read_only_declaration(monkeypatch, tmp_path, capsys):
    """Fails if the effect class does not follow the config's read_only declaration."""
    _configure(monkeypatch, tmp_path, {"lookup": True, "update": False})
    entries = _by_tool(_report(capsys))
    assert entries["external/lookup"]["effect_class"] == "read_only"
    assert entries["external/update"]["effect_class"] == "external_effect"


def test_unlisted_configured_tool_reported_typed(monkeypatch, tmp_path, capsys):
    """Fails if a configured tool the server does not list is not reported with its reason."""
    _configure(monkeypatch, tmp_path, {"lookup": True, "absent": True})
    with pytest.raises(SystemExit) as caught:
        cli.main(["pin-entries"])
    assert caught.value.code == 1
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report["unlisted"] == [{"tool": "external/absent", "reason": "tool_not_listed"}]
    assert [entry["tool"] for entry in report["dependencies"]] == ["external/lookup"]
    assert "extra" not in out


def test_all_listed_returns_normally(monkeypatch, tmp_path, capsys):
    """Fails if pin-entries exits non-zero when every configured tool is listed."""
    _configure(monkeypatch, tmp_path, {"lookup": True, "update": False})
    report = _report(capsys)
    assert report["unlisted"] == []
    assert report["server"] == "external"


@pytest.mark.parametrize("credential_kind", ["env", "file"])
def test_credential_never_in_output(monkeypatch, tmp_path, capsys, credential_kind):
    """Fails if the credential is not sent as the bearer token or appears in the output."""
    stub = _configure(monkeypatch, tmp_path, {"lookup": True}, credential_kind)
    cli.main(["pin-entries"])
    captured = capsys.readouterr()
    assert stub.seen
    assert all(headers.get("authorization") == f"Bearer {_SECRET}" for headers in stub.seen)
    assert _SECRET not in captured.out
    assert _SECRET not in captured.err


@pytest.mark.parametrize("credential_kind", ["env", "file"])
def test_credential_never_in_transport_failure(monkeypatch, tmp_path, capsys, credential_kind):
    """Fails if a transport failure is not typed or leaks the credential."""
    stub = _Stub(fail_all=True)
    _configure(monkeypatch, tmp_path, {"lookup": True}, credential_kind, stub=stub)
    with pytest.raises(SystemExit) as caught:
        cli.main(["pin-entries"])
    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert "transport_failed" in captured.err
    assert _SECRET not in captured.out
    assert _SECRET not in captured.err
    assert _SECRET not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("credential_kind", ["env", "file"])
def test_credential_never_in_config_error(monkeypatch, tmp_path, capsys, credential_kind):
    """Fails if an invalid config is not typed or leaks the credential."""
    _configure(monkeypatch, tmp_path, {"lookup": True}, credential_kind, error_marker="")
    with pytest.raises(SystemExit) as caught:
        cli.main(["pin-entries"])
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert "invalid_config" in captured.err
    assert _SECRET not in captured.out
    assert _SECRET not in captured.err
    assert _SECRET not in "".join(traceback.format_exception(caught.value))


def test_default_transport_is_real_http():
    """Fails if the default transport is not a real HTTP transport."""
    assert isinstance(pin_entries._default_transport(), httpx2.AsyncHTTPTransport)
