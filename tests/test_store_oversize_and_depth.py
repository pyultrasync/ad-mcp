"""A stored file with an over-long integer or too-deep nesting is reported as not JSON."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, promotion, store

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = ROOT / "examples" / "operations" / "customers.summarize_open_invoices.json"
SESSION = "s1"
TRACEBACK = "Traceback (most recent call last)"
CLI_CODE = "import sys; from ad_mcp.cli import main; main(sys.argv[1:])"
DIGITS = 5000
DEPTH = 100_000
LONG_INT = b'{"visibility": ' + b"1" * DIGITS + b"}"
DEEP = b"[" * DEPTH + b"]" * DEPTH
SHAPES = {"long-int": LONG_INT, "deep-nesting": DEEP}


def _operation() -> dict:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation["visibility"] = f"session:{SESSION}"
    return operation


def _write_shape(root: Path, content: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    operation = _operation()
    path = root / f"{operation['name']}@{operation['version']}.json"
    path.write_bytes(content)
    return path


def _names(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir())


def test_long_int_fixture_exceeds_the_digit_limit():
    """Fails if the long-int fixture no longer exceeds Python's integer string digit limit."""
    assert DIGITS > sys.get_int_max_str_digits()


@pytest.mark.parametrize(("shape", "content"), SHAPES.items(), ids=SHAPES.keys())
def test_scan_reports_shape_like_a_syntax_error_file(tmp_path, shape, content):
    """Fails if scan raises on the shape or reports it differently from a syntax-error file."""
    (tmp_path / f"{shape}.json").write_bytes(content)
    (tmp_path / "syntax.json").write_bytes(b"{not json")

    problems = store.scan(tmp_path, SESSION)[1]

    assert problems == [
        store.BadStoreFile(f"{shape}.json", store.BadFileReason.NOT_JSON),
        store.BadStoreFile("syntax.json", store.BadFileReason.NOT_JSON),
    ]
    assert problems[0].reason == problems[1].reason


@pytest.mark.parametrize(("shape", "content"), SHAPES.items(), ids=SHAPES.keys())
def test_list_operations_reports_shape_on_stderr(tmp_path, capsys, shape, content):
    """Fails if list-operations raises on the shape or does not report it as not_json."""
    (tmp_path / f"{shape}.json").write_bytes(content)

    assert cli.main(["list-operations", "--store", str(tmp_path), "--session", SESSION]) is None

    out, err = capsys.readouterr()
    assert err == f"ad-mcp: list-operations: bad store file: {shape}.json: not_json\n"
    assert json.loads(out) == []
    assert "Traceback" not in out
    assert "Traceback" not in err


@pytest.mark.parametrize("content", SHAPES.values(), ids=SHAPES.keys())
def test_get_refuses_shape(tmp_path, content):
    """Fails if store.get lets a raw ValueError or RecursionError escape the shape."""
    path = _write_shape(tmp_path, content)
    operation = _operation()

    with pytest.raises(store.BadStoreFiles) as exc_info:
        store.get(tmp_path, operation["name"], operation["version"], SESSION)

    assert str(path) in str(exc_info.value)
    assert path.read_bytes() == content


@pytest.mark.parametrize("content", SHAPES.values(), ids=SHAPES.keys())
def test_put_refuses_shape_before_writing(tmp_path, content):
    """Fails if store.put over the shape raises raw, replaces it or leaves a temp file."""
    path = _write_shape(tmp_path, content)
    names_before = _names(tmp_path)

    with pytest.raises(store.BadStoreFiles):
        store.put(tmp_path, _operation())

    assert path.read_bytes() == content
    assert not (tmp_path / f".{path.name}.tmp").exists()
    assert _names(tmp_path) == names_before


@pytest.mark.parametrize("content", SHAPES.values(), ids=SHAPES.keys())
def test_promote_refuses_shape_and_writes_nothing(tmp_path, content):
    """Fails if promote on the shape raises raw, rewrites it or writes the record."""
    root = tmp_path / "store"
    record_path = tmp_path / "record.jsonl"
    path = _write_shape(root, content)
    names_before = _names(root)
    operation = _operation()

    with pytest.raises(store.BadStoreFiles):
        promotion.promote(
            root,
            record_path,
            operation["name"],
            operation["version"],
            session_id=SESSION,
            owner="owner-a",
            catalog=catalog.build_catalog(),
        )

    assert path.read_bytes() == content
    assert not record_path.exists()
    assert _names(root) == names_before


@pytest.mark.parametrize("content", SHAPES.values(), ids=SHAPES.keys())
def test_cli_promote_operation_refuses_shape_without_traceback(tmp_path, content):
    """Fails if promote-operation on the shape prints a traceback, exits non-1 or writes."""
    root = tmp_path / "store"
    record_path = tmp_path / "record.jsonl"
    path = _write_shape(root, content)
    names_before = _names(root)
    operation = _operation()

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            CLI_CODE,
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
        ],
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 1
    assert result.stderr.startswith("ad-mcp: promotion refused: ")
    assert str(path) in result.stderr
    assert TRACEBACK not in result.stdout
    assert TRACEBACK not in result.stderr
    assert not record_path.exists()
    assert path.read_bytes() == content
    assert _names(root) == names_before
