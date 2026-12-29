"""Typed error detail from an error-marked external result, and its config field.

Pure functions and a config file under ``tmp_path``; no network. All values are synthetic.
"""

import json
from pathlib import Path

import pytest

from ad_mcp import error_detail, external_config
from ad_mcp.error_detail import ExclusionReason, extract
from ad_mcp.external_config import (
    CONFIG_ENV,
    ConfigError,
    ConfigErrorReason,
    ErrorDetailLocations,
    Secret,
    load,
)

CREDENTIAL = "synthetic-credential-e4c1"
LOCATIONS = ErrorDetailLocations(
    code=("error", "code"), status=("error", "status"), retryable=("error", "retryable")
)
_NESTED = {"code": "RATE_LIMITED", "status": 429, "retryable": True}


def _extract(value):
    return extract(value, LOCATIONS, Secret(CREDENTIAL))


def test_constants_and_reasons_are_pinned():
    assert error_detail.CODE_MAX_CHARS == 64
    assert error_detail.CODE_PATTERN.pattern == r"[A-Za-z_][A-Za-z0-9_]*"
    assert error_detail.STATUS_MIN == 0
    assert error_detail.STATUS_MAX == 999
    assert external_config.ERROR_DETAIL_MAX_DEPTH == 8
    assert {reason.name: reason.value for reason in ExclusionReason} == {
        "MISSING": "error_detail_missing",
        "WRONG_TYPE": "error_detail_wrong_type",
        "OUT_OF_BOUNDS": "error_detail_out_of_bounds",
        "NOT_IDENTIFIER": "error_detail_not_identifier",
        "CONTAINS_CREDENTIAL": "error_detail_contains_credential",
    }
    assert len({reason.value for reason in ExclusionReason}) == 5


def test_nested_location_is_carried_and_same_named_keys_elsewhere_are_ignored():
    value = {
        "SYNTHETIC_ERROR": "synthetic failure",
        "error": dict(_NESTED),
        "code": "TOP_LEVEL",
        "status": 500,
        "retryable": False,
        "sibling": {"code": "SIBLING", "status": 503, "retryable": False},
    }
    assert _extract(value) == {"values": _NESTED, "excluded": {}}


_PLANTED = "srv-detail-sentinel-3a9f"


def _with(name, found):
    error = dict(_NESTED)
    error[name] = found
    return {"error": error}


@pytest.mark.parametrize(
    ("value", "name", "reason"),
    [
        ({"error": {"status": 429, "retryable": True}}, "code", ExclusionReason.MISSING),
        (_with("status", "429"), "status", ExclusionReason.WRONG_TYPE),
        (_with("status", True), "status", ExclusionReason.WRONG_TYPE),
        (_with("retryable", "true"), "retryable", ExclusionReason.WRONG_TYPE),
        (_with("retryable", 1), "retryable", ExclusionReason.WRONG_TYPE),
        (_with("code", 7), "code", ExclusionReason.WRONG_TYPE),
        (_with("code", "A" * 65), "code", ExclusionReason.OUT_OF_BOUNDS),
        (_with("status", 1000), "status", ExclusionReason.OUT_OF_BOUNDS),
        (_with("status", -1), "status", ExclusionReason.OUT_OF_BOUNDS),
        (_with("code", "rate-limited"), "code", ExclusionReason.NOT_IDENTIFIER),
        (_with("code", "1abc"), "code", ExclusionReason.NOT_IDENTIFIER),
        (_with("code", "a b"), "code", ExclusionReason.NOT_IDENTIFIER),
        (_with("code", CREDENTIAL), "code", ExclusionReason.CONTAINS_CREDENTIAL),
        (_with("code", f"X_{CREDENTIAL}_Y"), "code", ExclusionReason.CONTAINS_CREDENTIAL),
    ],
    ids=[
        "missing-key",
        "status-string",
        "status-bool",
        "retryable-string",
        "retryable-int",
        "code-int",
        "code-65-chars",
        "status-1000",
        "status-negative",
        "code-dash",
        "code-leading-digit",
        "code-space",
        "code-is-credential",
        "code-contains-credential",
    ],
)
def test_each_exclusion_gives_one_typed_reason_and_no_value(value, name, reason):
    found = _extract(value)
    assert set(found) == {"values", "excluded"}
    assert found["excluded"] == {name: reason.value}
    assert name not in found["values"]
    dumped = json.dumps(found)
    original = value["error"].get(name)
    if type(original) is str:
        assert json.dumps(original) not in dumped
    assert CREDENTIAL not in dumped


