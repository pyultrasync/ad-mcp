"""The structure part judges a count fact's rows by id against the fact's own reference
step, so the run's call order, call count or absent tool results never change the verdict."""

from pathlib import Path

from ad_mcp import cs_task_checker, cs_task_replay, customer_service_tools
from ad_mcp.cs_task_checker import Verdict

DEV_PATH = (
    Path(__file__).resolve().parents[1]
    / "src/ad_mcp/fixtures/customer_service_tasks/development.json"
)
TASKS = [
    t for t in cs_task_replay.load_task_file(DEV_PATH)["tasks"] if t["kind"] == "read"
]
COUNT_TASKS = [
    t
    for t in TASKS
    if any(f["derivation"].get("measure") == "count" for f in t["required_facts"])
]
assert COUNT_TASKS


def _task(task_id: str) -> dict:
    return next(t for t in TASKS if t["id"] == task_id)


def _replay(task: dict, tmp_path: Path) -> cs_task_replay.TaskReplay:
    return cs_task_replay.replay_task(task, tmp_path / "r.jsonl", bound=False)


def _shuffled(task: dict, step_results) -> list:
    first = customer_service_tools.call("get_account", {"account_id": task["account"]})
    return [first] + list(reversed(step_results)) + list(step_results)


def _check(task: dict, replay, answer, tool_results) -> cs_task_checker.TaskCheck:
    return cs_task_checker.check_task(
        task, tool_results, answer, replay.before_state, replay.after_state
    )


def _dev_03(tmp_path: Path):
    task = _task("cs-dev-03")
    replay = _replay(task, tmp_path)
    answer = cs_task_checker.reference_answer(task, replay.step_results)
    return task, replay, answer


def test_correct_rows_pass_with_different_call_order_and_count(tmp_path):
    task, replay, answer = _dev_03(tmp_path)
    assert answer["rows"]["open_tickets"]
    shuffled = _shuffled(task, replay.step_results)
    assert len(shuffled) != len(task["reference_sequence"])
    check = _check(task, replay, answer, shuffled)
    assert check.structure is Verdict.PASS
    assert check.facts is Verdict.PASS
    assert check.overall is True


def test_correct_rows_pass_with_no_tool_results(tmp_path):
    task, replay, answer = _dev_03(tmp_path)
    assert _check(task, replay, answer, []).structure is Verdict.PASS


def test_dropped_row_fails_with_different_call_order(tmp_path):
    task, replay, answer = _dev_03(tmp_path)
    rows = answer["rows"]["open_tickets"][:-1]
    seeded = {**answer, "rows": {**answer["rows"], "open_tickets": rows}}
    check = _check(task, replay, seeded, _shuffled(task, replay.step_results))
    assert check.structure is Verdict.FAIL
    assert check.facts is Verdict.PASS


def test_invented_row_fails_with_different_call_order(tmp_path):
    task, replay, answer = _dev_03(tmp_path)
    rows = answer["rows"]["open_tickets"] + ["cs-tkt-invented-zz"]
    seeded = {**answer, "rows": {**answer["rows"], "open_tickets": rows}}
    check = _check(task, replay, seeded, _shuffled(task, replay.step_results))
    assert check.structure is Verdict.FAIL


def test_structure_verdict_identical_for_every_arm_shape(tmp_path):
    for task in COUNT_TASKS:
        replay = _replay(task, tmp_path / task["id"])
        answer = cs_task_checker.reference_answer(task, replay.step_results)
        shapes = (
            list(replay.step_results),
            [],
            _shuffled(task, replay.step_results),
        )
        verdicts = {_check(task, replay, answer, s).structure for s in shapes}
        assert verdicts == {Verdict.PASS}, task["id"]
        name = cs_task_checker._count_facts(task)[0]["name"]
        rows = answer["rows"][name][:-1]
        seeded = {**answer, "rows": {**answer["rows"], name: rows}}
        failed = [_check(task, replay, seeded, s).structure for s in shapes]
        assert failed == [Verdict.FAIL] * 3, task["id"]


def test_facts_only_answer_not_applicable_in_every_shape(tmp_path):
    task, replay, answer = _dev_03(tmp_path)
    facts_only = {"facts": answer["facts"]}
    shapes = (list(replay.step_results), [], _shuffled(task, replay.step_results))
    for shape in shapes:
        assert _check(task, replay, facts_only, shape).structure is Verdict.NOT_APPLICABLE
