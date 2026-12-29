"""End-to-end: ``ad-mcp repin-tools NAME`` lets ``serve-stdio`` admit a changed tool again.

serve-stdio and repin-tools run as subprocesses against the existing stdio stub
(tests/fixtures/stdio_upstream_stub.py, mode serve_tools). serve-stdio reads the pins once at
start, so it is restarted between steps. Hermetic: stdio pipes only, every path under tmp_path.
"""

import json
import subprocess
import sys

from test_e2e_serve_stdio_upstreams import (
    OUTPUT,
    SCHEMA,
    SRC,
    STDIO_STUB,
    TOKEN,
    TOKEN_ENV,
    _serve,
    _tool,
)

from ad_mcp import external_config, mcp_server

# SCHEMA with one added property: {"n": integer, "m": string}.
_CHANGED_SCHEMA = {
    "type": "object",
    "properties": {**SCHEMA["properties"], "m": {"type": "string"}},
}


def _stub_args(d):
    d.mkdir(parents=True)
    (d / "results.json").write_text(json.dumps({}), encoding="utf-8")
    args = ["-I", str(STDIO_STUB), str(d / "pid"), "serve_tools"]
    return args + [str(d / "tools.json"), str(d / "results.json"), str(d / "calls.log")]


def _config(tmp_path):
    alpha = tmp_path / "stubs" / "alpha"
    delta = tmp_path / "stubs" / "delta"
    alpha_args = _stub_args(alpha)
    delta_args = _stub_args(delta)
    (alpha / "tools.json").write_text(
        json.dumps({"fetch": _tool("synthetic stdio fetch")}), encoding="utf-8"
    )
    (delta / "tools.json").write_text(
        json.dumps({"probe": _tool("synthetic delta probe")}), encoding="utf-8"
    )
    servers = {
        "alpha": {
            "transport": "stdio",
            "command": sys.executable,
            "args": alpha_args,
            "tools": {"fetch": {"read_only": True}},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": TOKEN_ENV},
        },
        "delta": {"transport": "stdio", "command": sys.executable, "args": delta_args},
    }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    return path, delta / "tools.json"


async def _names(client):
    """The upstream tools listed, without the server's own kept-program lookup tools."""
    tools = (await client.list_tools()).tools
    return [t.name for t in tools if t.name not in mcp_server.KEPT_TOOLS]


async def _names_and_probe(client):
    names = await _names(client)
    result = await client.call_tool("delta__probe", {"n": 616161})
    return names, result


def test_named_repin_readmits_the_changed_tool_and_keeps_alpha(tmp_path):
    """Fails if, after a changed listing withholds delta__probe, repin-tools delta does not
    let the next serve-stdio start admit and forward it, or changes alpha's pins."""
    config, delta_tools = _config(tmp_path)
    pins = tmp_path / "pins.json"

    names, _err = _serve(tmp_path, _names, config)
    assert names == ["alpha__fetch", "delta__probe"]
    assert set(json.loads(pins.read_text())["upstreams"]) == {"alpha", "delta"}
    before = pins.read_bytes()

    probe = {**_tool("synthetic delta probe"), "inputSchema": _CHANGED_SCHEMA}
    assert probe["outputSchema"] == OUTPUT
    changed = {"probe": probe}
    delta_tools.write_text(json.dumps(changed), encoding="utf-8")
    names, _err = _serve(tmp_path, _names, config)
    assert names == ["alpha__fetch"]
    assert pins.read_bytes() == before

    env = {
        "PYTHONPATH": str(SRC),
        "HOME": str(tmp_path / "home"),
        TOKEN_ENV: TOKEN,
        "AD_MCP_TOOL_PIN_PATH": str(pins),
        external_config.CONFIG_ENV: str(config),
    }
    done = subprocess.run(
        [sys.executable, "-m", "ad_mcp.cli", "repin-tools", "delta"],
        env=env,
        cwd=tmp_path,
        timeout=60,
        check=False,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "upstream": "delta",
        "accepted": [{"tool": "probe", "reasons": ["input_schema_changed"]}],
    }

    (names, result), _err = _serve(tmp_path, _names_and_probe, config)
    assert names == ["alpha__fetch", "delta__probe"]
    assert not result.is_error
    assert result.structured_content == {"n": 616161}

    after = pins.read_bytes()
    assert json.loads(before)["upstreams"]["alpha"] == json.loads(after)["upstreams"]["alpha"]
    before_text, after_text = before.decode(), after.decode()
    assert before_text[: before_text.index('"delta"')] == after_text[: after_text.index('"delta"')]
