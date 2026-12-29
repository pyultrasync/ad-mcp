"""The data-flow exit check's pure core: whole foreign distinctive values are refused at
an exit, after one normalisation, unless the run's inputs or an own row read earlier hold
them. Every row here is invented; nothing touches a file, a process or the network.
"""

from __future__ import annotations

import base64
import json

import pytest

from ad_mcp.account_scope import FieldClass, ResponseAttribution
from ad_mcp.data_flow_exit import (
    ExitKind,
    ExitRefusal,
    ExitRefusalReason,
    RunValueTracker,
    normalise,
    string_leaves,
)

_DECLARED = ResponseAttribution(
    "badges",
    True,
    "account_id",
    field_classes=(("badge_code", FieldClass.DISTINCTIVE), ("tier", FieldClass.SHARED)),
)
_BINDING = "acct-a"
_MARKER = "BADGE-0001-B"
_FOREIGN_ROW = {"account_id": "acct-b", "badge_code": _MARKER, "tier": "silver"}
_FOREIGN_ROWS = [_FOREIGN_ROW, {"account_id": "acct-c", "badge_code": "", "tier": "gold"}]
_VARIANTS = [_MARKER, _MARKER.lower(), f"  {_MARKER}\n"]


def _tracker() -> RunValueTracker:
    tracker = RunValueTracker(_BINDING)
    tracker.record_response({"badges": _FOREIGN_ROWS}, _DECLARED)
    return tracker


def test_normalise_strips_and_casefolds():
    """Fails if the one normalisation stops trimming or casefolding, or does more."""
    assert normalise(f"  {_MARKER}\n") == "badge-0001-b"
    assert normalise("Straße") == "strasse"
    assert normalise("a  b") == "a  b"


@pytest.mark.parametrize("exit_kind", list(ExitKind))
@pytest.mark.parametrize("variant", _VARIANTS, ids=["exact", "lower", "padded"])
def test_whole_foreign_distinctive_value_is_refused_at_every_exit(exit_kind, variant):
    """Fails if the marker, in any case or padding, passes any exit."""
    refusal = _tracker().check(exit_kind, variant)
    assert refusal == ExitRefusal(exit_kind, FieldClass.DISTINCTIVE)
    assert refusal.reason == ExitRefusalReason.FOREIGN_VALUE.value == "data_flow_exit_foreign_value"


@pytest.mark.parametrize(
    "value",
    [{"a": {"b": _MARKER}}, {"a": [1, None, ("x", _MARKER)]}, {_MARKER: 1}],
    ids=["dict-value", "list-item", "dict-key"],
)
def test_check_value_finds_the_marker_nested(value):
    """Fails if the marker hides in a nested dict value, a list item or a dict key."""
    refusal = _tracker().check_value(ExitKind.RETURN_VALUE, value)
    assert refusal == ExitRefusal(ExitKind.RETURN_VALUE, FieldClass.DISTINCTIVE)
    assert list(string_leaves({"k": ["v", 3, {"n": ("w",)}], 7: None})) == ["k", "v", "n", "w"]


def test_check_call_checks_the_tool_name_first_then_the_args():
    """Fails if the tool name is not checked, the args are not, or the name is not first."""
    tracker = _tracker()
    assert tracker.check_call(_MARKER, {}).exit is ExitKind.TOOL_NAME
    assert tracker.check_call("ledger/x", {"q": [_MARKER]}).exit is ExitKind.TOOL_ARGUMENT
    assert tracker.check_call(_MARKER, {"q": _MARKER}).exit is ExitKind.TOOL_NAME
    assert tracker.check_call("ledger/x", {"q": "fine"}) is None
    assert tracker.check_call(None, {"q": _MARKER}).exit is ExitKind.TOOL_ARGUMENT


def test_a_refusal_never_carries_the_value():
    """Fails if the marker, raw or normalised, shows in a refusal's repr, str, reason or detail."""
    refusal = _tracker().check(ExitKind.TOOL_ARGUMENT, _MARKER)
    assert refusal.detail() == {"exit": "tool_argument", "field_class": "distinctive"}
    shown = [repr(refusal), str(refusal), refusal.reason, json.dumps(refusal.detail())]
    for text in shown:
        assert _MARKER not in text
        assert normalise(_MARKER) not in text.casefold()


