"""``ad-mcp cs-context-ledger --chains``: byte-deterministic, additive, direct figures fixed."""

import json
import re
from pathlib import Path

import pytest

from ad_mcp import cli
from ad_mcp.cs_chain_arm import ChainOutcome
from ad_mcp.settings import RETIRED_SETTINGS

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "examples" / "chains" / "index.json"
NAMES = (
    "AD_MCP_MONTY_EXECUTOR",
    "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
    "AD_MCP_DATA_FLOW_CHECK",
)
FORBIDDEN_KEYS = {"ts", "event_id", "latency_ms", "execution_id", "duration", "created_at"}


def _set(monkeypatch: pytest.MonkeyPatch, off: tuple[str, ...] = ()) -> None:
    for name in RETIRED_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    for name in NAMES:
        if name in off:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, "1")


def _run(out: Path, chains: bool = True) -> None:
    argv = ["cs-context-ledger", "--out", str(out)]
    if chains:
        argv += ["--chains", str(INDEX)]
    cli.main(argv)


def _ledger(out: Path) -> dict:
    return json.loads((out / "ledger.json").read_text(encoding="utf-8"))


def _without_chain_arm(ledger: dict) -> str:
    rest = {k: v for k, v in ledger.items() if k != "chain_arm"}
    return json.dumps(rest, sort_keys=True, indent=2) + "\n"


def _keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value).union(*(_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(v) for v in value))
    return set()


@pytest.fixture(scope="module")
def all_on(tmp_path_factory: pytest.TempPathFactory) -> Path:
    with pytest.MonkeyPatch.context() as monkeypatch:
        _set(monkeypatch)
        out = tmp_path_factory.mktemp("all-on") / "out"
        _run(out)
    return out


def test_two_runs_byte_identical_and_clean(
    all_on: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(monkeypatch)
    b = tmp_path / "b"
    _run(b)
    text = (all_on / "ledger.json").read_text(encoding="utf-8")
    assert text.encode() == (b / "ledger.json").read_bytes()
    assert str(tmp_path) not in text and str(all_on.parent) not in text
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-", text)
    assert not re.search(r"\d{4}-\d{2}-\d{2}T", text)
    assert not _keys(json.loads(text)) & FORBIDDEN_KEYS


def test_opt_in_off_direct_section_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(monkeypatch, off=("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",))
    with_chains, without = tmp_path / "with", tmp_path / "without"
    _run(with_chains)
    _run(without, chains=False)
    ledger = _ledger(with_chains)
    rows = ledger["chain_arm"]["tasks"]
    assert rows
    for row in rows:
        assert row["outcome"] == "not_run"
        assert row["off_settings"] == ["AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"]
    assert _without_chain_arm(ledger).encode() == (without / "ledger.json").read_bytes()


def test_direct_figures_same_with_flow_check_on_and_off(
    all_on: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(monkeypatch, off=("AD_MCP_DATA_FLOW_CHECK",))
    off = tmp_path / "off"
    _run(off)
    assert _without_chain_arm(_ledger(all_on)) == _without_chain_arm(_ledger(off))


def test_non_matched_have_no_figures(all_on: Path) -> None:
    ledger = _ledger(all_on)
    direct = {entry["task"]: entry for entry in ledger["tasks"]}
    rows = ledger["chain_arm"]["tasks"]
    outcomes = {o.value for o in ChainOutcome}
    assert any(row["outcome"] == "matched" for row in rows)
    for row in rows:
        assert row["outcome"] in outcomes
        if row["outcome"] == "matched":
            assert row["chain"]["agent_calls"] == 1
            assert row["direct"] == {
                k: direct[row["task"]][k] for k in ("status", "tool_calls", "context_bytes")
            }
        else:
            assert row["chain"] is None
            assert row["direct"] is None
    counts = ledger["chain_arm"]["outcome_counts"]
    assert set(counts) == outcomes
    reads = [entry for entry in ledger["tasks"] if entry["kind"] == "read"]
    assert sum(counts.values()) == len(reads) == len(rows)


def test_out_required_and_repo_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set(monkeypatch)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as raised:
        cli.main(["cs-context-ledger", "--chains", str(INDEX)])
    assert raised.value.code == 2
    assert list(tmp_path.iterdir()) == []
    for name in ("ledger.json", "record.jsonl", "chain_record.jsonl"):
        assert not (ROOT / name).exists()
    capsys.readouterr()
    out = ROOT / "ledger-chains-out-should-not-exist"
    with pytest.raises(SystemExit) as raised:
        _run(out)
    assert raised.value.code == 2
    assert capsys.readouterr().err == "ad-mcp: cs-context-ledger: output_inside_repository\n"
    assert not out.exists()


def test_bad_index_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set(monkeypatch)
    index = tmp_path / "index.json"
    index.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        cli.main(["cs-context-ledger", "--out", str(tmp_path / "out"), "--chains", str(index)])
    assert raised.value.code == 2
    assert capsys.readouterr().err == "ad-mcp: cs-context-ledger: chain_index_invalid\n"
