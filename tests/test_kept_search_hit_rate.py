"""Holds the invented shelf of poc/fixtures/kept_search_shelf.json to its rules, and pins what
poc/kept_search_hit_rate.py measures on it with the shipped kept-program search.
"""

import importlib.util
import json
import re
import socket
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

import pytest

from ad_mcp import (
    cli,
    container_executor,
    cs_model_client,
    executor,
    http_transport,
    kept_programs,
    list_upstream_tools,
    model_client,
    monty_executor,
    runner,
    stdio_transport,
    upstream_session,
)
from ad_mcp.cs_catalog_search import words

# Shares measured while each group was listed in name order, before the closest match came first.
NAME_ORDER_FIRST_SHARE = 36 / 150
NAME_ORDER_FIRST_THREE_SHARE = 77 / 150

POC = Path(__file__).resolve().parents[1] / "poc"
_spec = importlib.util.spec_from_file_location("hit_rate", POC / "kept_search_hit_rate.py")
hit_rate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hit_rate)


@pytest.fixture(scope="module")
def shelf():
    return json.loads(hit_rate.SHELF_PATH.read_text(encoding="utf-8"))


def _store(tmp_path, shelf):
    root = tmp_path / "shelf-store"
    return root, hit_rate.build_store(root, shelf["programs"])


def _listed(root, question):
    return [result["name"] for result in kept_programs.search(root, question["question"])]


def _files(*folders):
    return {
        path: path.read_bytes()
        for folder in folders
        for path in folder.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


def test_shelf_counts_and_unreviewed(tmp_path, shelf):
    """Fails if the shelf is too small, repeats an entry, or a program is not kept unreviewed."""
    programs, questions = shelf["programs"], shelf["questions"]
    assert len(programs) >= 30
    assert all(set(program) == {"id", "need"} for program in programs)
    assert len({program["id"] for program in programs}) == len(programs)
    assert len({program["need"] for program in programs}) == len(programs)
    assert len({question["question"] for question in questions}) == len(questions)
    per_program = Counter(question["expected"] for question in questions)
    assert all(per_program[program["id"]] >= 5 for program in programs)

    root, names = _store(tmp_path, shelf)
    entries, problems = kept_programs.list_kept(root)
    assert problems == []
    assert sorted(entry["name"] for entry in entries) == sorted(names.values())
    assert len(entries) == len(programs)
    assert {entry["trust_tier"] for entry in entries} == {"generated_unreviewed"}


def test_baseline_shares(tmp_path, shelf):
    """Fails if the right program is listed first, or in the first three, less often than in
    name order, or if the share of questions that do not find it moves."""
    path = tmp_path / "report.json"
    hit_rate.main(["--report", str(path)])
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["questions"] == len(shelf["questions"])
    assert report["first_share"] >= NAME_ORDER_FIRST_SHARE
    assert report["first_three_share"] >= NAME_ORDER_FIRST_THREE_SHARE
    assert report["not_listed_share"] == 30 / 150


def test_direct_search_gives_the_same_shares(tmp_path, shelf):
    """Fails if the measure reports other shares than the shipped search itself gives."""
    root, names = _store(tmp_path, shelf)
    positions = []
    for question in shelf["questions"]:
        listed, right = _listed(root, question), names[question["expected"]]
        positions.append(listed.index(right) if right in listed else None)
    total = len(positions)
    report = hit_rate.measure(shelf)
    assert report["first_share"] == sum(p == 0 for p in positions) / total
    assert report["first_three_share"] == sum(p in {0, 1, 2} for p in positions) / total
    assert report["not_listed_share"] == sum(p is None for p in positions) / total


def test_most_questions_match_several_programs(tmp_path, shelf):
    """Fails if half of the questions or fewer match more than one program, so that the order
    of the results would hardly matter."""
    root, _names = _store(tmp_path, shelf)
    several = sum(len(_listed(root, question)) > 1 for question in shelf["questions"])
    assert several > len(shelf["questions"]) / 2


def test_a_question_shares_no_word_with_its_program(tmp_path, shelf):
    """Fails if every question shares a word with its program, so that none tests a full
    rewording."""
    _root, names = _store(tmp_path, shelf)
    needs = {program["id"]: program["need"] for program in shelf["programs"]}
    assert any(
        words(question["question"])
        and not words(question["question"])
        & (words(names[question["expected"]]) | words(needs[question["expected"]]))
        for question in shelf["questions"]
    )


def test_no_question_repeats_its_need(shelf):
    """Fails if a question equals, contains or is contained in its program's need."""

    def normal(text):
        return " ".join(re.findall("[a-z0-9]+", text.lower()))

    needs = {program["id"]: normal(program["need"]) for program in shelf["programs"]}
    repeats = [
        question["question"]
        for question in shelf["questions"]
        if normal(question["question"]) in needs[question["expected"]]
        or needs[question["expected"]] in normal(question["question"])
    ]
    assert repeats == []


@pytest.mark.parametrize("extra", [{}, {"expected": "not-on-the-shelf"}])
def test_bad_expected_program_stops_the_run(tmp_path, extra):
    """Fails if a question without a program on the shelf is measured, or the committed shelf
    is refused."""
    text = "Which kites flew highest?"
    path, report = tmp_path / "shelf.json", tmp_path / "report.json"
    bad = {
        "about": "Invented.",
        "programs": [{"id": "kite-heights", "need": "Rank kites by height"}],
        "questions": [{"question": text, **extra}],
    }
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(SystemExit) as refused:
        hit_rate.main(["--report", str(report), "--shelf", str(path)])
    assert text in str(refused.value)
    assert not report.exists()
    assert hit_rate.load_shelf(hit_rate.SHELF_PATH)["questions"]


def test_run_starts_nothing(tmp_path, monkeypatch):
    """Fails if the measure runs a program, opens an upstream, calls a model, connects a socket
    or starts a process."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("the measure started something")

    for owner, name in (
        (runner, "run_task"),
        (cli, "_attended_need_run"),
        (kept_programs, "run_reviewed"),
        (executor, "run"),
        (monty_executor, "run"),
        (container_executor, "run"),
        (list_upstream_tools, "open_spec"),
        (upstream_session, "open_upstream"),
        (upstream_session, "open_stdio_session"),
        (http_transport, "open_session"),
        (stdio_transport, "open_session"),
        (cs_model_client, "_run_transport"),
        (model_client.CommandClient, "_run_command"),
        (socket.socket, "connect"),
        (subprocess, "run"),
        (subprocess, "Popen"),
    ):
        monkeypatch.setattr(owner, name, refuse)
    report = tmp_path / "report.json"
    hit_rate.main(["--report", str(report)])
    assert report.exists()


def test_run_writes_only_its_report(tmp_path, monkeypatch):
    """Fails if the measure writes to the user's kept store, to poc/ or anywhere else under the
    test's folder than its report, or leaves its temporary store behind."""
    hit_rate.build_store(
        kept_programs.store_root(), [{"id": "kite-heights", "need": "Rank kites by height"}]
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    report = tmp_path / "report.json"
    before = _files(tmp_path, POC)
    assert any(kept_programs.store_root() in path.parents for path in before)
    hit_rate.main(["--report", str(report)])
    after = _files(tmp_path, POC)
    assert after.pop(report)
    assert after == before
    assert list(scratch.iterdir()) == []
