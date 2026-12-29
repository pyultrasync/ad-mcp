"""The parsed JSON text result a program receives (``gateway.program_result``).

Fails if a program does not find the parsed value of a lone JSON text item in
``structuredContent``, if any other result changes, or if a direct tool call's result changes.
Hermetic: stdio pipes to the existing stub only, every path under tmp_path, synthetic data only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import test_mcp_server_upstream_tools as served
from mcp_types import SERVER_INFO_META_KEY
from test_e2e_serve_stdio_upstreams import _tool
from test_kept_programs import _invoke, _run
from test_rerun_kept_program import _kept, _rerun
from test_run_attended_code import _DECLARED
from test_run_operation_named_upstreams import _repin, _setup

from ad_mcp import code_arm, external_admission, gateway
from ad_mcp.external_config import Secret

_ARG_SENTINEL = 918273645
_FIELD_SENTINEL = "synthetic-field-sentinel"
_WHOLE_RESULT = 'def run(tools, args):\n    return tools.call("alpha/fetch", {"n": 1})\n'


def _text(*texts: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text} for text in texts]}


def _ready(tmp_path: Path, monkeypatch, result: dict[str, Any]) -> None:
    """Upstream alpha, pinned, whose ``fetch`` declares no output schema and returns ``result``."""
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    tool = _tool("synthetic alpha fetch")
    del tool["outputSchema"]
    (root / "alpha" / "tools.json").write_text(json.dumps({"fetch": tool}), encoding="utf-8")
    (root / "alpha" / "results.json").write_text(json.dumps({"fetch": result}), encoding="utf-8")
    _repin(tmp_path, "alpha")


def test_program_reads_a_field_of_json_text(tmp_path, monkeypatch, capsys):
    """Fails if a program cannot read a JSON text field directly, or the record keeps a value."""
    _ready(tmp_path, monkeypatch, _text(json.dumps({"name": _FIELD_SENTINEL})))
    capsys.readouterr()
    code = (
        "def run(tools, args):\n"
        '    a = tools.call("alpha/fetch", {"n": args["n"]})\n'
        '    return a["structuredContent"]["name"]\n'
    )
    assert _run(tmp_path, code, f"--arg=n={_ARG_SENTINEL}") == 0
    assert json.loads(capsys.readouterr().out) == _FIELD_SENTINEL
    recorded = (tmp_path / "r.jsonl").read_text(encoding="utf-8")
    assert '"tool_call"' in recorded
    assert str(_ARG_SENTINEL) not in recorded
    assert _FIELD_SENTINEL not in recorded


@pytest.mark.parametrize(
    "result",
    [
        pytest.param({**_text('{"n": 1}'), "structuredContent": {"n": 2}}, id="structured"),
        pytest.param(_text("plain synthetic text"), id="plain_text"),
        pytest.param(_text("NaN"), id="nan"),
        pytest.param(_text(r'"\ud800"'), id="lone_surrogate"),
        pytest.param(_text('{"n": 1}', '{"n": 2}'), id="two_blocks"),
        pytest.param({"content": []}, id="no_blocks"),
        pytest.param({**_text('{"n": 1}'), "isError": True}, id="server_flagged_error"),
    ],
)
def test_other_results_reach_the_program_unchanged(tmp_path, monkeypatch, capsys, result):
    """Fails if a result that is not one successful JSON text item is changed for a program."""
    _ready(tmp_path, monkeypatch, result)
    capsys.readouterr()
    assert _run(tmp_path, _WHOLE_RESULT) == 0
    assert json.loads(capsys.readouterr().out) == {"structuredContent": None, **result}


def test_too_deeply_nested_text_is_left_unparsed():
    """Fails if text nested too deeply to parse raises or gives a structured result."""
    result = {**_text("[" * 100000 + "]" * 100000), "structuredContent": None}
    returned = gateway.program_result(result)
    assert returned["structuredContent"] is None
    assert returned["content"] == result["content"]


@pytest.mark.parametrize("value", [{"a": 1}, [1], 3, "s", True, None], ids=repr)
def test_every_json_type_is_parsed(tmp_path, monkeypatch, capsys, value):
    """Fails if a JSON type is not parsed as itself, or the text is not kept beside it."""
    result = _text(json.dumps(value))
    _ready(tmp_path, monkeypatch, result)
    capsys.readouterr()
    assert _run(tmp_path, _WHOLE_RESULT) == 0
    returned = json.loads(capsys.readouterr().out)
    assert returned == {**result, "structuredContent": value}
    assert type(returned["structuredContent"]) is type(value)


def test_kept_program_that_parses_the_text_still_works(tmp_path, monkeypatch, capsys):
    """Fails if a program kept under the old result, parsing the text itself, reruns differently."""
    _ready(tmp_path, monkeypatch, _text('{"n": 7}'))
    capsys.readouterr()
    code = (
        "import json\n"
        "def run(tools, args):\n"
        '    a = tools.call("alpha/fetch", {"n": 1})\n'
        '    return json.loads(a["content"][0]["text"])["n"]\n'
    )
    with monkeypatch.context() as old:
        old.setattr(gateway, "program_result", lambda result: result)
        assert _run(tmp_path, code) == 0
    assert json.loads(capsys.readouterr().out) == 7
    name, _version = _kept(tmp_path)
    exit_code, _rec = _rerun(tmp_path, name)
    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == 7


def test_served_face_result_is_unchanged(tmp_path, monkeypatch):
    """Fails if a direct tool call's JSON text result gains a structured result or _meta data."""
    result = _text('{"n": 7}')
    served._configure(
        tmp_path,
        monkeypatch,
        {"alpha": {"fetch": served._tool(output=None)}},
        results={"alpha": {"fetch": result}},
    )

    async def scenario(client):
        return await client.call_tool("alpha__fetch", {"n": 1})

    (reply,) = served._through_cli(tmp_path, monkeypatch, scenario)
    dumped = reply.model_dump(by_alias=True, exclude_none=True, mode="json")
    assert "structuredContent" not in dumped
    # The MCP SDK stamps its own server info on every reply; ad-mcp adds nothing beside it.
    assert set(dumped.get("_meta", {})) <= {SERVER_INFO_META_KEY}
    assert dumped["content"] == result["content"]


def test_credential_check_reads_the_parsed_value():
    """Fails if a credential spelled with a JSON escape is not caught in the parsed value."""
    secrets = (Secret("synthetic-secret"),)
    result = {**_text(r'{"token": "\u0073ynthetic-secret"}'), "structuredContent": None}
    assert external_admission.credentials_in(secrets, result) is False
    assert external_admission.credentials_in(secrets, gateway.program_result(result)) is True


def test_call_sheet_and_code_arm_state_the_parsed_value(tmp_path, monkeypatch, capsys):
    """Fails if the call sheet or the Code Mode arm's instructions do not state the rule."""
    _ready(tmp_path, monkeypatch, _text('{"n": 7}'))
    capsys.readouterr()
    assert _invoke(["call-sheet", "alpha"]) == 0
    success = json.loads(capsys.readouterr().out)["tools"][0]["result_shapes"]["success"]
    assert success["structuredContent"] == gateway.PROGRAM_STRUCTURED_CONTENT
    assert gateway.PROGRAM_STRUCTURED_CONTENT in code_arm.CODE_INSTRUCTIONS
    assert "parsed value" in gateway.PROGRAM_STRUCTURED_CONTENT
