import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ad_mcp import cli, cs_task_replay, erase_records, record, settings

OLD = "2000-01-01T00:00:00+00:00"
NEW = datetime.now(UTC).isoformat()
_STORE_EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "customers.summarize_open_invoices.json"
)


@pytest.fixture
def folder(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    monkeypatch.setattr(cs_task_replay, "_REPO_ROOT", repo)
    monkeypatch.delenv("AD_MCP_RECORD_RETENTION_DAYS", raising=False)
    return home / "ad-mcp-records"


def _write(path: Path, *ts: str, tail: str = "") -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for stamp in ts:
        event = record.make_event(
            kind="demand",
            session_id="s",
            task_id="t",
            caller="local",
            provenance_ref="p",
            intent_key={"family": "f", "parameters": {}},
        )
        event["ts"] = stamp
        lines.append(json.dumps(event) + "\n")
    path.write_text("".join(lines) + tail, encoding="utf-8")
    return path.read_bytes()


def _run(argv: list[str], capsys) -> dict:
    cli.main(["erase-records", *argv])
    return json.loads(capsys.readouterr().out)


def _exit_2(argv: list[str], capsys) -> tuple[str, str]:
    with pytest.raises(SystemExit) as exc:
        cli.main(["erase-records", *argv])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    return captured.out, captured.err


def test_old_record_reported_then_erased(folder, monkeypatch, capsys):
    """Fails if an all-old record is not reported without --confirm and erased with it."""
    monkeypatch.setenv("AD_MCP_RECORD_RETENTION_DAYS", "30")
    p = folder / "sub" / "r.jsonl"
    before = _write(p, OLD, OLD)
    out = _run(["--past-retention"], capsys)
    assert out["confirmed"] is False and out["retention_days"] == 30
    assert str(p) in out["would_erase"]
    assert p.read_bytes() == before
    out = _run(["--past-retention", "--confirm"], capsys)
    assert str(p) in out["erased"]
    assert not p.exists()


def test_each_kept_file_has_its_reason(folder, tmp_path, monkeypatch, capsys):
    """Fails if a file that must be kept is erased, changed or kept with another reason."""
    monkeypatch.setenv("AD_MCP_RECORD_RETENTION_DAYS", "30")
    expected: dict[Path, str] = {}
    cases = [
        (folder / "new.jsonl", (NEW,), "", "record_within_retention"),
        (folder / "mixed.jsonl", (NEW, OLD), "", "record_within_retention"),
        (folder / "damaged.jsonl", (OLD,), "not json\n", "not_an_execution_record"),
        (folder / "empty.jsonl", (), "", "not_an_execution_record"),
        (folder / "naive.jsonl", ("2000-01-01T00:00:00",), "", "record_time_unreadable"),
    ]
    for path, stamps, tail, reason in cases:
        _write(path, *stamps, tail=tail)
        expected[path] = reason
    store = folder / "demo" / "store" / "x@1.0.0.json"
    store.parent.mkdir(parents=True)
    store.write_bytes(_STORE_EXAMPLE.read_bytes())
    expected[store] = "not_an_execution_record"
    target = tmp_path / "outside" / "old.jsonl"
    target_bytes = _write(target, OLD)
    link = folder / "link.jsonl"
    link.symlink_to(target)
    expected[link] = "record_is_symlink"
    before = {p: p.read_bytes() for p in expected}
    out = _run(["--past-retention", "--confirm"], capsys)
    kept = {k["path"]: k["reason"] for k in out["kept"]}
    for path, reason in expected.items():
        assert kept[str(path)] == reason
        assert str(path) not in out["erased"]
        assert path.read_bytes() == before[path]
    assert link.is_symlink() and target.read_bytes() == target_bytes


def test_directory_symlink_not_followed(folder, tmp_path, monkeypatch, capsys):
    """Fails if a record reached through a directory symlink is erased."""
    monkeypatch.setenv("AD_MCP_RECORD_RETENTION_DAYS", "30")
    target = tmp_path / "outside" / "old.jsonl"
    before = _write(target, OLD)
    folder.mkdir()
    (folder / "linked").symlink_to(target.parent, target_is_directory=True)
    out = _run(["--past-retention", "--confirm"], capsys)
    assert target.read_bytes() == before
    assert str(target) not in out["erased"]
    assert str(folder / "linked" / "old.jsonl") not in out["erased"]


def test_outside_folder_kept_even_if_check_passes(folder, tmp_path, monkeypatch):
    """Fails if a path resolving outside the folder is selected when check() admits it."""
    monkeypatch.setattr(erase_records, "check", lambda path: None)
    target = tmp_path / "outside" / "old.jsonl"
    _write(target, OLD)
    folder.mkdir()
    link = folder / "link.jsonl"
    link.symlink_to(target)
    selected, kept = erase_records.select_past_retention(folder, 30, datetime.now(UTC))
    assert selected == []
    assert kept == [(link, erase_records.EraseRefusal.OUTSIDE_FOLDER)]


def test_missing_folder_selects_nothing(folder):
    """Fails if a missing records folder yields anything."""
    assert erase_records.select_past_retention(folder, 30, datetime.now(UTC)) == ([], [])


@pytest.mark.parametrize("period", (None, "0", "-3", "abc", "1.5"))
def test_unset_period_refused(folder, monkeypatch, capsys, period):
    """Fails if an unset or invalid period selects or erases anything."""
    if period is not None:
        monkeypatch.setenv("AD_MCP_RECORD_RETENTION_DAYS", period)
    p = folder / "r.jsonl"
    before = _write(p, OLD)
    out, err = _exit_2(["--past-retention", "--confirm"], capsys)
    assert "retention_period_unset" in err and out == ""
    assert p.read_bytes() == before


def test_path_and_flag_conflicts(folder, monkeypatch, capsys):
    """Fails if paths with --past-retention, or no paths at all, are not refused."""
    monkeypatch.setenv("AD_MCP_RECORD_RETENTION_DAYS", "30")
    p = folder / "r.jsonl"
    before = _write(p, OLD)
    _, err = _exit_2(["--past-retention", "--confirm", str(p)], capsys)
    assert "paths_with_past_retention" in err
    assert p.read_bytes() == before
    assert "no_paths" in _exit_2([], capsys)[1]
    assert "no_paths" in _exit_2(["--confirm"], capsys)[1]


@pytest.mark.parametrize(
    ("raw", "days"),
    (
        (None, None),
        ("", None),
        ("0", None),
        ("-3", None),
        ("1.5", None),
        ("abc", None),
        ("+5", None),
        ("٣", None),
        ("30", 30),
        (" 30 ", 30),
    ),
)
def test_retention_setting_parse(raw, days):
    """Fails if AD_MCP_RECORD_RETENTION_DAYS parses other than a whole number above 0."""
    env = {} if raw is None else {"AD_MCP_RECORD_RETENTION_DAYS": raw}
    assert settings.load_settings(env).record_retention_days == days


def test_huge_period_selects_nothing(folder, monkeypatch, capsys):
    """Fails if a period too large for a date crashes or erases anything."""
    monkeypatch.setenv("AD_MCP_RECORD_RETENTION_DAYS", "999999999999")
    p = folder / "r.jsonl"
    before = _write(p, OLD)
    out = _run(["--past-retention", "--confirm"], capsys)
    assert out["erased"] == []
    assert {"path": str(p), "reason": "record_within_retention"} in out["kept"]
    assert p.read_bytes() == before


def test_parser_past_retention_default():
    """Fails if --past-retention is on by default or does not parse without paths."""
    parser = cli._build_parser()
    assert parser.parse_args(["erase-records", "x"]).past_retention is False
    args = parser.parse_args(["erase-records", "--past-retention"])
    assert args.past_retention is True and args.paths == []
