"""The registered-values lock: typed refusals, the canonical hash and `ad-mcp check-lock`."""

import hashlib
import json

import pytest

from ad_mcp import cli
from ad_mcp.registered_values import (
    LockRefusal,
    LockRefused,
    content_sha256,
    load,
    validate,
)

VALID = {
    "family_count": 6,
    "rank_exponents": [0, 1, 1.5],
    "novel_fraction": 0.25,
    "split": 0.5,
    "stream_length": 60,
    "session_length": 10,
    "retriever_top_k": 3,
    "reference_price_ratio": 4,
}


def _write(tmp_path, content, name="lock.json"):
    path = tmp_path / name
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_text(json.dumps(content), encoding="utf-8")
    return path


def _refusal(path):
    with pytest.raises(LockRefused) as excinfo:
        load(path)
    return excinfo.value


def _cli_refusal(path, capsys):
    capsys.readouterr()
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["check-lock", str(path)])
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    return captured.err


def test_valid_file_prints_its_digest_and_nothing_else(tmp_path, capsys):
    """Fails if a valid lock stops printing exactly its content hash on stdout."""
    path = _write(tmp_path, VALID)
    cli.main(["check-lock", str(path)])
    captured = capsys.readouterr()
    assert captured.out == content_sha256(load(path)) + "\n"
    assert captured.err == ""


def test_digest_ignores_key_order_whitespace_grid_order_and_int_for_float(tmp_path, capsys):
    """Fails if key order, indentation, grid order or 6 against 6.0 changes the digest."""
    base = dict(VALID, reference_price_ratio=6)
    variant = dict(reversed(list(base.items())))
    variant["rank_exponents"] = [1.5, 0, 1]
    variant["reference_price_ratio"] = 6.0
    compact = _write(tmp_path, json.dumps(base, separators=(",", ":")), "a.json")
    indented = _write(tmp_path, json.dumps(variant, indent=4), "b.json")
    cli.main(["check-lock", str(compact)])
    first = capsys.readouterr().out
    cli.main(["check-lock", str(indented)])
    second = capsys.readouterr().out
    assert first == second
    assert len(first.strip()) == 64


def test_changing_one_value_changes_the_digest(tmp_path):
    """Fails if a changed registered value can keep the same digest."""
    before = load(_write(tmp_path, VALID, "a.json"))
    after = load(_write(tmp_path, dict(VALID, novel_fraction=0.3), "b.json"))
    assert content_sha256(before) != content_sha256(after)


def test_digest_matches_the_golden_canonical_text():
    """Fails if the canonical form or the hash rule drifts from the recorded one."""
    canonical = (
        '{"family_count":6,"novel_fraction":0.25,"rank_exponents":[0.0,1.0,1.5],'
        '"reference_price_ratio":4.0,"retriever_top_k":3,"session_length":10,'
        '"split":0.5,"stream_length":60}'
    )
    expected = hashlib.sha256(canonical.encode()).hexdigest()
    assert content_sha256(validate(VALID)) == expected


def test_missing_value_is_refused_naming_the_field(tmp_path, capsys):
    """Fails if a missing value is not refused as missing_value naming that field."""
    document = {k: v for k, v in VALID.items() if k != "session_length"}
    path = _write(tmp_path, document)
    exc = _refusal(path)
    assert exc.reason is LockRefusal.MISSING_VALUE
    assert exc.field == "session_length"
    assert _cli_refusal(path, capsys) == "ad-mcp: check-lock: missing_value session_length\n"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("novel_fraction", 1.5),
        ("split", -0.1),
        ("family_count", 0),
        ("reference_price_ratio", 0),
        ("rank_exponents", [0, 1]),
        ("rank_exponents", [0, 1, 1]),
        ("rank_exponents", [-1, 0, 1]),
    ],
)
def test_out_of_range_value_is_refused_naming_the_field(tmp_path, name, value):
    """Fails if a value outside its stated bound is not refused as out_of_range."""
    exc = _refusal(_write(tmp_path, dict(VALID, **{name: value})))
    assert exc.reason is LockRefusal.OUT_OF_RANGE
    assert exc.field == name


def test_out_of_range_cli_line(tmp_path, capsys):
    """Fails if check-lock stops exiting 1 with the typed out_of_range line."""
    path = _write(tmp_path, dict(VALID, novel_fraction=1.5))
    assert _cli_refusal(path, capsys) == "ad-mcp: check-lock: out_of_range novel_fraction\n"