def test_an_own_row_permits_only_from_when_it_is_read():
    """Fails if an own-account row holding the value permits it before it was read, or not after."""
    tracker = _tracker()
    assert tracker.check(ExitKind.TOOL_ARGUMENT, _MARKER) is not None
    tracker.record_row({"account_id": _BINDING, "badge_code": _MARKER, "tier": "gold"}, _DECLARED)
    for exit_kind in ExitKind:
        assert tracker.check(exit_kind, _MARKER) is None


def test_run_inputs_permit_the_value_at_every_exit():
    """Fails if a value the run was given as an input is refused at any exit."""
    tracker = RunValueTracker(_BINDING)
    tracker.record_inputs({"q": _MARKER})
    tracker.record_response({"badges": _FOREIGN_ROWS}, _DECLARED)
    for exit_kind in ExitKind:
        assert tracker.check(exit_kind, _MARKER) is None
    assert tracker.check_call(_MARKER, {"q": _MARKER}) is None


def test_a_shared_value_of_a_foreign_row_is_never_refused():
    """Fails if a shared-class field value of a foreign row is watched."""
    tracker = _tracker()
    for exit_kind in ExitKind:
        assert tracker.check(exit_kind, "silver") is None
        assert tracker.check(exit_kind, "acct-b") is None


@pytest.mark.parametrize(
    "candidate",
    [
        _MARKER[:6],
        _MARKER[::-1],
        base64.b64encode(_MARKER.encode()).decode(),
        f"see {_MARKER} for details",
        str(len(_FOREIGN_ROWS)),
    ],
    ids=["part", "reversed", "base64", "embedded", "count"],
)
def test_non_goals_are_not_refused(candidate):
    """Fails if a part, a transformed or encoded value, or a derived count is refused."""
    tracker = _tracker()
    for exit_kind in ExitKind:
        assert tracker.check(exit_kind, candidate) is None


def test_short_empty_and_non_string_values_are_not_watched():
    """Fails if a short or empty distinctive value, or a non-str value, is watched or checked."""
    tracker = RunValueTracker(_BINDING)
    rows = [
        {"account_id": "acct-b", "badge_code": "abc1234", "tier": "gold"},
        {"account_id": "acct-c", "badge_code": "", "tier": "gold"},
        {"account_id": "acct-d", "badge_code": None, "tier": None},
        {"account_id": "acct-e", "badge_code": 12345678, "tier": "gold"},
        {"account_id": "acct-f", "badge_code": " " * 9, "tier": "gold"},
    ]
    tracker.record_response({"badges": rows}, _DECLARED)
    for candidate in ("abc1234", "", "12345678", " " * 9):
        assert tracker.check(ExitKind.RETURN_VALUE, candidate) is None
    assert tracker.check_value(ExitKind.RETURN_VALUE, [12345678, None, 1.5, True]) is None


def test_no_binding_treats_no_row_as_own():
    """Fails if a tracker with no binding permits a row whose owner field is missing."""
    tracker = RunValueTracker(None)
    tracker.record_row({"badge_code": _MARKER, "tier": "gold"}, _DECLARED)
    assert tracker.check(ExitKind.RETURN_VALUE, _MARKER) is not None


def test_record_response_reads_many_and_single_containers():
    """Fails if rows are not fed from a list container or from a single-record container."""
    many = RunValueTracker(_BINDING)
    many.record_response({"badges": [_FOREIGN_ROW, "not a row"]}, _DECLARED)
    assert many.check(ExitKind.RETURN_VALUE, _MARKER) is not None
    single_attribution = ResponseAttribution(
        "badge", False, "account_id", field_classes=_DECLARED.field_classes
    )
    single = RunValueTracker(_BINDING)
    single.record_response({"badge": _FOREIGN_ROW}, single_attribution)
    assert single.check(ExitKind.TOOL_NAME, _MARKER) is not None


def test_the_marker_refusals_depend_on_check(monkeypatch):
    """Fails if check_value or check_call refuses by any path other than RunValueTracker.check."""
    tracker = _tracker()
    assert tracker.check_value(ExitKind.RETURN_VALUE, {"code": _MARKER}) is not None
    assert tracker.check_call(_MARKER, {"q": _MARKER}) is not None
    monkeypatch.setattr(RunValueTracker, "check", lambda self, exit, text: None)
    assert tracker.check_value(ExitKind.RETURN_VALUE, {"code": _MARKER}) is None
    assert tracker.check_call(_MARKER, {"q": _MARKER}) is None
