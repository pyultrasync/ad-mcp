"""Hermetic tests for running a reviewed kept program by name: kept_programs.run_reviewed and the
served `run_kept_program` tool of `ad-mcp serve-stdio`.

Fails if the run takes anything but a name, a version and optional inputs, if an unreviewed program
reaches an upstream or the executor, if a write tool or a spent call total is not refused before any
call, if a program's print output reaches stdout, or if the served tool is listed without an
upstream declared allowed for code runs. No network; stdio stubs only; every path under tmp_path.
Synthetic data only.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import mcp.types
import pytest
from mcp import Client
from reviewed_signing import reviewed_entry
from test_kept_programs import _fetch_code, _root
from test_run_attended_code import _ADMITTED_CODE, _DECLARED, _SENTINEL
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import (
    cli,
    contract,
    cs_model_client,
    external_config,
    kept_programs,
    list_upstream_tools,
    mcp_server,
    result_masking,
    settings,
    spend_ledger,
    store,
)
from ad_mcp.gateway import MASKING_FAILED
from ad_mcp.kept_programs import KeptRunRefused

_SRC = Path(__file__).resolve().parents[1] / "src"
# The child's HOME does not move the trusted key, so the child sets the in-process seam itself.
_SERVE_SCRIPT = """\
import sys
from pathlib import Path

from ad_mcp import cli, kept_approval

kept_approval._home = lambda: Path(sys.argv[1])
cli.main(["serve-stdio", "--record", sys.argv[2]])
"""
_PRINT_OK = 'def run(tools, args):\n    print("PRINTMARK_77")\n    return 1\n'
_PRINT_FAIL = 'def run(tools, args):\n    print("PRINTMARK_77")\n    raise ValueError("x")\n'


@pytest.fixture(autouse=True)
def _opt_in_off(monkeypatch):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")


def _seed(tmp_path: Path, code: str, reviewed: bool = True) -> str:
    root = _root(tmp_path)
    sha = contract.code_sha256(code)
    kept_programs.keep(
        root,
        {"code": code, "code_sha256": sha, "trust_tier": "generated_unreviewed"},
        ["alpha/fetch"],
        None,
    )
    if reviewed:
        path = root / f"{kept_programs.kept_name(sha)}@{kept_programs.VERSION}.json"
        entry = json.loads(path.read_text(encoding="utf-8"))
        store.put(root, reviewed_entry(entry, tmp_path))
    return kept_programs.kept_name(sha)


def _ready(tmp_path, monkeypatch, entries=None) -> Path:
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    root = _setup(tmp_path, monkeypatch, _DECLARED if entries is None else entries)
    _repin(tmp_path, "alpha")
    return root


def _run(tmp_path, name):
    return kept_programs.run_reviewed(
        tmp_path / "r.jsonl", name, kept_programs.VERSION, external_config.load_upstreams()
    )


def test_entry_takes_name_version_inputs_and_no_code():
    """Fails if run_reviewed accepts code or a path, or its parameters change."""
    params = list(inspect.signature(kept_programs.run_reviewed).parameters)
    assert params == ["record_path", "name", "version", "specs", "inputs", "caller"]


def test_reviewed_runs_once_one_reuse_hit(tmp_path, monkeypatch):
    """Fails if a reviewed kept program does not run once with one reuse_hit and no generation."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _fetch_code(1))
    result = _run(tmp_path, name)
    assert result.ok is True
    assert result.value == 1
    rec = tmp_path / "r.jsonl"
    hits = _events(rec, "reuse_hit")
    assert len(hits) == 1
    assert hits[0]["detail"]["name"] == name
    assert _events(rec, "generation") == []
    assert len(_calls(root, "alpha").splitlines()) == 1


