"""End-to-end: ``ad-mcp run-attended-code`` runs bare model-written code against declared upstreams.

Each upstream is the existing stdio stub (tests/fixtures/stdio_upstream_stub.py, mode
serve_tools): its pid file shows it was opened and its calls file holds one line per tools/call
it received. Only alpha is declared allowed for code runs. Every test runs with the synthetic
opt-in setting off and on, which must change nothing. Hermetic: stdio pipes only, every path
under tmp_path.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import pytest
from test_e2e_serve_stdio_upstreams import _tool
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import catalog, cli, code_wrap, external_admission, external_config, record, runner
from ad_mcp.gateway import Capability, Gateway
from ad_mcp.http_transport import ListedTool
from ad_mcp.upstream_code_run_gate import CodeRunScope

_REPO = Path(__file__).resolve().parents[1]
_SENTINEL = 731953
_DECLARED = {"alpha": {"code_runs_allowed": True}}
_DETAIL_KEYS = {"tool", "upstream", "execution_id", "pep"}

_ADMITTED_CODE = (
    "def run(tools, args):\n"
    '    a = tools.call("alpha/fetch", {"n": args["n"]})\n'
    '    return a["structuredContent"]["n"]\n'
)


@pytest.fixture(params=["", "1"], ids=["opt_in_off", "opt_in_on"], autouse=True)
def opt_in(request, monkeypatch):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", request.param)
    return request.param


def _code(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "code.py"
    path.write_text(text, encoding="utf-8")
    return path


def _run(tmp_path: Path, code: str, *extra: str) -> tuple[int, Path]:
    rec = tmp_path / "r.jsonl"
    argv = ["run-attended-code", str(_code(tmp_path, code)), "--record", str(rec), *extra]
    try:
        cli.main(argv)
    except SystemExit as exc:
        return int(exc.code), rec
    return 0, rec


def _breach_code(call: str) -> str:
    """One admitted alpha/fetch, then ``call`` inside try/except; returns the first value.

    The code catches the refusal, but the runner still fails the run with its reason."""
    return (
        "def run(tools, args):\n"
        '    a = tools.call("alpha/fetch", {"n": 1})\n'
        "    try:\n"
        f"        {call}\n"
        "    except Exception:\n"
        "        pass\n"
        '    return a["structuredContent"]["n"]\n'
    )


def _add_alpha_tools(root: Path, **tools: dict) -> None:
    path = root / "alpha" / "tools.json"
    listed = json.loads(path.read_text(encoding="utf-8"))
    listed.update(tools)
    path.write_text(json.dumps(listed), encoding="utf-8")


def _assert_breach(capsys, root: Path, rec: Path, code: int, reason: str, tool: str) -> None:
    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"ad-mcp: run-attended-code: failed: {reason}" in captured.err
    refusals = _events(rec, "refusal")
    assert [e["error_type"] for e in refusals] == [reason]
    (refusal,) = refusals
    assert set(refusal["detail"]) == _DETAIL_KEYS
    assert refusal["detail"]["pep"] == "upstream_code_run_gate"
    assert refusal["detail"]["tool"] == tool
    assert refusal["detail"]["upstream"] == tool.partition("/")[0]
    calls = _events(rec, "tool_call")
    assert [(e["tool"], e["outcome"]) for e in calls] == [("alpha/fetch", "ok")]
    assert _calls(root, "alpha") == "fetch\n"
    (attempt,) = _events(rec, "attempt")
    assert attempt["code_origin"] == "model_written"


def test_admitted_call_runs_value_free(tmp_path, monkeypatch, capsys):
    """Fails if a declared, pinned, read-only call does not run, or any value reaches the record."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, _ADMITTED_CODE, f"--arg=n={_SENTINEL}")
    assert code == 0
    assert json.loads(capsys.readouterr().out) == _SENTINEL
    calls = _events(rec, "tool_call")
    assert [(e["tool"], e["outcome"]) for e in calls] == [("alpha/fetch", "ok")]
    (attempt,) = _events(rec, "attempt")
    assert attempt["code_origin"] == "model_written"
    assert attempt["executor"] == "monty_executor"
    (demand,) = _events(rec, "demand")
    assert demand["intent_key"]["parameters"] == {}
    assert _events(rec, "refusal") == []
    assert str(_SENTINEL) not in rec.read_text(encoding="utf-8")