def test_unknown_key_is_refused_naming_the_key(tmp_path):
    """Fails if a key outside the eight registered values is accepted."""
    exc = _refusal(_write(tmp_path, dict(VALID, delta=0.1)))
    assert exc.reason is LockRefusal.UNKNOWN_KEY
    assert exc.field == "delta"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("family_count", True),
        ("family_count", 6.0),
        ("split", "0.5"),
        ("rank_exponents", "0,1,2"),
    ],
)
def test_wrong_type_is_refused_naming_the_field(tmp_path, name, value):
    """Fails if a bool, a float for an int, or a string passes as a registered value."""
    exc = _refusal(_write(tmp_path, dict(VALID, **{name: value})))
    assert exc.reason is LockRefusal.WRONG_TYPE
    assert exc.field == name


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"family_count": 1, "family_count": 2}',
        '{"split": NaN}',
    ],
)
def test_malformed_text_is_refused_with_no_field(tmp_path, capsys, text):
    """Fails if broken JSON, a non-object, a duplicate key or NaN is not malformed."""
    path = _write(tmp_path, text)
    exc = _refusal(path)
    assert exc.reason is LockRefusal.MALFORMED
    assert exc.field is None
    assert _cli_refusal(path, capsys) == "ad-mcp: check-lock: malformed\n"


@pytest.mark.parametrize("kind", ["absent", "directory", "invalid_utf8"])
def test_unreadable_file_is_refused_with_no_field(tmp_path, kind):
    """Fails if an absent path, a directory or non-UTF-8 bytes is not unreadable."""
    if kind == "absent":
        path = tmp_path / "absent.json"
    elif kind == "directory":
        path = tmp_path / "dir"
        path.mkdir()
    else:
        path = _write(tmp_path, b"\xff\xfe{")
    exc = _refusal(path)
    assert exc.reason is LockRefusal.UNREADABLE
    assert exc.field is None


def test_check_lock_is_a_registered_subcommand():
    """Fails if the parser stops accepting check-lock with a path."""
    assert cli._build_parser().parse_args(["check-lock", "x"]).command == "check-lock"


DECISIONS = {
    "correctness_margin": 0.05,
    "cost_margin": 0.2,
    "retrieval_floor": 0.4,
    "replay_count": 8,
    "replay_count_floor": 4,
}


def _validate_refusal(document):
    with pytest.raises(LockRefused) as excinfo:
        validate(document)
    return excinfo.value


def test_existing_shape_hash_is_pinned():
    """Fails if adding the decision values changes the hash of a lock without them."""
    expected = "c5f0d19a3c3cc3cff2b086f622ccf9408ba01bd949f7cbd721eb1f3f50519de8"
    assert content_sha256(validate(VALID)) == expected


def test_decision_values_golden_canonical_text():
    """Fails if the decision values stop entering the canonical text and its hash."""
    golden = (
        '{"correctness_margin":0.05,"cost_margin":0.2,"family_count":6,'
        '"novel_fraction":0.25,"rank_exponents":[0.0,1.0,1.5],'
        '"reference_price_ratio":4.0,"replay_count":8,"replay_count_floor":4,'
        '"retrieval_floor":0.4,"retriever_top_k":3,"session_length":10,"split":0.5,'
        '"stream_length":60}'
    )
    canonical = validate(dict(VALID, **DECISIONS))
    text = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    expected = "2088e7cf94e05c83e945de8a4d3dd5018092dcc6853eae2f306aa01a542e94bf"
    assert text == golden
    assert hashlib.sha256(golden.encode("utf-8")).hexdigest() == expected
    assert content_sha256(canonical) == expected


