"""Hermetic: in-process ASGI stub, no socket, no subprocess, synthetic values only."""

import copy
import json
import socket
import subprocess
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.server import Server
from mcp.types import ListToolsResult, Tool, ToolAnnotations

from ad_mcp import cli, contract, external_admission, http_transport, pin_entries, synthetic_tools
from ad_mcp.catalog import CatalogEntry
from ad_mcp.external_config import CONFIG_ENV

_DOCS_SECRET = "planted-credential-docs-5e17"
_LEGACY_SECRET = "planted-credential-pin-91c2"
# The host:port form is required by the SDK's localhost DNS-rebinding check.
_URL = "http://127.0.0.1:8000/mcp"
_EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)

_BASE_SCHEMAS = {
    "lookup": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
    "update": {
        "type": "object",
        "properties": {"key": {"type": "string"}, "value": {"type": "integer"}},
        "required": ["key", "value"],
    },
    "hinted": {"type": "object", "properties": {}},
}

_LEGACY_OUT = (
    '{"dependencies": [{"effect_class": "read_only", "schema_sha256": '
    '"cce40a5758094128a390e41ce319d5214578e04ec7004fbb22a653bb5245af82", '
    '"tool": "external/lookup"}, {"effect_class": "external_effect", "schema_sha256": '
    '"efe8fd6bc7ad2f36e38a352647bff6f081c243c07b37b34d5850d3c204cde47c", '
    '"tool": "external/update"}], "server": "external", "unlisted": []}\n'
)


class _Stub:
    """A real SDK server behind ASGI listing its per-instance schemas."""

    def __init__(
        self, schemas: dict[str, dict] | None = None, annotated: set[str] | None = None
    ) -> None:
        self.schemas: dict[str, dict] = copy.deepcopy(_BASE_SCHEMAS) if schemas is None else schemas
        self.annotated: set[str] = set() if annotated is None else annotated
        self.seen: list[dict[str, str]] = []

    async def _on_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        tools = [
            Tool(
                name=name,
                input_schema=schema,
                annotations=(
                    ToolAnnotations(read_only_hint=True) if name in self.annotated else None
                ),
            )
            for name, schema in self.schemas.items()
        ]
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


def _docs_entry(extra_tools: dict[str, dict] | None = None) -> dict[str, Any]:
    tools = {"lookup": {"read_only": True}, "update": {"read_only": False}}
    tools.update(extra_tools or {})
    return {
        "transport": "streamable_http",
        "url": _URL,
        "credential": {"env": "SYN_DOCS_TOKEN"},
        "tools": tools,
    }


def _write_config(monkeypatch, tmp_path: Path, config: dict[str, Any]) -> None:
    config_path = tmp_path / "upstreams.json"
    config_path.write_text(json.dumps(config))
    monkeypatch.setenv(CONFIG_ENV, str(config_path))


def _use_stub(monkeypatch, stub: _Stub) -> _Stub:
    monkeypatch.setattr(
        pin_entries, "_default_transport", lambda: httpx2.ASGITransport(app=stub.asgi)
    )
    return stub


def _configure(
    monkeypatch,
    tmp_path: Path,
    *,
    stub: _Stub | None = None,
    servers: dict[str, Any] | None = None,
) -> _Stub:
    monkeypatch.setenv("SYN_DOCS_TOKEN", _DOCS_SECRET)
    _write_config(
        monkeypatch,
        tmp_path,
        {"servers": servers if servers is not None else {"docs": _docs_entry()}},
    )
    return _use_stub(monkeypatch, stub if stub is not None else _Stub())


def _spy_open_session(monkeypatch) -> list[str]:
    urls: list[str] = []
    original = http_transport.open_session

    def spy(url: str, *args: Any, **kwargs: Any) -> Any:
        urls.append(url)
        return original(url, *args, **kwargs)

    monkeypatch.setattr(http_transport, "open_session", spy)
    return urls


def _named_report(capsys, name: str = "docs") -> dict[str, Any]:
    cli.main(["pin-entries", name])
    return json.loads(capsys.readouterr().out)


