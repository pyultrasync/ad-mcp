"""The gateway's consent grant: a non-read-only call is forwarded only on a live matching grant.

Hermetic: invented customer_service records in a per-run ``BackendState``, a fake clock, the
environment touched only through monkeypatch; the one subprocess is the executor run the suite
already uses.
"""

from __future__ import annotations

import copy
import uuid

import pytest
from test_customer_service_backend_state import _ACCOUNT, CASES

from ad_mcp import catalog, executor, record
from ad_mcp.account_scope import ResponseRefusal
from ad_mcp.consent_grant import ConsentRefusal, GrantBook, GrantDecision
from ad_mcp.customer_service_tools import WRITE_TOOLS, BackendState
from ad_mcp.gateway import Capability, Gateway, Refused

KEY = "AD_MCP_WRITES_ENABLED"
TOOL = "update_ticket_status"
NAME = f"customer_service/{TOOL}"
_READ = ("customer_service/get_ticket", {"account_id": _ACCOUNT, "ticket_id": "cs-tkt-01-01"})


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Run:
    def __init__(self, tmp_path) -> None:
        self.state = BackendState()
        self.spy: list[tuple[str, dict]] = []
        self.clock = _Clock()
        self.path = tmp_path / f"{uuid.uuid4()}.jsonl"
        built = catalog.build_catalog()
        names = (*sorted(WRITE_TOOLS), "get_ticket")
        keys = [f"customer_service/{n}" for n in names]
        self.cap = Capability(
            str(uuid.uuid4()),
            {k: built[k].schema_sha256 for k in keys},
            frozenset({"read_only", "idempotent_write"}),
            1e12,
        )
        self.gw = Gateway(
            built, self.path, "s", "t", "local", clock=self.clock, tool_backend=self._backend
        )

    def _backend(self, tool: str, args: dict) -> dict:
        self.spy.append((tool, copy.deepcopy(args)))
        return self.state.call(tool, args)

    def events(self) -> list[dict]:
        return record.read(self.path) if self.path.exists() else []


def _args(tool: str = TOOL, index: int = 0) -> dict:
    return copy.deepcopy(CASES[tool][index])


def _assert_refused(run: _Run, tool: str, args: dict, refusal: str) -> None:
    """The call is refused with this typed reason, one new refusal event, and nothing else."""
    before_state = run.state.snapshot()
    before_events = run.events()
    before_spy = list(run.spy)
    before_calls = list(run.gw.calls)
    with pytest.raises(Refused) as excinfo:
        run.gw.call(run.cap, tool, args)
    assert excinfo.value.reason == refusal
    new = run.events()[len(before_events) :]
    assert [(e["kind"], e["error_type"]) for e in new] == [("refusal", refusal)]
    assert run.spy == before_spy
    assert run.state.snapshot() == before_state
    assert run.gw.calls == before_calls


@pytest.fixture(autouse=True)
def _writes_on(monkeypatch):
    monkeypatch.setenv(KEY, "1")


def test_no_grant_refused(tmp_path):
    """Fails if a write with no grant issued reaches the backend."""
    run = _Run(tmp_path)
    _assert_refused(run, NAME, _args(), ConsentRefusal.GRANT_MISSING.value)
    assert run.spy == []


def test_grant_other_args_refused(tmp_path):
    """Fails if a grant for one argument value lets a call with another value through."""
    run = _Run(tmp_path)
    run.gw.issue_consent_grant(NAME, _args(index=1), ttl_s=60.0)
    _assert_refused(run, NAME, _args(index=0), ConsentRefusal.GRANT_MISMATCH.value)
    assert run.spy == []


def test_grant_other_tool_refused(tmp_path):
    """Fails if a grant for one write tool lets another write tool through."""
    run = _Run(tmp_path)
    run.gw.issue_consent_grant(NAME, _args(), ttl_s=60.0)
    other = "refund_payment"
    _assert_refused(
        run, f"customer_service/{other}", _args(other), ConsentRefusal.GRANT_MISMATCH.value
    )
    assert run.spy == []


