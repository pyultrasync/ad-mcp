"""``ad-mcp write-invented-database``: the written files, checked by loading them into SQLite."""

import json
import shlex
import sqlite3
from pathlib import Path

import pytest

from ad_mcp import cli, external_config, real_upstream_tasks

ROOT = Path(__file__).resolve().parents[1]
FILES = ("database.sql", "tasks.json")
SEEDS = (1, 2)
NEW_NAME = "invented-database-refusal-target"
TABLES = {
    "depots": ["depot_id", "depot_code", "region"],
    "parts": ["part_id", "part_code", "category", "unit_weight_grams"],
    "shipments": ["shipment_id", "depot_id", "part_id", "status", "quantity"],
}
PERSONAL = {
    *("name", "person", "customer", "email", "phone", "address"),
    *("street", "postcode", "birth", "dob", "gender"),
}
# Written from each task's question, never from the generator's rows.
QUERIES = {
    "top-depot-by-quantity": (
        "SELECT d.depot_code, SUM(s.quantity) AS total FROM shipments s "
        "JOIN depots d ON d.depot_id = s.depot_id "
        "GROUP BY d.depot_code ORDER BY total DESC LIMIT 2"
    ),
    "top-part-by-delivered-quantity": (
        "SELECT p.part_code, SUM(s.quantity) AS total FROM shipments s "
        "JOIN parts p ON p.part_id = s.part_id WHERE s.status = 'delivered' "
        "GROUP BY p.part_code ORDER BY total DESC LIMIT 2"
    ),
    "top-depot-by-returned-weight": (
        "SELECT d.depot_code, SUM(s.quantity * p.unit_weight_grams) AS total FROM shipments s "
        "JOIN depots d ON d.depot_id = s.depot_id JOIN parts p ON p.part_id = s.part_id "
        "WHERE s.status = 'returned' GROUP BY d.depot_code ORDER BY total DESC LIMIT 2"
    ),
    "total-delivered-quantity": "SELECT SUM(quantity) FROM shipments WHERE status = 'delivered'",
    "delivered-minus-returned-quantity": (
        "SELECT (SELECT SUM(quantity) FROM shipments WHERE status = 'delivered') - "
        "(SELECT SUM(quantity) FROM shipments WHERE status = 'returned')"
    ),
    "north-in-transit-quantity": (
        "SELECT SUM(s.quantity) FROM shipments s JOIN depots d ON d.depot_id = s.depot_id "
        "WHERE s.status = 'in_transit' AND d.region = 'north'"
    ),
    "valve-total-weight-grams": (
        "SELECT SUM(s.quantity * p.unit_weight_grams) FROM shipments s "
        "JOIN parts p ON p.part_id = s.part_id WHERE p.category = 'valve'"
    ),
    "west-bearing-delivered-weight-grams": (
        "SELECT SUM(s.quantity * p.unit_weight_grams) FROM shipments s "
        "JOIN depots d ON d.depot_id = s.depot_id JOIN parts p ON p.part_id = s.part_id "
        "WHERE s.status = 'delivered' AND p.category = 'bearing' AND d.region = 'west'"
    ),
}


def _run(seed, out):
    try:
        cli.main(["write-invented-database", "--seed", str(seed), "--out", str(out)])
    except SystemExit as error:
        return error.code
    return 0


def _written(seed, out):
    assert _run(seed, out) == 0
    return out


def _load(out):
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript((out / "database.sql").read_text(encoding="utf-8"))
    return conn


def _tasks(out):
    return json.loads((out / "tasks.json").read_text(encoding="utf-8"))["tasks"]


def test_writes_exactly_two_files(tmp_path):
    out = _written(1, tmp_path / "out")
    assert {path.name for path in out.iterdir()} == set(FILES)


def test_existing_task_file_check_accepts_the_file(tmp_path, monkeypatch):
    tasks_path = _written(1, tmp_path / "out") / "tasks.json"
    server = {
        "transport": "streamable_http",
        "url": "https://database.invalid/mcp",
        "code_runs_allowed": True,
    }
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"servers": {"database": server}}), encoding="utf-8")
    specs = external_config.load_upstreams({external_config.CONFIG_ENV: str(cfg)})
    assert len(real_upstream_tasks.load_task_file(tasks_path, specs)) == len(QUERIES)
    monkeypatch.setenv(external_config.CONFIG_ENV, str(cfg))
    cli.main(["check-real-upstream-tasks", str(tasks_path)])


def test_same_seed_gives_identical_bytes_and_sign_matters(tmp_path):
    first, second = _written(1, tmp_path / "a"), _written(1, tmp_path / "b")
    for name in FILES:
        assert (first / name).read_bytes() == (second / name).read_bytes()
    negative = _written(-1, tmp_path / "negative")
    assert (first / FILES[0]).read_bytes() != (negative / FILES[0]).read_bytes()