def test_unreviewed_refused_nothing_invoked(tmp_path, monkeypatch):
    """Fails if an unreviewed program opens an upstream or starts a run before its refusal."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _fetch_code(1), reviewed=False)
    spied: list[str] = []
    monkeypatch.setattr(cli, "_attended_need_run", lambda *a, **k: spied.append("run"))
    monkeypatch.setattr(list_upstream_tools, "open_spec", lambda *a, **k: spied.append("open"))
    with pytest.raises(KeptRunRefused) as exc:
        _run(tmp_path, name)
    assert exc.value.reason == "kept_not_reviewed"
    assert spied == []
    assert _calls(root, "alpha") == ""
    rec = tmp_path / "r.jsonl"
    assert [e["error_type"] for e in _events(rec, "refusal")] == ["kept_not_reviewed"]
    assert _events(rec, "reuse_hit") == []


def test_write_refused_with_writes_on(tmp_path, monkeypatch):
    """Fails if a write tool is called by a reviewed program while writes are on."""
    entries = {"alpha": {"code_runs_allowed": True, "tools": {"fetch": {"read_only": False}}}}
    root = _ready(tmp_path, monkeypatch, entries)
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    name = _seed(tmp_path, _fetch_code(1))
    with pytest.raises(KeptRunRefused) as exc:
        _run(tmp_path, name)
    assert exc.value.reason == "code_run_write_attempted"
    assert _calls(root, "alpha") == ""
    assert _events(tmp_path / "r.jsonl", "reuse_hit") == []
    assert settings.load_settings().writes_enabled is True


def test_spent_total_refused(tmp_path, monkeypatch):
    """Fails if a spent upstream call total does not refuse the run before any call."""
    root = _ready(
        tmp_path, monkeypatch, {"alpha": {"code_runs_allowed": True, "code_call_bound": 1}}
    )
    spend_ledger.append(spend_ledger.CountedCall("alpha"))
    name = _seed(tmp_path, _fetch_code(1))
    with pytest.raises(KeptRunRefused) as exc:
        _run(tmp_path, name)
    assert exc.value.reason == spend_ledger.REFUSAL_REASON
    assert _calls(root, "alpha") == ""
    assert _events(tmp_path / "r.jsonl", "reuse_hit") == []


@pytest.mark.parametrize(
    ("code", "ok"), [(_PRINT_OK, True), (_PRINT_FAIL, False)], ids=["ok", "fail"]
)
def test_print_never_reaches_stdout(tmp_path, monkeypatch, capfd, code, ok):
    """Fails if a kept program's print output reaches fd 1 or sys.stdout is swapped."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, code)
    before = sys.stdout
    result = _run(tmp_path, name)
    assert sys.stdout is before
    assert "PRINTMARK_77" not in capfd.readouterr().out
    assert result.ok is ok


def _serve(tmp_path, monkeypatch, scenario):
    out = []

    async def run(server):
        async with Client(server) as client:
            out.append(await scenario(client))

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    return out[0]


def _call_run(name):
    async def scenario(client):
        return await client.call_tool(
            mcp_server.KEPT_RUN_TOOL, {"name": name, "version": kept_programs.VERSION}
        )

    return scenario


def test_listed_once_name_version_no_code(tmp_path, monkeypatch):
    """Fails if the run tool is not listed once with only name, version and an optional inputs, or
    is listed with no upstream declared allowed for code runs."""

    async def scenario(client):
        return (await client.list_tools()).tools

    _ready(tmp_path, monkeypatch)
    tools = _serve(tmp_path, monkeypatch, scenario)
    runs = [t for t in tools if t.name == mcp_server.KEPT_RUN_TOOL]
    assert len(runs) == 1
    assert set(runs[0].input_schema["properties"]) == {"name", "version", "inputs"}
    assert runs[0].input_schema["required"] == ["name", "version"]
    assert "code" not in runs[0].input_schema["properties"]


def test_not_listed_without_declaration(tmp_path, monkeypatch):
    """Fails if the run tool is listed when no upstream is declared allowed for code runs."""

    async def scenario(client):
        return [t.name for t in (await client.list_tools()).tools]

    _ready(tmp_path, monkeypatch, {"alpha": {}})
    assert mcp_server.KEPT_RUN_TOOL not in _serve(tmp_path, monkeypatch, scenario)