def _by_tool(report: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {entry["tool"]: entry for entry in report["dependencies"]}


def test_named_entries_accepted_by_contract(monkeypatch, tmp_path, capsys):
    """Fails if a named upstream's entries are misnamed, misordered, mishashed or invalid."""
    stub = _configure(monkeypatch, tmp_path)
    report = _named_report(capsys)
    assert report["server"] == "docs"
    assert [entry["tool"] for entry in report["dependencies"]] == [
        "docs/hinted",
        "docs/lookup",
        "docs/update",
    ]
    assert report["unlisted"] == []
    entries = _by_tool(report)
    for name, schema in stub.schemas.items():
        digest = entries[f"docs/{name}"]["schema_sha256"]
        assert digest == external_admission.listed_schema_sha256(schema)
        assert digest == synthetic_tools.schema_sha256(
            {"inputSchema": schema, "outputSchema": None}
        )
    for entry in report["dependencies"]:
        operation = json.loads(_EXAMPLE.read_text())
        operation["dependencies"] = [entry]
        operation["effect_class"] = entry["effect_class"]
        contract.validate(operation, {entry["tool"]: CatalogEntry(**entry)})


def test_changed_schema_changes_only_that_hash(monkeypatch, tmp_path, capsys):
    """Fails if changing one tool's schema does not change exactly that tool's hash."""
    stub = _configure(monkeypatch, tmp_path)
    before = _by_tool(_named_report(capsys))
    stub.schemas["update"]["properties"]["note"] = {"type": "string"}
    after = _by_tool(_named_report(capsys))
    assert set(before) == set(after)
    changed = {
        tool for tool in before if before[tool]["schema_sha256"] != after[tool]["schema_sha256"]
    }
    assert changed == {"docs/update"}


def test_annotation_never_makes_read_only(monkeypatch, tmp_path, capsys):
    """Fails if a tool's own readOnlyHint annotation makes its entry read_only."""
    _configure(monkeypatch, tmp_path, stub=_Stub(annotated={"update", "hinted"}))
    entries = _by_tool(_named_report(capsys))
    assert entries["docs/lookup"]["effect_class"] == "read_only"
    assert entries["docs/update"]["effect_class"] == "external_effect"
    assert entries["docs/hinted"]["effect_class"] == "external_effect"


def test_only_named_upstream_opened_and_credential_read(monkeypatch, tmp_path, capsys):
    """Fails if pin-entries NAME opens or reads the credential of any other upstream."""
    monkeypatch.delenv("SYN_OTHER_TOKEN", raising=False)
    servers = {
        "docs": _docs_entry(),
        "other": {
            "transport": "streamable_http",
            "url": "http://127.0.0.1:8001/mcp",
            "credential": {"env": "SYN_OTHER_TOKEN"},
        },
        "third": {"transport": "stdio", "command": "/nonexistent/synthetic-upstream"},
    }
    stub = _configure(monkeypatch, tmp_path, servers=servers)
    urls = _spy_open_session(monkeypatch)
    cli.main(["pin-entries", "docs"])
    captured = capsys.readouterr()
    assert json.loads(captured.out)["server"] == "docs"
    assert urls == [_URL]
    assert stub.seen
    assert all(headers.get("authorization") == f"Bearer {_DOCS_SECRET}" for headers in stub.seen)


def test_legacy_output_and_refusal_byte_exact(monkeypatch, tmp_path, capsys):
    """Fails if pin-entries with no name changes its output or its servers-only refusal."""
    monkeypatch.setenv("SYN_PIN_TOKEN", _LEGACY_SECRET)
    _write_config(
        monkeypatch,
        tmp_path,
        {
            "endpoint": _URL,
            "tools": {"lookup": {"read_only": True}, "update": {"read_only": False}},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": "SYN_PIN_TOKEN"},
        },
    )
    _use_stub(monkeypatch, _Stub())
    cli.main(["pin-entries"])
    captured = capsys.readouterr()
    assert captured.out == _LEGACY_OUT
    assert captured.err == ""

    _write_config(
        monkeypatch,
        tmp_path,
        {"servers": {"docs": {"transport": "streamable_http", "url": _URL}}},
    )
    with pytest.raises(SystemExit) as caught:
        cli.main(["pin-entries"])
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        captured.err == "ad-mcp: pin-entries: invalid_config: missing_external_server: external\n"
    )


def test_unknown_upstream_refused_typed(monkeypatch, tmp_path, capsys):
    """Fails if an unknown upstream name is not refused, typed, before anything opens."""
    _configure(monkeypatch, tmp_path)
    urls = _spy_open_session(monkeypatch)
    with pytest.raises(SystemExit) as caught:
        cli.main(["pin-entries", "nosuch"])
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "ad-mcp: pin-entries: unknown_upstream\n"
    assert urls == []


def test_unlisted_configured_tool_exits_one(monkeypatch, tmp_path, capsys):
    """Fails if a configured tool the named upstream does not list is not reported, exit 1."""
    servers = {"docs": _docs_entry({"absent": {"read_only": True}})}
    _configure(monkeypatch, tmp_path, servers=servers)
    with pytest.raises(SystemExit) as caught:
        cli.main(["pin-entries", "docs"])
    assert caught.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["unlisted"] == [{"tool": "docs/absent", "reason": "tool_not_listed"}]


def test_named_without_config_typed(monkeypatch, capsys):
    """Fails if pin-entries NAME without a config does anything but exit 2 not_configured."""
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    with pytest.raises(SystemExit) as caught:
        cli.main(["pin-entries", "docs"])
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert "not_configured" in captured.err
    assert captured.out == ""
