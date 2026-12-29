import ast
import json
from pathlib import Path

import pytest

from ad_mcp import cli, cs_task_replay, erase_records, record


def _write_record(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record.append(
        path,
        record.make_event(
            kind="demand",
            session_id="s",
            task_id="t",
            caller="local",
            provenance_ref="p",
            intent_key={"family": "f", "parameters": {}},
        ),
    )


@pytest.fixture
def repo_root(tmp_path, monkeypatch) -> Path:
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    monkeypatch.setattr(cs_task_replay, "_REPO_ROOT", root)
    return root


def _refused(argv: list[str], capsys) -> str:
    with pytest.raises(SystemExit) as exc:
        cli.main(["erase-records", *argv])
    assert exc.value.code == 2
    return capsys.readouterr().err


def test_unconfirmed_reports_and_changes_nothing(tmp_path, repo_root, capsys):
    """Fails if the command without --confirm changes the record or reports otherwise."""
    p = tmp_path / "outside" / "record.jsonl"
    _write_record(p)
    before = p.read_bytes()
    cli.main(["erase-records", str(p)])
    assert json.loads(capsys.readouterr().out) == {"confirmed": False, "would_erase": [str(p)]}
    assert p.exists() and p.read_bytes() == before


def test_confirmed_erases_the_record(tmp_path, repo_root, capsys):
    """Fails if --confirm does not erase a valid outside record and report it."""
    p = tmp_path / "outside" / "record.jsonl"
    _write_record(p)
    cli.main(["erase-records", "--confirm", str(p)])
    assert json.loads(capsys.readouterr().out) == {"confirmed": True, "erased": [str(p)]}
    assert not p.exists()


@pytest.mark.parametrize("confirm", (False, True))
@pytest.mark.parametrize("content", (b"not json\n", b'{"a": 1}\n', b"", b"\n"))
def test_not_a_record_refused(tmp_path, repo_root, capsys, confirm, content):
    """Fails if a file that is not an execution record is erased or not refused."""
    p = tmp_path / "outside" / "other.jsonl"
    p.parent.mkdir(parents=True)
    p.write_bytes(content)
    err = _refused([*(["--confirm"] if confirm else []), str(p)], capsys)
    assert "not_an_execution_record" in err
    assert p.read_bytes() == content


def test_torn_record_refused(tmp_path, repo_root, capsys):
    """Fails if a record with a torn last line is erased instead of refused."""
    p = tmp_path / "outside" / "record.jsonl"
    _write_record(p)
    with p.open("ab") as handle:
        handle.write(b'{"kind": "dem')
    before = p.read_bytes()
    assert "not_an_execution_record" in _refused(["--confirm", str(p)], capsys)
    assert p.read_bytes() == before


@pytest.mark.parametrize("confirm", (False, True))
def test_inside_repository_refused(repo_root, capsys, confirm):
    """Fails if a record inside the repository is erased or not refused."""
    p = repo_root / "records" / "record.jsonl"
    _write_record(p)
    before = p.read_bytes()
    err = _refused([*(["--confirm"] if confirm else []), str(p)], capsys)
    assert "record_inside_repository" in err
    assert p.read_bytes() == before


def test_symlink_into_repository_refused(tmp_path, repo_root, capsys):
    """Fails if a symlink is followed to erase its target or the link itself is erased."""
    target = repo_root / "record.jsonl"
    _write_record(target)
    link = tmp_path / "outside" / "link.jsonl"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    assert "record_is_symlink" in _refused(["--confirm", str(link)], capsys)
    assert target.exists() and link.is_symlink()


def test_missing_and_directory_refused(tmp_path, repo_root, capsys):
    """Fails if a missing path or a directory is not refused with its own reason."""
    assert "record_missing" in _refused(["--confirm", str(tmp_path / "nope.jsonl")], capsys)
    folder = tmp_path / "outside"
    folder.mkdir()
    assert "record_not_a_regular_file" in _refused(["--confirm", str(folder)], capsys)
    assert folder.is_dir()


def test_named_twice_refused(tmp_path, repo_root, capsys):
    """Fails if the same record named twice is not refused before any erase."""
    p = tmp_path / "outside" / "record.jsonl"
    _write_record(p)
    assert "record_named_twice" in _refused(["--confirm", str(p), str(p)], capsys)
    assert p.exists()


def test_one_refusal_erases_nothing(tmp_path, repo_root, capsys):
    """Fails if a valid record is erased when another named path is refused."""
    good = tmp_path / "outside" / "record.jsonl"
    _write_record(good)
    before = good.read_bytes()
    bad = tmp_path / "outside" / "other.jsonl"
    bad.write_bytes(b"not json\n")
    assert "not_an_execution_record" in _refused(["--confirm", str(good), str(bad)], capsys)
    assert good.read_bytes() == before


def test_erase_failure_is_typed(tmp_path, repo_root, capsys, monkeypatch):
    """Fails if an unlink failure is not reported as erase_failed with exit 1."""
    p = tmp_path / "outside" / "record.jsonl"
    _write_record(p)

    def _fail(path):
        raise OSError("refused")

    monkeypatch.setattr(erase_records.os, "unlink", _fail)
    with pytest.raises(SystemExit) as exc:
        cli.main(["erase-records", "--confirm", str(p)])
    assert exc.value.code == 1
    assert "erase_failed" in capsys.readouterr().err


def test_module_never_opens_for_writing():
    """Fails if erase_records.py names any call that could open, rewrite or move a file."""
    source = Path(__file__).resolve().parents[1] / "src" / "ad_mcp" / "erase_records.py"
    banned = {"open", "write_text", "write_bytes", "truncate", "ftruncate", "replace", "rename"}
    for node in ast.walk(ast.parse(source.read_text())):
        assert not (isinstance(node, ast.Attribute) and node.attr in banned)
        assert not (isinstance(node, ast.Name) and node.id in banned)


def test_subcommand_parses():
    """Fails if erase-records does not parse or --confirm is not off by default."""
    parser = cli._build_parser()
    args = parser.parse_args(["erase-records", "x"])
    assert args.command == "erase-records" and args.confirm is False
    assert parser.parse_args(["erase-records", "--confirm", "x"]).confirm is True
