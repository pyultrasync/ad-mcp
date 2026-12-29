"""list-operations and store.scan/find: one bad store file does not hide the rest."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ad_mcp import cli, store

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
SESSION = "me"
GOOD_ENTRIES = [
    {"name": "good.alpha", "version": "1.0.0", "summary": "Alpha."},
    {"name": "good.beta", "version": "1.0.0", "summary": "Beta."},
]
BAD_NAMES = {
    "not-json.json",
    "not-utf8.json",
    "a-dir.json",
    "not-object.json",
    "missing-field.json",
    "wrong-type.json",
}


def _operation(**overrides) -> dict:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation.update(overrides)
    return operation


def _put_good(root: Path, name: str, summary: str, visibility: str) -> None:
    store.put(
        root, _operation(name=name, version="1.0.0", summary=summary, visibility=visibility)
    )


def _write_other_session(root: Path) -> None:
    (root / "other-session.json").write_text(
        json.dumps({"visibility": "session:other", "name": "x"})
    )


def _seed(root: Path) -> None:
    _put_good(root, "good.alpha", "Alpha.", "promoted")
    _put_good(root, "good.beta", "Beta.", f"session:{SESSION}")
    (root / "not-json.json").write_text("{")
    (root / "not-utf8.json").write_bytes(b"\xff\xfe{}")
    (root / "a-dir.json").mkdir()
    (root / "not-object.json").write_text("[1, 2]")
    missing = _operation(visibility="promoted")
    del missing["summary"]
    (root / "missing-field.json").write_text(json.dumps(missing))
    (root / "wrong-type.json").write_text(json.dumps(_operation(visibility="promoted", name=5)))
    _write_other_session(root)


def test_list_operations_lists_good_and_reports_each_bad_file_on_stderr(tmp_path, capsys):
    """Fails if a bad file hides the good entries, leaks to stdout, or is not reported."""
    _seed(tmp_path)

    assert cli.main(["list-operations", "--store", str(tmp_path), "--session", SESSION]) is None

    out, err = capsys.readouterr()
    assert json.loads(out) == GOOD_ENTRIES
    for bad in BAD_NAMES:
        assert bad in err
        assert bad not in out
    lines = err.splitlines()
    assert len(lines) == 6
    assert all(line.startswith("ad-mcp: list-operations: bad store file: ") for line in lines)
    assert "other-session.json" not in out
    assert "other-session.json" not in err


def test_list_operations_partial_listing_exit_status_is_zero(tmp_path):
    """Fails if a partial listing exits with anything other than status 0."""
    _seed(tmp_path)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from ad_mcp.cli import main; main(sys.argv[1:])",
            "list-operations",
            "--store",
            str(tmp_path),
            "--session",
            SESSION,
        ],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": os.environ.get("PATH", "")},
        timeout=60,
        check=False,
    )

    assert result.returncode == 0
    assert json.loads(result.stdout) == GOOD_ENTRIES
    for bad in BAD_NAMES:
        assert bad in result.stderr


def test_scan_names_each_bad_file_with_its_reason(tmp_path):
    """Fails if scan gives a wrong reason, misses a bad file, or does not sort by file name."""
    _seed(tmp_path)
    reason = store.BadFileReason

    assert store.scan(tmp_path, SESSION)[1] == [
        store.BadStoreFile("a-dir.json", reason.UNREADABLE),
        store.BadStoreFile("missing-field.json", reason.BAD_FIELD),
        store.BadStoreFile("not-json.json", reason.NOT_JSON),
        store.BadStoreFile("not-object.json", reason.NOT_OBJECT),
        store.BadStoreFile("not-utf8.json", reason.NOT_UTF8),
        store.BadStoreFile("wrong-type.json", reason.BAD_FIELD),
    ]


def test_find_raises_bad_store_files_naming_each_file(tmp_path):
    """Fails if find silently drops a bad file instead of raising a typed error naming it."""
    _seed(tmp_path)

    with pytest.raises(store.BadStoreFiles) as exc:
        store.find(tmp_path, SESSION)

    assert {p.file for p in exc.value.problems} == BAD_NAMES


def test_find_ignores_a_bad_file_of_another_session(tmp_path):
    """Fails if a file that shows it belongs to another session makes find raise."""
    _put_good(tmp_path, "good.alpha", "Alpha.", "promoted")
    _write_other_session(tmp_path)

    assert store.find(tmp_path, SESSION) == GOOD_ENTRIES[:1]


def test_unexpected_error_still_propagates(tmp_path, monkeypatch):
    """Fails if scan catches an exception other than the narrow read and parse errors."""
    _put_good(tmp_path, "good.alpha", "Alpha.", "promoted")

    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(store.json, "loads", _boom)

    with pytest.raises(RuntimeError):
        store.scan(tmp_path, SESSION)


INVALID_VISIBILITIES = {
    "vis-number.json": 5,
    "vis-null.json": None,
    "vis-list.json": ["promoted"],
    "vis-blank.json": "",
    "vis-spaces.json": "   ",
    "vis-session-no-id.json": "session:",
    "vis-session-bad-id.json": "session:bad id",
    "vis-session-slash.json": "session:a/b",
    "vis-other-text.json": "public",
    "vis-trailing-newline.json": "promoted\n",
}


def _seed_visibility(root: Path) -> None:
    _put_good(root, "good.alpha", "Alpha.", "promoted")
    _put_good(root, "good.beta", "Beta.", f"session:{SESSION}")
    for file, value in INVALID_VISIBILITIES.items():
        (root / file).write_text(json.dumps(_operation(visibility=value)))
    (root / "valid-other-session.json").write_text(
        json.dumps(_operation(name="good.gamma", visibility="session:other"))
    )


def test_list_operations_reports_each_invalid_visibility(tmp_path, capsys):
    """Fails if a file with an invalid visibility is dropped silently instead of reported."""
    _seed_visibility(tmp_path)

    assert cli.main(["list-operations", "--store", str(tmp_path), "--session", SESSION]) is None

    out, err = capsys.readouterr()
    assert json.loads(out) == GOOD_ENTRIES
    lines = err.splitlines()
    for file in INVALID_VISIBILITIES:
        assert f"ad-mcp: list-operations: bad store file: {file}: missing_or_invalid_field" in lines
    assert len(lines) == len(INVALID_VISIBILITIES)
    assert "valid-other-session.json" not in out
    assert "valid-other-session.json" not in err


def test_scan_reports_invalid_visibility_as_bad_field(tmp_path):
    """Fails if scan does not report every invalid visibility as a bad field, sorted by file."""
    _seed_visibility(tmp_path)

    assert store.scan(tmp_path, SESSION)[1] == sorted(
        (store.BadStoreFile(f, store.BadFileReason.BAD_FIELD) for f in INVALID_VISIBILITIES),
        key=lambda p: p.file,
    )


def test_listing_uses_the_contract_visibility_rule(tmp_path, monkeypatch):
    """Fails if the store checks visibility with its own copy of the rule instead of the contract's."""
    _put_good(tmp_path, "good.alpha", "Alpha.", "promoted")
    monkeypatch.setattr(store.contract, "visibility_is_valid", lambda value: False)

    assert store.scan(tmp_path, SESSION) == (
        [],
        [store.BadStoreFile("good.alpha@1.0.0.json", store.BadFileReason.BAD_FIELD)],
    )
