"""ad-mcp search-upstream-tools: one escaped JSON line over real stdio stubs, writing nothing.

Hermetic: stdio spawns only ``sys.executable`` on the one stdio stub; every path is under
tmp_path; invented tools only.
"""

import json
import sys
from pathlib import Path

import pytest

from ad_mcp import cli, external_config, list_upstream_tools, tool_pins

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_MARKER = "zqmarkerq7"
_HOSTILE_NAME = 'ledger\x1b[31m"}{\\\x01\n'
_HOSTILE_DESCRIPTION = (
    "ledger " + "".join(chr(c) for c in range(0x20)) + '\n\x1b[31m red "}{\\ ' + _MARKER
)


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch):
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


def _write_config(tmp_path: Path, upstreams: dict, missing: tuple[str, ...] = ()) -> Path:
    """Each upstream maps to its tools file content {tool: listed fields}; an upstream in
    ``missing`` names a script that does not exist."""
    servers = {}
    for name, tools in upstreams.items():
        d = tmp_path / "stubs" / name
        d.mkdir(parents=True)
        (d / "tools.json").write_text(json.dumps(tools))
        script = tmp_path / "absent" / "no_such_stub.py" if name in missing else STUB
        servers[name] = {
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-I", str(script), str(d / "pid"), "serve_tools", str(d / "tools.json")],
            "tools": {t: {"read_only": True} for t in tools},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": "SYN_LIST_TOKEN"},
        }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}))
    return path


def _configure(monkeypatch, path: Path) -> None:
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("SYN_LIST_TOKEN", "synthetic-token")


def _pin(pin_path: Path, name: str) -> None:
    spec = external_config.load_upstreams()[name]
    with list_upstream_tools.open_spec(spec) as session:
        listed = tuple(session.list_tools())
    tool_pins.write_pins(pin_path, name, tool_pins.pins_of(listed))


def _run(capsys, query: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = 0
    try:
        cli.main(["search-upstream-tools", query])
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    return code, out, err


def _tool(description: str) -> dict:
    return {"inputSchema": _SCHEMA, "description": description}


def test_hostile_text_stays_escaped_in_one_line(tmp_path, monkeypatch, capsys):
    tools = {
        "ledger_plain": _tool("plain ledger"),
        _HOSTILE_NAME: _tool(_HOSTILE_DESCRIPTION),
    }
    _configure(monkeypatch, _write_config(tmp_path, {"alpha": tools}))
    pin_path = tmp_path / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(pin_path))
    _pin(pin_path, "alpha")

    code, out, err = _run(capsys, "ledger")

    assert code == 0
    assert err == ""
    assert out.endswith("\n") and out.count("\n") == 1
    assert "\x1b" not in out
    assert not any(ord(c) < 0x20 for c in out[:-1])
    document = json.loads(out)
    assert isinstance(document, dict)
    assert set(document) == {"matches", "failures"}
    by_tool = {m["tool"]: m for m in document["matches"]}
    assert by_tool[_HOSTILE_NAME]["description"] == _HOSTILE_DESCRIPTION
    assert set(by_tool) == {"ledger_plain", _HOSTILE_NAME}
    assert document["failures"] == []


def test_empty_query_refused_before_any_upstream(tmp_path, monkeypatch, capsys):
    _configure(monkeypatch, _write_config(tmp_path, {"alpha": {"ledger_read": _tool("x")}}))

    code, out, err = _run(capsys, "")

    assert code == 2
    assert err == ""
    assert json.loads(out) == {"refusal": "upstream_search_query_empty"}
    assert not (tmp_path / "stubs" / "alpha" / "pid").exists()


def test_unreachable_upstream_reported_beside_good_matches(tmp_path, monkeypatch, capsys):
    path = _write_config(
        tmp_path,
        {"good": {"ledger_read": _tool("read the ledger")}, "lost": {"ledger_x": _tool("x")}},
        missing=("lost",),
    )
    _configure(monkeypatch, path)
    pin_path = tmp_path / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(pin_path))
    _pin(pin_path, "good")

    code, out, err = _run(capsys, "ledger")

    assert code == 1
    assert err == ""
    document = json.loads(out)
    assert len(document["failures"]) == 1
    failure = document["failures"][0]
    assert failure["upstream"] == "lost"
    assert failure["reason"] == "transport_failed"
    assert "kind" in failure
    assert [(m["upstream"], m["tool"]) for m in document["matches"]] == [("good", "ledger_read")]


def test_run_writes_no_pin(tmp_path, monkeypatch, capsys):
    tools = {"ledger_read": _tool("read the ledger"), "ledger_new": _tool("new ledger")}
    _configure(monkeypatch, _write_config(tmp_path, {"alpha": tools}))
    pin_path = tmp_path / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(pin_path))
    _pin(pin_path, "alpha")
    before = pin_path.read_bytes()

    code, _out, err = _run(capsys, "ledger")
    assert code == 0
    assert err == ""
    assert pin_path.read_bytes() == before

    missing = tmp_path / "absent-pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(missing))
    code, out, err = _run(capsys, "ledger")
    assert code == 0
    assert err == ""
    assert json.loads(out) == {"matches": [], "failures": []}
    assert not missing.exists()


def test_not_configured_refused(monkeypatch, capsys):
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)

    code, out, err = _run(capsys, "ledger")

    assert code == 2
    assert err == ""
    assert json.loads(out) == {"refusal": "not_configured"}
