"""``ad-mcp reset-code-call-count``: the operator's only reset of the cross-run ledger.

Hermetic: the ledger is pinned under tmp_path by conftest; nothing runs and no tool is called.
"""

import json

import pytest

from ad_mcp import (
    catalog,
    cli,
    code_wrap,
    executor,
    external_config,
    gateway,
    monty_executor,
    runner,
    spend_ledger,
)


def _fill() -> None:
    for _ in range(2):
        spend_ledger.admit("alpha", 10)
        spend_ledger.admit("beta", 10)


def _kinds() -> list[str]:
    text = spend_ledger.ledger_path().read_text()
    return [json.loads(line)["kind"] for line in text.splitlines() if line]


def test_reset_named(capsys):
    _fill()
    cli.main(["reset-code-call-count", "alpha"])
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "count": 0,
        "ledger": str(spend_ledger.ledger_path()),
        "reset": "alpha",
    }
    assert spend_ledger.count("alpha") == 0
    assert spend_ledger.count("beta") == 2
    assert _kinds() == ["call"] * 4 + ["reset"]


def test_reset_all(capsys):
    _fill()
    cli.main(["reset-code-call-count", "--all"])
    out = json.loads(capsys.readouterr().out)
    assert out["reset"] == "all"
    assert "count" not in out
    assert (spend_ledger.count("alpha"), spend_ledger.count("beta")) == (0, 0)


@pytest.mark.parametrize("argv", [[], ["alpha", "--all"], [""], ["", "--all"]])
def test_neither_or_both_refused(capsys, argv):
    _fill()
    before = spend_ledger.ledger_path().read_bytes()
    with pytest.raises(SystemExit) as exc:
        cli.main(["reset-code-call-count", *argv])
    assert exc.value.code == 2
    assert "name_one_upstream_or_all" in capsys.readouterr().err
    assert spend_ledger.ledger_path().read_bytes() == before


def test_starts_no_run(monkeypatch, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError("reset must start no run")

    monkeypatch.setattr(runner, "run_task", refuse)
    monkeypatch.setattr(gateway.Gateway, "__init__", refuse)
    monkeypatch.setattr(executor, "run", refuse)
    monkeypatch.setattr(monty_executor, "run", refuse)
    monkeypatch.setattr(external_config, "load_upstreams", refuse)
    _fill()
    cli.main(["reset-code-call-count", "alpha"])
    assert json.loads(capsys.readouterr().out)["count"] == 0


def test_not_on_code_visible_surface():
    assert all(
        module.__name__ != spend_ledger.__name__ for module in catalog.SERVER_MODULES.values()
    )
    for key in catalog.build_catalog():
        assert key.partition("/")[0] not in {"spend_ledger", spend_ledger.__name__}
    assert "spend_ledger" not in vars(code_wrap)
    assert "spend_ledger" not in vars(monty_executor)
    assert not [name for name in dir(gateway.Gateway) if name.startswith("reset")]
