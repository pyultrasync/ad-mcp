"""The two retired data-flow setting names: either one set to a non-blank value stops
settings loading and every ``ad-mcp`` command, naming ``AD_MCP_DATA_FLOW_CHECK``; a blank
value is unset. The refusal kind the fold removed stays gone.

Hermetic: environments are plain dicts or set by monkeypatch, and the parser and the runner
are replaced so a command that got past the check would fail the test.
"""

from __future__ import annotations

import pytest

from ad_mcp import cli, runner, settings
from ad_mcp.account_scope import DataFlowRefusal, ResponseRefusal

_KEY = "AD_MCP_DATA_FLOW_CHECK"


def _must_not_run(*args, **kwargs):
    raise AssertionError("a retired setting name must stop the command before this runs")


@pytest.mark.parametrize("name", settings.RETIRED_SETTINGS)
@pytest.mark.parametrize("raw", ["1", "0"])
def test_a_retired_name_stops_settings_loading(name, raw):
    """Fails if a retired name set to any non-blank value loads, or the error does not name
    both the retired name and its replacement on one line."""
    with pytest.raises(settings.RetiredSettingError) as exc:
        settings.load_settings({name: raw})
    assert exc.value.name == name
    assert name in str(exc.value)
    assert _KEY in str(exc.value)
    assert "\n" not in str(exc.value)


@pytest.mark.parametrize("name", settings.RETIRED_SETTINGS)
@pytest.mark.parametrize("raw", ["", "  "])
def test_a_blank_retired_name_is_unset(name, raw):
    """Fails if a blank or whitespace-only retired name raises or switches the check on."""
    assert settings.load_settings({name: raw}).data_flow_check is False


def test_the_first_retired_name_in_order_is_the_one_named():
    """Fails if, with both retired names set, the error names anything but the first."""
    env = dict.fromkeys(settings.RETIRED_SETTINGS, "1")
    with pytest.raises(settings.RetiredSettingError) as exc:
        settings.load_settings(env)
    assert exc.value.name == settings.RETIRED_SETTINGS[0]


@pytest.mark.parametrize("name", settings.RETIRED_SETTINGS)
@pytest.mark.parametrize("with_command", [True, False], ids=["run-example", "no-command"])
def test_a_retired_name_stops_every_command(name, with_command, tmp_path, monkeypatch, capsys):
    """Fails if, with a retired name set, a command parses its arguments, runs, writes a
    record, or says anything but one stderr line naming the replacement."""
    record_path = tmp_path / "r.jsonl"
    argv = ["run-example", "--record", str(record_path)] if with_command else []
    monkeypatch.setenv(name, "1")
    monkeypatch.setattr(cli, "_build_parser", _must_not_run)
    monkeypatch.setattr(runner, "run_task", _must_not_run)
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    lines = captured.err.splitlines()
    assert len(lines) == 1
    assert _KEY in lines[0]
    assert captured.out == ""
    assert not record_path.exists()


def test_the_not_monty_refusal_kind_is_gone():
    """Fails if the off-Monty refusal kind returns, or ResponseRefusal grows to replace it."""
    assert not hasattr(DataFlowRefusal, "NOT_MONTY_EXECUTOR")
    assert "data_flow_check_not_monty" not in {m.value for m in DataFlowRefusal}
    assert len(ResponseRefusal) == 2