def test_undeclared_upstream_refused_never_opened(tmp_path, monkeypatch, capsys):
    """Fails if a call to a configured but undeclared upstream is sent, or that upstream opened."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, _breach_code('tools.call("beta/fetch", {"n": 2})'))
    _assert_breach(capsys, root, rec, code, "code_run_upstream_not_declared", "beta/fetch")
    assert _calls(root, "beta") == ""
    assert not (root / "beta" / "pid").exists()


def test_unconfigured_upstream_refused(tmp_path, monkeypatch, capsys):
    """Fails if a call to an upstream the config does not name is not refused at the call."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, _breach_code('tools.call("zeta/fetch", {"n": 2})'))
    _assert_breach(capsys, root, rec, code, "code_run_upstream_not_configured", "zeta/fetch")


def test_write_tool_refused_with_writes_enabled(tmp_path, monkeypatch, capsys):
    """Fails if a tool the config declares not read-only is sent, even with writes on."""
    entries = {
        "alpha": {
            "code_runs_allowed": True,
            "tools": {"fetch": {"read_only": True}, "store": {"read_only": False}},
        }
    }
    root = _setup(tmp_path, monkeypatch, entries)
    _add_alpha_tools(root, store=_tool("synthetic alpha store"))
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, _breach_code('tools.call("alpha/store", {"n": 2})'))
    _assert_breach(capsys, root, rec, code, "code_run_write_attempted", "alpha/store")
    assert _events(rec, "upstream_write_forwarded") == []


def test_annotation_only_tool_refused(tmp_path, monkeypatch, capsys):
    """Fails if a tool read-only only by its own annotation is sent."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _add_alpha_tools(root, peek=_tool("synthetic alpha peek"))
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, _breach_code('tools.call("alpha/peek", {"n": 2})'))
    _assert_breach(capsys, root, rec, code, "code_run_tool_not_read_only", "alpha/peek")


def test_changed_listing_refused(tmp_path, monkeypatch, capsys):
    """Fails if a tool whose listing changed since its pin is sent."""
    entries = {
        "alpha": {
            "code_runs_allowed": True,
            "tools": {"fetch": {"read_only": True}, "probe": {"read_only": True}},
        }
    }
    root = _setup(tmp_path, monkeypatch, entries)
    _add_alpha_tools(root, probe=_tool("synthetic alpha probe"))
    _repin(tmp_path, "alpha")
    _add_alpha_tools(root, probe=_tool("synthetic alpha probe, changed"))
    code, rec = _run(tmp_path, _breach_code('tools.call("alpha/probe", {"n": 2})'))
    _assert_breach(capsys, root, rec, code, "code_run_pin_mismatch", "alpha/probe")


def test_call_limit_refuses_fifty_first(tmp_path, monkeypatch, capsys):
    """Fails if call 51 is sent, or any of the first fifty is refused."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    code_text = (
        "def run(tools, args):\n"
        "    done = 0\n"
        "    try:\n"
        "        for i in range(51):\n"
        '            tools.call("alpha/fetch", {"n": i})\n'
        "            done = done + 1\n"
        "    except Exception:\n"
        "        pass\n"
        "    return done\n"
    )
    code, rec = _run(tmp_path, code_text)
    assert code == 1
    assert "failed: code_run_call_limit_exceeded" in capsys.readouterr().err
    assert len(_events(rec, "tool_call")) == 50
    (refusal,) = _events(rec, "refusal")
    assert refusal["error_type"] == "code_run_call_limit_exceeded"
    assert set(refusal["detail"]) == _DETAIL_KEYS
    assert refusal["detail"]["pep"] == "upstream_code_run_gate"
    assert _calls(root, "alpha").splitlines() == ["fetch"] * 50


