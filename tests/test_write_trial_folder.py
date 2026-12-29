"""``ad-mcp write-trial-folder``: the folder, the printed settings and each refusal.

Hermetic: files under the test's own temporary folder; the only child process is the bundled
server over stdio.
"""

import json
import os
import shlex
from pathlib import Path

import pytest

from ad_mcp import cli, external_config, tool_pins

ROOT = Path(__file__).resolve().parents[1]
PIN_ENV = "AD_MCP_TOOL_PIN_PATH"
REFUSED_NAME = "trial-folder-refusal-target"


@pytest.fixture(autouse=True)
def _no_inherited_settings(monkeypatch):
    for name in list(os.environ):
        if name.startswith("AD_MCP_") or name == "PYTHONPATH":
            monkeypatch.delenv(name)


def _run(*argv):
    """0, or the code of the SystemExit the command raised."""
    try:
        cli.main([str(arg) for arg in argv])
    except SystemExit as stop:
        return stop.code
    return 0


def _assert_refused(capsys, target, reason):
    assert _run("write-trial-folder", target) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"ad-mcp: write-trial-folder: {reason}\n"


def _snapshot(folder):
    return {p: p.read_bytes() if p.is_file() else None for p in folder.rglob("*")}


def test_the_printed_settings_make_list_pin_and_task_check_work(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert _run("write-trial-folder", "it's a trial") == 0
    folder = tmp_path / "it's a trial"
    assert {p.name for p in folder.iterdir()} == {
        "database.sql",
        "tasks.json",
        "external-server.json",
    }
    settings = {}
    for line in capsys.readouterr().out.splitlines():
        keyword, assignment = shlex.split(line)
        assert keyword == "export"
        name, value = assignment.split("=", 1)
        assert name not in settings
        settings[name] = value
    assert set(settings) == {external_config.CONFIG_ENV, PIN_ENV}
    assert all(Path(value).is_absolute() for value in settings.values())

    # The server must start from an unrelated folder, even one holding another ad_mcp package.
    elsewhere = tmp_path / "elsewhere"
    decoy = elsewhere / "ad_mcp" / "__init__.py"
    decoy.parent.mkdir(parents=True)
    decoy.write_text("raise RuntimeError('decoy imported')\n", encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)

    assert external_config.load_upstreams()["database"].code_runs_allowed is True

    assert _run("list-upstream-tools") == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("database query read_only=true read_only_source=config ")

    assert _run("repin-tools", "database") == 0
    assert json.loads(capsys.readouterr().out)["upstream"] == "database"

    assert _run("list-upstream-tools") == 0
    assert " admission=admitted " in capsys.readouterr().out

    assert _run("check-real-upstream-tasks", folder / "tasks.json") == 0
    assert len(capsys.readouterr().out.splitlines()) == 8


def test_a_folder_pinned_before_the_output_schema_is_reported_and_works_once_repinned(
    tmp_path, monkeypatch, capsys
):
    """Fails if a pin without the output schema is not reported, or repinning does not cure it."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    folder = tmp_path / "trial"
    pins = folder / "tool-pins.json"
    assert _run("write-trial-folder", folder) == 0
    monkeypatch.setenv(external_config.CONFIG_ENV, str(folder / "external-server.json"))
    monkeypatch.setenv(PIN_ENV, str(pins))
    program = folder / "count.py"
    program.write_text(
        "def run(tools, args):\n"
        '    reply = tools.call("database/query", {"sql": "SELECT COUNT(*) FROM shipments"})\n'
        '    return reply["structuredContent"]["rows"][0][0]\n',
        encoding="utf-8",
    )
    run_program = ("run-attended-code", program, "--record", folder / "record.jsonl")
    assert _run("repin-tools", "database") == 0
    assert _run(*run_program) == 0

    # A tool listed without an output schema is pinned as the hash of null.
    recorded = tool_pins.read_pins(pins, "database")
    recorded["query"]["output_schema"] = tool_pins._sha256(None)
    tool_pins.write_pins(pins, "database", recorded)
    capsys.readouterr()

    assert _run(*run_program) == 1
    assert "failed: code_run_pin_mismatch" in capsys.readouterr().err

    assert _run("impact-report", "--store", tmp_path / "store") == 0
    [kept] = json.loads(capsys.readouterr().out)["kept_programs"]
    assert kept["tools"] == [{"tool": "database/query", "reasons": ["output_schema_changed"]}]

    assert _run("repin-tools", "database") == 0
    assert json.loads(capsys.readouterr().out) == {
        "upstream": "database",
        "accepted": [{"tool": "query", "reasons": ["output_schema_changed"]}],
    }

    assert _run(*run_program) == 0
    assert json.loads(capsys.readouterr().out) == 480


@pytest.mark.parametrize("existing", ["empty_folder", "folder_with_file", "regular_file"])
def test_refuses_a_target_that_exists_and_leaves_it_unchanged(tmp_path, capsys, existing):
    target = tmp_path / "trial"
    if existing == "regular_file":
        target.write_text("kept", encoding="utf-8")
    else:
        target.mkdir()
        if existing == "folder_with_file":
            (target / "database.sql").write_text("kept", encoding="utf-8")
    before = _snapshot(tmp_path)
    _assert_refused(capsys, target, "output_exists")
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("kind", ["absolute", "relative", "symlinked_parent"])
def test_refuses_a_target_inside_the_repository(tmp_path, monkeypatch, capsys, kind):
    if kind == "absolute":
        target = ROOT / REFUSED_NAME
    elif kind == "relative":
        monkeypatch.chdir(ROOT / "docs")
        target = Path("..") / REFUSED_NAME
    else:
        link = tmp_path / "link"
        link.symlink_to(ROOT, target_is_directory=True)
        target = link / REFUSED_NAME
    _assert_refused(capsys, target, "output_inside_repository")
    assert not (ROOT / REFUSED_NAME).exists()


def test_a_failed_write_is_reported_and_prints_no_setting(tmp_path, monkeypatch, capsys):
    write_text = Path.write_text

    def failing(self, *args, **kwargs):
        if self.name == "tasks.json":
            raise OSError("no space left")
        return write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", failing)
    target = tmp_path / "trial"
    _assert_refused(capsys, target, "output_unwritable")
    assert [p.name for p in target.iterdir()] == ["database.sql"]


def test_setup_doc_names_the_command():
    text = (ROOT / "docs" / "SETUP.md").read_text(encoding="utf-8")
    after_marker = text.split("<!-- trial-folder:command -->\n", 1)[1]
    assert after_marker.startswith("```")
    argv = shlex.split(after_marker.split("```", 2)[1])
    assert argv[:3] == ["uv", "run", "ad-mcp"]
    assert cli._build_parser().parse_args(argv[3:]).command == "write-trial-folder"
