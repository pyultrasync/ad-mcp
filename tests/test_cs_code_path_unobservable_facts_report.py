import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT_TEXT = (ROOT / "docs/2026-11-20_cs-code-path-unobservable-facts/REPORT.md").read_text(
    encoding="utf-8"
)
TASKS = json.loads(
    (ROOT / "src/ad_mcp/fixtures/customer_service_tasks/development.json").read_text(
        encoding="utf-8"
    )
)["tasks"]
WRITE = [t for t in TASKS if t["kind"] == "write"]
_MARKER = "<!-- code-path-unobservable-facts:entries -->"


def _entries():
    text = REPORT_TEXT.split(_MARKER, 1)[1]
    start = text.index("```json") + len("```json")
    end = text.index("```", start)
    return json.loads(text[start:end])


def _write_step(task):
    tool = task["consented_write"]["tool"]
    return next(i for i, s in enumerate(task["reference_sequence"], 1) if s["tool"] == tool)


def _census():
    census = []
    for task in WRITE:
        ws = _write_step(task)
        late = [f["name"] for f in task["required_facts"] if f["derivation"]["step"] > ws]
        census.append(
            {
                "task": task["id"],
                "write_step": ws,
                "status": "has_unobservable" if late else "all_observable",
                "unobservable_facts": late,
            }
        )
    return census


def test_every_write_fact_names_an_integer_step():
    for task in WRITE:
        for fact in task["required_facts"]:
            step = fact["derivation"]["step"]
            assert type(step) is int
            assert 1 <= step <= len(task["reference_sequence"])


def test_census_covers_every_write_task():
    assert [e["task"] for e in _entries()] == [t["id"] for t in WRITE]


def test_report_entries_equal_census():
    assert _entries() == _census()


def test_census_names_cs_dev_20():
    entry = next(e for e in _entries() if e["task"] == "cs-dev-20")
    assert entry == {
        "task": "cs-dev-20",
        "write_step": 4,
        "status": "all_observable",
        "unobservable_facts": [],
    }
    assert "cs-dev-20" in REPORT_TEXT.split(_MARKER, 1)[0]


def test_census_finds_cs_dev_24_reread():
    found = [(e["task"], f) for e in _entries() for f in e["unobservable_facts"]]
    assert found == [("cs-dev-24", "settled_ticket_status")]


def test_report_names_commit_and_rule():
    for needle in (
        "3fa1db3",
        "ae722f83fdea7d438f3e27bb047773965ba020f0",
        "UNOBSERVABLE",
        "_consent_after",
        "cs-code-consent-turn-and-post-write-reads",
    ):
        assert needle in REPORT_TEXT
