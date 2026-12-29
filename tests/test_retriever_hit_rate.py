"""Hermetic tests of poc/retriever_hit_rate.py: shape, consistency and determinism only.

Every model and network seam is forced to raise, so reaching one fails the test. No threshold is
set on the hit rate value.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

import ad_mcp.cs_model_client

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
MODULE_PATH = POC_DIR / "retriever_hit_rate.py"


def _boom(*a, **k):
    raise AssertionError("model/network reached")


@pytest.fixture
def hr(monkeypatch):
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in ("retriever_hit_rate", "lexical_retriever", "harness"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    for name in ("AD_MCP_WRITES_ENABLED", "ANTHROPIC_API_KEY", "POC_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(socket.socket, "connect", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(ad_mcp.cs_model_client, "_run_transport", _boom)
    return importlib.import_module("retriever_hit_rate")


def test_result_is_typed_and_consistent(hr):
    items, queries = hr.build_catalog()
    r = hr.evaluate(items, queries)
    assert isinstance(r, hr.HitRate)
    assert r.catalog_size >= 1000
    assert r.total_queries > 0
    assert r.total_queries == len(queries)
    assert 0 <= r.hits <= r.total_queries
    assert r.hit_rate == r.hits / r.total_queries
    assert 0.0 <= r.hit_rate <= 1.0
    assert r.k == 1
    assert dataclasses.is_dataclass(r)
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.hits = 0
    assert "harness" not in sys.modules
    assert "anthropic" not in sys.modules


def test_same_seed_same_result(hr):
    assert hr.build_catalog() == hr.build_catalog()
    items, queries = hr.build_catalog(size=300)
    assert hr.evaluate(items, queries) == hr.evaluate(*hr.build_catalog(size=300))
    assert hr.build_catalog(seed=1, size=50) != hr.build_catalog(seed=2, size=50)


def test_catalog_shape(hr):
    items, queries = hr.build_catalog()
    ids = [it.item_id for it in items]
    assert len(ids) == 1000
    assert len(set(ids)) == len(ids)
    expected = {q.expected_id for q in queries}
    assert expected <= set(ids)
    assert set(ids) <= expected
    texts = {it.name for it in items} | {it.description for it in items}
    assert not any(q.text in texts for q in queries)
    assert "AD_MCP_WRITES_ENABLED" not in os.environ


def test_k1_matches_retriever_select(hr):
    items, queries = hr.build_catalog(size=200)
    lexical_retriever = sys.modules["lexical_retriever"]
    index_texts = [it.index_text() for it in items]
    for q in queries[:25]:
        i = lexical_retriever.select(q.text, index_texts)
        expected = (items[i].item_id,) if i is not None else ()
        assert hr.rank(q.text, items, 1) == expected


def test_k_widens_hits(hr):
    items, queries = hr.build_catalog(size=200)
    wide = hr.evaluate(items, queries, k=3)
    narrow = hr.evaluate(items, queries, k=1)
    assert wide.hits >= narrow.hits
    assert (wide.k, narrow.k) == (3, 1)


def test_invalid_inputs_refused(hr):
    items, _ = hr.build_catalog(size=10)
    with pytest.raises(ValueError):
        hr.build_catalog(size=0)
    with pytest.raises(ValueError):
        hr.build_catalog(size=10**6)
    with pytest.raises(ValueError):
        hr.rank("x", items, 0)
    with pytest.raises(ValueError):
        hr.evaluate(items, ())


def test_main_prints_one_json_line(hr, capsys, monkeypatch):
    monkeypatch.setattr(hr, "DEFAULT_SIZE", 60)
    hr.main()
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert set(payload) == {"total_queries", "hits", "hit_rate", "k", "catalog_size"}
    assert payload["catalog_size"] == 60


def test_imports_are_stdlib_and_retriever_only():
    tree = ast.parse(MODULE_PATH.read_text())
    roots = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level:
            roots.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
        elif isinstance(node, ast.Try):
            for inner in [*node.body, *(s for h in node.handlers for s in h.body)]:
                if isinstance(inner, ast.Import):
                    roots.update(alias.name.split(".")[0] for alias in inner.names)
                elif isinstance(inner, ast.ImportFrom) and inner.level:
                    roots.update(alias.name for alias in inner.names)
    assert roots <= {"__future__", "json", "random", "dataclasses", "lexical_retriever"}
    assert "lexical_retriever" in roots
    banned = ("ad_mcp", "harness", "anthropic", "pydantic_monty")
    assert not any(root.startswith(banned) for root in roots)
