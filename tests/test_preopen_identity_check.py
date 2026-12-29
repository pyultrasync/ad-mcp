"""The pre-open identity check: an upstream whose recorded identity differs from its config is
never opened, by ``serve-stdio`` (skipped alone), ``run-operation`` and ``run-attended-code``
(the whole run refused ``discovered_identity_changed``).

Hermetic: every path under tmp_path, no network; ``open_spec`` is replaced by an in-memory fake
or a refusing fake, and the legacy runs use the existing stdio stub as their sibling tests do.
"""

import json
from contextlib import ExitStack, contextmanager
from pathlib import Path

from test_run_attended_code import _ADMITTED_CODE, _DECLARED, _run
from test_run_operation import _argv, _events, _exit_code
from test_run_operation_named_upstreams import _ARG, _calls, _operation, _repin, _setup

from ad_mcp import cli, list_upstream_tools, tool_pins, upstream_startup
from ad_mcp.external_config import Transport, UpstreamSpec
from ad_mcp.http_transport import ListedTool

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_REASON = "discovered_identity_changed"
_MISMATCHED = "0" * 64


def _spec(name: str) -> UpstreamSpec:
    return UpstreamSpec(
        name=name,
        transport=Transport.STDIO,
        url=None,
        command="/usr/bin/invented-server",
        args=("--upstream", name),
        tools=None,
        error_marker=None,
        credential_ref=None,
        credential=None,
    )


def _listed() -> tuple[ListedTool, ...]:
    return (
        ListedTool(
            "look",
            _SCHEMA,
            "unused",
            read_only_hint=True,
            annotations={"readOnlyHint": True},
        ),
    )


class _FakeSession:
    def list_tools(self):
        return _listed()

    def call(self, name, args):
        raise AssertionError("no call is sent in these tests")


def _refusing_open(monkeypatch) -> list[str]:
    opened: list[str] = []

    def _refuse(spec):
        opened.append(spec.name)
        raise AssertionError("no upstream may be opened")

    monkeypatch.setattr(list_upstream_tools, "open_spec", _refuse)
    return opened


def _strip_identities(pins: Path) -> None:
    document = json.loads(pins.read_text(encoding="utf-8"))
    document.pop(tool_pins.IDENTITIES)
    pins.write_text(json.dumps(document), encoding="utf-8")


# --- 1. the predicate --------------------------------------------------------------------


def test_identity_changed_only_on_a_recorded_differing_identity(tmp_path):
    """Fails if any unchecked case reads as changed, or a differing identity does not."""
    pin = tmp_path / "pins.json"
    spec = _spec("alpha")
    pins = tool_pins.pins_of(_listed())
    assert tool_pins.identity_changed(None, "alpha", spec) is False
    assert tool_pins.identity_changed(pin, "alpha", spec) is False
    pin.write_text(json.dumps({"format_version": 1, "upstreams": {"alpha": pins}}))
    assert tool_pins.identity_changed(pin, "alpha", spec) is False
    tool_pins.write_pins(pin, "alpha", pins, identity=tool_pins.identity_digest(spec))
    assert tool_pins.identity_changed(pin, "alpha", spec) is False
    tool_pins.write_pins(pin, "alpha", pins, identity=_MISMATCHED)
    assert tool_pins.identity_changed(pin, "alpha", spec) is True
    pin.write_text("not json", encoding="utf-8")
    assert tool_pins.identity_changed(pin, "alpha", spec) is False


# --- 2. serve-stdio startup ---------------------------------------------------------------