def test_non_dict_intermediate_counts_as_missing():
    found = _extract({"error": _PLANTED, "code": "TOP_LEVEL"})
    missing = ExclusionReason.MISSING.value
    assert found == {"values": {}, "excluded": dict.fromkeys(_NESTED, missing)}
    assert _PLANTED not in json.dumps(found)


def test_boundary_values_are_carried():
    value = {"error": {"code": "A" * 64, "status": 999, "retryable": False}}
    assert _extract(value)["values"] == {"code": "A" * 64, "status": 999, "retryable": False}
    assert _extract(_with("status", 0))["values"]["status"] == 0


def _valid():
    return {
        "endpoint": "https://synthetic.invalid/mcp",
        "tools": {"synthetic_lookup": {"read_only": True}},
        "error_marker": "SYNTHETIC_ERROR",
        "credential": {"env": "SYN_TOKEN"},
    }


def _load(tmp_path: Path, data):
    folder = tmp_path / "cfg"
    folder.mkdir(exist_ok=True)
    path = folder / "external-server.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return load(env={CONFIG_ENV: str(path), "SYN_TOKEN": CREDENTIAL}, repo_root=repo)


def test_config_without_error_detail_is_unchanged(tmp_path):
    cfg = _load(tmp_path, _valid())
    assert cfg.error_detail is None
    assert set(cfg.dump()) == {"endpoint", "tools", "error_marker", "credential_ref"}


def test_config_with_error_detail_loads_tuples_and_dumps_lists(tmp_path):
    locations = {"code": ["error", "code"], "status": ["error", "status"], "retryable": ["r"]}
    cfg = _load(tmp_path, {**_valid(), "error_detail": locations})
    assert cfg.error_detail == ErrorDetailLocations(
        code=("error", "code"), status=("error", "status"), retryable=("r",)
    )
    assert cfg.dump()["error_detail"] == locations
    assert CREDENTIAL not in json.dumps(cfg.dump())


_GOOD = {"code": ["c"], "status": ["s"], "retryable": ["r"]}


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
        {"code": ["c"], "status": ["s"]},
        {**_GOOD, "message": ["m"]},
        {**_GOOD, "code": []},
        {**_GOOD, "code": [1]},
        {**_GOOD, "code": [""]},
        {**_GOOD, "code": ["k"] * 9},
        {**_GOOD, "code": "c"},
    ],
    ids=[
        "null",
        "list",
        "empty",
        "missing-name",
        "extra-name",
        "empty-path",
        "non-str-key",
        "empty-key",
        "depth-9",
        "bare-string",
    ],
)
def test_invalid_error_detail_is_refused_with_a_typed_reason(tmp_path, value):
    with pytest.raises(ConfigError) as caught:
        _load(tmp_path, {**_valid(), "error_detail": value})
    assert caught.value.reason is ConfigErrorReason.INVALID_ERROR_DETAIL
    assert caught.value.field == "error_detail"
    assert str(caught.value) == "invalid_error_detail: error_detail"


def test_depth_eight_is_accepted(tmp_path):
    cfg = _load(tmp_path, {**_valid(), "error_detail": {**_GOOD, "code": ["k"] * 8}})
    assert cfg.error_detail.code == ("k",) * 8
