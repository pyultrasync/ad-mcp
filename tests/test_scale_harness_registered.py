"""Registered-run mode (--registered-lock) of poc/scale_harness.py.

Hermetic: the model is a stand-in for run_cli, and the snippets run in the real
pydantic_monty package locally. scale_harness is imported inside the fixture only, never at
collection time, because importing it sets POC_FIXTURE and repoints synthetic_tools.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from ad_mcp import registered_conformance, registered_values, stream_seed, synthetic_tools
from ad_mcp.registered_values import LockRefusal, LockRefused
from ad_mcp.stream_seed import SeedRefusal, SeedRefused

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)

POC_DIR = Path(__file__).resolve().parents[1] / "poc"
DICT_CODE = 'def run(tools, args):\n    return {"open_amount_cents": -1}\n'
SEED_ARGS = [
    "--stream-seed",
    "7",
    "--family-count",
    "2",
    "--rank-exponent",
    "1.0",
    "--novel-fraction",
    "0.0",
    "--split",
    "0.5",
    "--stream-length",
    "4",
]
VOLATILE = frozenset({"wall_ms", "api_ms", "exec_ms"})
ARGS = [*SEED_ARGS, "--reps", "2", "--conditions", "A,C,C+v"]
UNSET_DIGEST = "7469a57143809a874b3d7b4ed734e4b6e59b0837aa55aa531b0b252c1de8017e"

LOCK = {
    "family_count": 2,
    "rank_exponents": [2, 0, 1],
    "novel_fraction": 0.0,
    "split": 0.5,
    "stream_length": 4,
    "session_length": 2,
    "retriever_top_k": 1,
    "reference_price_ratio": 1,
}
D = hashlib.sha256(b"definition").hexdigest()
M = hashlib.sha256(b"materials").hexdigest()
NAMES = ["rank_exponent_0.0", "rank_exponent_1.0", "rank_exponent_2.0"]
OPTIONS = ["independent_replays", "split_input_tokens", "uniform_request"]
REGISTERED_KEYS = frozenset({"lock_sha256", "definition_sha256", "materials_sha256", "stream_seed"})


@pytest.fixture
def poc(monkeypatch):
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in (
        "scale_harness",
        "scale_tasks",
        "harness",
        "condition_d",
        "lexical_retriever",
        "task_events",
    ):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("scale_harness")
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", module.scale_tasks.FIXTURE_PATH)
    _stand_ins(monkeypatch, module)
    return module


def _reply(text) -> dict:
    return {"result": text, "usage": {}, "_wall_ms": 0.0}


def _python(code) -> dict:
    return _reply("```python\n" + code + "```")


def _stand_ins(monkeypatch, module):
    def fake_harness(prompt, system_prompt, extra, model, env=None):
        if system_prompt == module.harness.PROMPT_A:
            return _reply('{"open_amount_cents": 0}')
        return _python(DICT_CODE)

    def fake_c(prompt, system_prompt, extra, model, env=None):
        return _python(DICT_CODE)

    monkeypatch.setattr(module.harness, "run_cli", fake_harness)
    monkeypatch.setattr(module, "run_cli", fake_c)


def _lock(tmp_path, values=LOCK) -> Path:
    path = tmp_path / "lock.json"
    path.write_text(json.dumps(values))
    return path


def _run_main(poc, monkeypatch, out, extra) -> None:
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(out), "--conditions", "A,C", *extra]
    monkeypatch.setattr(sys, "argv", argv)
    poc.main()


def _main(poc, monkeypatch, out, extra) -> list:
    _run_main(poc, monkeypatch, out, extra)
    return [json.loads(r) for r in (out / "rows.jsonl").read_text().splitlines()]


class _Parsed(Exception):
    pass


def _parsed(poc, monkeypatch, tmp_path, extra):
    """main's parsed args for ``extra``, taken at the _registered_runs call; nothing runs."""
    seen = []
    original = poc._registered_runs

    def capture(args):
        seen.append(args)
        raise _Parsed

    monkeypatch.setattr(poc, "_registered_runs", capture)
    with pytest.raises(_Parsed):
        _run_main(poc, monkeypatch, tmp_path / "out", extra)
    monkeypatch.setattr(poc, "_registered_runs", original)
    return seen[0]


def _registered_args(lock, definition=D, materials=M) -> list:
    out = ["--registered-lock", str(lock)]
    if definition is not None:
        out += ["--definition-sha256", definition]
    if materials is not None:
        out += ["--materials-sha256", materials]
    return out


