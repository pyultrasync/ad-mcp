"""docs/SETUP.md is the setup document of record; its checkable claims are held true here."""

import argparse
import asyncio
import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import operator_terminal
import pytest
from dotenv import dotenv_values
from mcp import Client, StdioServerParameters, stdio_client

from ad_mcp import (
    account_scope,
    cli,
    cs_arm_matrix,
    data_flow_exit,
    demo,
    erase_records,
    external_config,
    http_transport,
    kept_programs,
    list_upstream_tools,
    mcp_server,
    operation_file,
    settings,
    spend_ledger,
    tool_pins,
    upstream_capture,
    upstream_startup,
)

ROOT = Path(__file__).resolve().parents[1]
SETUP = (ROOT / "docs" / "SETUP.md").read_text()


def _ci_run_steps() -> list[str]:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    return [m.group(1).strip() for m in re.finditer(r"^\s*- run: (.+)$", ci, re.MULTILINE)]


def _setup_gate() -> list[str]:
    block = SETUP.split("## The gate", 1)[1].split("```", 2)[1]
    return [line.strip() for line in block.strip().splitlines() if line.strip()]


TEMPLATE = (ROOT / ".env.example").read_text()


def _template_settings(text: str) -> list[str]:
    """Every setting name in an env template, active (`KEY=`) or commented out (`# KEY=`).

    A line counts only when, after removing one leading `# `, the text before its first `=`
    is an upper-case identifier; prose comment lines never are.
    """
    names = []
    for line in text.splitlines():
        body = line.removeprefix("# ")
        key, sep, _ = body.partition("=")
        if sep and key.isidentifier() and key == key.upper():
            names.append(key)
    return names


def _undocumented(template: str, setup: str) -> list[str]:
    return [key for key in _template_settings(template) if f"`{key}`" not in setup]


def test_the_documented_gate_is_the_one_ci_runs():
    """Fails if docs/SETUP.md and .github/workflows/ci.yml name different gate commands."""
    assert _setup_gate() == _ci_run_steps()


def test_every_template_setting_is_documented():
    """Fails if a key, active or commented out, is in .env.example without a matching entry
    in docs/SETUP.md."""
    assert _undocumented(TEMPLATE, SETUP) == []


def test_the_parser_reads_active_and_commented_settings():
    """Fails if the template parser stops seeing a commented-out opt-in or an active key."""
    names = _template_settings(TEMPLATE)
    assert names == [
        "AD_MCP_RECORD_PATH",
        "AD_MCP_PROVENANCE_DIR",
        "AD_MCP_CONTAINER_EXECUTOR",
        "AD_MCP_MONTY_EXECUTOR",
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
        "AD_MCP_A2A_FACE",
        "AD_MCP_TOOL_LISTING_RECORD_PATH",
        "AD_MCP_TOOL_PIN_PATH",
        "AD_MCP_CAPTURE_FILE",
        "AD_MCP_RETURN_SIZE_LIMIT_BYTES",
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_DATA_FLOW_CHECK",
        "AD_MCP_RECORD_RETENTION_DAYS",
    ]
    assert set(dotenv_values(ROOT / ".env.example")) <= set(names)


def test_the_parser_ignores_prose_comments():
    """Fails if a prose comment line mentioning `KEY=` is read as a setting."""
    text = "# because python-dotenv reads `KEY=  # comment` as the comment text.\n# Opt-in.\n"
    assert _template_settings(text) == []


def test_a_commented_setting_missing_from_the_document_is_caught():
    """Fails if removing a commented-out opt-in from docs/SETUP.md would go unnoticed."""
    key = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
    assert _undocumented(TEMPLATE, SETUP.replace(f"`{key}`", "")) == [key]


_DEMO_STEPS = ("run", "store-files", "store", "record")
_PATH_OPTIONS = frozenset({"--store", "--record"})
_RECORDS_HOME = "$HOME/ad-mcp-records"
_RECORD_PREFIXES = (_RECORDS_HOME + "/", "$HOME/ad-mcp-trial/")
_DEMO_DIR = f"{_RECORDS_HOME}/demo"


def _marked_block(text: str, name: str) -> str:
    marker = f"<!-- {name} -->\n```\n"
    assert text.count(marker) == 1, f"marker {name} missing or repeated"
    return text.split(marker, 1)[1].split("\n```", 1)[0]


def _command(text: str, step: str) -> list[str]:
    block = _marked_block(text, f"demo:{step}:command")
    assert len(block.splitlines()) == 1
    return shlex.split(block)


def _expected(text: str, step: str) -> str:
    return _marked_block(text, f"demo:{step}:output")


def _cli_argv(tokens: list[str]) -> list[str]:
    assert tokens[:3] == ["uv", "run", "ad-mcp"]
    return tokens[3:]


def _rebased(argv: list[str], root: Path) -> list[str]:
    rebased = list(argv)
    for i in range(1, len(argv)):
        if argv[i - 1] in _PATH_OPTIONS:
            assert argv[i].startswith(_RECORDS_HOME + "/")
            rebased[i] = str(root) + argv[i][len(_RECORDS_HOME):]
    return rebased


def _run_cli(argv: list[str]) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli.main(argv)
    return buf.getvalue()


