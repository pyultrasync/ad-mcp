"""Hermetic unit tests for kept_programs.search and kept_programs.describe (tmp paths only)."""

from __future__ import annotations

import json

import pytest

from ad_mcp import (
    contract,
    cs_model_client,
    gateway,
    kept_programs,
    reviewed_approval,
    store,
    synthetic_tools,
)

CODE_A = 'x = "CODEMARK_A_91"'
CODE_B = 'y = "CODEMARK_B_92"'
MARKERS = ("CODEMARK_A_91", "CODEMARK_B_92")


def _seed(root, code, need, reviewed):
    sha = contract.code_sha256(code)
    kept_programs.keep(
        root,
        {"code": code, "code_sha256": sha, "trust_tier": "generated_unreviewed"},
        ["alpha/fetch"],
        need,
    )
    if reviewed:
        path = root / f"{kept_programs.kept_name(sha)}@{kept_programs.VERSION}.json"
        entry = json.loads(path.read_text(encoding="utf-8"))
        store.put(root, {**entry, "trust_tier": reviewed_approval.REVIEWED_TIER})
    return kept_programs.kept_name(sha)


@pytest.fixture
def seeded(tmp_path):
    root = tmp_path / "kept"
    a = _seed(root, CODE_A, "overdue invoices per customer", reviewed=False)
    b = _seed(root, CODE_B, "open tickets per customer", reviewed=True)
    return root, a, b


def test_search_matches_hash_word_and_shared_word(seeded):
    root, a, b = seeded
    by_hash = kept_programs.search(root, contract.code_sha256(CODE_A))
    assert [e["name"] for e in by_hash] == [a]
    assert by_hash[0]["trust_tier"] == "generated_unreviewed"

    by_word = kept_programs.search(root, "tickets")
    assert [e["name"] for e in by_word] == [b]
    assert by_word[0]["trust_tier"] == reviewed_approval.REVIEWED_TIER

    both = kept_programs.search(root, "customer")
    assert {e["name"] for e in both} == {a, b}
    assert [(e["name"], e["version"]) for e in both] == sorted(
        (e["name"], e["version"]) for e in both
    )


def test_search_with_no_words_is_empty(seeded):
    root, _a, _b = seeded
    assert kept_programs.search(root, "  ") == []
    assert kept_programs.search(root, "!!") == []


def test_search_of_absent_root_is_empty_and_creates_nothing(tmp_path):
    absent = tmp_path / "absent"
    assert kept_programs.search(absent, "x") == []
    assert not absent.exists()


def test_describe_returns_listed_fields_and_input_names(seeded):
    root, a, _b = seeded
    entry = kept_programs.describe(root, a, kept_programs.VERSION)
    assert set(entry) == set(kept_programs.LISTED_FIELDS) | {
        "input_names",
        "input_names_determined",
    }
    assert entry["called_tools"] == ["alpha/fetch"]
    assert entry["trust_tier"] == "generated_unreviewed"
    assert "operation" not in entry


def test_describe_unknown_name_or_version_is_not_found(seeded):
    root, a, _b = seeded
    with pytest.raises(kept_programs.KeptLoadError) as unknown_name:
        kept_programs.describe(root, "kept.get_" + "0" * 64, kept_programs.VERSION)
    assert unknown_name.value.reason is kept_programs.LoadRefusal.NOT_FOUND
    with pytest.raises(kept_programs.KeptLoadError) as unknown_version:
        kept_programs.describe(root, a, "9.9.9")
    assert unknown_version.value.reason is kept_programs.LoadRefusal.NOT_FOUND


def test_results_never_hold_code(seeded):
    root, a, b = seeded
    results = [
        kept_programs.search(root, "customer"),
        kept_programs.search(root, "tickets"),
        kept_programs.search(root, contract.code_sha256(CODE_A)),
        kept_programs.describe(root, a, kept_programs.VERSION),
        kept_programs.describe(root, b, kept_programs.VERSION),
    ]
    for result in results:
        text = json.dumps(result)
        for marker in MARKERS:
            assert marker not in text


def test_search_and_describe_call_no_tool_and_no_model(seeded, monkeypatch):
    root, a, _b = seeded
    calls: list[str] = []

    def _spy(label):
        def _raise(*args, **kwargs):
            calls.append(label)
            raise AssertionError(label)

        return _raise

    monkeypatch.setattr(gateway.Gateway, "call", _spy("gateway.call"))
    monkeypatch.setattr(synthetic_tools, "call", _spy("synthetic_tools.call"))
    monkeypatch.setattr(cs_model_client, "_run_transport", _spy("_run_transport"))

    kept_programs.search(root, "customer")
    kept_programs.describe(root, a, kept_programs.VERSION)
    assert calls == []