def _runs(poc, monkeypatch, tmp_path, extra):
    return poc._registered_runs(_parsed(poc, monkeypatch, tmp_path, extra))


def _refusal(poc, monkeypatch, tmp_path, extra, exc_type):
    args = _parsed(poc, monkeypatch, tmp_path, extra)
    with pytest.raises(exc_type) as exc:
        poc._registered_runs(args)
    return exc.value


def _manifests(out) -> list:
    return sorted(out.rglob("registered_run.json"))


def test_registered_runs_one_per_exponent(poc, monkeypatch, tmp_path):
    """Fails if a run is missing, out of order, or takes a value from anywhere but the lock."""
    runs = _runs(poc, monkeypatch, tmp_path, _registered_args(_lock(tmp_path)))
    assert [name for _, name, _ in runs] == NAMES
    assert {run_args.rank_exponent for run_args, _, _ in runs} == {0.0, 1.0, 2.0}
    for run_args, _, _ in runs:
        assert run_args.stream_seed == stream_seed.derive(D, M)
        for name in ("family_count", "novel_fraction", "split", "stream_length", "session_length"):
            assert getattr(run_args, name) == LOCK[name]


def test_registered_options_on(poc, monkeypatch, tmp_path):
    """Fails if a registered run leaves any of the three options off."""
    runs = _runs(poc, monkeypatch, tmp_path, _registered_args(_lock(tmp_path)))
    for run_args, _, _ in runs:
        assert run_args.independent_replays is True
        assert run_args.split_input_tokens is True
        assert run_args.uniform_request is True


def test_main_writes_manifest_per_run(poc, monkeypatch, tmp_path):
    """Fails if a run's manifest or its stream differs from the lock and the derived seed."""
    lock = _lock(tmp_path)
    out = tmp_path / "out"
    _run_main(poc, monkeypatch, out, [*_registered_args(lock), "--retriever", "lexical"])
    values = registered_values.load(lock)
    seed = stream_seed.derive(D, M)
    for s, name in zip((0.0, 1.0, 2.0), NAMES, strict=True):
        run_dir = out / name
        manifest = json.loads((run_dir / "registered_run.json").read_text())
        assert manifest == {
            "lock_sha256": registered_values.content_sha256(values),
            "definition_sha256": D,
            "materials_sha256": M,
            "stream_seed": seed,
            "rank_exponent": s,
            "reps": 1,
            "values": values,
            "options": OPTIONS,
        }
        rows = [json.loads(r) for r in (run_dir / "rows.jsonl").read_text().splitlines()]
        ids = [r["task"] for r in rows if r["condition"] == "A"]
        stream = poc.scale_tasks.generated_stream(
            seed=poc._replay_seed(seed, 0),
            family_count=2,
            rank_exponent=s,
            novel_fraction=0.0,
            split=0.5,
            length=4,
        )
        assert ids == [t["id"] for t in stream]


def test_same_hashes_same_stream(poc):
    """Fails if the same two hashes can give two different streams."""
    gen = {"family_count": 2, "rank_exponent": 1.0, "novel_fraction": 0.0, "split": 0.5}
    first = poc.scale_tasks.generated_stream(seed=stream_seed.derive(D, M), length=4, **gen)
    second = poc.scale_tasks.generated_stream(seed=stream_seed.derive(D, M), length=4, **gen)
    assert [t["id"] for t in first] == [t["id"] for t in second]


@pytest.mark.parametrize(
    ("flag", "value", "field"),
    [
        ("--stream-seed", "7", "stream_seed"),
        ("--family-count", "2", "family_count"),
        ("--rank-exponent", "1.0", "rank_exponent"),
        ("--novel-fraction", "0.0", "novel_fraction"),
        ("--split", "0.5", "split"),
        ("--stream-length", "4", "stream_length"),
        ("--session-length", "2", "session_length"),
        ("--cache-in", "FILE", "cache_in"),
    ],
)
def test_conflicting_flag_refused(poc, monkeypatch, tmp_path, flag, value, field):
    """Fails if a hand stream flag or --cache-in is let through alongside the lock."""
    extra = [*_registered_args(_lock(tmp_path)), flag, value]
    exc = _refusal(poc, monkeypatch, tmp_path, extra, poc.RegisteredRunRefused)
    assert exc.reason is poc.RegisteredRunRefusal.CONFLICTING_FLAG
    assert exc.field == field
    out = tmp_path / "refused"
    with pytest.raises(SystemExit):
        _run_main(poc, monkeypatch, out, extra)
    assert _manifests(out) == []


