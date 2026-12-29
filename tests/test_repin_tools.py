"""ad-mcp repin-tools: accept the external upstream's current tools, keep every other one.

Hermetic: HTTP goes through the in-process ASGI seam (``pin_entries._default_transport``),
stdio spawns only ``sys.executable`` on the one stdio stub, and every path is under tmp_path.
"""

import json
import sys
from pathlib import Path

import pytest
import test_run_operation as base
from mcp.types import ListToolsResult, Tool
from test_setup_doc import SETUP, _external_argv

from ad_mcp import cli, external_config, pin_entries, tool_pins, upstream_session
from ad_mcp.tool_pins import ChangeReason, PinChange

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
_TOOLS = {"lookup": True, "other": True}
_CHANGED = {
    **base._SCHEMAS,
    "other": {"type": "object", "properties": {"extra": {"type": "string"}}},
}


class _SchemaStub(base._Stub):
    """The base stub, listing each tool with the given input schema."""

    def __init__(self, schemas: dict[str, dict]) -> None:
        super().__init__()
        self.schemas = schemas

    async def _on_list_tools(self, ctx, params) -> ListToolsResult:
        tools = [Tool(name=n, input_schema=s) for n, s in self.schemas.items()]
        return ListToolsResult(next_cursor=None, tools=tools)


def _serve(transport: str, schemas: dict, d: Path, monkeypatch) -> None:
    d.mkdir()
    if transport == "streamable_http":
        base._configure(monkeypatch, d, _TOOLS, _SchemaStub(schemas))
        return
    (d / "schemas.json").write_text(json.dumps(schemas))
    args = ["-I", str(STUB), str(d / "pid"), "serve_schemas", str(d / "schemas.json")]
    server = {
        "transport": "stdio",
        "command": sys.executable,
        "args": args,
        "tools": {n: {"read_only": True} for n in _TOOLS},
        "error_marker": "SYNTHETIC_ERROR",
        "credential": {"env": base._SECRET_ENV},
    }
    config_path = d / "external-server.json"
    config_path.write_text(json.dumps({"servers": {"external": server}}))
    monkeypatch.setenv(base._SECRET_ENV, base._SECRET)
    monkeypatch.setenv(external_config.CONFIG_ENV, str(config_path))


def _listing_changes() -> tuple[PinChange, ...]:
    config = external_config.load()
    with upstream_session.open_upstream(
        config, transport_factory=pin_entries._default_transport
    ) as session:
        listed = {t.name: t for t in session.list_tools()}
    configured = [listed[d.name] for d in config.tools if d.name in listed]
    return tool_pins.check_listing(external_config.EXTERNAL_UPSTREAM_NAME, configured)


def _pin_path(tmp_path, monkeypatch) -> Path:
    out = tmp_path / "out"
    out.mkdir()
    path = out / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(path))
    return path


@pytest.mark.parametrize("transport", ["streamable_http", "stdio"])
def test_repin_accepts_the_change_and_the_next_listing_reports_none(
    transport, tmp_path, monkeypatch, capsys
):
    """Fails if repin-tools does not accept the change or the next listing still reports it."""
    path = _pin_path(tmp_path, monkeypatch)
    _serve(transport, base._SCHEMAS, tmp_path / "a", monkeypatch)
    assert _listing_changes() == ()
    assert path.exists()

    _serve(transport, _CHANGED, tmp_path / "b", monkeypatch)
    assert _listing_changes() == (PinChange("other", (ChangeReason.INPUT_SCHEMA_CHANGED,)),)

    capsys.readouterr()
    cli.main(["repin-tools"])
    assert json.loads(capsys.readouterr().out) == {
        "upstream": "external",
        "accepted": [{"tool": "other", "reasons": ["input_schema_changed"]}],
    }
    assert _listing_changes() == ()


def test_repin_leaves_other_upstreams_byte_identical(tmp_path, monkeypatch, capsys):
    """Fails if repin-tools changes any byte of another upstream's entries."""
    path = _pin_path(tmp_path, monkeypatch)
    pins = {
        "synthetic_tool": {
            "input_schema": "a" * 64,
            "output_schema": "b" * 64,
            "annotations": "c" * 64,
        }
    }
    tool_pins.write_pins(path, "aaa_upstream", pins)
    tool_pins.write_pins(path, "zeta_upstream", pins)
    _serve("streamable_http", base._SCHEMAS, tmp_path / "a", monkeypatch)
    assert _listing_changes() == ()
    before = path.read_text()

    _serve("streamable_http", _CHANGED, tmp_path / "b", monkeypatch)
    cli.main(["repin-tools"])
    after = path.read_text()

    assert before[: before.index('"external"')] == after[: after.index('"external"')]
    zeta = '"zeta_upstream"'
    assert before[before.index(zeta) :] == after[after.index(zeta) :]
    assert json.loads(after)["upstreams"]["external"] != json.loads(before)["upstreams"]["external"]


def test_repin_inside_repository_is_refused_and_writes_nothing(tmp_path, monkeypatch, capsys):
    """Fails if a pin path inside the repository is listed, written or not refused typed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(tool_pins, "_REPO_ROOT", repo)
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(repo / "pins.json"))

    def _refuse(*args, **kwargs):
        raise AssertionError("repin-tools listed the upstream despite the refusal")

    monkeypatch.setattr(upstream_session, "open_upstream", _refuse)
    with pytest.raises(SystemExit) as exc:
        cli.main(["repin-tools"])
    assert exc.value.code == 2
    err = capsys.readouterr().err.splitlines()
    assert "ad-mcp: repin-tools: tool_pin_refused: inside_repository" in err
    assert list(repo.iterdir()) == []

    with pytest.raises(tool_pins.PinStoreError) as refused:
        tool_pins.write_pins(repo / "pins.json", "external", {})
    assert refused.value.reason is tool_pins.PinRefusal.INSIDE_REPOSITORY
    assert list(repo.iterdir()) == []


def test_repin_without_pin_path_exits_2(monkeypatch, capsys):
    """Fails if repin-tools runs, or exits otherwise, with AD_MCP_TOOL_PIN_PATH unset."""
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)
    with pytest.raises(SystemExit) as exc:
        cli.main(["repin-tools"])
    assert exc.value.code == 2
    err = capsys.readouterr().err.splitlines()
    assert "ad-mcp: repin-tools: not_configured: AD_MCP_TOOL_PIN_PATH is not set" in err


def test_the_documented_repin_command_parses():
    """Fails if docs/SETUP.md's repin command does not parse or its section drops the setting."""
    assert cli._build_parser().parse_args(_external_argv(SETUP, "repin")).command == "repin-tools"
    section = SETUP.split("## External Streamable HTTP server", 1)[1].split("\n## ", 1)[0]
    assert "AD_MCP_TOOL_PIN_PATH" in section
    assert "`inside_repository`" in section
