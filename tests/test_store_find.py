"""store.find: listing and searching the operations visible to one session."""

import json
from pathlib import Path

import pytest

from ad_mcp import store

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
SESSION = "s1"


def _put(root: Path, name: str, version: str, summary: str, visibility: str, **extra) -> None:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation.update(name=name, version=version, summary=summary, visibility=visibility, **extra)
    store.put(root, operation)


def test_no_filter_lists_every_visible_entry_sorted_with_only_three_keys(tmp_path):
    """Fails if find drops a visible entry, leaks extra keys, or depends on write order."""
    _put(tmp_path, "zeta.op", "1.0.0", "Last by name.", "promoted")
    _put(tmp_path, "alpha.op", "2.0.0", "Alpha two.", f"session:{SESSION}")
    _put(tmp_path, "alpha.op", "1.0.0", "Alpha one.", "promoted")

    entries = store.find(tmp_path, SESSION)

    assert entries == [
        {"name": "alpha.op", "version": "1.0.0", "summary": "Alpha one."},
        {"name": "alpha.op", "version": "2.0.0", "summary": "Alpha two."},
        {"name": "zeta.op", "version": "1.0.0", "summary": "Last by name."},
    ]
    assert all(set(entry) == {"name", "version", "summary"} for entry in entries)


def test_name_filter_is_exact_equality(tmp_path):
    """Fails if the name filter matches a prefix, a suffix or a different case."""
    _put(tmp_path, "invoices.sum", "1.0.0", "Sum.", "promoted")
    _put(tmp_path, "invoices.count", "1.0.0", "Count.", "promoted")

    assert store.find(tmp_path, SESSION, name="invoices.sum") == [
        {"name": "invoices.sum", "version": "1.0.0", "summary": "Sum."}
    ]
    assert store.find(tmp_path, SESSION, name="invoices") == []
    assert store.find(tmp_path, SESSION, name="sum") == []
    assert store.find(tmp_path, SESSION, name="INVOICES.SUM") == []


def test_word_filter_matches_name_or_summary_case_insensitively(tmp_path):
    """Fails if the word filter misses a name or summary substring, or ignores case."""
    _put(tmp_path, "invoices.sum_open", "1.0.0", "Add up amounts.", "promoted")
    _put(tmp_path, "customers.lookup", "1.0.0", "Find a customer by its OPEN ticket.", "promoted")
    _put(tmp_path, "payments.list", "1.0.0", "List payments.", "promoted")

    by_name = store.find(tmp_path, SESSION, word="SUM_O")
    assert [e["name"] for e in by_name] == ["invoices.sum_open"]

    by_summary = store.find(tmp_path, SESSION, word="ticket")
    assert [e["name"] for e in by_summary] == ["customers.lookup"]

    either = store.find(tmp_path, SESSION, word="Open")
    assert [e["name"] for e in either] == ["customers.lookup", "invoices.sum_open"]


def test_an_operation_of_another_session_never_appears(tmp_path):
    """Fails if find shows an operation that is neither promoted nor this session's."""
    _put(tmp_path, "secret.op", "1.0.0", "Hidden widget report.", "session:other")
    _put(tmp_path, "public.op", "1.0.0", "Shown.", "promoted")

    assert [e["name"] for e in store.find(tmp_path, SESSION)] == ["public.op"]
    assert store.find(tmp_path, SESSION, name="secret.op") == []
    assert store.find(tmp_path, SESSION, word="secret") == []
    assert store.find(tmp_path, SESSION, word="widget") == []


def test_find_agrees_with_get_on_visibility(tmp_path):
    """Fails if find and get stop sharing one visibility rule."""
    _put(tmp_path, "mine.op", "1.0.0", "Mine.", f"session:{SESSION}")
    _put(tmp_path, "theirs.op", "1.0.0", "Theirs.", "session:other")
    _put(tmp_path, "shared.op", "1.0.0", "Shared.", "promoted")

    assert store.get(tmp_path, "mine.op", "1.0.0", SESSION)["name"] == "mine.op"
    assert [e["name"] for e in store.find(tmp_path, SESSION, name="mine.op")] == ["mine.op"]

    with pytest.raises(store.OperationNotFound):
        store.get(tmp_path, "theirs.op", "1.0.0", SESSION)
    assert store.find(tmp_path, SESSION, name="theirs.op") == []

    for session in (SESSION, "other", "anyone"):
        assert store.get(tmp_path, "shared.op", "1.0.0", session)["name"] == "shared.op"
        found = store.find(tmp_path, session, name="shared.op")
        assert [e["name"] for e in found] == ["shared.op"]


def test_no_match_and_missing_root_give_an_empty_list(tmp_path):
    """Fails if find raises instead of returning [] for no match or no store directory."""
    _put(tmp_path, "only.op", "1.0.0", "Only one.", "promoted")

    assert store.find(tmp_path, SESSION, word="nothing-like-this") == []
    assert store.find(tmp_path / "does-not-exist", SESSION) == []


@pytest.mark.parametrize(
    "filters",
    [
        {"name": "only.op", "word": "only"},
        {"name": ""},
        {"word": ""},
        {"word": "  "},
    ],
)
def test_bad_filters_raise_invalid_search_filter(tmp_path, filters):
    """Fails if find accepts both filters, or an empty or whitespace-only filter."""
    _put(tmp_path, "only.op", "1.0.0", "Only one.", "promoted")

    with pytest.raises(store.InvalidSearchFilter):
        store.find(tmp_path, SESSION, **filters)


def test_generated_unreviewed_operation_is_listed_for_its_own_session(tmp_path):
    """Fails if find adds a trust_tier rule that get does not have."""
    _put(
        tmp_path,
        "draft.op",
        "0.1.0",
        "A draft.",
        f"session:{SESSION}",
        trust_tier="generated_unreviewed",
    )

    assert store.find(tmp_path, SESSION) == [
        {"name": "draft.op", "version": "0.1.0", "summary": "A draft."}
    ]
