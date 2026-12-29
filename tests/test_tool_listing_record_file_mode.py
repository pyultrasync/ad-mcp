"""The tool listing record file is owner-only: mode 0600.

``tool_listing_record.observe`` writes the record with mode 0600 whatever the process
umask, and narrows a record that already exists with wider permissions. The operation
store's file modes are unchanged: umask default for a new file, existing mode kept.
"""

import json
import os
import stat
from types import SimpleNamespace

import pytest

from ad_mcp import store, tool_listing_record

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def _observe(path):
    tool_listing_record.observe(
        "http://example.invalid/mcp",
        [
            SimpleNamespace(
                name="lookup", input_schema={"type": "object"}, output_schema=None, description="d"
            )
        ],
        env={"AD_MCP_TOOL_LISTING_RECORD_PATH": str(path)},
    )


@pytest.fixture(params=[0o000, 0o022])
def permissive_umask(request):
    old = os.umask(request.param)
    try:
        yield request.param
    finally:
        os.umask(old)


def test_new_record_is_owner_only(tmp_path, permissive_umask):
    path = tmp_path / "tools.json"
    _observe(path)
    assert _mode(path) == 0o600


def test_rewritten_record_stays_owner_only(tmp_path, permissive_umask):
    path = tmp_path / "tools.json"
    _observe(path)
    _observe(path)
    assert _mode(path) == 0o600
    document = json.loads(path.read_text(encoding="utf-8"))
    assert len(document["servers"]) == 1


def test_existing_wider_record_is_narrowed(tmp_path):
    path = tmp_path / "tools.json"
    _observe(path)
    os.chmod(path, 0o644)
    _observe(path)
    assert _mode(path) == 0o600
    document = json.loads(path.read_text(encoding="utf-8"))
    [tools] = document["servers"].values()
    assert "last_seen" in tools["lookup"]


def test_store_file_modes_unchanged(tmp_path, permissive_umask):
    stored = tmp_path / "op@1.0.0.json"
    store.restore_stored_bytes(tmp_path, "op", "1.0.0", b"{}")
    assert _mode(stored) == 0o666 & ~permissive_umask
    os.chmod(stored, 0o640)
    store.restore_stored_bytes(tmp_path, "op", "1.0.0", b"{}")
    assert _mode(stored) == 0o640


def test_no_temporary_file_left(tmp_path):
    _observe(tmp_path / "tools.json")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tools.json"]