@pytest.mark.parametrize("field", ["definition_sha256", "materials_sha256"])
def test_missing_hash_refused(poc, monkeypatch, tmp_path, field):
    """Fails if a registered run starts without both hashes."""
    hashes = {"definition": D, "materials": M}
    hashes[field.removesuffix("_sha256")] = None
    extra = _registered_args(_lock(tmp_path), **hashes)
    exc = _refusal(poc, monkeypatch, tmp_path, extra, poc.RegisteredRunRefused)
    assert exc.reason is poc.RegisteredRunRefusal.MISSING_HASH
    assert exc.field == field


def test_invalid_or_missing_lock_refused(poc, monkeypatch, tmp_path):
    """Fails if an unreadable or incomplete lock is not refused with its typed reason."""
    missing = _registered_args(tmp_path / "absent.json")
    exc = _refusal(poc, monkeypatch, tmp_path, missing, LockRefused)
    assert exc.reason is LockRefusal.UNREADABLE
    without_split = {k: v for k, v in LOCK.items() if k != "split"}
    partial = _registered_args(_lock(tmp_path, without_split))
    exc = _refusal(poc, monkeypatch, tmp_path, partial, LockRefused)
    assert exc.reason is LockRefusal.MISSING_VALUE
    assert exc.field == "split"
    for extra, reason in ((missing, LockRefusal.UNREADABLE), (partial, LockRefusal.MISSING_VALUE)):
        out = tmp_path / reason.value
        with pytest.raises(SystemExit) as stop:
            _run_main(poc, monkeypatch, out, extra)
        assert reason.value in str(stop.value)
        assert _manifests(out) == []


def test_malformed_hash_refused(poc, monkeypatch, tmp_path):
    """Fails if a malformed hash reaches the seed derivation without a typed refusal."""
    extra = _registered_args(_lock(tmp_path), definition=D.upper())
    exc = _refusal(poc, monkeypatch, tmp_path, extra, SeedRefused)
    assert exc.reason is SeedRefusal.MALFORMED
    assert exc.field == "definition_sha256"


def test_mode_off_unchanged(poc, monkeypatch, tmp_path):
    """Regression lock: with no --registered-lock the rows are today's, byte for byte."""

    def never(args):
        raise AssertionError("_registered_runs called with the mode off")

    monkeypatch.setattr(poc, "_registered_runs", never)
    rows = _main(poc, monkeypatch, tmp_path, ARGS)
    stable = [{k: v for k, v in r.items() if k not in VOLATILE} for r in rows]
    assert hashlib.sha256(json.dumps(stable).encode()).hexdigest() == UNSET_DIGEST
    assert all(not (REGISTERED_KEYS & set(r)) for r in rows)
    assert _manifests(tmp_path) == []


def test_hash_without_lock_refused(poc, monkeypatch, tmp_path):
    """Fails if a hash flag is accepted with the mode off."""
    with pytest.raises(SystemExit):
        _run_main(poc, monkeypatch, tmp_path, [*SEED_ARGS, "--definition-sha256", D])
    assert not (tmp_path / "rows.jsonl").exists()


class _FirstCall(Exception):
    pass


