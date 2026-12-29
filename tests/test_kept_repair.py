"""``ad-mcp propose-kept-program-repair``: one model call proposes a repair of a kept program that
a tool change stopped, and writes it beside a summary; it runs, approves and registers nothing.

Hermetic: stdio stubs only, a scripted model client, every path under tmp_path (the kept store and
the trusted key through the conftest ``_home`` seams). Synthetic data only.
"""

from __future__ import annotations

import ast
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from reviewed_signing import reviewed_entry
from test_e2e_serve_stdio_upstreams import _tool
from test_impact_report import _record
from test_impact_report_kept_programs import _ENTRIES, _write_tools
from test_kept_program_served_run import _run, _seed
from test_kept_programs import _fetch_code, _invoke, _root
from test_kept_programs_search_rank import _count_opens
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import (
    cli,
    contract,
    executor,
    external_config,
    kept_approval,
    kept_programs,
    model_client,
    monty_executor,
    store,
)

_COMMAND = "propose-kept-program-repair"
_PREFIX = f"ad-mcp: {_COMMAND}: "
_RECORD_KEY = "AD_MCP_TOOL_LISTING_RECORD_PATH"
_MODEL_ID = "synthetic-model-id"
_REPO = Path(cli.__file__).resolve().parents[2]
_PINNED_SCHEMA = _tool("")["inputSchema"]
_CHANGED_DESCRIPTION = "changed fetch, now with a limit"
_KEPT = _fetch_code(1)
_REPAIRED = _KEPT.replace('{"n": 1}', '{"n": 1, "limit": 5}')
_STEADY = _KEPT.replace("alpha/fetch", "alpha/steady")


class _Recorder(model_client.StubClient):
    """The stub client, keeping what it was sent; ``failure`` is raised in place of a reply."""

    def __init__(self, reply: dict[str, Any], failure: Exception | None = None) -> None:
        super().__init__([reply])
        self.failure = failure
        self.sent: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []

    def write_code(self, request, tools, code_instructions, failure=None):
        self.sent.append((json.loads(request), list(tools)))
        if self.failure is not None:
            self.invocations += 1
            raise self.failure
        return super().write_code(request, tools, code_instructions, failure)


@dataclass
class _Bench:
    tmp_path: Path
    stubs: Path
    name: str
    monkeypatch: Any
    capsys: Any
    client: _Recorder = field(default_factory=lambda: _Recorder({"code": _REPAIRED}))

    @property
    def out(self) -> Path:
        return self.tmp_path / "repair"

    def propose(self, code: str | None = None, **over: Any) -> tuple[int, str, str]:
        """Run the command with a scripted reply; return exit code, stdout and stderr."""
        if code is not None:
            self.client = _Recorder({"code": code})
        self.monkeypatch.setattr(cli, "_model_client_for", lambda *_: self.client)
        argv = [_COMMAND, over.get("name", self.name), kept_programs.VERSION]
        argv += ["--model", _MODEL_ID, "--out", str(over.get("out", self.out))]
        self.capsys.readouterr()
        rc = _invoke(argv)
        out, err = self.capsys.readouterr()
        assert _MODEL_ID not in out + err
        return rc, out, err

    def summary(self) -> str:
        return (self.out / "summary.txt").read_text(encoding="utf-8")

    def write_tools(self, **tools: dict[str, Any]) -> None:
        path = self.stubs / "alpha" / "tools.json"
        path.write_text(json.dumps(tools), encoding="utf-8")


def _changed_fetch() -> dict[str, Any]:
    properties = {**_PINNED_SCHEMA["properties"], "limit": {"type": "integer"}}
    return {
        **_tool(_CHANGED_DESCRIPTION),
        "inputSchema": {**_PINNED_SCHEMA, "properties": properties},
    }


@pytest.fixture
def bench(tmp_path, monkeypatch, capsys) -> _Bench:
    """One reviewed kept program calling alpha/fetch, whose definition changed after the pin."""
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    monkeypatch.delenv(_RECORD_KEY, raising=False)
    stubs = _setup(tmp_path, monkeypatch, _ENTRIES)
    _write_tools(stubs, fetch="synthetic fetch", steady="synthetic steady")
    _repin(tmp_path, "alpha")
    made = _Bench(tmp_path, stubs, _seed(tmp_path, _KEPT), monkeypatch, capsys)
    made.write_tools(fetch=_changed_fetch(), steady=_tool("synthetic steady"))
    return made


