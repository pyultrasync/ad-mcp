"""store.put: an interrupted write leaves the store folder exactly as it was."""

import json
import os
import stat
from pathlib import Path

import pytest

from ad_mcp import store

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
SESSION = "s1"


def _example() -> dict:
    return json.loads(EXAMPLE_PATH.read_text())


def _snapshot(root: Path) -> dict[str, bytes]:
    # iterdir, not glob, so a hidden temporary file is seen too.
    return {p.name: p.read_bytes() for p in root.iterdir()}


class _PartialWriter:
    def __init__(self, handle):
        self._handle = handle

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self._handle.close()
        return False

    def write(self, data):
        self._handle.write(data[: len(data) // 2])
        self._handle.flush()
        raise OSError("injected partial write")


def _interrupt_writes(monkeypatch) -> None:
    # Path.write_text and Path.open("w") both reach this seam; read modes pass through.
    real = Path.open

    def fake_open(self, mode="r", *args, **kwargs):
        handle = real(self, mode, *args, **kwargs)
        if "w" in mode:
            return _PartialWriter(handle)
        return handle

    monkeypatch.setattr(Path, "open", fake_open)


def test_interrupted_overwrite_leaves_existing_operation_intact(tmp_path, monkeypatch):
    """Fails if an interrupted write truncates the existing file or leaves a temp file."""
    store.put(tmp_path, _example())
    before = _snapshot(tmp_path)
    changed = _example()
    changed["summary"] = "A different summary."
    _interrupt_writes(monkeypatch)

    with pytest.raises(OSError, match="injected partial write"):
        store.put(tmp_path, changed)

    assert _snapshot(tmp_path) == before


def test_interrupted_first_write_leaves_no_file(tmp_path, monkeypatch):
    """Fails if an interrupted first write leaves a partial operation file or a temp file."""
    other = _example()
    other["name"] = "other.op"
    store.put(tmp_path, other)
    before = _snapshot(tmp_path)
    _interrupt_writes(monkeypatch)

    with pytest.raises(OSError, match="injected partial write"):
        store.put(tmp_path, _example())

    assert _snapshot(tmp_path) == before


def test_successful_write_bytes_name_and_new_file_mode(tmp_path):
    """Fails if a successful write changes the bytes, the name or the new file's mode."""
    op = _example()

    path = store.put(tmp_path, op)

    assert path == tmp_path / f"{op['name']}@{op['version']}.json"
    assert path.read_text() == json.dumps(op, indent=2, sort_keys=True)
    umask = os.umask(0)
    os.umask(umask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o666 & ~umask
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]


def test_successful_overwrite_keeps_existing_mode(tmp_path):
    """Fails if overwriting an operation resets the existing file's permission bits."""
    path = store.put(tmp_path, _example())
    os.chmod(path, 0o640)
    changed = _example()
    changed["summary"] = "A different summary."

    store.put(tmp_path, changed)

    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert path.read_text() == json.dumps(changed, indent=2, sort_keys=True)


def test_leftover_temp_file_is_not_listed_by_find(tmp_path):
    """Fails if find loads a leftover temporary file as an operation."""
    (tmp_path / ".x@1.0.0.json.tmp").write_text("{")
    op = _example()
    op["visibility"] = "promoted"
    store.put(tmp_path, op)

    entries = store.find(tmp_path, SESSION)

    assert entries == [{"name": op["name"], "version": op["version"], "summary": op["summary"]}]
