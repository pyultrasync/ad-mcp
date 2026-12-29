"""The run-operation tool pin check: report only, stderr lines and the pin file."""

import socket
from typing import Any

import pytest
import test_run_operation as base
from mcp.types import ListToolsResult, Tool

from ad_mcp import cli, tool_pins

_TOOLS = {"lookup": True, "other": True}
_CHANGED = {
    **base._SCHEMAS,
    "other": {"type": "object", "properties": {"extra": {"type": "string"}}},
}
_CHANGED_LINE = "ad-mcp: run-operation: tool_pin_changed: other: input_schema_changed"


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


class _SchemaStub(base._Stub):
    """The base stub, listing each tool with the given input schema."""

    def __init__(self, schemas: dict[str, dict]) -> None:
        super().__init__()
        self.schemas = schemas

    async def _on_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        tools = [Tool(name=n, input_schema=s) for n, s in self.schemas.items()]
        return ListToolsResult(next_cursor=None, tools=tools)


def _run(tmp_path, monkeypatch, capsys, sub, stub):
    d = tmp_path / sub
    d.mkdir()
    base._configure(monkeypatch, d, _TOOLS, stub)
    op = base._write_op(d, code=base._LOOKUP_CODE)
    argv = base._argv(op, d / "r.jsonl", '--arg=key="k-1"')
    try:
        cli.main(argv)
        status = 0
    except SystemExit as exc:
        status = exc.code
    captured = capsys.readouterr()
    return status, captured.err


def _pin_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if "tool_pin" in line]


def test_pins_once_then_reports_each_change_without_updating(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    out.mkdir()
    path = out / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(path))

    status, err = _run(tmp_path, monkeypatch, capsys, "a", _SchemaStub(base._SCHEMAS))
    assert status == 0
    assert path.exists()
    assert "tool_pin_changed" not in err
    pinned = path.read_bytes()

    status, err = _run(tmp_path, monkeypatch, capsys, "b", _SchemaStub(_CHANGED))
    assert status == 0
    assert _pin_lines(err) == [_CHANGED_LINE]

    status, err = _run(tmp_path, monkeypatch, capsys, "c", _SchemaStub(_CHANGED))
    assert status == 0
    assert _pin_lines(err) == [_CHANGED_LINE]
    assert path.read_bytes() == pinned


def test_location_inside_the_repository_is_refused(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(tool_pins, "_REPO_ROOT", repo)
    path = repo / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(path))

    status, err = _run(tmp_path, monkeypatch, capsys, "a", _SchemaStub(base._SCHEMAS))
    assert status == 0
    assert "ad-mcp: run-operation: tool_pin_refused: inside_repository" in err.splitlines()
    assert not path.exists()


def test_unset_setting_prints_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)
    status, err = _run(tmp_path, monkeypatch, capsys, "a", _SchemaStub(base._SCHEMAS))
    assert status == 0
    assert "tool_pin" not in err


_DISCOVERED_LINE = (
    "ad-mcp: run-operation: discovered_tool_refused: other: discovered_pin_mismatch"
)


def _discovered_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if "discovered_tool_refused" in line]


def test_discovered_admission_reports_each_refused_tool(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(out / "pins.json"))

    status, err = _run(tmp_path, monkeypatch, capsys, "a", _SchemaStub(base._SCHEMAS))
    assert status == 0
    assert _discovered_lines(err) == []

    status, err = _run(tmp_path, monkeypatch, capsys, "b", _SchemaStub(_CHANGED))
    assert status == 0
    assert _discovered_lines(err) == [_DISCOVERED_LINE]


def test_discovered_admission_silent_without_pin_path(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)
    status, err = _run(tmp_path, monkeypatch, capsys, "a", _SchemaStub(base._SCHEMAS))
    assert status == 0
    assert "discovered_tool_refused" not in err


_LOOKUP_CHANGED = {
    **base._SCHEMAS,
    "lookup": {
        "type": "object",
        "properties": {"key": {"type": "string"}, "extra": {"type": "string"}},
    },
}


def _operation_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if "operation_tool_refused" in line]


def test_operation_tool_admission_reports_refused_dependency(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(out / "pins.json"))

    status, err = _run(tmp_path, monkeypatch, capsys, "a", _SchemaStub(base._SCHEMAS))
    assert status == 0
    assert _operation_lines(err) == []

    # The changed schema also ends this run contract_invalid; only the report is asserted.
    _, err = _run(tmp_path, monkeypatch, capsys, "b", _SchemaStub(_LOOKUP_CHANGED))
    assert _operation_lines(err) == [
        "ad-mcp: run-operation: operation_tool_refused: lookup: discovered_pin_mismatch"
    ]


def test_operation_tool_admission_silent_without_pin_path(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)
    status, err = _run(tmp_path, monkeypatch, capsys, "a", _SchemaStub(base._SCHEMAS))
    assert status == 0
    assert "operation_tool_refused" not in err


def test_operation_tool_admission_leaves_malformed_dependencies_to_the_contract(
    tmp_path, monkeypatch, capsys
):
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(out / "pins.json"))
    d = tmp_path / "a"
    d.mkdir()
    base._configure(monkeypatch, d, _TOOLS, _SchemaStub(base._SCHEMAS))
    op = base._write_op(d, dependencies=5)

    with pytest.raises(SystemExit) as caught:
        cli.main(base._argv(op, d / "r.jsonl", '--arg=key="k-1"'))
    assert caught.value.code == 2
    assert "operation_tool_refused" not in capsys.readouterr().err
