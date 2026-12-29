"""The record guard: a caller-given record or store location that resolves inside the
repository is refused before anything is written, run or served."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from ad_mcp import a2a_face, cli, cs_task_replay, demo, mcp_server, promotion, record

REPO = Path(__file__).resolve().parents[1]
REFUSED = "output_inside_repository"
_HANDLERS = (
    "_run_example",
    "_run_operation",
    "_run_submitted_code",
    "_promote_operation",
    "_demo",
    "_serve_stdio",
    "_serve_a2a",
    "_record_empty_binding",
)


@pytest.fixture
def name():
    """A unique folder name inside the repository that every test must leave absent."""
    unique = f"record-guard-{uuid4().hex}"
    yield unique
    created = (REPO / unique).exists()
    if created:
        shutil.rmtree(REPO / unique)
    assert not created, f"test wrote inside the repository: {unique}"


@pytest.fixture(autouse=True)
def _no_record_setting(monkeypatch):
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)


def _boom(*_args, **_kwargs):
    raise AssertionError("seam called on a refused run")


def _block_seams(monkeypatch) -> None:
    for handler in _HANDLERS:
        monkeypatch.setattr(cli, handler, _boom)
    monkeypatch.setattr(record, "append", _boom)


def _argv(command: str, option: str, target: str, out: Path) -> list[str]:
    """The command line with ``target`` at ``option`` and every other path under ``out``;
    option ``env`` puts the record in AD_MCP_RECORD_PATH instead (set by the caller)."""
    record_path = target if option == "record" else str(out / "r.jsonl")
    store_path = target if option == "store" else str(out / "store")
    if command == "run-example":
        return ["run-example"] if option == "env" else ["run-example", "--record", record_path]
    if command in ("run-operation", "run-submitted-code"):
        return [command, str(out / "op.json"), "--record", record_path]
    if command == "promote-operation":
        return [
            command,
            "--store",
            store_path,
            "--record",
            record_path,
            "--session",
            "s",
            "--name",
            "n",
            "--version",
            "1.0.0",
            "--owner",
            "o",
        ]
    if command == "demo":
        return [command, "--store", store_path, "--record", record_path]
    return [command, "--record", record_path]


def _spell(spelling: str, name: str, leaf: str, tmp_path: Path, monkeypatch) -> str:
    if spelling == "absolute":
        return str(REPO / name / leaf)
    if spelling == "symlink":
        link = tmp_path / "link"
        link.symlink_to(REPO, target_is_directory=True)
        return str(link / name / leaf)
    monkeypatch.chdir(REPO)
    return str(Path(name) / leaf)


def test_inside_repository_helper(tmp_path, monkeypatch, name):
    link = tmp_path / "link"
    link.symlink_to(REPO, target_is_directory=True)
    assert cs_task_replay.inside_repository(REPO)
    assert cs_task_replay.inside_repository(REPO / name / "r.jsonl")
    assert cs_task_replay.inside_repository(Path(f"{link}/{name}/r.jsonl"))
    assert not cs_task_replay.inside_repository(tmp_path / "out" / "r.jsonl")
    monkeypatch.chdir(REPO)
    assert cs_task_replay.inside_repository(Path(name) / "r.jsonl")


_CASES = [
    ("run-example", "record"),
    ("run-example", "env"),
    ("run-operation", "record"),
    ("run-submitted-code", "record"),
    ("promote-operation", "store"),
    ("promote-operation", "record"),
    ("demo", "store"),
    ("demo", "record"),
    ("serve-stdio", "record"),
    ("serve-a2a", "record"),
]


@pytest.mark.parametrize("spelling", ["absolute", "symlink", "relative"])
@pytest.mark.parametrize(("command", "option"), _CASES)
def test_inside_location_refused(command, option, spelling, tmp_path, monkeypatch, capsys, name):
    out = tmp_path / "out"
    leaf = "store" if option == "store" else "r.jsonl"
    target = _spell(spelling, name, leaf, tmp_path, monkeypatch)
    if option == "env":
        monkeypatch.setenv("AD_MCP_RECORD_PATH", target)
    _block_seams(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        cli.main(_argv(command, option, target, out))
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == f"ad-mcp: {command}: {REFUSED}\n"
    assert captured.out == ""
    assert not (REPO / name).exists()
    assert not out.exists()


@pytest.mark.parametrize(
    "argv_tail",
    [
        ["demo", "--store", "STORE", "--record", "RECORD"],
        ["run-example", "--record", "RECORD", "--stdio-transport"],
    ],
)
def test_derived_server_record_inside_refused(argv_tail, tmp_path, monkeypatch, capsys, name):
    out = tmp_path / "out"
    out.mkdir()
    record_path = out / "r.jsonl"
    server = cli._server_record_path(record_path)
    assert server == out / "r.server.jsonl"
    server.symlink_to(REPO / name / "s.jsonl")
    argv = [
        {"STORE": str(out / "store"), "RECORD": str(record_path)}.get(part, part)
        for part in argv_tail
    ]
    _block_seams(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == f"ad-mcp: {argv[0]}: {REFUSED}\n"
    assert captured.out == ""
    assert not (REPO / name).exists()
    assert sorted(p.name for p in out.iterdir()) == ["r.server.jsonl"]


@pytest.mark.parametrize(
    ("command", "option"),
    [
        ("run-example", "record"),
        ("run-example", "env"),
        ("run-operation", "record"),
        ("run-submitted-code", "record"),
        ("demo", "record"),
    ],
)
def test_inside_record_refused_before_empty_binding(
    command, option, tmp_path, monkeypatch, capsys, name
):
    assert command in cli._BINDING_COMMANDS
    target = str(REPO / name / "r.jsonl")
    if option == "env":
        monkeypatch.setenv("AD_MCP_RECORD_PATH", target)
    appended: list = []
    monkeypatch.setattr(record, "append", lambda *a, **k: appended.append(a))
    argv = [*_argv(command, option, target, tmp_path / "out"), "--account-binding", ""]
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert err == f"ad-mcp: {command}: {REFUSED}\n"
    assert "account_binding_empty" not in err
    assert appended == []
    assert not (REPO / name).exists()


def _recorder(calls: list, value=None):
    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return value

    return fake


@pytest.mark.parametrize(
    ("command", "module", "attr", "value"),
    [
        ("serve-stdio", mcp_server, "serve", None),
        ("serve-a2a", a2a_face, "serve", None),
        ("demo", demo, "run_demo", {}),
        ("promote-operation", promotion, "promote", {}),
        ("run-operation", cli, "_run_operation", None),
        ("run-submitted-code", cli, "_run_submitted_code", None),
    ],
)
def test_outside_locations_proceed(command, module, attr, value, tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    calls: list = []
    monkeypatch.setattr(module, attr, _recorder(calls, value))
    cli.main(_argv(command, "record", str(out / "r.jsonl"), out))
    assert len(calls) == 1
    assert REFUSED not in capsys.readouterr().err


@pytest.mark.parametrize("option", ["record", "env"])
def test_run_example_outside_runs_for_real(option, tmp_path, monkeypatch, capsys):
    record_path = tmp_path / "out" / "r.jsonl"
    if option == "env":
        monkeypatch.setenv("AD_MCP_RECORD_PATH", str(record_path))
    cli.main(_argv("run-example", option, str(record_path), tmp_path / "out"))
    json.loads(capsys.readouterr().out)
    assert record_path.exists()


def test_unresolvable_record_left_to_the_command(tmp_path, monkeypatch, capsys):
    first, second = tmp_path / "a", tmp_path / "b"
    first.symlink_to(second)
    second.symlink_to(first)
    calls: list = []
    monkeypatch.setattr(mcp_server, "serve", _recorder(calls))
    cli.main(["serve-stdio", "--record", str(first)])
    assert len(calls) == 1
    assert REFUSED not in capsys.readouterr().err