def test_lock_without_decisions_accepted_and_hashes_differently(tmp_path):
    """Fails if a lock without decision values is refused or hashes as one with them."""
    without = load(_write(tmp_path, VALID, "without.json"))
    with_decisions = load(_write(tmp_path, dict(VALID, **DECISIONS), "with.json"))
    assert not set(DECISIONS) & set(without)
    assert content_sha256(without) != content_sha256(with_decisions)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("correctness_margin", 0.06),
        ("cost_margin", 0.3),
        ("retrieval_floor", 0.5),
        ("replay_count", 9),
        ("replay_count_floor", 5),
    ],
)
def test_each_decision_value_changes_the_hash(name, value):
    """Fails if changing one decision value leaves the hash unchanged."""
    base = content_sha256(validate(dict(VALID, **DECISIONS)))
    changed = content_sha256(validate(dict(VALID, **dict(DECISIONS, **{name: value}))))
    assert changed != base


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("correctness_margin", -0.01),
        ("correctness_margin", 1.01),
        ("correctness_margin", float("nan")),
        ("correctness_margin", float("inf")),
        ("cost_margin", -0.1),
        ("cost_margin", float("inf")),
        ("cost_margin", float("nan")),
        ("retrieval_floor", -0.1),
        ("retrieval_floor", 1.1),
        ("retrieval_floor", float("nan")),
        ("replay_count", 0),
        ("replay_count_floor", 0),
    ],
)
def test_decision_value_out_of_range_is_refused_naming_the_field(name, value):
    """Fails if a decision value outside its structural range, or not finite, passes."""
    exc = _validate_refusal(dict(VALID, **dict(DECISIONS, **{name: value})))
    assert exc.reason is LockRefusal.OUT_OF_RANGE
    assert exc.field == name


def test_overflowing_cost_margin_from_file_is_out_of_range(tmp_path):
    """Fails if a cost_margin that parses to infinity is accepted from a file."""
    text = json.dumps(dict(VALID, **dict(DECISIONS, cost_margin=0)))
    text = text.replace('"cost_margin": 0,', '"cost_margin": 1e400,')
    assert "1e400" in text
    exc = _refusal(_write(tmp_path, text))
    assert exc.reason is LockRefusal.OUT_OF_RANGE
    assert exc.field == "cost_margin"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("correctness_margin", True),
        ("cost_margin", "0.2"),
        ("retrieval_floor", False),
        ("replay_count", True),
        ("replay_count", 8.0),
        ("replay_count_floor", True),
    ],
)
def test_decision_value_wrong_type_is_refused_naming_the_field(name, value):
    """Fails if a bool, a string or a float for an int passes as a decision value."""
    exc = _validate_refusal(dict(VALID, **dict(DECISIONS, **{name: value})))
    assert exc.reason is LockRefusal.WRONG_TYPE
    assert exc.field == name


@pytest.mark.parametrize("dropped", list(DECISIONS))
def test_one_decision_value_dropped_is_partial_naming_it(dropped):
    """Fails if a decision group missing one value is accepted or names another field."""
    decisions = {k: v for k, v in DECISIONS.items() if k != dropped}
    exc = _validate_refusal(dict(VALID, **decisions))
    assert exc.reason is LockRefusal.PARTIAL_DECISION_VALUES
    assert exc.field == dropped


@pytest.mark.parametrize("present", list(DECISIONS))
def test_one_decision_value_alone_is_partial_naming_the_first_absent(present):
    """Fails if a lone decision value is accepted or the first absent one is not named."""
    exc = _validate_refusal(dict(VALID, **{present: DECISIONS[present]}))
    assert exc.reason is LockRefusal.PARTIAL_DECISION_VALUES
    assert exc.field == next(name for name in DECISIONS if name != present)


def test_replay_count_below_its_floor_is_refused_and_equal_is_accepted():
    """Fails if replay_count below replay_count_floor passes, or equal to it is refused."""
    below = dict(VALID, **dict(DECISIONS, replay_count=3, replay_count_floor=4))
    exc = _validate_refusal(below)
    assert exc.reason is LockRefusal.REPLAY_COUNT_BELOW_FLOOR
    assert exc.field == "replay_count"
    equal = validate(dict(VALID, **dict(DECISIONS, replay_count=4, replay_count_floor=4)))
    assert equal["replay_count"] == equal["replay_count_floor"] == 4


def test_partial_decision_values_cli_line(tmp_path, capsys):
    """Fails if check-lock stops printing the partial-group refusal and its field."""
    decisions = {k: v for k, v in DECISIONS.items() if k != "cost_margin"}
    path = _write(tmp_path, dict(VALID, **decisions))
    assert (
        _cli_refusal(path, capsys) == "ad-mcp: check-lock: partial_decision_values cost_margin\n"
    )
