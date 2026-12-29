"""Kept model-written programs: every clean ``ad-mcp run-attended-code`` run is kept once.

The store is ``tmp_path / "home" / "ad-mcp-kept"`` through the conftest ``_home`` seam. The
upstreams are the stdio stubs of tests/test_run_operation_named_upstreams.py; only alpha is
declared allowed for code runs. Hermetic: stdio pipes only, every path under tmp_path, synthetic
data only.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import pytest
from mcp import Client
from test_run_attended_code import _ADMITTED_CODE, _DECLARED, _REPO, _SENTINEL, _breach_code
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import cli, code_wrap, contract, kept_programs, mcp_server, record


@pytest.fixture(autouse=True)
def _opt_in_off(monkeypatch):
    # The attended-run tests set this; run-attended-code ignores it, so one value is enough.
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")


def _root(tmp_path: Path) -> Path:
    return tmp_path / "home" / "ad-mcp-kept"


def _kept_files(tmp_path: Path) -> list[Path]:
    root = _root(tmp_path)
    return sorted(root.glob("*.json")) if root.is_dir() else []


def _invoke(argv: list[str]) -> int:
    try:
        cli.main(argv)
    except SystemExit as exc:
        return int(exc.code)
    return 0


def _write_code(tmp_path: Path, code: str) -> Path:
    path = tmp_path / f"code-{uuid.uuid4().hex}.py"
    path.write_text(code, encoding="utf-8")
    return path


def _run(tmp_path: Path, code: str, *extra: str) -> int:
    rec = tmp_path / "r.jsonl"
    path = _write_code(tmp_path, code)
    return _invoke(["run-attended-code", str(path), "--record", str(rec), *extra])


def _fetch_code(n: int) -> str:
    return (
        "def run(tools, args):\n"
        f'    a = tools.call("alpha/fetch", {{"n": {n}}})\n'
        '    return a["structuredContent"]["n"]\n'
    )


def _ready(tmp_path: Path, monkeypatch) -> Path:
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    return root


def test_clean_run_keeps_one_entry(tmp_path, monkeypatch, capsys):
    """Fails if a clean run is not kept once, at its tier, with its called tools and no value."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _ADMITTED_CODE, f"--arg=n={_SENTINEL}") == 0
    (path,) = _kept_files(tmp_path)
    doc = json.loads(path.read_text(encoding="utf-8"))
    sha = contract.code_sha256(_ADMITTED_CODE)
    assert doc["name"] == "kept.get_" + sha
    assert doc["version"] == "1.0.0"
    assert doc["trust_tier"] == "generated_unreviewed"
    assert doc["code_origin"] == "model_written"
    assert doc["code_sha256"] == sha
    assert doc["called_tools"] == ["alpha/fetch"]
    assert doc["need"] is None
    assert doc["operation"]["code"] == _ADMITTED_CODE
    for kept in _root(tmp_path).rglob("*"):
        if kept.is_file():
            assert str(_SENTINEL) not in kept.read_text(encoding="utf-8")


def test_two_programs_two_entries_no_overwrite(tmp_path, monkeypatch):
    """Fails if a second program overwrites the first or shares its name."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    (first,) = _kept_files(tmp_path)
    first_bytes = first.read_bytes()
    assert _run(tmp_path, _fetch_code(2)) == 0
    files = _kept_files(tmp_path)
    assert len(files) == 2
    names = {json.loads(p.read_text(encoding="utf-8"))["name"] for p in files}
    assert len(names) == 2
    assert first.read_bytes() == first_bytes


def test_same_code_twice_one_entry(tmp_path, monkeypatch):
    """Fails if the same code run twice is kept twice or rewritten."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    (path,) = _kept_files(tmp_path)
    before = path.read_bytes()
    assert _run(tmp_path, _fetch_code(1)) == 0
    assert _kept_files(tmp_path) == [path]
    assert path.read_bytes() == before


def test_raising_run_keeps_nothing(tmp_path, monkeypatch):
    """Fails if a run whose code raises is kept."""
    root = _ready(tmp_path, monkeypatch)
    code = (
        "def run(tools, args):\n"
        '    tools.call("alpha/fetch", {"n": 1})\n'
        '    raise ValueError("synthetic failure")\n'
    )
    assert _run(tmp_path, code) == 1
    assert _calls(root, "alpha") == "fetch\n"
    assert _kept_files(tmp_path) == []