def test_served_reviewed_run_then_direct_call(tmp_path, monkeypatch):
    """Fails if a served reviewed run does not answer its value, or blocks a later direct call."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _fetch_code(1))

    async def scenario(client):
        ran = await _call_run(name)(client)
        direct = await client.call_tool("alpha__fetch", {"n": 2})
        return ran, direct

    ran, direct = _serve(tmp_path, monkeypatch, scenario)
    assert ran.is_error is False
    assert ran.structured_content == {"value": 1}
    assert direct.is_error is False
    assert len(_events(tmp_path / "r.jsonl", "reuse_hit")) == 1


def test_served_unreviewed_refused(tmp_path, monkeypatch):
    """Fails if the served tool runs an unreviewed kept program."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _fetch_code(1), reviewed=False)
    result = _serve(tmp_path, monkeypatch, _call_run(name))
    assert result.is_error is True
    assert result.content[0].text == "kept_not_reviewed"
    assert _calls(root, "alpha") == ""


def test_served_invalid_args_refused(tmp_path, monkeypatch):
    """Fails if the served tool accepts a code field or a non-string name."""
    root = _ready(tmp_path, monkeypatch)

    async def scenario(client):
        return [
            await client.call_tool(mcp_server.KEPT_RUN_TOOL, args)
            for args in (
                {"name": "x", "version": "1.0.0", "code": "def run(tools, args): ..."},
                {"name": 1, "version": "1.0.0"},
                {"name": "x"},
                {"name": "x", "version": "1.0.0", "inputs": []},
                {"name": "x", "version": "1.0.0", "inputs": None},
            )
        ]

    for result in _serve(tmp_path, monkeypatch, scenario):
        assert result.is_error is True
        assert result.content[0].text == mcp_server.KEPT_INVALID_ARGS
    assert _calls(root, "alpha") == ""


def test_served_write_refused_direct_write_forwarded(tmp_path, monkeypatch):
    """Fails if the served run forwards a write with writes on, or the direct path changes."""
    entries = {"alpha": {"code_runs_allowed": True, "tools": {"fetch": {"read_only": False}}}}
    root = _ready(tmp_path, monkeypatch, entries)
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    name = _seed(tmp_path, _fetch_code(1))

    async def scenario(client):
        ran = await _call_run(name)(client)
        direct = await client.call_tool("alpha__fetch", {"n": 1})
        return ran, direct

    ran, direct = _serve(tmp_path, monkeypatch, scenario)
    assert ran.is_error is True
    assert ran.content[0].text == "code_run_write_attempted"
    assert direct.is_error is False
    assert len(_events(tmp_path / "r.jsonl", "upstream_write_forwarded")) == 1
    assert _calls(root, "alpha") == "fetch\n"


def test_served_spent_total_refused(tmp_path, monkeypatch):
    """Fails if the served run ignores a spent upstream call total."""
    root = _ready(
        tmp_path, monkeypatch, {"alpha": {"code_runs_allowed": True, "code_call_bound": 1}}
    )
    spend_ledger.append(spend_ledger.CountedCall("alpha"))
    name = _seed(tmp_path, _fetch_code(1))
    result = _serve(tmp_path, monkeypatch, _call_run(name))
    assert result.is_error is True
    assert result.content[0].text == "code_call_bound_reached"
    assert _calls(root, "alpha") == ""


EMAIL = "jane.doe@example.com"
_TEXT_CODE = (
    "def run(tools, args):\n"
    '    a = tools.call("alpha/fetch", {"n": 1})\n'
    '    return {"contact": a["content"][0]["text"], "rows": [a["content"][0]["text"], 1]}\n'
)


def _answer(root: Path, text: str) -> None:
    result = {"content": [{"type": "text", "text": text}], "structuredContent": {"n": 42}}
    (root / "alpha" / "results.json").write_text(json.dumps({"fetch": result}), encoding="utf-8")


