"""Hermetic: in-process ASGI stub, no socket, no subprocess, synthetic values only."""

import copy
import errno
import hashlib
import json
import socket
import subprocess
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.server import Server
from mcp.types import ListToolsResult, Tool

from ad_mcp import cli, http_transport, pin_entries, settings, tool_listing_record
from ad_mcp.external_config import CONFIG_ENV

ROOT = Path(__file__).resolve().parents[1]
_KEY = "AD_MCP_TOOL_LISTING_RECORD_PATH"
_SECRET = "planted-credential-listing-4e7a"
# The host:port form is required by the SDK's localhost DNS-rebinding check.
_URL = "http://127.0.0.1:8000/mcp"
_ENTRY_KEYS = {
    "name",
    "server",
    "input_schema",
    "output_schema",
    "description_sha256",
    "first_seen",
    "last_seen",
    "changes",
}
_LOOKUP_IN = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}
_LOOKUP_OUT = {"type": "object", "properties": {"value": {"type": "string"}}}
_LOOKUP_DESC = "Look up one synthetic key."


def _tools() -> list[Tool]:
    return [
        Tool(
            name="lookup",
            input_schema=_LOOKUP_IN,
            output_schema=_LOOKUP_OUT,
            description=_LOOKUP_DESC,
        ),
        Tool(name="extra", input_schema={"type": "object", "properties": {}}),
    ]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Stub:
    """A real SDK server behind ASGI that only lists ``self.tools``."""

    def __init__(self, tools: list[Tool]) -> None:
        self.tools = tools

    async def _on_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        return ListToolsResult(tools=list(self.tools), next_cursor=None)

    async def asgi(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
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
def _hermetic(monkeypatch):
    attempts: list[str] = []

    def _refuse(name: str):
        def refuse(*args: Any, **kwargs: Any) -> None:
            attempts.append(name)
            raise AssertionError(f"hermetic test attempted {name}")

        return refuse

    monkeypatch.setattr(socket.socket, "connect", _refuse("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _refuse("socket.create_connection"))
    monkeypatch.setattr(subprocess, "Popen", _refuse("subprocess.Popen"))
    monkeypatch.delenv(_KEY, raising=False)
    ticks = iter(f"t{n}" for n in range(1, 1000))
    monkeypatch.setattr(tool_listing_record, "_now", lambda: next(ticks))
    yield
    assert attempts == []


def _configure(monkeypatch, tmp_path: Path, tools: dict[str, bool], stub: _Stub) -> _Stub:
    monkeypatch.setenv("SYN_LISTING_TOKEN", _SECRET)
    config = {
        "endpoint": _URL,
        "tools": {name: {"read_only": read_only} for name, read_only in tools.items()},
        "error_marker": "SYNTHETIC_ERROR",
        "credential": {"env": "SYN_LISTING_TOKEN"},
    }
    config_path = tmp_path / "external-server.json"
    config_path.write_text(json.dumps(config))
    monkeypatch.setenv(CONFIG_ENV, str(config_path))
    monkeypatch.setattr(
        pin_entries, "_default_transport", lambda: httpx2.ASGITransport(app=stub.asgi)
    )
    return stub


def _run(capsys) -> tuple[int, str, str]:
    try:
        cli.main(["pin-entries"])
        code = 0
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _failures(err: str) -> list[str]:
    return [line for line in err.splitlines() if "tool_listing_record_failed" in line]


def _entries(location: Path) -> dict[str, dict[str, Any]]:
    return json.loads(location.read_text())["servers"][_URL]


@pytest.mark.parametrize("value", [None, "  "])
def test_unset_or_blank_writes_nothing(monkeypatch, tmp_path, capsys, value):
    """Fails if an unset or blank setting writes any record."""
    _configure(monkeypatch, tmp_path, {"lookup": True}, _Stub(_tools()))
    if value is not None:
        monkeypatch.setenv(_KEY, value)
    code, _, err = _run(capsys)
    assert code == 0
    assert _failures(err) == []
    assert not (tmp_path / "tools.json").exists()


def test_first_listing_writes_one_entry_per_listed_tool(monkeypatch, tmp_path, capsys):
    """Fails if a listed tool, configured or not, lacks its full first-seen entry."""
    _configure(monkeypatch, tmp_path, {"lookup": True}, _Stub(_tools()))
    location = tmp_path / "tools.json"
    monkeypatch.setenv(_KEY, str(location))
    _run(capsys)
    entries = _entries(location)
    assert set(entries) == {"lookup", "extra"}
    for name, entry in entries.items():
        assert set(entry) == _ENTRY_KEYS
        assert entry["name"] == name
        assert entry["server"] == _URL
        assert entry["first_seen"] == entry["last_seen"] == "t1"
        assert entry["changes"] == []
    assert entries["lookup"]["input_schema"] == _LOOKUP_IN
    assert entries["lookup"]["output_schema"] == _LOOKUP_OUT
    assert entries["lookup"]["description_sha256"] == _sha(_LOOKUP_DESC)
    assert entries["extra"]["description_sha256"] is None
    assert _SECRET not in location.read_text()


def test_unchanged_listing_updates_only_last_seen(monkeypatch, tmp_path, capsys):
    """Fails if a re-ordered but equal listing records a change or keeps last_seen."""
    stub = _configure(monkeypatch, tmp_path, {"lookup": True}, _Stub(_tools()))
    location = tmp_path / "tools.json"
    monkeypatch.setenv(_KEY, str(location))
    _run(capsys)
    reordered = dict(reversed(list(_LOOKUP_IN.items())))
    stub.tools = [
        Tool(
            name="lookup",
            input_schema=reordered,
            output_schema=_LOOKUP_OUT,
            description=_LOOKUP_DESC,
        ),
        stub.tools[1],
    ]
    _run(capsys)
    for entry in _entries(location).values():
        assert entry["first_seen"] == "t1"
        assert entry["last_seen"] == "t2"
        assert entry["changes"] == []


@pytest.mark.parametrize("field", ["input_schema", "output_schema", "description"])
def test_each_change_appends_one_entry(monkeypatch, tmp_path, capsys, field):
    """Fails if one changed field does not append exactly one change naming its old value."""
    stub = _configure(monkeypatch, tmp_path, {"lookup": True}, _Stub(_tools()))
    location = tmp_path / "tools.json"
    monkeypatch.setenv(_KEY, str(location))
    _run(capsys)
    changed = {
        "input_schema": _LOOKUP_IN,
        "output_schema": _LOOKUP_OUT,
        "description": _LOOKUP_DESC,
    }
    old = {
        "input_schema": _LOOKUP_IN,
        "output_schema": _LOOKUP_OUT,
        "description_sha256": _sha(_LOOKUP_DESC),
    }
    if field == "description":
        changed["description"] = "Look up one synthetic key, revised."
        tracked = "description_sha256"
    else:
        changed[field] = {"type": "object", "properties": {"other": {"type": "integer"}}}
        tracked = field
    stub.tools = [Tool(name="lookup", **changed), stub.tools[1]]
    _run(capsys)
    entries = _entries(location)
    assert entries["lookup"]["changes"] == [
        {"seen": "t2", "fields": [tracked], "before": {tracked: old[tracked]}}
    ]
    assert entries["lookup"]["last_seen"] == "t2"
    assert entries["extra"]["changes"] == []


def test_absent_output_schema_recorded_as_null(monkeypatch, tmp_path, capsys):
    """Fails if a tool publishing no output schema is not recorded with null."""
    _configure(monkeypatch, tmp_path, {"extra": True}, _Stub(_tools()))
    location = tmp_path / "tools.json"
    monkeypatch.setenv(_KEY, str(location))
    _run(capsys)
    raw = json.loads(location.read_text())["servers"][_URL]["extra"]
    assert "output_schema" in raw
    assert raw["output_schema"] is None


def test_pin_entries_output_and_exit_identical_off_on_unwritable_inside_repo(
    monkeypatch, tmp_path, capsys
):
    """Fails if the record changes pin-entries' stdout or exit, or a failure is not one line."""
    _configure(monkeypatch, tmp_path, {"lookup": True, "absent": True}, _Stub(_tools()))
    (tmp_path / "f").write_text("x")
    inside = ROOT / "tool-listing-probe.json"
    locations = {
        "off": None,
        "on": tmp_path / "tools.json",
        "unwritable": tmp_path / "f" / "tools.json",
        "inside": inside,
    }
    results = {}
    for mode, location in locations.items():
        if location is None:
            monkeypatch.delenv(_KEY, raising=False)
        else:
            monkeypatch.setenv(_KEY, str(location))
        results[mode] = _run(capsys)
    assert results["off"][0] == 1
    for mode in locations:
        assert results[mode][:2] == results["off"][:2]
    assert _failures(results["off"][2]) == []
    assert _failures(results["on"][2]) == []
    assert _failures(results["unwritable"][2]) == [
        "ad-mcp: tool_listing_record_failed: write_failed: NotADirectoryError"
    ]
    assert _failures(results["inside"][2]) == [
        "ad-mcp: tool_listing_record_failed: inside_repository"
    ]
    assert not inside.exists()
    assert (tmp_path / "tools.json").exists()


def test_record_persists_across_runs(monkeypatch, tmp_path, capsys):
    """Fails if a second run does not extend the record the first run wrote."""
    _configure(monkeypatch, tmp_path, {"lookup": True}, _Stub(_tools()))
    location = tmp_path / "tools.json"
    monkeypatch.setenv(_KEY, str(location))
    _run(capsys)
    _run(capsys)
    lookup = json.loads(location.read_text())["servers"][_URL]["lookup"]
    assert lookup["first_seen"] == "t1"
    assert lookup["last_seen"] == "t2"


def test_malformed_existing_record_is_kept_and_reported(monkeypatch, tmp_path, capsys):
    """Fails if a malformed record is overwritten or not reported in one line."""
    _configure(monkeypatch, tmp_path, {"lookup": True}, _Stub(_tools()))
    location = tmp_path / "tools.json"
    original = b'{"format_version": 1, "servers": []}\n'
    location.write_bytes(original)
    monkeypatch.setenv(_KEY, str(location))
    code, _, err = _run(capsys)
    assert code == 0
    assert _failures(err) == ["ad-mcp: tool_listing_record_failed: malformed"]
    assert location.read_bytes() == original



def _loop(tmp_path: Path) -> dict[str, Path]:
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    return {"path": tmp_path / "a", "parent": tmp_path / "a" / "tools.json"}


@pytest.mark.parametrize("where", ["path", "parent"])
def test_pin_entries_identical_off_and_on_a_symlink_loop(monkeypatch, tmp_path, capsys, where):
    """Fails if a symlink loop at the record changes pin-entries or is not one fixed line."""
    _configure(monkeypatch, tmp_path, {"lookup": True, "absent": True}, _Stub(_tools()))
    location = _loop(tmp_path)[where]
    monkeypatch.delenv(_KEY, raising=False)
    off = _run(capsys)
    monkeypatch.setenv(_KEY, str(location))
    loop = _run(capsys)
    assert loop[:2] == off[:2]
    assert _failures(off[2]) == []
    assert _failures(loop[2]) == ["ad-mcp: tool_listing_record_failed: symlink_loop"]
    assert "Traceback" not in loop[2]
    assert str(location) not in loop[2]
    assert str(tmp_path) not in loop[2]
    rest = [line for line in loop[2].splitlines() if "tool_listing_record_failed" not in line]
    assert rest == off[2].splitlines()


def test_record_failure_leaves_listing_unchanged(tmp_path):
    """Fails if a symlink loop at the record raises or changes the listing."""
    schema = {"type": "object", "properties": {}}
    listed = (
        http_transport.ListedTool("lookup", schema, http_transport.input_schema_sha256(schema)),
    )
    before = copy.deepcopy(listed)
    for location in _loop(tmp_path).values():
        assert tool_listing_record.observe(_URL, listed, env={_KEY: str(location)}) is None
        assert listed == before


def test_eloop_from_the_write_maps_to_symlink_loop(monkeypatch, tmp_path, capsys):
    """Fails if ELOOP from the write step is not reported as symlink_loop."""

    def _raise(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.ELOOP, "x")

    monkeypatch.setattr(tool_listing_record.store, "_replace_atomically", _raise)
    tool_listing_record.observe(_URL, (), env={_KEY: str(tmp_path / "tools.json")})
    assert _failures(capsys.readouterr().err) == [
        "ad-mcp: tool_listing_record_failed: symlink_loop"
    ]

def test_server_identity_drops_userinfo_query_fragment(tmp_path):
    """Fails if userinfo, query or fragment of the endpoint reach the record."""
    location = tmp_path / "tools.json"
    schema = {"type": "object", "properties": {}}
    listed = (
        http_transport.ListedTool("lookup", schema, http_transport.input_schema_sha256(schema)),
    )
    tool_listing_record.observe(
        "https://u:p@example.test/mcp?k=v#f", listed, env={_KEY: str(location)}
    )
    document = json.loads(location.read_text())
    assert list(document["servers"]) == ["https://example.test/mcp"]
    assert document["servers"]["https://example.test/mcp"]["lookup"]["server"] == (
        "https://example.test/mcp"
    )


def test_setting_is_off_unless_a_path():
    """Fails if an unset or blank setting is not off, or a path is not kept."""
    assert settings.load_settings({}).tool_listing_record_path == ""
    assert settings.load_settings({_KEY: " "}).tool_listing_record_path == ""
    assert settings.load_settings({_KEY: "/x"}).tool_listing_record_path == "/x"