@pytest.mark.parametrize(
    "code",
    [
        _breach_code('tools.call("beta/fetch", {"n": 2})'),
        _breach_code('tools.call("zeta/fetch", {"n": 2})'),
    ],
    ids=["undeclared", "unconfigured"],
)
def test_gate_refused_run_keeps_nothing(tmp_path, monkeypatch, code):
    """Fails if a run with a gate refusal is kept, even though its code caught the refusal."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, code) == 1
    assert _kept_files(tmp_path) == []


def test_need_is_kept(tmp_path, monkeypatch):
    """Fails if each need's program is not kept with its own need text."""
    _ready(tmp_path, monkeypatch)
    rec = tmp_path / "r.jsonl"
    argv = ["run-attended-code", "--record", str(rec)]
    argv += ["--need", "need one", str(_write_code(tmp_path, _fetch_code(1)))]
    argv += ["--need", "need two", str(_write_code(tmp_path, _fetch_code(2)))]
    assert _invoke(argv) == 0
    docs = [json.loads(p.read_text(encoding="utf-8")) for p in _kept_files(tmp_path)]
    by_sha = {doc["code_sha256"]: doc["need"] for doc in docs}
    assert by_sha == {
        contract.code_sha256(_fetch_code(1)): "need one",
        contract.code_sha256(_fetch_code(2)): "need two",
    }


def _run_need(tmp_path: Path, need: str, code: str, *extra: str) -> int:
    rec = tmp_path / "r.jsonl"
    path = _write_code(tmp_path, code)
    return _invoke(["run-attended-code", "--record", str(rec), "--need", need, str(path), *extra])


@pytest.mark.parametrize(
    ("code", "extra"),
    [(_ADMITTED_CODE, [f"--arg=n={_SENTINEL}"]), (_fetch_code(1), [])],
    ids=["with_arg", "without_arg"],
)
def test_single_need_is_kept_exactly(tmp_path, monkeypatch, capsys, code, extra):
    """Fails if a single need is refused, altered when kept, or kept with an argument value."""
    _ready(tmp_path, monkeypatch)
    need = "  Widgets of the Depot "
    assert _run_need(tmp_path, need, code, *extra) == 0
    assert "need_not_stored" not in capsys.readouterr().err
    (path,) = _kept_files(tmp_path)
    text = path.read_text(encoding="utf-8")
    assert json.loads(text)["need"] == need
    assert str(_SENTINEL) not in text
    assert str(_SENTINEL) not in (tmp_path / "r.jsonl").read_text(encoding="utf-8")