def test_served_value_is_masked_like_a_direct_result(tmp_path, monkeypatch):
    """Fails if a served value reaches the client unmasked in either form, or its events differ
    from a direct result's or hold any of the value."""
    root = _ready(tmp_path, monkeypatch)
    _answer(root, EMAIL)
    name = _seed(tmp_path, _TEXT_CODE)

    async def scenario(client):
        ran = await _call_run(name)(client)
        direct = await client.call_tool("alpha__fetch", {"n": 1})
        return ran, direct

    ran, direct = _serve(tmp_path, monkeypatch, scenario)
    assert ran.is_error is False
    assert ran.structured_content == {
        "value": {"contact": "<EMAIL_ADDRESS>", "rows": ["<EMAIL_ADDRESS>", 1]}
    }
    assert json.loads(ran.content[0].text) == ran.structured_content
    assert direct.content[0].text == "<EMAIL_ADDRESS>"
    assert EMAIL not in ran.model_dump_json()
    rec = tmp_path / "r.jsonl"
    assert [(e["tool"], e["detail"]) for e in _events(rec, "result_masked")] == [
        ("ad-mcp/run_kept_program", {"masked_kind": "EMAIL_ADDRESS"}),
        ("alpha/fetch", {"masked_kind": "EMAIL_ADDRESS"}),
    ]
    text = rec.read_text(encoding="utf-8")
    assert EMAIL not in text
    assert "<EMAIL_ADDRESS>" not in text


def test_served_value_without_personal_data_is_unchanged(tmp_path, monkeypatch):
    """Fails if masking changes a value, or a value's type, that holds no personal data."""
    _ready(tmp_path, monkeypatch)
    expected = {"n": 1, "f": 3388.75, "t": True, "x": None, "rows": [{"id": "1234567890"}, []]}
    code = (
        "def run(tools, args):\n"
        '    tools.call("alpha/fetch", {"n": 1})\n'
        f"    return {expected!r}\n"
    )
    name = _seed(tmp_path, code)
    ran = _serve(tmp_path, monkeypatch, _call_run(name))
    assert ran.is_error is False
    for payload in (ran.structured_content, json.loads(ran.content[0].text)):
        assert payload == {"value": expected}
        assert type(payload["value"]["t"]) is bool
        assert type(payload["value"]["f"]) is float
    assert _events(tmp_path / "r.jsonl", "result_masked") == []


def test_served_masking_failure_returns_no_value(tmp_path, monkeypatch):
    """Fails if a masking failure returns or records any of the value, or is not refused."""
    root = _ready(tmp_path, monkeypatch)
    _answer(root, EMAIL)
    name = _seed(tmp_path, _TEXT_CODE)

    def broken(value):
        raise RuntimeError(EMAIL)

    monkeypatch.setattr(result_masking, "mask_value", broken)
    ran = _serve(tmp_path, monkeypatch, _call_run(name))
    assert ran.is_error is True
    assert ran.content[0].text == MASKING_FAILED
    rec = tmp_path / "r.jsonl"
    assert [e["error_type"] for e in _events(rec, "refusal")] == [MASKING_FAILED]
    assert EMAIL not in ran.model_dump_json()
    assert EMAIL not in rec.read_text(encoding="utf-8")


def test_command_line_kept_run_stays_unmasked(tmp_path, monkeypatch, capsys):
    """Fails if a kept program rerun from the command line prints a masked value."""
    root = _ready(tmp_path, monkeypatch)
    _answer(root, EMAIL)
    name = _seed(tmp_path, _TEXT_CODE)
    rec = tmp_path / "r.jsonl"
    capsys.readouterr()
    cli.main(["run-attended-code", "--kept", name, kept_programs.VERSION, "--record", str(rec)])
    assert json.loads(capsys.readouterr().out) == {"contact": EMAIL, "rows": [EMAIL, 1]}
    assert _events(rec, "result_masked") == []


def test_command_line_code_file_run_stays_unmasked(tmp_path, monkeypatch, capsys):
    """Fails if a code file run from the command line prints a masked value."""
    root = _ready(tmp_path, monkeypatch)
    _answer(root, EMAIL)
    path = tmp_path / "program.py"
    path.write_text(_TEXT_CODE, encoding="utf-8")
    rec = tmp_path / "r.jsonl"
    capsys.readouterr()
    cli.main(["run-attended-code", str(path), "--record", str(rec)])
    assert json.loads(capsys.readouterr().out) == {"contact": EMAIL, "rows": [EMAIL, 1]}
    assert _events(rec, "result_masked") == []


_UNDETERMINED_CODE = (
    "def run(tools, args):\n"
    '    key = "n"\n'
    '    a = tools.call("alpha/fetch", {"n": args.get(key, 1)})\n'
    '    return a["structuredContent"]["n"]\n'
)
_ECHO_INPUT_CODE = (
    "def run(tools, args):\n"
    '    tools.call("alpha/fetch", {"n": 1})\n'
    '    return {"who": args["who"]}\n'
)


