"""End-to-end: ``ad-mcp run-operation`` with an operation naming several configured upstreams.

Each upstream is the existing stdio stub (tests/fixtures/stdio_upstream_stub.py, mode
serve_tools): its pid file shows it was opened and its calls file holds one line per tools/call
it received. Hermetic: stdio pipes only, every path under tmp_path.
"""

import json
import sys
from pathlib import Path
from typing import Any

from test_e2e_serve_stdio_upstreams import SCHEMA, STDIO_STUB, _tool
from test_run_operation import _argv, _events, _exit_code, _write_op

from ad_mcp import cli, external_admission, external_config, upstream_startup

_CODE = (
    "def run(tools, args):\n"
    '    a = tools.call("alpha/fetch", {"n": args["n"]})\n'
    '    b = tools.call("beta/fetch", {"n": args["n"]})\n'
    '    return {"a": a["structuredContent"]["n"], "b": b["structuredContent"]["n"]}\n'
)
_ARG = "--arg=n=5"


def _dependency(tool: str, schema_sha256: str | None = None) -> dict[str, str]:
    return {
        "tool": tool,
        "schema_sha256": (
            external_admission.listed_schema_sha256(SCHEMA)
            if schema_sha256 is None
            else schema_sha256
        ),
        "effect_class": "read_only",
    }


def _operation(tmp_path: Path, dependencies: list[dict[str, str]] | None = None, **extra: Any):
    return _write_op(
        tmp_path,
        _CODE,
        name="records.get_two_values",
        summary="Fetch n from two named upstreams.",
        docstring="Calls alpha/fetch and beta/fetch once each with n and returns both values.",
        dependencies=(
            [_dependency("alpha/fetch"), _dependency("beta/fetch")]
            if dependencies is None
            else dependencies
        ),
        inputs={"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}},
        outputs={
            "type": "object",
            "required": ["a", "b"],
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
        },
        errors=[{"type": "KeyError", "when": "args is missing n"}],
        preconditions=["alpha and beta each list fetch"],
        examples=[{"args": {"n": 5}, "expected": {"a": 5, "b": 5}}],
        **extra,
    )


def _setup(tmp_path: Path, monkeypatch, entries: dict[str, dict[str, Any]] | None = None) -> Path:
    """Write stub dirs alpha/beta/gamma and a `servers` config naming them; return the stubs root."""
    root = tmp_path / "stubs"
    servers = {}
    for name in ("alpha", "beta", "gamma"):
        d = root / name
        d.mkdir(parents=True)
        (d / "tools.json").write_text(
            json.dumps({"fetch": _tool(f"synthetic {name} fetch")}), encoding="utf-8"
        )
        (d / "results.json").write_text(json.dumps({}), encoding="utf-8")
        args = ["-I", str(STDIO_STUB), str(d / "pid"), "serve_tools"]
        args += [str(d / "tools.json"), str(d / "results.json"), str(d / "calls.log")]
        entry: dict[str, Any] = {
            "transport": "stdio",
            "command": sys.executable,
            "args": args,
            "tools": {"fetch": {"read_only": True}},
        }
        servers[name] = {**entry, **((entries or {}).get(name, {}))}
        if servers[name].get("tools") is None:
            del servers[name]["tools"]
    config = tmp_path / "external-server.json"
    config.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    monkeypatch.setenv(external_config.CONFIG_ENV, str(config))
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    return root


def _repin(tmp_path: Path, *names: str) -> None:
    specs = external_config.load_upstreams()
    for name in names:
        upstream_startup.repin(specs, name, tmp_path / "pins.json")


def _calls(root: Path, name: str) -> str:
    path = root / name / "calls.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _clear_pids(root: Path) -> None:
    # repin opens the stub, which writes its pid file; a run's own open is what is checked.
    for name in ("alpha", "beta", "gamma"):
        (root / name / "pid").unlink(missing_ok=True)


def _assert_refused_before_any_call(capsys, tmp_path, root, op, reason) -> None:
    rec = tmp_path / "r.jsonl"
    assert _exit_code(_argv(op, rec, _ARG)) == 1
    assert f"ad-mcp: run-operation failed: {reason}" in capsys.readouterr().err
    assert [_calls(root, n) for n in ("alpha", "beta", "gamma")] == ["", "", ""]
    results = _events(rec, "result")
    assert [e["error_type"] for e in results] == [reason]
    assert _events(rec, "tool_call") == []


def test_two_named_upstreams_run_and_attribute_each_call(tmp_path, monkeypatch, capsys):
    """Fails if an operation naming two upstreams (no `external`) does not run through both,
    or a tool_call event does not name its upstream."""
    root = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha", "beta")
    op = _operation(tmp_path)
    rec = tmp_path / "r.jsonl"
    cli.main(_argv(op, rec, _ARG))
    assert json.loads(capsys.readouterr().out) == {"a": 5, "b": 5}
    calls = _events(rec, "tool_call")
    assert [e["tool"] for e in calls] == ["alpha/fetch", "beta/fetch"]
    assert [e["outcome"] for e in calls] == ["ok", "ok"]
    assert _calls(root, "alpha") == "fetch\n"
    assert _calls(root, "beta") == "fetch\n"


def test_unused_upstream_is_never_opened(tmp_path, monkeypatch, capsys):
    """Fails if a configured upstream the operation does not name is opened."""
    root = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha", "beta")
    _clear_pids(root)
    cli.main(_argv(_operation(tmp_path), tmp_path / "r.jsonl", _ARG))
    assert json.loads(capsys.readouterr().out) == {"a": 5, "b": 5}
    assert (root / "alpha" / "pid").exists()
    assert not (root / "gamma" / "pid").exists()
    assert not (root / "gamma" / "calls.log").exists()


def test_hash_mismatch_refused_before_any_call(tmp_path, monkeypatch, capsys):
    """Fails if a dependency whose declared hash differs from the listing reaches a call."""
    root = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha", "beta")
    op = _operation(tmp_path, [_dependency("alpha/fetch", "0" * 64), _dependency("beta/fetch")])
    _assert_refused_before_any_call(
        capsys, tmp_path, root, op, "discovered_listing_hash_mismatch"
    )


def test_unpinned_tool_refused_before_any_call(tmp_path, monkeypatch, capsys):
    """Fails if a tool with no recorded pin is admitted, or run-operation pins it."""
    root = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "beta")
    _assert_refused_before_any_call(
        capsys, tmp_path, root, _operation(tmp_path), "discovered_not_pinned"
    )


