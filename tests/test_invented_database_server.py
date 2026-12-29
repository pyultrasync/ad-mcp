"""``ad-mcp serve-invented-database``: a real MCP client over stdio drives the command.

Hermetic: temporary files and a child process only.
"""

import asyncio
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import jsonschema
import pytest
from mcp import Client, StdioServerParameters, stdio_client

from ad_mcp import cli, invented_database, invented_database_server

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TIMEOUT_S = 60.0
COUNT = "SELECT COUNT(*) FROM shipments"


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "database.sql"
    path.write_text(invented_database.render_sql(invented_database.generate(1)), encoding="utf-8")
    return path


def _served(database, *statements):
    """The listed tools and one query result per statement, all from the same child."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "ad_mcp.cli", "serve-invented-database", str(database)],
        env={"PYTHONPATH": str(SRC)},
        cwd=str(database.parent),
    )
    with tempfile.TemporaryFile("w+") as errlog:

        async def run():
            transport = stdio_client(params, errlog=errlog)
            async with Client(transport, read_timeout_seconds=30.0, cache=None) as client:
                tools = (await client.list_tools()).tools
                return tools, [await client.call_tool("query", {"sql": s}) for s in statements]

        return asyncio.run(asyncio.wait_for(run(), TIMEOUT_S))


def _assert_count_unchanged(result):
    assert not result.is_error
    assert result.structured_content["rows"] == [[480]]


def test_one_read_only_tool_returns_the_rows_of_every_table(database):
    statements = [f"SELECT * FROM {table}" for table in ("depots", "parts", "shipments")]
    tools, results = _served(database, *statements)
    assert [tool.name for tool in tools] == ["query"]
    assert tools[0].annotations.read_only_hint is True
    direct = sqlite3.connect(":memory:")
    try:
        direct.executescript(database.read_text(encoding="utf-8"))
        for statement, result in zip(statements, results, strict=True):
            cursor = direct.execute(statement)
            assert not result.is_error, statement
            assert result.structured_content == {
                "columns": [column[0] for column in cursor.description],
                "rows": [list(row) for row in cursor],
            }
    finally:
        direct.close()


def test_the_listed_output_schema_describes_the_unchanged_result(database):
    """Fails if the listed output schema, a query result or a query error changes."""
    expected = {
        "SELECT NULL AS a, 1 AS b, 2.5 AS c, 'x' AS d": (
            '{"columns": ["a", "b", "c", "d"], "rows": [[null, 1, 2.5, "x"]]}'
        ),
        "SELECT region FROM depots WHERE 0": '{"columns": ["region"], "rows": []}',
    }
    tools, results = _served(database, *expected, "SELECT * FROM absent")
    schema = tools[0].output_schema
    assert schema == {
        "type": "object",
        "properties": {
            "columns": {"type": "array", "items": {"type": "string"}},
            "rows": {
                "type": "array",
                "items": {"type": "array", "items": {"type": ["null", "number", "string"]}},
            },
        },
        "required": ["columns", "rows"],
        "additionalProperties": False,
    }
    for text, result in zip(expected.values(), results[:-1], strict=True):
        assert not result.is_error
        assert [item.text for item in result.content] == [text]
        assert result.structured_content == json.loads(text)
        jsonschema.Draft202012Validator(schema).validate(result.structured_content)
    assert results[-1].is_error
    assert [item.text for item in results[-1].content] == [
        "OperationalError: no such table: absent"
    ]
    assert results[-1].structured_content is None


def test_every_statement_but_a_plain_read_is_refused(database, tmp_path):
    before = (database.read_bytes(), sorted(os.listdir(tmp_path)))
    statements = [
        "INSERT INTO shipments VALUES (481, 1, 1, 'delivered', 1)",
        "UPDATE shipments SET quantity = 0",
        "DELETE FROM shipments",
        "DROP TABLE shipments",
        "CREATE TABLE extra (n INTEGER)",
        f"ATTACH '{tmp_path / 'attached.db'}' AS attached",
        f"VACUUM INTO '{tmp_path / 'vacuumed.db'}'",
        "PRAGMA user_version = 3",
        "SELECT load_extension('x')",
        "SELECT 1; DROP TABLE shipments",
    ]
    _, results = _served(database, *statements, COUNT)
    for statement, result in zip(statements, results[:-1], strict=True):
        assert result.is_error, statement
    _assert_count_unchanged(results[-1])
    assert (database.read_bytes(), sorted(os.listdir(tmp_path))) == before


def test_a_failed_query_says_why_and_the_server_keeps_answering(database):
    cases = {
        "SELEC 1": "syntax error",
        "SELECT * FROM absent": "no such table",
        "SELECT x'ff'": "TypeError",
        "SELECT * FROM shipments a, shipments b": (
            f"more than {invented_database_server.MAX_ROWS} rows"
        ),
        "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c) "
        "SELECT COUNT(*) FROM c": "query stopped after",
    }
    statements = [s for statement in cases for s in (statement, COUNT)]
    _, results = _served(database, *statements)
    for (statement, expected), failed, count in zip(
        cases.items(), results[::2], results[1::2], strict=True
    ):
        assert failed.is_error, statement
        assert expected in failed.content[0].text
        _assert_count_unchanged(count)


@pytest.mark.parametrize("content", [None, "not a load script"], ids=["missing", "unloadable"])
def test_a_file_that_cannot_be_loaded_exits_2(tmp_path, content):
    path = tmp_path / "database.sql"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    before = sorted(os.listdir(tmp_path))
    done = subprocess.run(
        [sys.executable, "-m", "ad_mcp.cli", "serve-invented-database", str(path)],
        check=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        env={"PYTHONPATH": str(SRC)},
        cwd=tmp_path,
    )
    assert done.returncode == 2
    assert done.stdout == ""
    assert done.stderr.startswith("ad-mcp: serve-invented-database: cannot load: ")
    assert sorted(os.listdir(tmp_path)) == before


def test_help_and_setup_doc_name_the_command(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "serve a written invented database over MCP stdio" in out
    text = (ROOT / "docs" / "SETUP.md").read_text(encoding="utf-8")
    after_marker = text.split("<!-- serve-invented-database:command -->\n", 1)[1]
    assert after_marker.startswith("```")
    argv = shlex.split(after_marker.split("```", 2)[1])
    assert argv[:3] == ["uv", "run", "ad-mcp"]
    assert cli._build_parser().parse_args(argv[3:]).command == "serve-invented-database"