def _call_with_inputs(name, *inputs):
    """A scenario calling the served run tool once per inputs object, in one session."""

    async def scenario(client):
        return [
            await client.call_tool(
                mcp_server.KEPT_RUN_TOOL,
                {"name": name, "version": kept_programs.VERSION, "inputs": given},
            )
            for given in inputs
        ]

    return scenario


def test_served_inputs_reach_the_program_with_no_model_call(tmp_path, monkeypatch):
    """Fails if inputs do not reach the program, a model is called, or a value is recorded."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _ADMITTED_CODE)

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("a served kept run must not call the model client")

    for attr, obj in vars(cs_model_client).items():
        if inspect.isfunction(obj) and obj.__module__ == cs_model_client.__name__:
            monkeypatch.setattr(cs_model_client, attr, _forbidden)
    ran = _serve(tmp_path, monkeypatch, _call_with_inputs(name, {"n": _SENTINEL}, {"n": 5}))
    assert [r.structured_content for r in ran] == [{"value": _SENTINEL}, {"value": 5}]
    assert spend_ledger.count("alpha") == 2
    assert str(_SENTINEL) not in (tmp_path / "r.jsonl").read_text(encoding="utf-8")


def test_served_runs_with_inputs_count_against_the_call_total(tmp_path, monkeypatch):
    """Fails if a run with inputs is not counted against, or ignores, the upstream's call total."""
    root = _ready(
        tmp_path, monkeypatch, {"alpha": {"code_runs_allowed": True, "code_call_bound": 1}}
    )
    name = _seed(tmp_path, _ADMITTED_CODE)
    first, second = _serve(tmp_path, monkeypatch, _call_with_inputs(name, {"n": 1}, {"n": 2}))
    assert first.is_error is False
    assert first.structured_content == {"value": 1}
    assert second.is_error is True
    assert second.content[0].text == spend_ledger.REFUSAL_REASON
    assert _calls(root, "alpha") == "fetch\n"


@pytest.mark.parametrize(
    "code", [_ADMITTED_CODE, _fetch_code(1)], ids=["reads_another_name", "reads_no_input"]
)
def test_served_unknown_input_name_refused(tmp_path, monkeypatch, code):
    """Fails if an input name the program does not read is run, or its name or value recorded."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, code)
    (ran,) = _serve(tmp_path, monkeypatch, _call_with_inputs(name, {"SENTINEL_NAME": _SENTINEL}))
    assert ran.is_error is True
    assert ran.content[0].text == "kept_input_unknown"
    assert _calls(root, "alpha") == ""
    rec = tmp_path / "r.jsonl"
    assert [e["detail"] for e in _events(rec, "refusal")] == [{"reason": "kept_input_unknown"}]
    text = rec.read_text(encoding="utf-8")
    assert "SENTINEL_NAME" not in text
    assert str(_SENTINEL) not in text


def test_served_undetermined_inputs_refused(tmp_path, monkeypatch):
    """Fails if an input is accepted for a program whose input names cannot be determined."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _UNDETERMINED_CODE)
    (ran,) = _serve(tmp_path, monkeypatch, _call_with_inputs(name, {"n": _SENTINEL}))
    assert ran.is_error is True
    assert ran.content[0].text == "kept_inputs_undetermined"
    assert _calls(root, "alpha") == ""
    assert str(_SENTINEL) not in (tmp_path / "r.jsonl").read_text(encoding="utf-8")


def test_served_undetermined_program_runs_without_inputs(tmp_path, monkeypatch):
    """Fails if absent or empty inputs refuse a program whose input names are undetermined."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _UNDETERMINED_CODE)

    async def scenario(client):
        return [await _call_run(name)(client), *await _call_with_inputs(name, {})(client)]

    ran = _serve(tmp_path, monkeypatch, scenario)
    assert [r.structured_content for r in ran] == [{"value": 1}, {"value": 1}]


def test_served_unreviewed_refused_before_input_names(tmp_path, monkeypatch):
    """Fails if an unreviewed program's input names are checked before its review tier."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _ADMITTED_CODE, reviewed=False)
    (ran,) = _serve(tmp_path, monkeypatch, _call_with_inputs(name, {"SENTINEL_NAME": 1}))
    assert ran.is_error is True
    assert ran.content[0].text == "kept_not_reviewed"
    assert _calls(root, "alpha") == ""