def test_another_seed_keeps_wording_and_changes_every_answer(tmp_path):
    first, second = (_written(seed, tmp_path / str(seed)) for seed in SEEDS)
    one, two = _tasks(first), _tasks(second)
    fixed = [[(t["id"], t["upstream"], t["question"]) for t in tasks] for tasks in (one, two)]
    assert fixed[0] == fixed[1]
    assert (first / FILES[0]).read_bytes() != (second / FILES[0]).read_bytes()
    for a, b in zip(one, two, strict=True):
        assert a["expected"]["value"] != b["expected"]["value"], a["id"]


@pytest.mark.parametrize("seed", SEEDS)
def test_answers_are_true_of_the_loaded_database_read_only(tmp_path, seed):
    out = _written(seed, tmp_path / "out")
    tasks = _tasks(out)
    assert sorted(QUERIES) == sorted(task["id"] for task in tasks)
    conn = _load(out)
    before = list(conn.iterdump())
    conn.execute("PRAGMA query_only=ON")
    for task in tasks:
        assert task["question"].startswith(("Which ", "What is ")), task["id"]
        rows = conn.execute(QUERIES[task["id"]]).fetchall()
        value = task["expected"]["value"]
        assert type(value) in (str, int), task["id"]
        assert type(rows[0][0]) is type(value), task["id"]
        assert rows[0][0] == value, task["id"]
        if task["id"].startswith("top-"):
            assert len(rows) == 2 and rows[0][1] != rows[1][1], task["id"]
    assert list(conn.iterdump()) == before


@pytest.mark.parametrize("case", ["absolute", "relative", "symlinked_parent", "symlinked_file"])
def test_refuses_output_inside_the_repository(tmp_path, monkeypatch, capsys, case):
    target = ROOT / NEW_NAME
    if case == "absolute":
        out = target
    elif case == "relative":
        monkeypatch.chdir(ROOT)
        out = Path(NEW_NAME)
    elif case == "symlinked_parent":
        target = ROOT / "docs" / NEW_NAME
        (tmp_path / "link").symlink_to(ROOT / "docs", target_is_directory=True)
        out = tmp_path / "link" / NEW_NAME
    else:
        out = tmp_path / "out"
        out.mkdir()
        (out / "database.sql").symlink_to(target)
    assert not target.exists()
    assert _run(1, out) == 2
    assert "output_inside_repository" in capsys.readouterr().err
    assert not target.exists()
    assert not any((out / name).exists() for name in FILES)


def test_refuses_existing_output_and_leaves_it_unchanged(tmp_path, capsys):
    out = _written(1, tmp_path / "out")
    before = [(out / name).read_bytes() for name in FILES]
    assert _run(2, out) == 2
    assert "output_exists" in capsys.readouterr().err
    assert [(out / name).read_bytes() for name in FILES] == before


def test_refuses_an_output_that_is_a_regular_file(tmp_path, capsys):
    out = tmp_path / "plain-file"
    out.write_text("kept", encoding="utf-8")
    assert _run(1, out) == 2
    assert "output_unwritable" in capsys.readouterr().err
    assert out.read_text(encoding="utf-8") == "kept"


@pytest.mark.parametrize("seed", SEEDS)
def test_schema_and_portability(tmp_path, seed):
    out = _written(seed, tmp_path / "out")
    conn = _load(out)
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    schema = {
        name: [column[1] for column in conn.execute(f"PRAGMA table_info({name})")]
        for name in names
    }
    assert schema == TABLES
    columns = [column for table in schema.values() for column in table]
    assert not PERSONAL & {token for column in columns for token in column.split("_")}
    assert all(identifier == identifier.lower() for identifier in [*names, *columns])

    cells = [v for name in names for row in conn.execute(f"SELECT * FROM {name}") for v in row]
    values = cells + [task["expected"]["value"] for task in _tasks(out)]
    assert {type(value) for value in values} == {int, str}
    assert all(-(2**31) <= value <= 2**31 - 1 for value in values if type(value) is int)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    script = (out / "database.sql").read_bytes()
    assert script.isascii()
    assert b'"' not in script and b"`" not in script


def test_setup_doc_section_and_command():
    text = (ROOT / "docs" / "SETUP.md").read_text(encoding="utf-8")
    after_marker = text.split("<!-- invented-database:command -->\n", 1)[1]
    assert after_marker.startswith("```")
    argv = shlex.split(after_marker.split("```", 2)[1])
    assert argv[:3] == ["uv", "run", "ad-mcp"]
    assert cli._build_parser().parse_args(argv[3:]).command == "write-invented-database"
    section = text.split("## Writing the invented database and its tasks", 1)[1]
    section = section.split("\n## ", 1)[0]
    for phrase in (
        "PostgreSQL",
        "SQLite",
        "has not been loaded into a live PostgreSQL server",
        "`database`",
        "`code_runs_allowed`",
    ):
        assert phrase in section