def _state(tmp_path: Path) -> dict[Path, bytes]:
    files = [p for d in ("home", "operator-home") for p in (tmp_path / d).rglob("*")]
    return {p: p.read_bytes() for p in [*files, tmp_path / "pins.json"] if p.is_file()}


def test_success_writes_the_reply_and_runs_nothing(bench):
    """Fails if the proposal is not the reply exactly, the model is asked other than once, the
    request lacks what it needs, or a program is run or a tool called."""
    ran: list[str] = []
    for module, name in ((cli, "_attended_need_run"), (monty_executor, "run"), (executor, "run")):
        bench.monkeypatch.setattr(module, name, lambda *a, _n=name, **k: ran.append(_n))
    rc, out, err = bench.propose()
    proposal, summary = bench.out / "proposal.py", bench.out / "summary.txt"
    assert (rc, err) == (0, "")
    assert out == f"proposal: {proposal.resolve()}\nsummary: {summary.resolve()}\n"
    assert proposal.read_bytes() == _REPAIRED.encode("utf-8")
    assert sorted(bench.out.iterdir()) == [proposal, summary]
    assert not bench.out.resolve().is_relative_to(_REPO)
    assert _MODEL_ID not in bench.summary()
    assert bench.client.invocations == 1
    ((request, offered),) = bench.client.sent
    assert request["program"] == _KEPT
    (used,) = request["tools_used"]
    assert used["tool"] == "alpha/fetch"
    assert used["what_changed"] == ["input_schema_changed", "description_changed"]
    assert used["still_listed"] is True
    assert used["current"]["description"] == _CHANGED_DESCRIPTION
    assert used["current"]["input_schema"] == _changed_fetch()["inputSchema"]
    assert used["earlier"] == {}
    assert "only its fingerprint was recorded" in used["earlier_note"]
    # steady is listed and read-only, but fetch is still there, so only fetch is offered.
    assert [tool["name"] for tool in offered] == ["alpha/fetch"]
    assert _calls(bench.stubs, "alpha") == ""
    assert ran == []


def test_summary_states_what_changed_and_what_was_not_done(bench):
    """Fails if the summary omits the program, the changed tool, its changes, the missing earlier
    definition, the not-run and not-approved statement or the difference."""
    assert bench.propose()[0] == 0
    lines = bench.summary().split("\n")
    assert lines[0] == "This proposal has not been run and has not been approved."
    assert f"kept program: {bench.name} version {kept_programs.VERSION}" in lines
    assert f"kept program code sha256: {contract.code_sha256(_KEPT)}" in lines
    assert f"proposal code sha256: {contract.code_sha256(_REPAIRED)}" in lines
    assert "changed tool: alpha/fetch" in lines
    assert "  - its input schema changed" in lines
    assert "  - its description changed" in lines
    unavailable = "unavailable, because only a fingerprint was recorded"
    assert f"  earlier input schema: {unavailable}" in lines
    assert f"  earlier output schema: {unavailable}" in lines
    diff = lines[lines.index("--- kept program") :]
    assert "-" + _KEPT.split("\n")[1] in diff
    assert "+" + _REPAIRED.split("\n")[1] in diff


def test_stored_state_is_unchanged(bench):
    """Fails if a proposal changes the kept store, the trusted key, any ledger or the pins, or
    creates a tool-listing record."""
    record = bench.tmp_path / "tool-record.json"
    bench.monkeypatch.setenv(_RECORD_KEY, str(record))
    before = _state(bench.tmp_path)
    assert {p.name for p in before} >= {"approval.pub", "pins.json"}
    assert bench.propose()[0] == 0
    assert _state(bench.tmp_path) == before
    assert not record.exists()