def test_served_invalid_approval_refused_before_input_names(tmp_path, monkeypatch):
    """Fails if input names are checked before an approval that no longer verifies is refused."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _ADMITTED_CODE)
    # Seeding a second program trusts a new key, so the first one's approval no longer verifies.
    _seed(tmp_path, _fetch_code(1))
    (ran,) = _serve(tmp_path, monkeypatch, _call_with_inputs(name, {"SENTINEL_NAME": 1}))
    assert ran.is_error is True
    assert ran.content[0].text == "signature_invalid"
    assert _calls(root, "alpha") == ""


def test_served_input_echoed_in_the_value_is_masked(tmp_path, monkeypatch):
    """Fails if personal data given as an input comes back unmasked or is recorded."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _ECHO_INPUT_CODE)
    (ran,) = _serve(tmp_path, monkeypatch, _call_with_inputs(name, {"who": EMAIL}))
    assert ran.structured_content == {"value": {"who": "<EMAIL_ADDRESS>"}}
    assert json.loads(ran.content[0].text) == ran.structured_content
    assert EMAIL not in (tmp_path / "r.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("doc", ["docs/SETUP.md"])
def test_docs_state_the_served_inputs(doc):
    """Fails if a doc stops stating the served tool's inputs or either input refusal."""
    path = Path(__file__).resolve().parents[1] / doc
    text = " ".join(path.read_text(encoding="utf-8").split())
    assert "a name, a version and optional inputs" in text
    assert kept_programs.RunRefusal.INPUT_UNKNOWN.value in text
    assert kept_programs.RunRefusal.INPUTS_UNDETERMINED.value in text


def test_mask_value_masks_every_json_shape():
    """Fails if a tuple or a non-string key escapes masking, or a number is changed."""
    assert result_masking.mask_value((EMAIL, {1: [EMAIL]}, 4111111111111111)) == (
        ["<EMAIL_ADDRESS>", {"1": ["<EMAIL_ADDRESS>"]}, 4111111111111111],
        ("EMAIL_ADDRESS",),
    )


def test_stdout_only_jsonrpc_when_program_prints(tmp_path, monkeypatch):
    """Fails if a served kept program's print output reaches the server's stdout."""
    _ready(tmp_path, monkeypatch)
    code = (
        "def run(tools, args):\n"
        '    print("PRINTMARK_88")\n'
        '    a = tools.call("alpha/fetch", {"n": 1})\n'
        '    return a["structuredContent"]["n"]\n'
    )
    name = _seed(tmp_path, code)
    env = {
        "PYTHONPATH": str(_SRC),
        "HOME": str(tmp_path / "home"),
        "AD_MCP_TOOL_PIN_PATH": str(tmp_path / "pins.json"),
        external_config.CONFIG_ENV: os.environ[external_config.CONFIG_ENV],
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _SERVE_SCRIPT,
            str(tmp_path / "operator-home"),
            str(tmp_path / "r.jsonl"),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        cwd=tmp_path,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": mcp.types.LATEST_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": mcp_server.KEPT_RUN_TOOL,
                "arguments": {"name": name, "version": kept_programs.VERSION},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "alpha__fetch", "arguments": {"n": 2}},
        },
    ]
    lines: list[str] = []
    try:
        for message in messages[:-1]:
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if line == "":
                break
            lines.append(line)
            answered = json.loads(line).get("id") if line.strip() else None
            if answered == 2:
                proc.stdin.write(json.dumps(messages[-1]) + "\n")
                proc.stdin.flush()
            if answered == 3:
                break
        proc.stdin.close()
        rest = proc.stdout.read()
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    out = "".join(lines) + rest
    responses = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        doc = json.loads(line)
        assert isinstance(doc, dict)
        assert doc["jsonrpc"] == "2.0"
        if "id" in doc:
            responses[doc["id"]] = doc
    assert "PRINTMARK_88" not in out
    assert responses[2]["result"]["isError"] is False
    assert responses[3]["result"]["isError"] is False