def test_annotation_only_read_only_refused_before_any_call(tmp_path, monkeypatch, capsys):
    """Fails if a tool read-only only by its own annotation is admitted."""
    root = _setup(tmp_path, monkeypatch, {"alpha": {"tools": None}})
    _repin(tmp_path, "alpha", "beta")
    _assert_refused_before_any_call(
        capsys, tmp_path, root, _operation(tmp_path), "discovered_read_only_by_annotation_only"
    )


def test_write_tool_refused_with_writes_enabled(tmp_path, monkeypatch, capsys):
    """Fails if a tool the config declares not read-only is admitted, even with writes on."""
    root = _setup(tmp_path, monkeypatch, {"alpha": {"tools": {"fetch": {"read_only": False}}}})
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    _repin(tmp_path, "alpha", "beta")
    _assert_refused_before_any_call(
        capsys, tmp_path, root, _operation(tmp_path), "discovered_write_tool"
    )


def test_model_written_operation_refused(tmp_path, monkeypatch, capsys):
    """Fails if a model-written operation naming upstreams opens any of them."""
    root = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha", "beta")
    _clear_pids(root)
    op = _operation(
        tmp_path,
        trust_tier="generated_unreviewed",
        visibility="session:s1",
        provenance={**json.loads(_write_op(tmp_path).read_text())["provenance"], "session_id": "s1"},
    )
    assert _exit_code(_argv(op, tmp_path / "r.jsonl", _ARG)) == 2
    assert "model_written" in capsys.readouterr().err
    assert [(root / n / "pid").exists() for n in ("alpha", "beta", "gamma")] == [
        False,
        False,
        False,
    ]
    assert [_calls(root, n) for n in ("alpha", "beta", "gamma")] == ["", "", ""]


def test_bound_run_refuses_undeclared_tool(tmp_path, monkeypatch, capsys):
    """Fails if a bound run admits a named-upstream tool with no scope declaration."""
    root = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha", "beta")
    rec = tmp_path / "r.jsonl"
    op = _operation(tmp_path)
    assert _exit_code(_argv(op, rec, _ARG, "--account-binding", "c-001")) == 1
    assert "ad-mcp: run-operation failed: tool_undeclared" in capsys.readouterr().err
    assert [_calls(root, n) for n in ("alpha", "beta", "gamma")] == ["", "", ""]
    assert [e["error_type"] for e in _events(rec, "result")] == ["tool_undeclared"]
    assert _events(rec, "tool_call") == []


def test_operation_naming_absent_external_refused_typed(tmp_path, monkeypatch, capsys):
    """Fails if an operation naming `external` runs, opens a stub or writes a record when the
    config names no `external` upstream."""
    root = _setup(tmp_path, monkeypatch)
    op = _operation(tmp_path, [_dependency("alpha/fetch"), _dependency("external/lookup")])
    rec = tmp_path / "r.jsonl"
    assert _exit_code(_argv(op, rec, _ARG)) == 2
    assert capsys.readouterr().err == (
        "ad-mcp: run-operation: invalid_config: missing_external_server: external\n"
    )
    assert [(root / n / "pid").exists() for n in ("alpha", "beta", "gamma")] == [
        False,
        False,
        False,
    ]
    assert not rec.exists()
