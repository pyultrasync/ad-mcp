"""Hermetic pins applied to every test."""

import pytest

from ad_mcp import kept_approval, kept_programs, promotion_events, result_masking, spend_ledger


@pytest.fixture(autouse=True)
def _capture_file_unset(monkeypatch):
    monkeypatch.delenv("AD_MCP_CAPTURE_FILE", raising=False)


@pytest.fixture(autouse=True)
def _promotion_ledger_in_tmp(monkeypatch, tmp_path):
    monkeypatch.setattr(promotion_events, "_home", lambda: tmp_path / "home")


@pytest.fixture(autouse=True)
def _spend_ledger_in_tmp(monkeypatch, tmp_path):
    monkeypatch.setattr(
        spend_ledger, "ledger_path", lambda: tmp_path / "home" / "ad-mcp-spend" / "ledger.jsonl"
    )


@pytest.fixture(autouse=True)
def _kept_programs_in_tmp(monkeypatch, tmp_path):
    monkeypatch.setattr(kept_programs, "_home", lambda: tmp_path / "home")


@pytest.fixture(autouse=True)
def _trusted_key_in_tmp(monkeypatch, tmp_path):
    # Writes no key: a test that needs one trusts it through reviewed_signing.trust_public_key.
    monkeypatch.setattr(kept_approval, "_home", lambda: tmp_path / "operator-home")


@pytest.fixture(autouse=True)
def _detector_load_finished():
    # No background load outlives the test that started it: other tests compare the running
    # threads or clear the analyzer cache.
    yield
    if result_masking._load is not None:
        result_masking._load.result(60)
