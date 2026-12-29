"""store.get, store.put, promote and the CLI refuse a damaged stored file with BadStoreFiles."""

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from ad_mcp import catalog, promotion, store

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = ROOT / "examples" / "operations" / "customers.summarize_open_invoices.json"
SESSION = "s1"
TRACEBACK = "Traceback (most recent call last)"
CLI_CODE = "import sys; from ad_mcp.cli import main; main(sys.argv[1:])"


def _operation() -> dict:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation["visibility"] = f"session:{SESSION}"
    return operation


def _key_path(root: Path) -> Path:
    operation = _operation()
    return root / f"{operation['name']}@{operation['version']}.json"


def _without(field: str) -> Callable[[Path], None]:
    def build(path: Path) -> None:
        operation = _operation()
        del operation[field]
        path.write_text(json.dumps(operation))

    return build


def _make_dir(path: Path) -> None:
    path.mkdir()


DAMAGE = {
    "not-json": lambda path: path.write_bytes(b"{not json"),
    "not-utf8": lambda path: path.write_bytes(b"\xff\xfe\x00bad"),
    "directory": _make_dir,
    "not-object": lambda path: path.write_bytes(b"[1, 2]"),
}
READ_DAMAGE = {**DAMAGE, "no-visibility": _without("visibility")}
OVERWRITE_DAMAGE = {**DAMAGE, "no-code-sha256": _without("code_sha256")}
PROMOTE_DAMAGE = {
    **DAMAGE,
    "no-owner": _without("owner"),
    "no-visibility": _without("visibility"),
}


def _damage(root: Path, build: Callable[[Path], None]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = _key_path(root)
    build(path)
    return path


def _snapshot(path: Path) -> bytes | None:
    # None stands for the directory case, checked separately as still empty.
    return None if path.is_dir() else path.read_bytes()


def _assert_unchanged(path: Path, before: bytes | None) -> None:
    if before is None:
        assert path.is_dir()
        assert list(path.iterdir()) == []
    else:
        assert path.read_bytes() == before


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", CLI_CODE, *args],
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("build", READ_DAMAGE.values(), ids=READ_DAMAGE.keys())
def test_get_refuses_damaged_file_naming_its_path(tmp_path, build):
    """Fails if store.get lets a raw read, parse or missing-field error escape a damaged file."""
    path = _damage(tmp_path, build)
    operation = _operation()

    with pytest.raises(store.BadStoreFiles) as exc_info:
        store.get(tmp_path, operation["name"], operation["version"], SESSION)

    assert str(path) in str(exc_info.value)


@pytest.mark.parametrize("build", OVERWRITE_DAMAGE.values(), ids=OVERWRITE_DAMAGE.keys())
def test_put_refuses_damaged_file_before_writing(tmp_path, build):
    """Fails if store.put on a damaged existing file raises raw, replaces it or leaves a temp."""
    path = _damage(tmp_path, build)
    before = _snapshot(path)
    names_before = sorted(p.name for p in tmp_path.iterdir())

    with pytest.raises(store.BadStoreFiles) as exc_info:
        store.put(tmp_path, _operation())

    assert str(path) in str(exc_info.value)
    _assert_unchanged(path, before)
    assert not (tmp_path / f".{path.name}.tmp").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == names_before


@pytest.mark.parametrize("build", PROMOTE_DAMAGE.values(), ids=PROMOTE_DAMAGE.keys())
def test_promote_refuses_damaged_file_and_writes_nothing(tmp_path, build):
    """Fails if promote on a damaged stored file raises raw, rewrites it or writes the record."""
    root = tmp_path / "store"
    record_path = tmp_path / "record.jsonl"
    path = _damage(root, build)
    before = _snapshot(path)
    operation = _operation()

    with pytest.raises(store.BadStoreFiles) as exc_info:
        promotion.promote(
            root,
            record_path,
            operation["name"],
            operation["version"],
            session_id=SESSION,
            owner="owner-a",
            catalog=catalog.build_catalog(),
        )

    assert str(path) in str(exc_info.value)
    _assert_unchanged(path, before)
    assert not record_path.exists()


@pytest.mark.parametrize("damage", ["not-json", "no-owner"])
def test_cli_promote_operation_reports_damaged_file_without_traceback(tmp_path, damage):
    """Fails if promote-operation on a damaged stored file prints a traceback or exits non-1."""
    root = tmp_path / "store"
    record_path = tmp_path / "record.jsonl"
    path = _damage(root, PROMOTE_DAMAGE[damage])
    operation = _operation()

    result = _run_cli(
        "promote-operation",
        "--store",
        str(root),
        "--record",
        str(record_path),
        "--session",
        SESSION,
        "--name",
        operation["name"],
        "--version",
        operation["version"],
        "--owner",
        "owner-a",
    )

    assert result.returncode == 1
    assert result.stderr.startswith("ad-mcp: promotion refused: ")
    assert str(path) in result.stderr
    assert TRACEBACK not in result.stdout
    assert TRACEBACK not in result.stderr
    assert not record_path.exists()


def test_cli_demo_reports_damaged_file_without_traceback(tmp_path):
    """Fails if demo over a damaged stored file prints a traceback, exits non-1 or rewrites it."""
    root = tmp_path / "store"
    root.mkdir()
    path = root / "customers.summarize_open_invoices@1.0.0.json"
    path.write_bytes(b"{not json")

    result = _run_cli("demo", "--store", str(root), "--record", str(tmp_path / "record.jsonl"))

    assert result.returncode == 1
    assert "ad-mcp: demo failed: " in result.stderr
    assert str(path) in result.stderr
    assert TRACEBACK not in result.stdout
    assert TRACEBACK not in result.stderr
    assert path.read_bytes() == b"{not json"
