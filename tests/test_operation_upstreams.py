"""Which named upstreams an operation references, and run-operation's refusal of others.

Hermetic: no network, no subprocess; configs are written under ``tmp_path``. All values
are synthetic.
"""

import json
from pathlib import Path

import pytest

from ad_mcp import cli, external_config, http_transport, pin_entries, upstream_session
from ad_mcp.external_config import CONFIG_ENV, ConfigError, ConfigErrorReason
from ad_mcp.operation_upstreams import resolve

_REPO = Path(__file__).resolve().parents[1]
_EXAMPLE = _REPO / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
HTTP_MIN = {"transport": "streamable_http", "url": "https://minimal.invalid/mcp"}
LEGACY = {
    "endpoint": "https://synthetic.invalid/mcp",
    "tools": {"lookup": {"read_only": True}},
    "error_marker": "SYNTHETIC_ERROR",
    "credential": {"env": "SYN_TOKEN"},
}
TWO = {"servers": {"alpha": HTTP_MIN, "beta": HTTP_MIN}}


def _write(tmp_path, data):
    path = tmp_path / "cfg.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _env(path):
    return {CONFIG_ENV: str(path), "SYN_TOKEN": "synthetic-token"}


def _load(tmp_path, data):
    return external_config.load_upstreams(
        env=_env(_write(tmp_path, data)), repo_root=tmp_path / "repo"
    )


def _op(*tools):
    return {
        "dependencies": [
            {"tool": tool, "schema_sha256": "0" * 64, "effect_class": "read_only"}
            for tool in tools
        ]
    }


def test_two_named_upstreams_without_legacy(tmp_path):
    upstreams = _load(tmp_path, TWO)
    assert resolve(_op("beta/x", "alpha/y", "beta/z"), upstreams) == ("beta", "alpha")


def test_unnamed_upstream_refused_typed(tmp_path):
    upstreams = _load(tmp_path, TWO)
    with pytest.raises(ConfigError) as info:
        resolve(_op("alpha/x", "gamma/y"), upstreams)
    assert info.value.reason is ConfigErrorReason.MISSING_EXTERNAL_SERVER
    assert info.value.field == "gamma"


def test_legacy_name_without_legacy_upstream_same_reason_as_load(tmp_path):
    data = {"servers": {"alpha": HTTP_MIN}}
    upstreams = _load(tmp_path, data)
    with pytest.raises(ConfigError) as from_resolve:
        resolve(_op("external/lookup"), upstreams)
    with pytest.raises(ConfigError) as from_load:
        external_config.load(env=_env(_write(tmp_path, data)), repo_root=tmp_path / "repo")
    assert from_resolve.value.reason is ConfigErrorReason.MISSING_EXTERNAL_SERVER
    assert from_load.value.reason is ConfigErrorReason.MISSING_EXTERNAL_SERVER
    assert type(from_resolve.value) is type(from_load.value)


def test_legacy_config_resolves_external(tmp_path):
    upstreams = _load(tmp_path, LEGACY)
    assert set(upstreams) == {"external"}
    assert resolve(_op("external/lookup", "ledger/get_customer"), upstreams) == ("external",)


def test_configured_but_unreferenced_absent(tmp_path):
    result = resolve(_op("alpha/x"), _load(tmp_path, TWO))
    assert result == ("alpha",)
    assert "beta" not in result


def test_in_process_and_malformed_skipped():
    operation = {
        "dependencies": [
            {"tool": "ledger/get_customer"},
            {"tool": "customer_service/x"},
            {"tool": "op:a.get_b@1.0.0"},
            {"tool": "op:other/b@1.0.0"},
            {"tool": "noslash"},
            {"tool": "/x"},
            {"tool": 3},
            "bad",
        ]
    }
    assert resolve(operation, ()) == ()
    assert resolve({}, ()) == ()


def test_resolve_opens_nothing(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("resolve opened a connection")

    monkeypatch.setattr(http_transport, "open_session", refuse)
    monkeypatch.setattr(upstream_session, "open_upstream", refuse)
    upstreams = _load(tmp_path, TWO)
    assert resolve(_op("beta/x", "alpha/y", "beta/z"), upstreams) == ("beta", "alpha")


def test_run_operation_refuses_unnamed_upstream_before_open(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(CONFIG_ENV, str(_write(tmp_path, LEGACY)))
    monkeypatch.setenv("SYN_TOKEN", "synthetic-token")
    monkeypatch.setattr(pin_entries, "_default_transport", lambda: object())
    opened: list[str] = []

    def refuse(*args, **kwargs):
        opened.append("open_session")
        raise AssertionError("a session was opened")

    monkeypatch.setattr(http_transport, "open_session", refuse)
    operation = json.loads(_EXAMPLE.read_text(encoding="utf-8"))
    operation["dependencies"][0]["tool"] = "other/lookup"
    op_path = tmp_path / "op.json"
    op_path.write_text(json.dumps(operation), encoding="utf-8")
    record_path = tmp_path / "r.jsonl"
    with pytest.raises(SystemExit) as caught:
        cli.main(
            [
                "run-operation",
                str(op_path),
                "--record",
                str(record_path),
                '--arg=customer_id="c-001"',
            ]
        )
    assert caught.value.code == 2
    assert capsys.readouterr().err == (
        "ad-mcp: run-operation: invalid_config: missing_external_server: other\n"
    )
    assert opened == []
    assert not record_path.exists()