def test_proposal_is_served_only_after_its_own_approval(bench):
    """Fails if the kept program's approval, or none, lets the proposal be served, or if a fresh
    approval of its exact content does not."""
    tmp_path, root = bench.tmp_path, _root(bench.tmp_path)
    assert bench.propose()[0] == 0
    text = (bench.out / "proposal.py").read_text(encoding="utf-8")
    original = kept_programs.load(root, bench.name, kept_programs.VERSION)
    name = _seed(tmp_path, text, reviewed=False)
    kept = kept_programs.load(root, name, kept_programs.VERSION)

    def refusal() -> str:
        with pytest.raises(kept_programs.KeptRunRefused) as exc:
            _run(tmp_path, name)
        return exc.value.reason

    assert refusal() == "kept_not_reviewed"
    reused = {**kept, "trust_tier": original["trust_tier"], "approval": original["approval"]}
    store.put(root, reused)
    assert refusal() == "operation_mismatch"
    swapped = {**original, "operation": {**original["operation"], "code": text}}
    verdict = kept_approval.decide(
        swapped, original["approval"], root, external_config.load_upstreams()
    )
    assert verdict == "code_hash_mismatch"
    assert _calls(bench.stubs, "alpha") == ""
    _repin(tmp_path, "alpha")
    store.put(root, reviewed_entry(kept, tmp_path))
    result = _run(tmp_path, name)
    assert (result.ok, result.value) == (True, 1)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("unknown", 'kept_not_found: "absent" "1.0.0"'),
        ("unaffected", "not_affected: no tool this program calls has changed since it was pinned"),
        ("inside", "output_inside_repository"),
        ("symlink", "output_inside_repository"),
        ("exists", "output_exists"),
    ],
)
def test_refused_before_the_model_is_asked(bench, case, reason):
    """Fails if a refused request asks the model, writes anything, or, when the output path is the
    fault, opens an upstream."""
    over: dict[str, Any] = {}
    unique = f"repair-{uuid.uuid4().hex}"
    if case == "unknown":
        over["name"] = "absent"
    elif case == "unaffected":
        _write_tools(bench.stubs, fetch="synthetic fetch", steady="synthetic steady")
    elif case == "inside":
        over["out"] = _REPO / unique
    elif case == "symlink":
        (bench.tmp_path / "link").symlink_to(_REPO, target_is_directory=True)
        over["out"] = bench.tmp_path / "link" / unique
    else:
        bench.out.mkdir()
    opened = _count_opens(bench.monkeypatch)
    assert bench.propose(**over) == (2, "", f"{_PREFIX}{reason}\n")
    assert bench.client.invocations == 0
    assert opened == (["alpha"] if case == "unaffected" else [])
    assert not (_REPO / unique).exists()
    if case == "exists":
        assert list(bench.out.iterdir()) == []
    else:
        assert not bench.out.exists()


def test_unreachable_upstream_is_not_checked(bench):
    """Fails if an upstream that cannot be listed is read as a change or reaches the model."""
    _count_opens(bench.monkeypatch, failing="alpha")
    assert bench.propose() == (2, "", f"{_PREFIX}not_checked: transport_failed\n")
    assert bench.client.invocations == 0
    assert not bench.out.exists()


_TIMED_OUT = model_client.ModelClientError(model_client.ModelClientError.Outcome.TIMED_OUT)


@pytest.mark.parametrize(
    ("client", "reason"),
    [
        (_Recorder({"text": "x"}), "model_failed: malformed"),
        (_Recorder({}, _TIMED_OUT), "model_failed: timed_out"),
        (_Recorder({"code": ""}), "proposal_not_usable: wrap_no_entrypoint"),
        (_Recorder({"code": "def run(tools, args:\n"}), "proposal_not_usable: wrap_not_parseable"),
        (
            _Recorder({"code": "def run(tools, args):\n    return tools.call(args['t'], {})\n"}),
            "proposal_not_usable: wrap_tool_name_not_static",
        ),
        (
            _Recorder({"code": "def run(tools, args):\n    return 1\n"}),
            "proposal_not_usable: calls_no_tool",
        ),
        (_Recorder({"code": _STEADY}), "proposal_not_usable: tool_not_offered"),
        (_Recorder({"code": _KEPT}), "proposal_unchanged"),
    ],
    ids=[
        "malformed",
        "timed_out",
        "empty",
        "syntax",
        "name_not_literal",
        "no_tool",
        "not_offered",
        "unchanged",
    ],
)
def test_model_failure_leaves_nothing(bench, client, reason):
    """Fails if a failed call or an unusable reply is written, retried or quoted on stderr."""
    bench.client = client
    assert bench.propose() == (1, "", f"{_PREFIX}{reason}\n")
    assert client.invocations == 1
    assert not bench.out.exists()


