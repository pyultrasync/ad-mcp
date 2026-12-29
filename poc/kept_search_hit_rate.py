"""Run: uv run python poc/kept_search_hit_rate.py --report /tmp/kept_search_report.json

Measures how often the shipped kept-program search (ad_mcp.kept_programs.search, the function
the served search tool calls) finds the right program for a reworded question. The shelf of
needs and questions, poc/fixtures/kept_search_shelf.json, is invented. Every program is kept
unreviewed in a temporary store, so the search opens no upstream; nothing here runs a program
or calls a model. The search orders equal matches by kept name, a hash of the program's code,
and the code is made from the program's id, so the result is the same on every machine.
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from ad_mcp import contract, kept_programs

SHELF_PATH = Path(__file__).resolve().parent / "fixtures" / "kept_search_shelf.json"
DEFINITIONS = {
    "first_share": "share of all questions whose right program is listed first",
    "first_three_share": (
        "share of all questions whose right program is listed first, second or third"
    ),
    "not_listed_share": (
        "share of all questions whose right program is not in the search results at all; "
        "the search has no result limit"
    ),
    "note": (
        "a right program listed fourth or later counts in neither first_three_share nor "
        "not_listed_share, and first_three_share includes first_share, so the shares do not "
        "sum to one"
    ),
}


def load_shelf(path: Path) -> dict[str, Any]:
    """Read a shelf; ValueError names the first question without an expected program on it."""
    shelf = json.loads(path.read_text(encoding="utf-8"))
    ids = {program["id"] for program in shelf["programs"]}
    for question in shelf["questions"]:
        text, expected = question["question"], question.get("expected")
        if not expected:
            raise ValueError(f"question names no expected program: {text!r}")
        if expected not in ids:
            raise ValueError(f"question names {expected!r}, which is not on the shelf: {text!r}")
    return shelf


def build_store(root: Path, programs: list[dict[str, str]]) -> dict[str, str]:
    """Keep every program unreviewed under root and return its kept name by shelf id."""
    names = {}
    for program in programs:
        code = f"def run(tools, args):\n    return {program['id']!r}\n"
        sha = contract.code_sha256(code)
        operation = {"code": code, "code_sha256": sha, "trust_tier": "generated_unreviewed"}
        kept_programs.keep(root, operation, [], program["need"])
        names[program["id"]] = kept_programs.kept_name(sha)
    return names


def measure(shelf: dict[str, Any]) -> dict[str, Any]:
    """Ask the shipped search every question and return the report."""
    first = first_three = not_listed = 0
    with tempfile.TemporaryDirectory(prefix="kept_search_") as tmp:
        root = Path(tmp)
        names = build_store(root, shelf["programs"])
        for question in shelf["questions"]:
            listed = [r["name"] for r in kept_programs.search(root, question["question"])]
            right = names[question["expected"]]
            first += right in listed[:1]
            first_three += right in listed[:3]
            not_listed += right not in listed
    total = len(shelf["questions"])
    return {
        "programs": len(shelf["programs"]),
        "questions": total,
        "first_share": first / total,
        "first_three_share": first_three / total,
        "not_listed_share": not_listed / total,
        "definitions": DEFINITIONS,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Measure the kept-program search.")
    parser.add_argument("--report", type=Path, required=True, help="the JSON report to write")
    parser.add_argument("--shelf", type=Path, default=SHELF_PATH)
    args = parser.parse_args(argv)
    try:
        shelf = load_shelf(args.shelf)
    except ValueError as exc:
        raise SystemExit(f"shelf refused: {exc}") from None
    text = json.dumps(measure(shelf), indent=2) + "\n"
    args.report.write_text(text, encoding="utf-8")
    print(text, end="")


if __name__ == "__main__":
    main()
