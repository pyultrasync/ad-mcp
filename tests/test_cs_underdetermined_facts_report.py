import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT = ROOT / "docs/2026-11-20_cs-underdetermined-facts/REPORT.md"
TASKS_FILE = ROOT / "src/ad_mcp/fixtures/customer_service_tasks/development.json"
REPORT_TEXT = REPORT.read_text(encoding="utf-8")
TASKS = json.loads(TASKS_FILE.read_text(encoding="utf-8"))["tasks"]
_TYPES = {str: "string", int: "integer"}
_MARKER = "<!-- underdetermined-facts:entries -->"


def _entries():
    text = REPORT_TEXT.split(_MARKER, 1)[1]
    start = text.index("```json") + len("```json")
    end = text.index("```", start)
    return json.loads(text[start:end])


def test_report_entries_name_existing_facts():
    for entry in _entries():
        matches = [t for t in TASKS if t["id"] == entry["task"]]
        assert len(matches) == 1
        facts = [f for f in matches[0]["required_facts"] if f["name"] == entry["fact"]]
        assert facts
        assert _TYPES[type(facts[0]["value"])] == entry["type"]


def test_report_entries_unique_and_typed():
    entries = _entries()
    assert isinstance(entries, list) and entries
    for entry in entries:
        assert set(entry) == {"task", "fact", "type"}
        assert entry["type"] in {"string", "integer"}
    assert len({(e["task"], e["fact"]) for e in entries}) == len(entries)


def test_report_names_commit_and_rule():
    for needle in ("eb4ef3b", "DETERMINABLE", "UNDERDETERMINED"):
        assert needle in REPORT_TEXT