@pytest.fixture(scope="module")
def demo_outputs(tmp_path_factory) -> dict[str, str]:
    """Runs every documented demo command once, under a temp folder, and keeps its stdout."""
    root = tmp_path_factory.mktemp("setup_demo")
    out = {}
    out["run"] = _run_cli(_rebased(_cli_argv(_command(SETUP, "run")), root))
    assert _command(SETUP, "store-files") == ["ls", f"{_DEMO_DIR}/store"]
    out["store-files"] = "".join(
        f"{p.name}\n" for p in sorted((root / "demo" / "store").iterdir())
    )
    out["store"] = _run_cli(_rebased(_cli_argv(_command(SETUP, "store")), root))
    tokens = _command(SETUP, "record")
    assert tokens[:4] == ["uv", "run", "python", "-c"] and len(tokens) == 5
    assert _RECORDS_HOME in tokens[4]
    out["record"] = subprocess.run(
        [sys.executable, "-c", tokens[4].replace(_RECORDS_HOME, str(root))],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    return out


def test_the_demo_entry_point_and_documented_options_exist():
    """Fails if `ad-mcp` stops pointing at the CLI or a documented demo option is unknown."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["scripts"]["ad-mcp"] == "ad_mcp.cli:main"
    for step in ("run", "store"):
        args = cli._build_parser().parse_args(_cli_argv(_command(SETUP, step)))
        assert args.command == {"run": "demo", "store": "list-operations"}[step]


@pytest.mark.parametrize("step", _DEMO_STEPS)
def test_each_documented_demo_output_is_what_the_demo_produces(demo_outputs, step):
    """Fails if a documented demo output differs by any character from what the demo prints."""
    assert demo_outputs[step] == _expected(SETUP, step) + "\n"


def test_a_renamed_demo_option_is_caught():
    """Fails if a documented demo option the CLI does not accept would go unnoticed."""
    mutated = SETUP.replace('--store "$HOME', '--stores "$HOME')
    assert mutated != SETUP
    bad = _cli_argv(_command(mutated, "run"))
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(bad)


def test_a_changed_expected_value_is_caught(demo_outputs):
    """Fails if a wrong value in the documented demo output would go unnoticed."""
    mutated = SETUP.replace("134999", "134998")
    assert mutated != SETUP
    assert demo_outputs["run"] != _expected(mutated, "run") + "\n"


def test_a_missing_marker_fails_loudly():
    """Fails if a removed demo marker is not reported by its name."""
    with pytest.raises(AssertionError, match="demo:run:command"):
        _marked_block(SETUP.replace("<!-- demo:run:command -->", ""), "demo:run:command")


def _record_and_store_values(text: str) -> list[str]:
    values = []
    for block in text.split("```")[1::2]:
        for line in block.splitlines():
            try:
                tokens = shlex.split(line)
            except ValueError:
                continue
            for i, token in enumerate(tokens):
                if token in _PATH_OPTIONS and i + 1 < len(tokens):
                    values.append(tokens[i + 1])
                if token.startswith("AD_MCP_RECORD_PATH="):
                    values.append(token.split("=", 1)[1])
    return values


def _inside_repository_examples(text: str) -> list[str]:
    found = [v for v in _record_and_store_values(text) if not v.startswith(_RECORD_PREFIXES)]
    if "records/" in text.replace(_RECORDS_HOME + "/", ""):
        found.append("records/")
    return found


def test_no_record_or_store_example_points_inside_the_repository():
    """Fails if a documented record or store example is missing or points inside the repository."""
    assert _record_and_store_values(SETUP) != []
    assert _inside_repository_examples(SETUP) == []


def test_the_steps_name_the_one_outside_location():
    """Fails if docs/SETUP.md stops naming the one folder outside the repository for records."""
    assert f"one folder outside the repository, `{_RECORDS_HOME}`" in _flat(SETUP)


def test_an_in_repository_record_example_is_caught():
    """Fails if a store example moved back inside the repository would go unnoticed."""
    mutated = SETUP.replace(f"{_RECORDS_HOME}/demo/store", "records/demo/store", 1)
    assert mutated != SETUP
    assert _inside_repository_examples(mutated) != []


def test_the_tests_statement_names_the_local_synthetic_server():
    """Fails if docs/SETUP.md stops saying some tests start the local synthetic MCP server."""
    assert "no real MCP server" not in SETUP
    assert "repository's own synthetic MCP server" in SETUP
    assert "as a local child process" in SETUP


_REPO_PLACEHOLDER = "/ABSOLUTE/PATH/TO/ad-mcp"
_UV_PLACEHOLDER = "/ABSOLUTE/PATH/TO/uv"
_CLIENT_MARKERS = ("clients:claude-code:entry", "clients:claude-desktop:entry")
_CLAUDE_CODE_ENTRY = (
    "claude mcp add --transport stdio ad-mcp -- "
    "uv --directory /ABSOLUTE/PATH/TO/ad-mcp run ad-mcp serve-stdio"
)
_CLAUDE_DESKTOP_ENTRY = {
    "mcpServers": {
        "ad-mcp": {
            "command": _UV_PLACEHOLDER,
            "args": ["--directory", _REPO_PLACEHOLDER, "run", "ad-mcp", "serve-stdio"],
        }
    }
}


def _client_entry(marker: str) -> str:
    return _marked_block(SETUP, marker)


def _server_cli_argv(command: str, args: list[str]) -> list[str]:
    """The ad-mcp argv a client entry starts: `uv --directory <clone> run ad-mcp ...`."""
    assert command in ("uv", _UV_PLACEHOLDER)
    assert args[:4] == ["--directory", _REPO_PLACEHOLDER, "run", "ad-mcp"]
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["scripts"]["ad-mcp"] == "ad_mcp.cli:main"
    return args[4:]


def _has_record_argument(entry: str) -> bool:
    return "record" in entry.lower()


def test_the_claude_code_entry_is_the_pinned_one():
    """Fails if the documented Claude Code entry differs from the pinned command line."""
    assert _client_entry("clients:claude-code:entry") == _CLAUDE_CODE_ENTRY


def test_the_claude_desktop_entry_is_the_pinned_one():
    """Fails if the documented Claude Desktop entry differs from the pinned JSON."""
    assert json.loads(_client_entry("clients:claude-desktop:entry")) == _CLAUDE_DESKTOP_ENTRY


def test_the_claude_code_entry_starts_the_stdio_server():
    """Fails if the Claude Code entry stops resolving to `serve-stdio` with no record."""
    tokens = shlex.split(_client_entry("clients:claude-code:entry"))
    assert tokens[:7] == ["claude", "mcp", "add", "--transport", "stdio", "ad-mcp", "--"]
    argv = _server_cli_argv(tokens[7], tokens[8:])
    assert argv == ["serve-stdio"]
    parsed = cli._build_parser().parse_args(argv)
    assert parsed.command == "serve-stdio" and parsed.record is None


def test_the_claude_desktop_entry_starts_the_stdio_server():
    """Fails if the Claude Desktop entry stops resolving to `serve-stdio` with no record."""
    entry = _client_entry("clients:claude-desktop:entry")
    server = json.loads(entry)["mcpServers"]["ad-mcp"]
    assert isinstance(server["command"], str)
    assert isinstance(server["args"], list) and all(isinstance(a, str) for a in server["args"])
    argv = _server_cli_argv(server["command"], server["args"])
    assert argv == ["serve-stdio"]
    parsed = cli._build_parser().parse_args(argv)
    assert parsed.command == "serve-stdio" and parsed.record is None


@pytest.mark.parametrize("marker", _CLIENT_MARKERS)
def test_no_client_entry_carries_a_record_argument_or_writes(marker):
    """Fails if a client entry gains a record argument or the writes setting."""
    entry = _client_entry(marker)
    assert not _has_record_argument(entry)
    assert "AD_MCP_WRITES_ENABLED" not in entry


def test_a_client_entry_with_a_record_argument_is_caught():
    """Fails if a record argument added to a client entry would go unnoticed."""
    assert _has_record_argument(_CLAUDE_CODE_ENTRY + " --record x")


@pytest.mark.parametrize("marker", _CLIENT_MARKERS)
def test_a_missing_client_entry_fails_loudly(marker):
    """Fails if a removed client entry marker is not reported by its name."""
    with pytest.raises(AssertionError, match=marker):
        _marked_block(SETUP.replace(f"<!-- {marker} -->", ""), marker)


_EXTERNAL_SECTION = SETUP.split("## External Streamable HTTP server", 1)[1].split("\n## ", 1)[0]


def _external_config(text: str) -> dict:
    return json.loads(_marked_block(text, "external:config"))


def _external_argv(text: str, step: str) -> list[str]:
    block = _marked_block(text, f"external:{step}:command")
    assert len(block.splitlines()) == 1
    return _cli_argv(shlex.split(block))


def _load_documented(text, tmp_path):
    cfg = _external_config(text)
    path = tmp_path / external_config.CONFIG_FILENAME
    path.write_text(json.dumps(cfg))
    env = {external_config.CONFIG_ENV: str(path), cfg["credential"]["env"]: "placeholder"}
    return external_config.load(env, repo_root=ROOT)


def test_the_documented_external_config_loads(tmp_path):
    """Fails if the config block in docs/SETUP.md is not accepted by external_config.load."""
    loaded = _load_documented(SETUP, tmp_path)
    assert isinstance(loaded, external_config.ExternalServerConfig)


def test_the_documented_external_config_is_placeholder_only():
    """Fails if the documented config uses a host outside .invalid or a non-reference credential."""
    cfg = _external_config(SETUP)
    assert urlsplit(cfg["endpoint"]).hostname.endswith(".invalid")
    assert list(cfg["credential"]) == ["env"]


def test_the_external_section_names_the_switch_and_says_off_by_default():
    """Fails if the external section stops naming the switch variable or saying off by default."""
    assert f"`{external_config.CONFIG_ENV}`" in _EXTERNAL_SECTION
    assert "off by default" in _EXTERNAL_SECTION


def test_the_external_section_states_the_https_or_loopback_rule():
    """Fails if the external section stops saying plain http is only for loopback hosts."""
    assert "`127.0.0.1`, `localhost` or `[::1]`" in _EXTERNAL_SECTION
    assert "`invalid_endpoint`" in _EXTERNAL_SECTION
    assert "an https URL" in _EXTERNAL_SECTION


_DATA_FLOW_SECTION = SETUP.split("## The data-flow check is a lint, not a defence", 1)[1].split(
    "\n## ", 1
)[0]


def test_the_data_flow_section_says_lint_not_defence():
    """Fails if the data-flow section stops saying it is a lint and not a defence."""
    assert "a lint over operation code that is not trying to defeat it" in _DATA_FLOW_SECTION
    assert "not a defence and not a security boundary" in _DATA_FLOW_SECTION
    assert "`AD_MCP_DATA_FLOW_CHECK`" in _DATA_FLOW_SECTION
    for retired in settings.RETIRED_SETTINGS:
        assert retired not in _DATA_FLOW_SECTION
    assert "off by default" in _DATA_FLOW_SECTION


def test_the_data_flow_section_names_what_the_code_implements():
    """Fails if the section's exits, classes, reason, length or normalisation drift from code."""
    for kind in data_flow_exit.ExitKind:
        assert f"`{kind.value}`" in _DATA_FLOW_SECTION
    for cls in account_scope.FieldClass:
        assert f"`{cls.value}`" in _DATA_FLOW_SECTION
    assert f"`{data_flow_exit.ExitRefusalReason.FOREIGN_VALUE.value}`" in _DATA_FLOW_SECTION
    assert f"at least {account_scope.MIN_DISTINCTIVE_CHARS} characters" in _DATA_FLOW_SECTION
    assert "trimmed" in _DATA_FLOW_SECTION and "casefolded" in _DATA_FLOW_SECTION
    assert data_flow_exit.normalise("  AbC ") == "abc"
    assert "the run's own inputs" in _DATA_FLOW_SECTION
    assert "a row of the bound account that the run has already read" in _DATA_FLOW_SECTION


def test_the_data_flow_section_lists_what_passes_and_what_a_refusal_says():
    """Fails if the section stops listing the by-design passes or the value-free refusal."""
    for phrase in ("shared fields", "parts of values", "transformed values", "counts"):
        assert phrase in _DATA_FLOW_SECTION
    assert "names the exit and the field class and never the value" in _DATA_FLOW_SECTION


_SETTINGS_SECTION = SETUP.split("## Settings", 1)[1].split("\n## ", 1)[0]


def test_the_documents_name_every_typed_refusal_and_the_walk_depth():
    """Fails if docs/SETUP.md stops naming an exit refusal reason in the data-flow section, a
    settings refusal reason in the settings section, or the walk's depth limit."""
    from ad_mcp.gateway import SettingsRefusal

    for reason in data_flow_exit.ExitRefusalReason:
        assert f"`{reason.value}`" in _DATA_FLOW_SECTION
    for reason in SettingsRefusal:
        assert f"`{reason.value}`" in _flat(_SETTINGS_SECTION)
    depth = f"nested more than {data_flow_exit.MAX_WALK_DEPTH} levels deep"
    assert depth in _flat(_DATA_FLOW_SECTION)


def test_the_documented_external_commands_parse():
    """Fails if a documented external subcommand, flag or argument is unknown to the CLI."""
    parser = cli._build_parser()
    assert parser.parse_args(_external_argv(SETUP, "pin")).command == "pin-entries"
    run_args = parser.parse_args(_external_argv(SETUP, "run"))
    assert run_args.command == "run-operation"
    assert Path(run_args.path).is_absolute()
    assert operation_file.parse_arguments(run_args.arg) == {"item_id": "item-001"}


@pytest.mark.parametrize("step", ("pin", "run"))
def test_the_documented_external_commands_are_off_when_unset(monkeypatch, capsys, tmp_path, step):
    """Fails if a documented external command does not exit 2 when the switch is unset."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    with pytest.raises(SystemExit) as exc:
        cli.main(_rebased(_external_argv(SETUP, step), tmp_path))
    assert exc.value.code == 2
    assert "output_inside_repository" not in capsys.readouterr().err


def test_a_renamed_external_config_key_is_caught(tmp_path):
    """Fails if a renamed key in the documented external config would go unnoticed."""
    mutated = SETUP.replace('"error_marker": "error"', '"error_mark": "error"')
    assert mutated != SETUP
    with pytest.raises(external_config.ConfigError) as exc:
        _load_documented(mutated, tmp_path)
    assert exc.value.reason is external_config.ConfigErrorReason.UNKNOWN_FIELD


_NO_VALUES = "The record of a real read-only run keeps no input or output values:"
_KEEP_LOCAL = "Keep the record on the machine that ran the test; do not copy, commit or share it."


def test_the_external_section_says_the_record_keeps_no_values():
    """Fails if the external section stops saying run-operation keeps no input or output
    values in the record."""
    assert _NO_VALUES in _EXTERNAL_SECTION
    assert "leaves the `--arg` values out of the `demand` event" in _EXTERNAL_SECTION
    assert "inputs and outputs in clear" not in _EXTERNAL_SECTION


def test_the_external_section_says_keep_the_record_local():
    """Fails if the external section stops telling the reader to keep the record local."""
    assert _KEEP_LOCAL in _EXTERNAL_SECTION


def _check_erase_commands(section: str) -> None:
    run_argv = _external_argv(section, "run")
    record_path = run_argv[run_argv.index("--record") + 1]
    report = _external_argv(section, "erase-report")
    confirm = _external_argv(section, "erase")
    assert report == ["erase-records", record_path]
    assert confirm == ["erase-records", "--confirm", record_path]
    parser = cli._build_parser()
    assert parser.parse_args(report).confirm is False
    assert parser.parse_args(confirm).confirm is True
    assert all(not line.lstrip().startswith("rm ") for line in section.splitlines())


def test_the_documented_erase_commands_name_the_documented_record():
    """Fails if the external section's report-only or confirmed erase command is missing,
    names a path other than the documented run command's --record path, or the section
    falls back to a hand deletion."""
    _check_erase_commands(_EXTERNAL_SECTION)


@pytest.mark.parametrize(
    "old, new",
    (
        (
            'uv run ad-mcp erase-records --confirm "$HOME/ad-mcp-records/external/record.jsonl"',
            'rm "$HOME/ad-mcp-records/external/record.jsonl"',
        ),
        (
            'erase-records --confirm "$HOME/ad-mcp-records/external/record.jsonl"',
            'erase-records --confirm "$HOME/ad-mcp-records/other/record.jsonl"',
        ),
    ),
)
def test_a_reverted_or_moved_erase_command_is_caught(old, new):
    """Fails if a hand deletion or a different path in the erase step would go unnoticed."""
    mutated = _EXTERNAL_SECTION.replace(old, new)
    assert mutated != _EXTERNAL_SECTION
    with pytest.raises(AssertionError):
        _check_erase_commands(mutated)


def test_a_removed_record_statement_is_caught():
    """Fails if removing the no-values or keep-local sentence would go unnoticed."""
    for sentence in (_NO_VALUES, _KEEP_LOCAL):
        assert sentence not in SETUP.replace(sentence, "")
    with pytest.raises(AssertionError, match="external:erase:command"):
        _marked_block(
            SETUP.replace("<!-- external:erase:command -->", ""), "external:erase:command"
        )


_RECORD_SECTION = _EXTERNAL_SECTION.split("### 4. Keep the record local", 1)[1].split("\n### ", 1)[0]
_ERROR_DETAIL_KEPT = (
    "When the config names `error_detail`, the `tool_call` event of an `error_marker_present` "
    "result also holds the server's error code, status and retry flag, under `error_detail`."
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_record_section_names_the_carried_error_detail():
    """Fails if the record section stops saying a named error_detail keeps the server's error
    code, status and retry flag in the record."""
    assert "error_detail" in external_config._OPTIONAL_FIELDS
    assert _ERROR_DETAIL_KEPT in _flat(_RECORD_SECTION)


def test_a_removed_error_detail_statement_is_caught():
    """Fails if removing the error-detail record statement would go unnoticed."""
    first_line = "When the config names `error_detail`, the `tool_call` event of an"
    assert first_line in _RECORD_SECTION
    assert _ERROR_DETAIL_KEPT not in _flat(_RECORD_SECTION.replace(first_line, ""))


_BINDING_SECTION = SETUP.split("## The account binding and the return-size limit's scope", 1)[
    1
].split("\n## ", 1)[0]
_UNBOUND_SERVING = (
    "`serve-stdio` and `serve-a2a` take no `--account-binding`, so every run started through "
    "them is unbound"
)
_RETURN_SIZE_SCOPE = (
    "`AD_MCP_RETURN_SIZE_LIMIT_BYTES` overrides a default bound. `run-example`, `run-operation` "
    "and every submitted run (`run-submitted-code`, runs submitted through `serve-a2a`, and the "
    "code and chain runs of `cs-compare`) face `cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES` "
    "while the setting is unset, and the setting's value when it is set. It does not apply to "
    "`demo`."
)


def test_the_binding_section_names_the_commands_and_the_unbound_serving_commands():
    """Fails if docs/SETUP.md stops naming --account-binding with every binding command, the
    binding refusals, the unbound serving commands or the return-size limit's commands."""
    from ad_mcp.gateway import WITHHELD_REASON

    flat = _flat(_BINDING_SECTION)
    assert "`--account-binding" in flat
    assert "never read from the environment" in flat
    for name in sorted(cli._BINDING_COMMANDS):
        assert f"`{name}`" in flat
    for reason in (*account_scope.BindingRefusal, *account_scope.ResponseRefusal):
        assert f"`{reason.value}`" in flat
    assert f"`{WITHHELD_REASON}`" in flat
    assert _UNBOUND_SERVING in flat
    assert _RETURN_SIZE_SCOPE in flat


_NO_ACCOUNT_PASSES = (
    "A tool declared `NoAccountResponse` in `RESPONSE_ATTRIBUTIONS` returns no account's data: its "
    "dict response passes under a binding unchanged, and its tool error is still withheld."
)
_UNSCOPED_EMPTY_WITHHELD = (
    "An explicitly unscoped tool's empty list is withheld with the reason "
    "`response_unattributable`, so it looks like a withheld foreign list."
)
_OVERSIZE_WITHHELD = (
    "An over-limit response that the binding would withhold reports `response_withheld`, not "
    "`result_too_large`; the `refusal` event keeps its typed reason."
)


def test_the_binding_section_states_the_three_bound_response_rules():
    """Fails if docs/SETUP.md's binding section stops stating that a NoAccountResponse tool
    passes, that an unscoped tool's empty list is withheld as unattributable, or that an
    over-limit response the binding would withhold reports response_withheld."""
    from ad_mcp.gateway import WITHHELD_REASON

    assert isinstance(account_scope.NoAccountResponse(), account_scope.NoAccountResponse)
    assert account_scope.ResponseRefusal.UNATTRIBUTABLE.value == "response_unattributable"
    assert WITHHELD_REASON == "response_withheld"
    flat = _flat(_BINDING_SECTION)
    for sentence in (_NO_ACCOUNT_PASSES, _UNSCOPED_EMPTY_WITHHELD, _OVERSIZE_WITHHELD):
        assert sentence in flat
        assert sentence not in _flat(SETUP).replace(flat, "")


_NO_CLONE_HEADING = "## Running the stdio server without a clone"
_GIT_ADDRESS = "git+https://github.com/pyultrasync/ad-mcp.git"
_WHEELS_HOME = "$HOME/ad-mcp-wheels"
_CLONE_ONLY = ("run-example", "demo", "check-cs-arm-matrix")
_CLONE_ONLY_LIMIT = "Commands that read the repository's `examples/` folder still need a clone"
_WHEEL_SHARING_LIMIT = "No wheel is published; build one yourself as shown above."


def _wheel_name() -> str:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    return f"{project['name'].replace('-', '_')}-{project['version']}-py3-none-any.whl"


def _no_clone_section(text: str) -> str:
    if _NO_CLONE_HEADING not in text:
        return ""
    return text.split(_NO_CLONE_HEADING, 1)[1].split("\n## ", 1)[0]


def _no_clone_missing(text: str) -> list[str]:
    section = _no_clone_section(text)
    flat = _flat(section)

    def held(marker: str, command: str) -> bool:
        return f"<!-- {marker} -->\n```\n{command}\n```" in section

    build = f'uv build --wheel --out-dir "{_WHEELS_HOME}"'
    install = f'uv tool install "{_WHEELS_HOME}/{_wheel_name()}"'
    checks = {
        "git_route": held("no-clone:git:install", f"uv tool install {_GIT_ADDRESS}"),
        "wheel_route": held("no-clone:wheel:build", build)
        and held("no-clone:wheel:install", install),
        "clone_only_limit": _CLONE_ONLY_LIMIT in flat
        and all(f"`{c}`" in section for c in _CLONE_ONLY),
        "wheel_sharing_limit": _WHEEL_SHARING_LIMIT in flat,
    }
    return [name for name, ok in checks.items() if not ok]


def test_the_no_clone_section_holds_all_four_statements():
    """Fails if the no-clone section loses an install route or a stated limit."""
    assert _no_clone_missing(SETUP) == []


@pytest.mark.parametrize(
    ("name", "removed"),
    (
        ("git_route", _GIT_ADDRESS),
        ("wheel_route", _wheel_name()),
        ("clone_only_limit", _CLONE_ONLY_LIMIT),
        ("wheel_sharing_limit", _WHEEL_SHARING_LIMIT),
    ),
)
def test_a_removed_no_clone_statement_is_caught(name, removed):
    """Fails if removing a no-clone install route or limit would go unnoticed."""
    mutated = SETUP.replace(removed, "", 1)
    assert mutated != SETUP
    assert _no_clone_missing(mutated) == [name]


def test_the_git_route_uses_the_clone_steps_address():
    """Fails if the clone step stops using the repository the git install route names."""
    assert "git clone https://github.com/pyultrasync/ad-mcp.git" in SETUP
    assert _GIT_ADDRESS == "git+https://github.com/pyultrasync/ad-mcp.git"


def test_the_wheel_route_names_the_package_wheel():
    """Fails if the documented wheel file name stops matching pyproject.toml's package."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["build-system"]["build-backend"] == "hatchling.build"
    expected = f'uv tool install "{_WHEELS_HOME}/{_wheel_name()}"'
    assert _marked_block(SETUP, "no-clone:wheel:install") == expected


def test_both_no_clone_routes_start_the_stdio_server():
    """Fails if the documented start command stops resolving to `serve-stdio` with no record."""
    tokens = shlex.split(_marked_block(SETUP, "no-clone:start"))
    assert tokens == ["ad-mcp", "serve-stdio"]
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["scripts"]["ad-mcp"] == "ad_mcp.cli:main"
    parsed = cli._build_parser().parse_args(tokens[1:])
    assert parsed.command == "serve-stdio" and parsed.record is None


def test_the_clone_only_commands_read_the_examples_folder():
    """Fails if a clone-only command is gone or its repository file leaves examples/."""
    actions = cli._build_parser()._actions
    choices = next(a for a in actions if isinstance(a, argparse._SubParsersAction)).choices
    assert set(_CLONE_ONLY) <= set(choices) and "serve-stdio" in choices
    for path in (cli._EXAMPLE_PATH, demo._OPERATION_PATH, cs_arm_matrix.CHAINS_PATH):
        assert path.is_relative_to(ROOT / "examples") and path.is_file()


_CUSTOM_HEADING = "## Connecting a custom MCP server"
_CUSTOM_SECTION = SETUP.split(_CUSTOM_HEADING, 1)[1].split("\n## ", 1)[0]
_CUSTOM_SUBSECTIONS = (
    "### 1. Write the config file",
    "### 2. Look first: the dry run",
    "### 3. Register with Claude Code",
    "### 4. Register with Claude Desktop",
    "### 5. Read the record",
    "### 6. Erase the record",
)
_CONFIG_PH = "/ABSOLUTE/PATH/TO/external-server.json"
_PINS_PH = "/ABSOLUTE/PATH/TO/tool-pins.json"
_CAPTURE_PH = "/ABSOLUTE/PATH/TO/upstream-capture.jsonl"
_CUSTOM_NAME = "ad-mcp-custom"
_CUSTOM_BASE_ENV = {external_config.CONFIG_ENV: _CONFIG_PH, "AD_MCP_TOOL_PIN_PATH": _PINS_PH}
_CUSTOM_WC_ENV = {
    **_CUSTOM_BASE_ENV,
    "AD_MCP_WRITES_ENABLED": "1",
    "AD_MCP_CAPTURE_FILE": _CAPTURE_PH,
}
_CUSTOM_CODE = {
    "custom:claude-code:entry": _CUSTOM_BASE_ENV,
    "custom:claude-code:writes-capture:entry": _CUSTOM_WC_ENV,
}
_CUSTOM_DESKTOP = {
    "custom:claude-desktop:entry": _CUSTOM_BASE_ENV,
    "custom:claude-desktop:writes-capture:entry": _CUSTOM_WC_ENV,
}
_CUSTOM_MARKERS = (
    "custom:config",
    "custom:shell-env",
    "custom:dry-run:command",
    *_CUSTOM_CODE,
    *_CUSTOM_DESKTOP,
    "custom:record:command",
    "custom:capture:command",
    "custom:erase-report:command",
    "custom:erase:command",
    "custom:capture-erase-report:command",
    "custom:capture-erase:command",
)
_SERVE_DEFAULT = "$HOME/" + "/".join(cli._SERVE_STDIO_DEFAULT_RECORD)
_WRITES_REFUSED = "Writes stay refused unless `AD_MCP_WRITES_ENABLED` is set to exactly `1`."
_CAPTURE_WHERE = "The capture file lives at the path you chose in `AD_MCP_CAPTURE_FILE`."
_CAPTURE_OWNED = (
    "It may contain upstream call arguments and results, unredacted, so you own its retention."
)
_NOT_AN_AD_MCP_COMMAND = "This read is plain Python reading JSON lines, not an ad-mcp command"
_CAPTURE_ERASE_STILL_REFUSED = (
    "`erase-records` still refuses the capture file as `not_an_execution_record`."
)
_CAPTURE_ERASE_REFUSALS = (
    erase_records.EraseRefusal.MISSING,
    erase_records.EraseRefusal.SYMLINK,
    erase_records.EraseRefusal.NOT_A_REGULAR_FILE,
    erase_records.EraseRefusal.INSIDE_REPOSITORY,
    erase_records.EraseRefusal.UNREADABLE,
    erase_records.EraseRefusal.NOT_A_CAPTURE,
)
_OLD_NO_CAPTURE_ERASE = "No ad-mcp command erases the capture file"


def _pinned_code_entry(env: dict) -> str:
    flags = " ".join(f"--env {key}={value}" for key, value in env.items())
    return (
        f"claude mcp add --transport stdio {flags} {_CUSTOM_NAME} -- "
        f"uv --directory {_REPO_PLACEHOLDER} run ad-mcp serve-stdio"
    )


def _parse_code_entry(entry: str) -> tuple[str, dict, list[str]]:
    tokens = shlex.split(entry)
    assert tokens[:5] == ["claude", "mcp", "add", "--transport", "stdio"]
    i = 5
    env = {}
    while tokens[i] == "--env":
        key, value = tokens[i + 1].split("=", 1)
        env[key] = value
        i += 2
    name = tokens[i]
    i += 1
    assert tokens[i] == "--"
    return name, env, _server_cli_argv(tokens[i + 1], tokens[i + 2 :])


def _pinned_desktop(env: dict) -> dict:
    server = {
        "command": _UV_PLACEHOLDER,
        "args": ["--directory", _REPO_PLACEHOLDER, "run", "ad-mcp", "serve-stdio"],
        "env": env,
    }
    return {"mcpServers": {_CUSTOM_NAME: server}}


def _assert_real_settings(env: dict) -> None:
    loaded = settings.load_settings(dict(env))
    assert loaded.tool_pin_path == env["AD_MCP_TOOL_PIN_PATH"]
    assert loaded.writes_enabled is (env.get("AD_MCP_WRITES_ENABLED") == "1")
    assert loaded.capture_file == env.get("AD_MCP_CAPTURE_FILE", "")
    assert set(env) <= {
        external_config.CONFIG_ENV,
        "AD_MCP_TOOL_PIN_PATH",
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_CAPTURE_FILE",
    }


def _check_custom_erase_commands(section: str) -> None:
    report = _cli_argv(shlex.split(_marked_block(section, "custom:erase-report:command")))
    confirm = _cli_argv(shlex.split(_marked_block(section, "custom:erase:command")))
    assert report == ["erase-records", _SERVE_DEFAULT]
    assert confirm == ["erase-records", "--confirm", _SERVE_DEFAULT]
    parser = cli._build_parser()
    assert parser.parse_args(report).confirm is False
    assert parser.parse_args(confirm).confirm is True
    assert all(not line.lstrip().startswith("rm ") for line in section.splitlines())
    assert _CAPTURE_PH not in report + confirm


def _check_capture_erase_commands(section: str) -> None:
    report = _cli_argv(shlex.split(_marked_block(section, "custom:capture-erase-report:command")))
    confirm = _cli_argv(shlex.split(_marked_block(section, "custom:capture-erase:command")))
    assert report == ["erase-capture", _CAPTURE_PH]
    assert confirm == ["erase-capture", "--confirm", _CAPTURE_PH]
    parser = cli._build_parser()
    assert parser.parse_args(report).confirm is False
    assert parser.parse_args(confirm).confirm is True
    flat = _flat(section)
    assert "`ad-mcp: erase-capture: <reason>: <path>`" in flat
    for reason in _CAPTURE_ERASE_REFUSALS:
        assert f"`{reason.value}`" in flat
    assert _OLD_NO_CAPTURE_ERASE not in flat


def _capture_file(tmp_path: Path) -> Path:
    path = tmp_path / "capture.jsonl"
    result = SimpleNamespace(content=[], structured_content=None, is_error=False)
    upstream_capture.append(path, "get_item", {"item_id": "item-001"}, result=result)
    upstream_capture.append(path, "get_item", {"item_id": "item-002"}, error="transport_failed")
    return path


def test_the_custom_section_has_the_six_subsections_in_order():
    """Fails if a custom-server subsection is missing, repeated or out of order."""
    assert [_CUSTOM_SECTION.count(heading) for heading in _CUSTOM_SUBSECTIONS] == [1] * 6
    indexes = [_CUSTOM_SECTION.index(heading) for heading in _CUSTOM_SUBSECTIONS]
    assert indexes == sorted(set(indexes))


def test_the_custom_config_loads(tmp_path):
    """Fails if the documented config stops loading, or a transport or optional field the
    loader accepts goes unnamed."""
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps(json.loads(_marked_block(SETUP, "custom:config"))))
    specs = external_config.load_upstreams(
        {external_config.CONFIG_ENV: str(path)}, repo_root=ROOT
    )
    assert list(specs) == ["mine"]
    assert specs["mine"].transport is external_config.Transport.STDIO
    for field in external_config._UPSTREAM_OPTIONAL_FIELDS:
        assert f"`{field}`" in _CUSTOM_SECTION
    for transport in external_config.Transport:
        assert f"`{transport.value}`" in _CUSTOM_SECTION
    assert "`servers`" in _CUSTOM_SECTION


def test_the_custom_shell_env_names_the_real_settings():
    """Fails if the documented shell exports stop naming the settings ad-mcp reads."""
    lines = _marked_block(SETUP, "custom:shell-env").splitlines()
    assert all(line.startswith("export ") for line in lines)
    env = dict(line.removeprefix("export ").split("=", 1) for line in lines)
    assert env == _CUSTOM_BASE_ENV
    _assert_real_settings(env)


def test_the_custom_dry_run_parses_and_is_off_when_unset(monkeypatch, capsys):
    """Fails if the dry-run command stops parsing, or runs with no config set."""
    argv = _cli_argv(shlex.split(_marked_block(SETUP, "custom:dry-run:command")))
    assert argv == ["list-upstream-tools"]
    assert cli._build_parser().parse_args(argv).command == "list-upstream-tools"
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    assert "not_configured" in capsys.readouterr().err


def test_the_dry_run_admission_statements_match_the_code():
    """Fails if the dry run's line fields or admission values differ from the documented ones."""
    ro = http_transport.ListedTool(
        name="get_item",
        input_schema={"type": "object"},
        input_schema_sha256="x",
        annotations={"readOnlyHint": True},
    )
    rw = http_transport.ListedTool(
        name="delete_item",
        input_schema={"type": "object"},
        input_schema_sha256="x",
        annotations=None,
    )
    # Lines come back sorted by tool name: delete_item, then get_item.
    rw_line, ro_line = list_upstream_tools.tool_lines("mine", [ro, rw], {}, {})
    pinned = list_upstream_tools.tool_lines("mine", [ro], tool_pins.pins_of([ro]), {})
    expected = (
        (ro_line, "admission=discovered_pin_mismatch"),
        (rw_line, "admission=discovered_not_read_only"),
        (pinned[0], "admission=admitted"),
    )
    for line, admission in expected:
        assert admission in line
        assert admission in _CUSTOM_SECTION
    for field in ("read_only=", "input_schema=", "output_schema=", "annotations="):
        assert field in pinned[0] and field in _CUSTOM_SECTION


def test_the_documented_dry_run_line_matches_the_emitted_line():
    """Fails if the documented line's fields or order, or the documented start-up count line,
    differ from what the code writes."""
    documented = _CUSTOM_SECTION.split("It prints one line per tool: `", 1)[1].split("`", 1)[0]
    doc_keys = [token.split("=", 1)[0] for token in documented.split()[2:]]
    hint = {"readOnlyHint": True}
    tools = [
        http_transport.ListedTool(name, {"type": "object"}, "x", annotations=annotations)
        for name, annotations in (("ann", hint), ("cfg", None), ("rw", None))
    ]
    lines = {
        line.split()[1]: line
        for line in list_upstream_tools.tool_lines("mine", tools, {}, {"cfg": True})
    }
    keys = {name: [t.split("=", 1)[0] for t in ln.split()[2:]] for name, ln in lines.items()}
    assert keys["ann"] == doc_keys
    assert keys["cfg"] == doc_keys
    assert keys["rw"] == [k for k in doc_keys if k != "read_only_source"]
    assert "read_only_source=annotation" in lines["ann"]
    assert "read_only_source=config" in lines["cfg"]
    assert "read_only_source=" not in lines["rw"]
    assert "read_only_source=config|annotation" in documented
    count_line = f"`{upstream_startup._PREFIX}: annotation_only_read_only: <server>: <count>`"
    assert count_line in _CUSTOM_SECTION


@pytest.mark.parametrize("marker", tuple(_CUSTOM_CODE))
def test_the_custom_claude_code_entry_is_the_pinned_one(marker):
    """Fails if a custom-server Claude Code entry differs from the pinned command line."""
    assert _marked_block(SETUP, marker) == _pinned_code_entry(_CUSTOM_CODE[marker])


@pytest.mark.parametrize("marker", tuple(_CUSTOM_CODE))
def test_the_custom_claude_code_entry_starts_the_stdio_server(marker):
    """Fails if a custom-server Claude Code entry stops resolving to `serve-stdio` with its
    settings and no record."""
    entry = _marked_block(SETUP, marker)
    name, env, argv = _parse_code_entry(entry)
    assert name == _CUSTOM_NAME
    assert env == _CUSTOM_CODE[marker]
    assert argv == ["serve-stdio"]
    assert cli._build_parser().parse_args(argv).record is None
    _assert_real_settings(env)
    assert not _has_record_argument(entry)


@pytest.mark.parametrize("marker", tuple(_CUSTOM_DESKTOP))
def test_the_custom_claude_desktop_entry_is_the_pinned_one_and_starts_the_stdio_server(marker):
    """Fails if a custom-server Claude Desktop entry differs from the pinned JSON or stops
    resolving to `serve-stdio`."""
    config = json.loads(_marked_block(SETUP, marker))
    assert config == _pinned_desktop(_CUSTOM_DESKTOP[marker])
    server = config["mcpServers"][_CUSTOM_NAME]
    assert _server_cli_argv(server["command"], server["args"]) == ["serve-stdio"]
    _assert_real_settings(server["env"])


def test_the_configured_stdio_passages_name_the_kept_program_tools():
    """Fails if a configured-stdio tool-list passage stops naming a kept-program tool."""
    heading = "## The stdio server renews its capability per call"
    renews = SETUP.split(heading, 1)[1].split("\n## ", 1)[0]
    for section in (renews, _CUSTOM_SECTION):
        for name in (*mcp_server.KEPT_TOOLS, mcp_server.KEPT_RUN_TOOL):
            assert f"`{name}`" in section


def test_the_custom_section_says_writes_stay_refused():
    """Fails if the section stops saying writes are off by default, or a read-only entry
    turns them on."""
    assert _WRITES_REFUSED in _flat(_CUSTOM_SECTION)
    for marker in ("custom:claude-code:entry", "custom:claude-desktop:entry"):
        assert "AD_MCP_WRITES_ENABLED" not in _marked_block(SETUP, marker)
    assert settings.load_settings({}).writes_enabled is False


def test_the_custom_record_read_is_the_demo_read_on_the_serve_stdio_record():
    """Fails if the record read differs from the demo's read or names another record."""
    demo_read = _marked_block(SETUP, "demo:record:command")
    expected = demo_read.replace(_DEMO_DIR + "/record.jsonl", _SERVE_DEFAULT)
    assert _marked_block(SETUP, "custom:record:command") == expected


def test_the_capture_read_reads_a_real_capture_file(tmp_path):
    """Fails if the documented capture read cannot read what the capture writes."""
    tokens = shlex.split(_marked_block(SETUP, "custom:capture:command"))
    assert tokens[:4] == ["uv", "run", "python", "-c"] and len(tokens) == 5
    assert _CAPTURE_PH in tokens[4]
    path = _capture_file(tmp_path)
    out = subprocess.run(
        [sys.executable, "-c", tokens[4].replace(_CAPTURE_PH, str(path))],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    assert out == "get_item ok\nget_item error\n"
    assert _NOT_AN_AD_MCP_COMMAND in _flat(_CUSTOM_SECTION)
    assert _CUSTOM_WC_ENV["AD_MCP_CAPTURE_FILE"] == _CAPTURE_PH


def test_the_custom_section_says_where_the_capture_lives_and_who_owns_it():
    """Fails if the section stops saying where the capture file is and who keeps it."""
    assert _CAPTURE_WHERE in _flat(_CUSTOM_SECTION)
    assert _CAPTURE_OWNED in _flat(_CUSTOM_SECTION)


def test_the_custom_erase_commands_name_the_serve_stdio_record():
    """Fails if the report-only or confirmed erase command is missing, names another path, or
    the section falls back to a hand deletion."""
    _check_custom_erase_commands(_CUSTOM_SECTION)


@pytest.mark.parametrize(
    ("old", "new"),
    (
        (
            f'uv run ad-mcp erase-records --confirm "{_SERVE_DEFAULT}"',
            f'rm "{_SERVE_DEFAULT}"',
        ),
        (
            f'erase-records --confirm "{_SERVE_DEFAULT}"',
            'erase-records --confirm "$HOME/ad-mcp-records/other/record.jsonl"',
        ),
    ),
)
def test_a_reverted_or_moved_custom_erase_command_is_caught(old, new):
    """Fails if a hand deletion or a moved erase path in the section would go unnoticed."""
    mutated = _CUSTOM_SECTION.replace(old, new)
    assert mutated != _CUSTOM_SECTION
    with pytest.raises(AssertionError):
        _check_custom_erase_commands(mutated)


def test_the_custom_capture_erase_commands_name_the_capture_file():
    """Fails if a capture erase command is missing or names another path, or the section stops
    naming the refusals or says again that no command erases the capture file."""
    _check_capture_erase_commands(_CUSTOM_SECTION)


def test_the_documented_capture_erase_commands_erase_a_real_capture(tmp_path, capsys):
    """Fails if the documented commands do not report and then erase a real capture file, or
    `erase-records` starts accepting one."""
    path = _capture_file(tmp_path)
    assert erase_records.check(path) is erase_records.EraseRefusal.NOT_A_RECORD
    assert _CAPTURE_ERASE_STILL_REFUSED in _flat(_CUSTOM_SECTION)
    report, confirm = (
        [
            str(path) if t == _CAPTURE_PH else t
            for t in _cli_argv(shlex.split(_marked_block(_CUSTOM_SECTION, marker)))
        ]
        for marker in ("custom:capture-erase-report:command", "custom:capture-erase:command")
    )
    before = path.read_bytes()
    cli.main(report)
    assert json.loads(capsys.readouterr().out) == {"confirmed": False, "would_erase": [str(path)]}
    assert path.read_bytes() == before
    cli.main(confirm)
    assert json.loads(capsys.readouterr().out) == {"confirmed": True, "erased": [str(path)]}
    assert not path.exists()


@pytest.mark.parametrize(
    ("old", "new"),
    (
        (f"uv run ad-mcp erase-capture --confirm {_CAPTURE_PH}", f"rm {_CAPTURE_PH}"),
        (f"erase-capture {_CAPTURE_PH}", "erase-capture /ABSOLUTE/PATH/TO/other.jsonl"),
    ),
)
def test_a_reverted_or_moved_capture_erase_command_is_caught(old, new):
    """Fails if a hand deletion or a moved capture erase path would go unnoticed."""
    mutated = _CUSTOM_SECTION.replace(old, new)
    assert mutated != _CUSTOM_SECTION
    with pytest.raises(AssertionError):
        _check_capture_erase_commands(mutated)


def test_a_renamed_custom_setting_is_caught():
    """Fails if renaming a setting in a custom-server entry would go unnoticed."""
    mutated = SETUP.replace("--env AD_MCP_CAPTURE_FILE=", "--env AD_MCP_CAPTURE_PATH=", 1)
    assert mutated != SETUP
    entry = _marked_block(mutated, "custom:claude-code:writes-capture:entry")
    assert entry != _pinned_code_entry(_CUSTOM_WC_ENV)
    assert settings.load_settings({"AD_MCP_CAPTURE_PATH": _CAPTURE_PH}).capture_file == ""


def test_a_renamed_custom_subcommand_is_caught():
    """Fails if renaming the dry-run subcommand in the document would go unnoticed."""
    mutated = SETUP.replace(
        "uv run ad-mcp list-upstream-tools", "uv run ad-mcp list-upstream-tool", 1
    )
    assert mutated != SETUP
    argv = _cli_argv(shlex.split(_marked_block(mutated, "custom:dry-run:command")))
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(argv)


@pytest.mark.parametrize("marker", _CUSTOM_MARKERS)
def test_a_missing_custom_marker_fails_loudly(marker):
    """Fails if a removed custom-server marker would be skipped instead of reported."""
    with pytest.raises(AssertionError, match=marker):
        _marked_block(SETUP.replace(f"<!-- {marker} -->", ""), marker)


def test_the_executors_section_points_to_the_cross_run_bound():
    """Fails if a not-checked list names spend across runs, or the executors section stops
    pointing to the cross-run bound, its default and the operator reset command."""
    section = _flat(SETUP.split("\n## Executors and trust\n", 1)[1].split("\n## ", 1)[0])
    assert "spend across runs" not in _flat(SETUP)
    assert f"`code_call_bound` ({spend_ledger.DEFAULT_BOUND} when its config names none)" in section
    assert f"`{spend_ledger.REFUSAL_REASON}`" in section
    assert "`ad-mcp reset-code-call-count NAME` (or `--all`)" in section
    parsed = cli._build_parser().parse_args(["reset-code-call-count", "NAME"])
    assert parsed.command == "reset-code-call-count"


_TRIAL_HEADING = "## The read-only trial, step by step\n"
_TRIAL_COMMANDS = {
    "look": "list-upstream-tools",
    "pin": "repin-tools",
    "database": "write-invented-database",
    "check-tasks": "check-real-upstream-tasks",
    "model-step": "model-step",
    "compare": "run-two-arm-trial",
    "score": "check-real-upstream-tasks",
    "verdict": "cs-compare-verdict",
}


def _trial_section() -> str:
    assert SETUP.count(_TRIAL_HEADING) == 1
    return SETUP.split(_TRIAL_HEADING, 1)[1].split("\n## ", 1)[0]


def _trial_argv(name: str) -> list[str]:
    block = _marked_block(_trial_section(), f"read-only-trial:{name}:command")
    return _cli_argv(shlex.split(block))


def test_the_trial_section_gives_its_steps_and_commands_in_order():
    """Fails if a trial step or command is missing, repeated, out of order or does not parse, or
    the section stops saying writes stay off."""
    section = _trial_section()
    assert re.findall(r"^### Step (\d)\. ", section, re.MULTILINE) == list("1234567")
    markers = re.findall(r"<!-- read-only-trial:([a-z-]+):command -->", section)
    assert markers == [*_TRIAL_COMMANDS, "record"]
    for name, command in _TRIAL_COMMANDS.items():
        assert cli._build_parser().parse_args(_trial_argv(name)).command == command
    assert "Leave `AD_MCP_WRITES_ENABLED` unset for the whole trial." in section
    assert "AD_MCP_WRITES_ENABLED=1" not in section


def test_the_trial_offline_steps_print_what_the_section_shows(tmp_path, monkeypatch, capsys):
    """Fails if the trial's config, database, task check or dry-run model step stops doing what
    the section shows."""
    section = _trial_section()

    def run(name: str) -> str:
        cli.main([t.replace("$HOME/ad-mcp-comparison", str(tmp_path)) for t in _trial_argv(name)])
        return capsys.readouterr().out

    config = tmp_path / "external-server.json"
    config.write_text(_marked_block(section, "read-only-trial:config"), encoding="utf-8")
    monkeypatch.setenv(external_config.CONFIG_ENV, str(config))
    assert run("database") == ""
    lines = run("check-tasks").splitlines()
    assert len(lines) == 8
    assert lines[0] == _marked_block(section, "read-only-trial:check-tasks:output")
    tools = _marked_block(section, "read-only-trial:tools-file")
    (tmp_path / "tools.json").write_text(tools, encoding="utf-8")
    assert run("model-step") == _marked_block(section, "read-only-trial:model-step:output") + "\n"


README = (ROOT / "README.md").read_text(encoding="utf-8")
_FINISH_HEADING = "Finishing the trial"
_FINISH = SETUP.split(f"\n## {_FINISH_HEADING}\n", 1)[1].split("\n## ", 1)[0]
# The whole trial: the README's quick start, then the setup guide's section that finishes it.
TRIAL = README + _FINISH
_QUICK_START_PASSPHRASE = "synthetic quick start passphrase"
_PASSPHRASE_PROMPT = "Operator key passphrase: "
_REPEAT_PROMPT = "Repeat the passphrase: "
_HASH_PROMPT = "Last 6 characters of the code hash only (the passphrase is asked next): "


def _quick_start_steps(text: str, kind: str) -> list[str]:
    """The steps `text` marks with a block of this kind (`command` or `output`), in page order."""
    return re.findall(rf"<!-- quick-start:([a-z]+):{kind} -->", text)


def _quick_start_mismatches(text: str, outputs: dict[str, str]) -> list[str]:
    """The quick start steps whose real output differs from the one `text` shows."""
    return [
        step
        for step, printed in outputs.items()
        if printed != _marked_block(text, f"quick-start:{step}:output") + "\n"
    ]


def _quick_start_argv(text: str, step: str, home: Path) -> list[str]:
    """The ad-mcp arguments of one shown command, with `$HOME` as `home`."""
    block = _marked_block(text, f"quick-start:{step}:command")
    return [token.replace("$HOME", str(home)) for token in _cli_argv(shlex.split(block))]


def _quick_start_outputs(
    text: str, steps: list[str], tmp_path: Path, monkeypatch
) -> dict[str, str]:
    """Run the shown commands in order under the test's homes; return what each one printed."""
    home = tmp_path / "home"  # where tests/conftest.py puts the kept store
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for name in list(os.environ):
        if name.startswith("AD_MCP_"):
            monkeypatch.delenv(name)
    hash_end = _quick_start_argv(text, "page", home)[1][-6:]
    terminal_steps = {
        "key": ([_PASSPHRASE_PROMPT, _REPEAT_PROMPT], [_QUICK_START_PASSPHRASE] * 2),
        "sign": ([_HASH_PROMPT, _PASSPHRASE_PROMPT], [hash_end, _QUICK_START_PASSPHRASE]),
    }
    outputs = {}
    for step in steps:
        if step == "program":
            block = _marked_block(text, "quick-start:program:command")
            subprocess.run(["sh", "-c", block], check=True)
            continue
        argv = _quick_start_argv(text, step, home)
        if step in terminal_steps:
            prompts, answers = terminal_steps[step]
            code, shown = operator_terminal.run(tmp_path, argv, answers, prompts=prompts)
            assert code == 0, shown
            printed = shown.split(prompts[-1] + "\n", 1)[1]
        else:
            printed = _run_cli(argv)
        if step == "folder":
            for line in printed.splitlines():
                keyword, assignment = shlex.split(line)
                assert keyword == "export"
                monkeypatch.setenv(*assignment.split("=", 1))
        if step == "run":
            session = json.loads(printed)["session_id"]
            uuid.UUID(session.removeprefix("session-"))
            printed = printed.replace(session, "session-...")
        printed = printed.replace(str(tmp_path / "operator-home"), "$HOME")
        outputs[step] = printed.replace(str(home), "$HOME")
    return outputs


def _quick_start_server(text: str) -> tuple[list[str], dict[str, str]]:
    """The ad-mcp arguments and settings of the shown client entry, checked against step 1."""
    servers = json.loads(_marked_block(text, "quick-start:client:entry"))["mcpServers"]
    assert len(servers) == 1
    (server,) = servers.values()
    assert set(server) == {"command", "args", "env"}
    assert server["command"] == _UV_PLACEHOLDER
    argv = _server_cli_argv(server["command"], server["args"])
    assert argv == ["serve-stdio"]
    shown = _marked_block(text, "quick-start:folder:output").replace("$HOME", "/ABSOLUTE/PATH/TO")
    settings_shown = dict(shlex.split(line)[1].split("=", 1) for line in shown.splitlines())
    assert len(settings_shown) == 2
    assert server["env"] == settings_shown
    return argv, server["env"]


def _quick_start_calls(text: str, tmp_path: Path) -> list:
    """Start the shown client entry's server and send it the shown calls; return the results."""
    argv, entry_env = _quick_start_server(text)
    child = operator_terminal.command(tmp_path, argv)
    home = child["env"]["HOME"]
    # Only these: a setting exported by step 1 must not hide one missing from the entry.
    env = {"HOME": home, "PYTHONPATH": child["env"]["PYTHONPATH"]}
    env |= {name: v.replace("/ABSOLUTE/PATH/TO", home) for name, v in entry_env.items()}
    params = StdioServerParameters(
        command=child["args"][0], args=child["args"][1:], cwd=str(tmp_path), env=env
    )
    calls = _marked_block(text, "quick-start:use:calls").splitlines()

    async def send(errlog) -> list:
        results = []
        transport = stdio_client(params, errlog=errlog)
        async with Client(transport, read_timeout_seconds=60.0, cache=None) as client:
            for line in calls:
                tool, _, arguments = line.partition(" ")
                results.append(await client.call_tool(tool, json.loads(arguments)))
        return results

    async def bounded(errlog) -> list:
        return await asyncio.wait_for(send(errlog), 120)

    with tempfile.TemporaryFile("w+") as errlog:
        return asyncio.run(bounded(errlog))


def test_the_whole_trial_prints_what_the_pages_show(tmp_path, monkeypatch):
    """Fails if a command, call or client entry of the README quick start or of "Finishing the
    trial" stops working or prints anything but the output shown, a changed shown output would go
    unnoticed, the program is not reviewed after the sign step, or the folders written outside the
    trial folder are not the ones the section lists."""
    steps = _quick_start_steps(README, "command") + _quick_start_steps(_FINISH, "command")
    outputs = _quick_start_outputs(TRIAL, steps, tmp_path, monkeypatch)
    name, version = _quick_start_argv(TRIAL, "page", tmp_path / "home")[1:3]
    kept = kept_programs.load(kept_programs.store_root(), name, version)
    assert kept["trust_tier"] == "promoted_reviewed"
    found, ran = _quick_start_calls(TRIAL, tmp_path)
    assert not found.is_error, found
    assert not ran.is_error, ran
    (program,) = found.structured_content["programs"]
    assert program["name"] == name
    assert program["runnable"] is True
    outputs["use"] = ran.content[0].text + "\n"
    assert list(outputs) == _quick_start_steps(TRIAL, "output")
    assert _quick_start_mismatches(TRIAL, outputs) == []
    for step in outputs:
        marker = f"<!-- quick-start:{step}:output -->\n```\n"
        assert _quick_start_mismatches(TRIAL.replace(marker, marker + "x"), outputs) == [step]
    homes = (tmp_path / "home", tmp_path / "operator-home")
    written = {path.name for home in homes for path in home.iterdir() if path.is_dir()}
    listed = set(re.findall(r"^- `\$HOME/([a-z-]+)`: ", _FINISH, re.MULTILINE))
    assert written - {"ad-mcp-trial"} == listed


def test_a_changed_quick_start_command_is_caught(tmp_path, monkeypatch):
    """Fails if a shown command could change its answer without the shown output differing."""
    steps = ["folder", "accept", "program", "run"]
    changed = TRIAL.replace("'status=\"delivered\"'", "'status=\"returned\"'")
    assert changed != TRIAL
    outputs = _quick_start_outputs(changed, steps, tmp_path, monkeypatch)
    assert _quick_start_mismatches(changed, outputs) == ["run"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(_UV_PLACEHOLDER, "/ABSOLUTE/PATH/TO/other", id="command"),
        pytest.param('"serve-stdio"]', '"serve-http"]', id="argument"),
        pytest.param(
            "TO/ad-mcp-trial/tool-pins.json", "TO/ad-mcp-trial/other.json", id="setting"
        ),
    ],
)
def test_a_changed_quick_start_client_entry_is_caught(old, new):
    """Fails if a changed command, argument or setting in the shown client entry is accepted."""
    assert TRIAL.count(old) == 1
    with pytest.raises(AssertionError):
        _quick_start_server(TRIAL.replace(old, new))


def _headings(text: str) -> list[str]:
    """The Markdown headings of a page, leaving out lines inside fenced code blocks."""
    headings, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and (heading := re.match(r"#{1,6} +(.+)", line)):
            headings.append(heading[1].strip())
    return headings


def _anchors(text: str) -> set[str]:
    """The section anchors GitHub gives a page: lower case, punctuation dropped, each space a
    hyphen, and `-1`, `-2` added to a repeated one."""
    anchors, seen = set(), {}
    for heading in _headings(text):
        slug = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(f"{slug}-{count}" if count else slug)
    return anchors


def _broken_links(page: str, text: str) -> list[str]:
    """The links in `text`, read as the repository file `page`, that name a missing file or
    section of this repository. Links to other sites are not checked."""
    prose = re.sub(r"^ *```.*?^ *```", "", text, flags=re.MULTILINE | re.DOTALL)
    links = re.findall(r"\]\(([^)\s]+)", prose) + re.findall(r'(?:href|src)="([^"]+)"', prose)
    for candidates in re.findall(r'srcset="([^"]+)"', prose):
        links += [candidate.split()[0] for candidate in candidates.split(",")]
    broken = []
    for link in links:
        if urlsplit(link).scheme:
            continue
        name, _, section = link.partition("#")
        target = ((ROOT / page).parent / name).resolve() if name else ROOT / page
        if not (target.is_relative_to(ROOT) and target.exists()):
            broken.append(link)
        elif section:
            held = target.read_text(encoding="utf-8") if name else text
            if section not in _anchors(held):
                broken.append(link)
    return broken


@pytest.mark.parametrize("page", ["README.md", "docs/SETUP.md"])
def test_every_link_into_the_repository_resolves(page):
    """Fails if a link in the page names a missing file or section of this repository."""
    assert _broken_links(page, (ROOT / page).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "link",
    [
        "[a](docs/MISSING.md)",
        "[a](docs/SETUP.md#no-such-section)",
        "[a](#no-such-section)",
        '<a href="#no-such-section">',
        '<img src="assets/missing.png">',
        '<source srcset="assets/logo.png 1x, assets/missing.png 2x">',
    ],
)
def test_a_broken_link_is_caught(link):
    """Fails if a link of any checked form to a missing file or section would go unnoticed."""
    assert len(_broken_links("README.md", f"# A page\n\n{link}\n")) == 1


def test_anchors_are_built_as_github_builds_them():
    """Fails if punctuation, a repeated heading or a code block gives the wrong anchor."""
    page = "# It's `x_y`, 2.0!\n## A - b\n## A - b\n```\n# not a heading\n```\n"
    assert _anchors(page) == {"its-x_y-20", "a---b", "a---b-1"}


def _missing_skill_sections(setup: str) -> set[str]:
    """The sections of the setup guide the skill names that are not headings in `setup`."""
    skill = _flat((ROOT / ".claude/skills/ad-mcp/SKILL.md").read_text(encoding="utf-8"))
    named = set(re.findall(r'"([^"]+)" in `docs/SETUP\.md`', skill))
    assert _FINISH_HEADING in named
    return named - set(_headings(setup))


def test_the_setup_guide_has_the_sections_the_skill_names():
    """Fails if a section the skill sends the user to is missing from docs/SETUP.md, or the skill
    stops naming the one that finishes the trial."""
    assert _missing_skill_sections(SETUP) == set()
    renamed = SETUP.replace(f"\n## {_FINISH_HEADING}\n", "\n## Another heading\n")
    assert _missing_skill_sections(renamed) == {_FINISH_HEADING}