def test_single_need_is_found_by_word(tmp_path, monkeypatch, capsys):
    """Fails if a program kept from a single need is not listed or found by a word of it."""
    _ready(tmp_path, monkeypatch)
    assert _run_need(tmp_path, "  Widgets of the Depot ", _fetch_code(1)) == 0
    name = kept_programs.kept_name(contract.code_sha256(_fetch_code(1)))
    capsys.readouterr()
    assert _invoke(["list-kept-programs"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert "Widgets" in json.loads(line)["need"]
    assert [p["name"] for p in kept_programs.search(_root(tmp_path), "widgets")] == [name]

    async def served_search():
        async with Client(mcp_server.build_server(None, None)) as client:
            return await client.call_tool(mcp_server.KEPT_SEARCH_TOOL, {"word": "widgets"})

    result = asyncio.run(served_search())
    assert not result.is_error
    assert [p["name"] for p in result.structured_content["programs"]] == [name]


def test_already_kept_need_is_not_stored(tmp_path, monkeypatch, capsys):
    """Fails if a second need rewrites the kept file or is dropped without one line saying so."""
    _ready(tmp_path, monkeypatch)
    assert _run_need(tmp_path, "first", _fetch_code(1)) == 0
    (path,) = _kept_files(tmp_path)
    before = path.read_bytes()
    capsys.readouterr()
    assert _run_need(tmp_path, "second", _fetch_code(1)) == 0
    captured = capsys.readouterr()
    assert _kept_files(tmp_path) == [path]
    assert path.read_bytes() == before
    lines = captured.out.splitlines() + captured.err.splitlines()
    assert len([line for line in lines if "need_not_stored" in line]) == 1


def test_run_without_need_is_unchanged(tmp_path, monkeypatch, capsys):
    """Fails if a run with no stated need changes its events, ids, output or kept need."""
    _ready(tmp_path, monkeypatch)
    capsys.readouterr()
    assert _run(tmp_path, _ADMITTED_CODE, f"--arg=n={_SENTINEL}") == 0
    assert capsys.readouterr().out == f"{json.dumps(_SENTINEL)}\n"
    (path,) = _kept_files(tmp_path)
    assert json.loads(path.read_text(encoding="utf-8"))["need"] is None
    events = record.read(tmp_path / "r.jsonl")
    assert [e["kind"] for e in events] == ["demand", "tool_call", "attempt", "result"]
    assert {e["session_id"] for e in events} == {code_wrap.DEFAULT_SESSION_ID}
    assert {e["task_id"] for e in events} == {"cli-task"}
    assert _run(tmp_path, _ADMITTED_CODE, f"--arg=n={_SENTINEL}") == 0
    captured = capsys.readouterr()
    assert "need_not_stored" not in captured.out + captured.err


def test_default_store_outside_repository(monkeypatch):
    """Fails if the default kept store lies inside the repository."""
    monkeypatch.setattr(kept_programs, "_home", Path.home)
    assert not kept_programs.store_root().resolve().is_relative_to(_REPO.resolve())


def test_keep_error_does_not_fail_run(tmp_path, monkeypatch, capsys):
    """Fails if a store error changes the run's stdout or exit code, or is not reported."""
    _ready(tmp_path, monkeypatch)

    def broken_keep(*_args, **_kwargs):
        raise OSError("synthetic store failure")

    monkeypatch.setattr(kept_programs, "keep", broken_keep)
    assert _run(tmp_path, _ADMITTED_CODE, f"--arg=n={_SENTINEL}") == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == _SENTINEL
    assert "ad-mcp: run-attended-code: keep_failed: OSError" in captured.err


def test_list_after_run_in_fresh_call(tmp_path, monkeypatch, capsys):
    """Fails if a later list-kept-programs call does not show the kept program's listed fields."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _ADMITTED_CODE, f"--arg=n={_SENTINEL}") == 0
    capsys.readouterr()
    assert _invoke(["list-kept-programs"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    entry = json.loads(line)
    sha = contract.code_sha256(_ADMITTED_CODE)
    assert set(entry) == set(kept_programs.LISTED_FIELDS)
    assert entry == {
        "name": "kept.get_" + sha,
        "version": "1.0.0",
        "trust_tier": "generated_unreviewed",
        "code_origin": "model_written",
        "code_sha256": sha,
        "called_tools": ["alpha/fetch"],
        "need": None,
    }


def test_list_two_programs_and_dedup(tmp_path, monkeypatch, capsys):
    """Fails if two programs plus a repeat do not list as exactly two sorted lines."""
    _ready(tmp_path, monkeypatch)
    for n in (1, 2, 1):
        assert _run(tmp_path, _fetch_code(n)) == 0
    capsys.readouterr()
    assert _invoke(["list-kept-programs"]) == 0
    names = [json.loads(line)["name"] for line in capsys.readouterr().out.splitlines()]
    expected = {"kept.get_" + contract.code_sha256(_fetch_code(n)) for n in (1, 2)}
    assert len(names) == 2
    assert set(names) == expected
    assert names == sorted(names)


def test_list_missing_and_empty_store(tmp_path, capsys):
    """Fails if listing a missing or empty store prints anything, fails, or writes."""
    root = _root(tmp_path)
    assert _invoke(["list-kept-programs"]) == 0
    assert capsys.readouterr().out == ""
    assert not root.exists()
    root.mkdir(parents=True)
    assert _invoke(["list-kept-programs"]) == 0
    assert capsys.readouterr().out == ""
    assert list(root.iterdir()) == []


def test_list_bad_file(tmp_path, capsys):
    """Fails if a damaged kept file is not named on stderr with exit 1, or is changed."""
    root = _root(tmp_path)
    root.mkdir(parents=True)
    bad = root / "x.json"
    bad.write_bytes(b"not json")
    with pytest.raises(SystemExit) as exc:
        cli.main(["list-kept-programs"])
    assert exc.value.code == 1
    assert "ad-mcp: list-kept-programs: bad_file: x.json: not_json" in capsys.readouterr().err
    assert bad.read_bytes() == b"not json"


def test_called_tools_filters_session_and_task():
    """Fails if called_tools keeps another session's, task's or kind's tool, or repeats one."""
    events = [
        {"kind": "tool_call", "session_id": "s", "task_id": "t", "tool": "beta/fetch"},
        {"kind": "tool_call", "session_id": "s", "task_id": "t", "tool": "alpha/fetch"},
        {"kind": "tool_call", "session_id": "s", "task_id": "t", "tool": "alpha/fetch"},
        {"kind": "tool_call", "session_id": "other", "task_id": "t", "tool": "gamma/fetch"},
        {"kind": "tool_call", "session_id": "s", "task_id": "other", "tool": "gamma/list"},
        {"kind": "refusal", "session_id": "s", "task_id": "t", "tool": "zeta/fetch"},
        {"kind": "tool_call", "session_id": "s", "task_id": "t", "tool": 7},
    ]
    assert kept_programs.called_tools(events, "s", "t") == ["alpha/fetch", "beta/fetch"]