def _counted(poc, monkeypatch, stop=False) -> list:
    """Every model call, through the existing stand-ins; with stop, the first call stops the run."""
    calls = []

    def counting(original):
        def wrapper(*args, **kwargs):
            calls.append(args)
            if stop:
                raise _FirstCall
            return original(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(poc, "run_cli", counting(poc.run_cli))
    monkeypatch.setattr(poc.harness, "run_cli", counting(poc.harness.run_cli))
    return calls


DECIDED_LOCK = {
    **LOCK,
    "correctness_margin": 0.1,
    "cost_margin": 0.1,
    "retrieval_floor": 0.5,
    "replay_count": 2,
    "replay_count_floor": 1,
}


@pytest.mark.parametrize(
    ("extra", "lock", "reason", "field"),
    [
        ([], LOCK, "family_keyed_lookup", "retriever"),
        (["--retriever", "lexical", "--cache-out"], LOCK, "shared_or_seeded_store", "cache_out"),
        (["--retriever", "lexical", "--tasks", "t1"], LOCK, "task_subset", "tasks"),
        (["--retriever", "lexical", "--reps", "3"], DECIDED_LOCK, "hand_override", "reps"),
        (
            ["--retriever", "lexical"],
            {**LOCK, "retriever_top_k": 2},
            "unsupported_value",
            "retriever_top_k",
        ),
    ],
)
def test_nonconforming_registered_run_refused(
    poc, monkeypatch, tmp_path, extra, lock, reason, field
):
    """Fails if a nonconforming registered run is not refused before any model call or manifest."""
    if extra[-1:] == ["--cache-out"]:
        extra = [*extra, str(tmp_path / "shared.json")]
    calls = _counted(poc, monkeypatch)
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as stop:
        _run_main(poc, monkeypatch, out, [*_registered_args(_lock(tmp_path, lock)), *extra])
    assert str(stop.value) == f"registered run refused: {reason} {field}"
    assert calls == []
    assert _manifests(out) == []


def test_conforming_registered_run_reaches_model(poc, monkeypatch, tmp_path):
    """Fails if a conforming registered run is refused before its first model call."""
    calls = _counted(poc, monkeypatch, stop=True)
    out = tmp_path / "out"
    with pytest.raises(_FirstCall):
        _run_main(
            poc, monkeypatch, out, [*_registered_args(_lock(tmp_path)), "--retriever", "lexical"]
        )
    assert len(calls) == 1
    assert _manifests(out) != []


def test_mode_off_ignores_conformance(poc, monkeypatch, tmp_path):
    """Fails if the conformance check runs, or refuses anything, with the mode off."""

    def never(run, lock):
        raise AssertionError("registered_conformance.check called with the mode off")

    monkeypatch.setattr(poc.registered_conformance, "check", never)
    seed = tmp_path / "seed.json"
    seed.write_text("{}")
    first = poc.scale_tasks.generated_stream(
        seed=7, family_count=2, rank_exponent=1.0, novel_fraction=0.0, split=0.5, length=4
    )[0]["id"]
    out = tmp_path / "out"
    extra = [
        *SEED_ARGS,
        "--cache-in",
        str(seed),
        "--cache-out",
        str(tmp_path / "c.json"),
        "--tasks",
        first,
    ]
    rows = _main(poc, monkeypatch, out, extra)
    assert rows
    assert all(r["task"] == first for r in rows)


def test_conformance_names_match_harness(poc):
    """Fails if the check's retriever or condition names drift from the harness's."""
    assert poc.DEFAULT_RETRIEVER == registered_conformance.KEYED_RETRIEVER
    assert registered_conformance.CACHE_CONDITIONS <= set(poc.CONDITIONS)


@pytest.mark.parametrize("shape", ["missing", "empty"])
def test_family_without_promotion_inputs_refused(poc, monkeypatch, tmp_path, shape):
    """Fails if a family declaring no promotion_inputs is not refused, typed, before any model."""
    for family in poc.scale_tasks.FAMILIES:
        if shape == "missing":
            monkeypatch.delitem(family, "promotion_inputs")
        else:
            monkeypatch.setitem(family, "promotion_inputs", [])
    lock = _lock(tmp_path)
    args = [*_registered_args(lock), "--retriever", "lexical"]
    runs = _runs(poc, monkeypatch, tmp_path, args)
    first = runs[0][0]
    expected = poc._task_stream(first, poc._replay_seed(first.stream_seed, 0))[0]["family"]
    with pytest.raises(poc.RegisteredRunRefused) as exc:
        poc._refuse_undeclared_promotion_inputs(runs)
    assert exc.value.reason is poc.RegisteredRunRefusal.NO_PROMOTION_INPUTS
    assert exc.value.field == expected
    calls = _counted(poc, monkeypatch)
    out = tmp_path / "out"
    with pytest.raises(SystemExit):
        _run_main(poc, monkeypatch, out, args)
    assert calls == []
    assert _manifests(out) == []


def test_registered_run_with_declared_inputs_not_refused(poc, monkeypatch, tmp_path):
    """Fails if a registered run whose families all declare promotion_inputs is refused."""
    args = [*_registered_args(_lock(tmp_path)), "--retriever", "lexical"]
    runs = _runs(poc, monkeypatch, tmp_path, args)
    assert poc._refuse_undeclared_promotion_inputs(runs) is None


def test_mode_off_ignores_promotion_inputs(poc, monkeypatch, tmp_path):
    """Fails if the promotion-inputs check runs, or refuses anything, with the mode off."""
    for family in poc.scale_tasks.FAMILIES:
        monkeypatch.delitem(family, "promotion_inputs")

    def never(runs):
        raise AssertionError("_refuse_undeclared_promotion_inputs called with the mode off")

    monkeypatch.setattr(poc, "_refuse_undeclared_promotion_inputs", never)
    rows = _main(poc, monkeypatch, tmp_path / "out", SEED_ARGS)
    assert rows