def _legacy(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "cfg"
    folder.mkdir()
    config = folder / external_config.CONFIG_FILENAME
    config.write_text(
        json.dumps(
            {
                "endpoint": "https://synthetic.invalid/mcp",
                "tools": {"lookup": {"read_only": True}},
                "error_marker": "SYNTHETIC_ERROR",
                "credential": {"env": "SYN_TOKEN"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(external_config.CONFIG_ENV, str(config))
    monkeypatch.setenv("SYN_TOKEN", "synthetic-attended-token")
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))


def _no_open(monkeypatch) -> list[str]:
    from ad_mcp import list_upstream_tools

    opened: list[str] = []

    def _refuse(spec):
        opened.append(str(spec))
        raise AssertionError("no upstream may be opened")

    monkeypatch.setattr(list_upstream_tools, "open_spec", _refuse)
    return opened


@pytest.mark.parametrize(
    ("tool", "reason"),
    [
        ("external/lookup", "code_run_upstream_not_declared"),
        ("zeta/x", "code_run_upstream_not_configured"),
    ],
)
def test_legacy_config_refused_nothing_opened(tmp_path, monkeypatch, capsys, tool, reason):
    """Fails if a legacy single-server config with no declaration lets a call through or opens."""
    _legacy(tmp_path, monkeypatch)
    opened = _no_open(monkeypatch)
    code, rec = _run(tmp_path, f'def run(tools, args):\n    return tools.call("{tool}", {{}})\n')
    assert code == 1
    assert "ad-mcp: run-attended-code: failed:" in capsys.readouterr().err
    assert opened == []
    (refusal,) = _events(rec, "refusal")
    assert refusal["error_type"] == reason
    assert refusal["detail"]["tool"] == tool
    assert _events(rec, "tool_call") == []


class _RecordingSession:
    def __init__(self, listed: list[ListedTool]) -> None:
        self.listed = listed
        self.requests: list[tuple] = []

    def list_tools(self):
        self.requests.append(("list_tools",))
        return self.listed

    def call(self, bare, args):
        self.requests.append(("call", bare))
        raise AssertionError("no call may be sent")


def test_runner_refuses_underived_tool(tmp_path):
    """Fails if a scope whose derived list omits a tool lets the runner forward a call to it."""
    from ad_mcp import tool_pins

    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    listed = ListedTool(
        "fetch",
        schema,
        external_admission.listed_schema_sha256(schema),
        description="synthetic fetch",
        annotations={"readOnlyHint": True},
    )
    session = _RecordingSession([listed])
    specs = {
        "alpha": external_config.UpstreamSpec(
            name="alpha",
            transport=external_config.Transport.STDIO,
            url=None,
            command="unused",
            args=(),
            tools=(external_config.ToolDeclaration("fetch", True),),
            error_marker=None,
            credential_ref=None,
            credential=None,
            code_runs_allowed=True,
        )
    }
    scope = CodeRunScope(
        derived_tools=frozenset(),
        specs=specs,
        listed={"alpha": {"fetch": listed}},
        recorded_pins={"alpha": tool_pins.pins_of([listed])},
    )
    code = (
        "def run(tools, args):\n"
        '    return tools.call("alpha/fetch", {"n": 1})\n'
    )
    entry = catalog.CatalogEntry("alpha/fetch", listed.input_schema_sha256, "read_only")
    operation = code_wrap.wrap(code, {"alpha/fetch": entry}, created_at="2026-12-05T00:00:00Z")
    rec = tmp_path / "r.jsonl"
    gateway = Gateway(
        catalog.build_catalog(),
        rec,
        "s",
        "t",
        "local",
        discovered_sessions={"alpha": session},
        discovered_overrides={"alpha": {"fetch": True}},
    )
    try:
        result = runner.run_task(
            task_id="t",
            intent_key={"family": operation["name"], "parameters": {}},
            operation=operation,
            args={},
            session_id="s",
            max_attempts=1,
            caller="local",
            record_path=rec,
            provenance_ref="ref-test",
            gateway=gateway,
            capability=Capability(
                execution_id=str(uuid.uuid4()),
                allowed_tools={"alpha/fetch": listed.input_schema_sha256},
                allowed_effects=frozenset({"read_only"}),
                deadline=time.monotonic() + 10.0,
            ),
            timeout_s=10.0,
            use_monty_executor=True,
            code_run_scope=scope,
        )
    finally:
        gateway.close()
    assert result.ok is False
    assert session.requests == []
    events = record.read(rec)
    refusals = [e for e in events if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == ["code_run_tool_not_derived"]
    assert refusals[0]["detail"]["pep"] == "upstream_code_run_gate"
    assert [e for e in events if e["kind"] == "tool_call"] == []


def test_help_names_spend(capsys):
    """Fails if the command's help does not say it may spend quota at a real server."""
    with pytest.raises(SystemExit):
        cli.main(["run-attended-code", "--help"])
    assert "may spend quota at a real server" in " ".join(capsys.readouterr().out.split())


def test_scope_and_gate_named_only_on_the_attended_path():
    """Fails if any module beyond the runner and the CLI passes a scope or reaches the gate (the
    listing and the kept-program summary read its constants only), or the command takes an
    account binding."""
    files = [
        path
        for folder in ("src/ad_mcp", "poc", "scripts")
        for path in sorted((_REPO / folder).rglob("*.py"))
    ]

    def holders(text: str) -> set[str]:
        return {p.name for p in files if text in p.read_text(encoding="utf-8")}

    assert holders("code_run_scope") == {"runner.py", "cli.py"}
    assert holders("upstream_code_run_gate") == {
        "runner.py",
        "cli.py",
        "upstream_code_run_gate.py",
        "list_upstream_tools.py",
        "kept_program_summary.py",
    }
    for reader in ("list_upstream_tools.py", "kept_program_summary.py"):
        source = (_REPO / "src/ad_mcp" / reader).read_text(encoding="utf-8")
        for name in ("decide_call", "CodeRunScope", "code_run_scope"):
            assert name not in source, (reader, name)
    assert "run-attended-code" not in cli._BINDING_COMMANDS