def test_module_level_code_in_the_reply_never_runs(bench):
    """Fails if writing or checking a proposal executes its module-level code."""
    marker = bench.tmp_path / "marker"
    code = f'open({str(marker)!r}, "w").close()\n{_REPAIRED}'
    assert bench.propose(code)[0] == 0
    assert (bench.out / "proposal.py").read_text(encoding="utf-8") == code
    assert not marker.exists()


def test_removed_tool_offers_the_declared_read_only_ones(bench):
    """Fails if a removed tool's upstream does not offer its other declared read-only tools, or
    offers a listed tool the config does not declare read-only."""
    bench.write_tools(steady=_tool("synthetic steady"), undeclared=_tool("synthetic undeclared"))
    assert bench.propose(_STEADY)[0] == 0
    ((request, offered),) = bench.client.sent
    assert [tool["name"] for tool in offered] == ["alpha/steady"]
    (used,) = request["tools_used"]
    assert (used["still_listed"], used["current"]) == (False, None)
    assert used["what_changed"] == ["tool_removed"]
    lines = bench.summary().split("\n")
    assert "  - the upstream no longer lists it" in lines
    assert "tools only the proposal calls: alpha/steady" in lines
    assert "tools only the kept program calls: alpha/fetch" in lines


@pytest.mark.parametrize("pinned", [True, False], ids=["pinned", "different"])
def test_earlier_schema_comes_only_from_a_matching_record(bench, pinned):
    """Fails if the recorded schema that matches the pin does not reach the request and summary,
    or a recorded schema that does not match is used."""
    recorded = _PINNED_SCHEMA if pinned else {"type": "object", "title": "other"}
    change = {
        "seen": "2026-01-01T00:00:00+00:00",
        "fields": ["input_schema"],
        "before": {"input_schema": recorded},
    }
    path = _record(bench.tmp_path, {"fetch": (_changed_fetch()["inputSchema"], [change])})
    before = path.read_bytes()
    bench.monkeypatch.setenv(_RECORD_KEY, str(path))
    assert bench.propose()[0] == 0
    (used,) = bench.client.sent[0][0]["tools_used"]
    assert used["earlier"].get("input_schema") == (_PINNED_SCHEMA if pinned else None)
    shown = (
        json.dumps(_PINNED_SCHEMA, sort_keys=True)
        if pinned
        else "unavailable, because only a fingerprint was recorded"
    )
    assert f"  earlier input schema: {shown}" in bench.summary().split("\n")
    assert path.read_bytes() == before


def test_failed_write_leaves_no_output(bench):
    """Fails if a write failure on the proposal leaves the summary or the directory behind."""
    real, written = store._replace_atomically, []

    def failing(path, data, mode=None):
        written.append(path.name)
        if path.name == "proposal.py":
            raise OSError("synthetic")
        real(path, data, mode=mode)

    bench.monkeypatch.setattr(store, "_replace_atomically", failing)
    assert bench.propose() == (1, "", f"{_PREFIX}output_unwritable\n")
    assert written == ["summary.txt", "proposal.py"]
    assert not bench.out.exists()


def test_control_characters_reach_the_summary_escaped(bench):
    """Fails if a proposal line holding an escape character is shown raw in the summary."""
    line = '    note = "\x1b[2J"'
    assert bench.propose(_REPAIRED.replace("\n", f"\n{line}\n", 1))[0] == 0
    assert "\x1b" not in bench.summary()
    assert json.dumps(f"+{line}") in bench.summary().split("\n")


def test_only_the_cli_imports_the_module():
    """Fails if a served face, or anything but the command line, can reach the proposal code."""
    importing = {
        path.name
        for path in Path(cli.__file__).parent.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.alias) and node.name.split(".")[-1] == "kept_repair")
        or (isinstance(node, ast.ImportFrom) and node.module == "ad_mcp.kept_repair")
    }
    assert importing == {"cli.py"}