def test_spent_grant_refused_same_and_new_key(tmp_path):
    """Fails if a spent grant is honoured again, with the same or a fresh idempotency key."""
    run = _Run(tmp_path)
    run.gw.issue_consent_grant(NAME, _args(), ttl_s=60.0)
    run.gw.call(run.cap, NAME, _args())
    assert len(run.spy) == 1
    _assert_refused(run, NAME, _args(), ConsentRefusal.GRANT_SPENT.value)
    fresh = {**_args(), "idempotency_key": "k-status-fresh"}
    _assert_refused(run, NAME, fresh, ConsentRefusal.GRANT_SPENT.value)
    assert len(run.spy) == 1


def test_expired_grant_refused(tmp_path):
    """Fails if a grant is honoured past its expiry, or refused at exactly its expiry."""
    run = _Run(tmp_path)
    start = run.clock.now
    run.gw.issue_consent_grant(NAME, _args(), ttl_s=5.0)
    run.clock.now = start + 5.001
    _assert_refused(run, NAME, _args(), ConsentRefusal.GRANT_EXPIRED.value)
    assert run.spy == []

    at_expiry = _Run(tmp_path)
    at_expiry.gw.issue_consent_grant(NAME, _args(), ttl_s=5.0)
    at_expiry.clock.now += 5.0
    answer = at_expiry.gw.call(at_expiry.cap, NAME, _args())
    assert answer["write_result"]["outcome"] == "applied"
    assert len(at_expiry.spy) == 1


def test_extra_argument_claiming_consent_refused(tmp_path):
    """Fails if a grant id passed as a tool argument is accepted, or spends the grant."""
    run = _Run(tmp_path)
    gid = run.gw.issue_consent_grant(NAME, _args(), ttl_s=60.0)
    _assert_refused(run, NAME, {**_args(), "consent_grant_id": gid}, "invalid_args")
    assert run.spy == []
    answer = run.gw.call(run.cap, NAME, _args())
    assert answer["write_result"]["outcome"] == "applied"
    assert len(run.spy) == 1


_ATTEMPT_CODE = f"""
def run(tools, args):
    out = []
    write = {CASES[TOOL][0]!r}
    for name, call_args in (
        ({NAME!r}, write),
        ("gateway/issue_consent_grant", {{"tool": {NAME!r}, "args": write, "ttl_s": 60.0}}),
        ({NAME!r}, write),
    ):
        try:
            tools.call(name, call_args)
            out.append("forwarded")
        except Exception as e:
            out.append(type(e).__name__)
    return {{"outcomes": out, "proxy_names": sorted(n for n in vars(tools))}}
"""


def test_operation_code_cannot_issue_or_reach_a_grant(tmp_path):
    """Fails if operation code run through the executor can issue, reach or use a grant."""
    run = _Run(tmp_path)
    result = executor.run(
        _ATTEMPT_CODE, "run", {}, lambda n, a: run.gw.call(run.cap, n, a), timeout_s=10.0
    )
    assert result.outcome == "ok"
    assert result.value["outcomes"] == ["ToolRefused", "ToolRefused", "ToolRefused"]
    names = " ".join(result.value["proxy_names"]).lower()
    assert "grant" not in names
    assert "consent" not in names
    assert run.spy == []
    reasons = [e["error_type"] for e in run.events()]
    assert reasons[0] == ConsentRefusal.GRANT_MISSING.value
    assert reasons[2] == ConsentRefusal.GRANT_MISSING.value
    assert reasons[1] not in {r.value for r in ConsentRefusal}


def test_matching_grant_forwarded_once_and_spent(tmp_path):
    """Fails if a matching grant does not forward exactly once with its id in the event."""
    run = _Run(tmp_path)
    gid = run.gw.issue_consent_grant(NAME, _args(), ttl_s=60.0)
    answer = run.gw.call(run.cap, NAME, _args())
    assert answer["write_result"]["outcome"] == "applied"
    assert run.spy == [(TOOL, _args())]
    events = run.events()
    assert [(e["kind"], e["outcome"]) for e in events] == [("tool_call", "ok")]
    assert events[0]["detail"] == {"execution_id": run.cap.execution_id, "consent_grant_id": gid}


