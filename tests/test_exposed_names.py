"""Exposed names '<server>__<tool>': the mapping and its two typed refusals."""

import pytest

from ad_mcp.exposed_names import ExposedNameError, ExposedNameReason, build_exposed_names


def test_valid_pairs_map_to_server_double_underscore_tool():
    """Fails if valid pairs do not map '<server>__<tool>' to their pair, in sorted order."""
    result = build_exposed_names([("second", "fetch"), ("external", "lookup")])
    assert result == {
        "external__lookup": ("external", "lookup"),
        "second__fetch": ("second", "fetch"),
    }
    assert list(result) == sorted(result)


def test_empty_pairs_give_empty_mapping():
    """Fails if no pairs do not give an empty mapping."""
    assert build_exposed_names([]) == {}


def test_exactly_64_is_accepted():
    """Fails if a name of exactly 64 bytes is refused."""
    tool = "t" * (64 - len("s__"))
    name = f"s__{tool}"
    assert len(name) == 64
    assert name in build_exposed_names([("s", tool)])


def test_65_is_refused_name_too_long():
    """Fails if a 65-byte name is not refused name_too_long with its name and source."""
    tool = "t" * (65 - len("s__"))
    name = f"s__{tool}"
    with pytest.raises(ExposedNameError) as raised:
        build_exposed_names([("s", tool)])
    assert raised.value.reason is ExposedNameReason.NAME_TOO_LONG
    assert raised.value.name == name
    assert raised.value.sources == (("s", tool),)
    assert name in str(raised.value)


def test_non_ascii_measured_in_bytes():
    """Fails if the limit counts characters instead of UTF-8 bytes."""
    with pytest.raises(ExposedNameError) as raised:
        build_exposed_names([("s", "é" * 31)])
    assert raised.value.reason is ExposedNameReason.NAME_TOO_LONG
    tool = "é" * 30 + "x"
    assert f"s__{tool}" in build_exposed_names([("s", tool)])


def test_collision_lists_both_sources():
    """Fails if two pairs with one name are not refused name_collision naming both."""
    with pytest.raises(ExposedNameError) as raised:
        build_exposed_names([("a__b", "c"), ("a", "b__c")])
    assert raised.value.reason is ExposedNameReason.NAME_COLLISION
    assert raised.value.name == "a__b__c"
    assert len(raised.value.sources) == 2
    assert set(raised.value.sources) == {("a__b", "c"), ("a", "b__c")}


def test_reasons_distinct():
    """Fails if either refusal reason's value changes."""
    assert ExposedNameReason.NAME_TOO_LONG.value == "name_too_long"
    assert ExposedNameReason.NAME_COLLISION.value == "name_collision"
