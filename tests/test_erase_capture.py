import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ad_mcp import cli, cs_task_replay, erase_records, record, upstream_capture


@pytest.fixture
def repo_root(tmp_path, monkeypatch) -> Path:
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    monkeypatch.setattr(cs_task_replay, "_REPO_ROOT", root)
    return root


def _refused(argv: list[str], capsys) -> str:
    with pytest.raises(SystemExit) as exc:
        cli.main(["erase-capture", *argv])
    assert exc.value.code == 2
    return capsys.readouterr().err


def _result(is_error: bool) -> SimpleNamespace:
    return SimpleNamespace(content=[], structured_content=None, is_error=is_error)


def _capture(path: Path, args: object = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    arguments = {"id": "c1"} if args is None else args
    upstream_capture.append(path, "external/get", arguments, result=_result(False))
    upstream_capture.append(path, "external/get", arguments, result=_result(True))
    upstream_capture.append(path, "external/get", arguments, error="transport_failed")


def _record_bytes(tmp_path: Path) -> bytes:
    p = tmp_path / "scratch" / "record.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    record.append(
        p,
        record.make_event(
            kind="demand",
            session_id="s",
            task_id="t",
            caller="local",
            provenance_ref="p",
            intent_key={"family": "f", "parameters": {}},
        ),
    )
    return p.read_bytes()


def _capture_bytes(tmp_path: Path) -> bytes:
    p = tmp_path / "scratch" / "capture.jsonl"
    _capture(p)
    return p.read_bytes()


def _extra_key_bytes(tmp_path: Path) -> bytes:
    first = _capture_bytes(tmp_path).split(b"\n")[0]
    entry = json.loads(first)
    entry["extra"] = 1
    return (json.dumps(entry) + "\n").encode("utf-8")


def _torn_bytes(tmp_path: Path) -> bytes:
    return _capture_bytes(tmp_path) + b'{"tool"'


def test_unconfirmed_reports_and_changes_nothing(tmp_path, repo_root, capsys):
    """Fails if erase-capture without --confirm changes the file or reports otherwise."""
    p = tmp_path / "outside" / "capture.jsonl"
    _capture(p)
    before = p.read_bytes()
    mtime = os.stat(p).st_mtime_ns
    cli.main(["erase-capture", str(p)])
    assert json.loads(capsys.readouterr().out) == {"confirmed": False, "would_erase": [str(p)]}
    assert p.read_bytes() == before
    assert os.stat(p).st_mtime_ns == mtime


def test_confirmed_erases_the_capture(tmp_path, repo_root, capsys):
    """Fails if --confirm does not erase a real capture file outside the repository."""
    p = tmp_path / "outside" / "capture.jsonl"
    _capture(p)
    cli.main(["erase-capture", "--confirm", str(p)])
    assert json.loads(capsys.readouterr().out) == {"confirmed": True, "erased": [str(p)]}
    assert not p.exists()


@pytest.mark.parametrize("confirm", (False, True))
def test_inside_repository_refused(repo_root, capsys, confirm):
    """Fails if a capture inside the repository is erased or not refused."""
    p = repo_root / "captures" / "capture.jsonl"
    _capture(p)
    before = p.read_bytes()
    err = _refused([*(["--confirm"] if confirm else []), str(p)], capsys)
    assert "record_inside_repository" in err
    assert p.read_bytes() == before


def test_symlink_refused(tmp_path, repo_root, capsys):
    """Fails if a symlink is followed to erase its target or the link itself is erased."""
    target = tmp_path / "outside" / "capture.jsonl"
    _capture(target)
    before = target.read_bytes()
    link = tmp_path / "outside" / "link.jsonl"
    link.symlink_to(target)
    assert "record_is_symlink" in _refused(["--confirm", str(link)], capsys)
    assert link.is_symlink()
    assert target.read_bytes() == before


def test_missing_and_directory_refused(tmp_path, repo_root, capsys):
    """Fails if a missing path or a directory is not refused with its own reason."""
    assert "record_missing" in _refused(["--confirm", str(tmp_path / "nope.jsonl")], capsys)
    folder = tmp_path / "outside"
    folder.mkdir()
    assert "record_not_a_regular_file" in _refused(["--confirm", str(folder)], capsys)
    assert folder.is_dir()


_LITERAL_CONTENTS = (b"", b"\n", b"not json\n", b'{"a": 1}\n')
_BUILT_CONTENTS = (_extra_key_bytes, _torn_bytes, _record_bytes)


@pytest.mark.parametrize("confirm", (False, True))
@pytest.mark.parametrize(
    "content",
    (*_LITERAL_CONTENTS, *_BUILT_CONTENTS),
    ids=("empty", "newline", "not_json", "other_json", "extra_key", "torn", "record"),
)
def test_not_a_capture_refused(tmp_path, repo_root, capsys, confirm, content):
    """Fails if a file that is not wholly capture lines is erased or not refused."""
    data = content(tmp_path) if callable(content) else content
    p = tmp_path / "outside" / "other.jsonl"
    p.parent.mkdir(parents=True)
    p.write_bytes(data)
    err = _refused([*(["--confirm"] if confirm else []), str(p)], capsys)
    assert "not_a_capture_file" in err
    assert p.read_bytes() == data


def test_line_separator_in_arguments_accepted(tmp_path, repo_root):
    """Fails if a capture holding a raw U+2028 is split on it and refused."""
    p = tmp_path / "outside" / "capture.jsonl"
    _capture(p, args={"note": "a\u2028b"})
    assert "\u2028".encode() in p.read_bytes()
    assert erase_records.check_capture(p) is None


def test_unlink_failure_reported(tmp_path, repo_root, capsys, monkeypatch):
    """Fails if an unlink failure is not reported as erase_failed with exit 1."""
    p = tmp_path / "outside" / "capture.jsonl"
    _capture(p)

    def _fail(path):
        raise OSError("refused")

    monkeypatch.setattr(erase_records.os, "unlink", _fail)
    with pytest.raises(SystemExit) as exc:
        cli.main(["erase-capture", "--confirm", str(p)])
    assert exc.value.code == 1
    assert "erase_failed" in capsys.readouterr().err
    assert p.exists()


def test_refusal_line_is_exact(tmp_path, repo_root, capsys):
    """Fails if the refusal stderr line differs from the documented form."""
    p = tmp_path / "outside" / "other.jsonl"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"not json\n")
    assert _refused([str(p)], capsys) == f"ad-mcp: erase-capture: not_a_capture_file: {p}\n"


def test_erase_records_still_refuses_a_capture(tmp_path, repo_root):
    """Fails if erase-records' check starts accepting a capture file."""
    p = tmp_path / "outside" / "capture.jsonl"
    _capture(p)
    assert erase_records.check(p) is erase_records.EraseRefusal.NOT_A_RECORD


def test_parser_confirm_flag():
    """Fails if erase-capture's --confirm is not off by default and on when given."""
    parser = cli._build_parser()
    assert parser.parse_args(["erase-capture", "x"]).confirm is False
    assert parser.parse_args(["erase-capture", "--confirm", "x"]).confirm is True
