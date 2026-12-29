"""The serve-stdio record order (--record, then AD_MCP_RECORD_PATH, then the default) and the
default record under the home folder."""

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
from mcp import Client, StdioServerParameters, stdio_client

from ad_mcp import cli, cs_task_replay, mcp_server, record

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
DEFAULT = ("ad-mcp-records", "serve-stdio", "record.jsonl")


@pytest.fixture(autouse=True)
def _no_record_setting(monkeypatch):
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)


def _home(monkeypatch, home):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))


@pytest.fixture
def inside_name():
    name = f"serve-stdio-default-{uuid4().hex}"
    yield name
    created = (REPO / name).exists()
    if created:
        shutil.rmtree(REPO / name)
    assert not created


def test_handshake_with_no_record_writes_under_home(tmp_path):
    home = tmp_path / "home"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "ad_mcp.cli", "serve-stdio", "--allow", "ledger/list_invoices"],
        env={"PYTHONPATH": str(SRC), "HOME": str(home)},
        cwd=str(tmp_path),
    )
    with tempfile.TemporaryFile("w+") as errlog:

        async def scenario():
            transport = stdio_client(params, errlog=errlog)
            async with Client(transport, read_timeout_seconds=30.0, cache=None) as client:
                result = await client.call_tool("list_invoices", {"customer_id": "c-001"})
                assert not result.is_error

        asyncio.run(asyncio.wait_for(scenario(), 30))
    expected = home.joinpath(*DEFAULT)
    assert expected.exists()
    assert [e["kind"] for e in record.read(expected)] == ["tool_call"]
    assert not cs_task_replay.inside_repository(expected)
    assert not (REPO / "ad-mcp-records").exists()


def test_default_inside_repository_refused_like_any_record(inside_name, monkeypatch, capsys):
    def refuse(*a):
        raise AssertionError("serve must not run")

    monkeypatch.setattr(mcp_server, "serve", refuse)
    with pytest.raises(SystemExit) as explicit:
        cli.main(["serve-stdio", "--record", str(REPO / inside_name / "r.jsonl")])
    assert explicit.value.code == 2
    given = capsys.readouterr().err
    _home(monkeypatch, REPO / inside_name)
    with pytest.raises(SystemExit) as defaulted:
        cli.main(["serve-stdio"])
    assert defaulted.value.code == 2
    assert capsys.readouterr().err == given == "ad-mcp: serve-stdio: output_inside_repository\n"


@pytest.fixture
def calls(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(mcp_server, "serve", lambda *a: seen.append(a))
    _home(monkeypatch, tmp_path / "home")
    return seen


def test_record_argument_wins(tmp_path, monkeypatch, calls):
    monkeypatch.setenv("AD_MCP_RECORD_PATH", str(tmp_path / "env.jsonl"))
    cli.main(["serve-stdio", "--record", str(tmp_path / "arg.jsonl")])
    assert calls == [
        (tmp_path / "arg.jsonl", mcp_server.DEFAULT_ALLOWED_TOOLS, mcp_server.DEFAULT_LIFETIME_S)
    ]


def test_setting_wins_over_default(tmp_path, monkeypatch, calls):
    monkeypatch.setenv("AD_MCP_RECORD_PATH", str(tmp_path / "env.jsonl"))
    cli.main(["serve-stdio"])
    assert calls[0][0] == tmp_path / "env.jsonl"


def test_default_when_neither_given(tmp_path, calls):
    cli.main(["serve-stdio"])
    assert calls[0][0] == (tmp_path / "home").joinpath(*DEFAULT)


def test_setup_states_default_and_order():
    text = " ".join((REPO / "docs" / "SETUP.md").read_text(encoding="utf-8").split())
    assert (
        "takes its record from `--record`, then `AD_MCP_RECORD_PATH`, then the default "
        "`$HOME/ad-mcp-records/serve-stdio/record.jsonl`"
    ) in text
    assert cli._SERVE_STDIO_DEFAULT_RECORD == DEFAULT