def test_open_all_skips_only_the_mismatched_upstream(tmp_path, monkeypatch, capsys):
    """Fails if a mismatched upstream is opened, or a matching or legacy one is skipped."""
    pin = tmp_path / "pins.json"
    specs = {name: _spec(name) for name in ("alpha", "beta", "gamma")}
    pins = tool_pins.pins_of(_listed())
    tool_pins.write_pins(pin, "alpha", pins, identity=_MISMATCHED)
    tool_pins.write_pins(pin, "beta", pins, identity=tool_pins.identity_digest(specs["beta"]))
    tool_pins.write_pins(pin, "gamma", pins)
    opened: list[str] = []

    @contextmanager
    def _open(spec):
        opened.append(spec.name)
        yield _FakeSession()

    monkeypatch.setattr(list_upstream_tools, "open_spec", _open)
    with ExitStack() as stack:
        connected = upstream_startup.open_all(specs, stack, env={"AD_MCP_TOOL_PIN_PATH": str(pin)})
    assert "alpha" not in opened
    assert sorted(opened) == ["beta", "gamma"]
    assert [c.name for c in connected] == ["beta", "gamma"]
    lines = capsys.readouterr().err.splitlines()
    assert [line for line in lines if "alpha" in line] == [
        f"ad-mcp: serve-stdio: upstream_skipped: alpha: {_REASON}"
    ]
    for name in ("beta", "gamma"):
        assert not [line for line in lines if "upstream_skipped" in line and name in line]


# --- 3/4. run-operation -------------------------------------------------------------------


def test_run_operation_mismatch_refused_nothing_opened(tmp_path, monkeypatch, capsys):
    """Fails if run-operation opens any upstream when a named one's identity changed."""
    _setup(tmp_path, monkeypatch)
    tool_pins.write_pins(tmp_path / "pins.json", "alpha", {}, identity=_MISMATCHED)
    opened = _refusing_open(monkeypatch)
    op = _operation(tmp_path)
    rec = tmp_path / "r.jsonl"
    assert _exit_code(_argv(op, rec, _ARG)) == 1
    assert f"ad-mcp: run-operation failed: {_REASON}" in capsys.readouterr().err
    assert opened == []
    results = _events(rec, "result")
    assert [e["error_type"] for e in results] == [_REASON]
    assert results[0]["detail"] == {"upstream": "alpha"}
    assert _events(rec, "tool_call") == []


def test_run_operation_legacy_pins_unchecked(tmp_path, monkeypatch, capsys):
    """Fails if a pin file with no recorded identities blocks a run-operation."""
    root = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha", "beta")
    _strip_identities(tmp_path / "pins.json")
    op = _operation(tmp_path)
    rec = tmp_path / "r.jsonl"
    cli.main(_argv(op, rec, _ARG))
    assert json.loads(capsys.readouterr().out) == {"a": 5, "b": 5}
    assert _calls(root, "alpha") == "fetch\n"
    assert _calls(root, "beta") == "fetch\n"


# --- 5/6. run-attended-code ---------------------------------------------------------------


def test_run_attended_code_mismatch_refused_nothing_opened(tmp_path, monkeypatch, capsys):
    """Fails if run-attended-code opens a mismatched upstream or records more than one result."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    tool_pins.write_pins(tmp_path / "pins.json", "alpha", {}, identity=_MISMATCHED)
    opened = _refusing_open(monkeypatch)
    code, rec = _run(tmp_path, _ADMITTED_CODE, "--arg=n=5")
    assert code == 1
    assert f"ad-mcp: run-attended-code: failed: {_REASON}" in capsys.readouterr().err
    assert opened == []
    results = _events(rec, "result")
    assert [e["error_type"] for e in results] == [_REASON]
    assert _events(rec, "generation") == []
    assert _events(rec, "tool_call") == []


def test_run_attended_code_legacy_pins_unchecked(tmp_path, monkeypatch, capsys):
    """Fails if a pin file with no recorded identities blocks a run-attended-code."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    _strip_identities(tmp_path / "pins.json")
    code, _rec = _run(tmp_path, _ADMITTED_CODE, "--arg=n=5")
    assert code == 0
    assert json.loads(capsys.readouterr().out) == 5
    assert _calls(root, "alpha") == "fetch\n"