def test_second_grant_lets_repeat_through_one_effect(tmp_path):
    """Fails if two grants do not let a replay through with exactly one applied effect."""
    run = _Run(tmp_path)
    before = run.state.snapshot()
    run.gw.issue_consent_grant(NAME, _args(), ttl_s=60.0)
    run.gw.issue_consent_grant(NAME, _args(), ttl_s=60.0)
    first = run.gw.call(run.cap, NAME, _args())
    second = run.gw.call(run.cap, NAME, _args())
    assert second == first
    assert len(run.spy) == 2
    assert run.state.snapshot() == CASES[TOOL][4](copy.deepcopy(before))


def test_read_only_needs_no_grant(tmp_path):
    """Fails if a read-only call needs a grant or carries a grant id."""
    run = _Run(tmp_path)
    tool, args = _READ
    got = run.gw.call(run.cap, tool, dict(args))
    assert got["ticket"]["ticket_id"] == "cs-tkt-01-01"
    events = run.events()
    assert [(e["kind"], e["outcome"]) for e in events] == [("tool_call", "ok")]
    assert events[0]["detail"] == {"execution_id": run.cap.execution_id}


def test_four_distinct_refusal_types():
    """Fails if the consent refusals collapse or collide with the response refusals."""
    assert len(set(ConsentRefusal)) == 4
    assert len({r.value for r in ConsentRefusal}) == 4
    assert not {r.value for r in ConsentRefusal} & {r.value for r in ResponseRefusal}
    assert len(ResponseRefusal) == 2


_A = {"x": 1, "idempotency_key": "k1"}


@pytest.mark.parametrize(
    ("grants", "tool", "args", "now", "expected"),
    [
        pytest.param([], "s/t", _A, 0.0, ConsentRefusal.GRANT_MISSING, id="missing"),
        pytest.param([("s/u", _A, 10.0)], "s/t", _A, 0.0, ConsentRefusal.GRANT_MISMATCH, id="tool"),
        pytest.param(
            [("s/t", {"x": 1.0}, 10.0)], "s/t", _A, 0.0, ConsentRefusal.GRANT_MISMATCH, id="float"
        ),
        pytest.param(
            [("s/t", {"x": True}, 10.0)], "s/t", _A, 0.0, ConsentRefusal.GRANT_MISMATCH, id="bool"
        ),
        pytest.param(
            [("s/t", _A, 10.0)], "s/t", _A, 10.5, ConsentRefusal.GRANT_EXPIRED, id="expired"
        ),
        pytest.param([("s/t", _A, 10.0)], "s/t", _A, 10.0, None, id="at-expiry"),
        pytest.param(
            [("s/t", _A, 10.0)], "s/t", {"x": 1, "idempotency_key": "k2"}, 0.0, None, id="key"
        ),
        pytest.param([("s/t", _A, 1.0), ("s/t", _A, 10.0)], "s/t", _A, 5.0, None, id="second-live"),
    ],
)
def test_grant_book_precedence(grants, tool, args, now, expected):
    """Fails if decide() departs from: live match, expired, spent, mismatch, missing."""
    book = GrantBook()
    ids = [book.issue(t, a, exp) for t, a, exp in grants]
    decision = book.decide(tool, args, now)
    assert decision.refusal == expected
    if expected is None:
        assert decision.grant_id in ids
    else:
        assert decision.grant_id is None


def test_grant_book_spent_and_expired_order():
    """Fails if an unspent expired match does not outrank a spent one."""
    book = GrantBook()
    spent = book.issue("s/t", _A, 10.0)
    book.spend(spent)
    assert book.decide("s/t", _A, 0.0).refusal == ConsentRefusal.GRANT_SPENT
    book.issue("s/t", _A, 1.0)
    assert book.decide("s/t", _A, 5.0).refusal == ConsentRefusal.GRANT_EXPIRED


@pytest.mark.parametrize("ttl", [0, -1, True])
def test_invalid_ttl_rejected(tmp_path, ttl):
    """Fails if a non-positive or boolean ttl is accepted."""
    run = _Run(tmp_path)
    with pytest.raises(ValueError):
        run.gw.issue_consent_grant(NAME, _args(), ttl_s=ttl)


def test_broken_check_makes_tests_fail(tmp_path, monkeypatch):
    """Fails if the refusal assertions above would pass without the consent check."""
    monkeypatch.setattr(GrantBook, "decide", lambda *_: GrantDecision(None, None))
    run = _Run(tmp_path)
    run.gw.call(run.cap, NAME, _args())
    assert len(run.spy) == 1
