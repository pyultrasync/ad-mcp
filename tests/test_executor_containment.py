"""Containment properties of the sandboxed child-process executor.

Network and filesystem confinement are explicitly NOT tested here, because
executor.py's module docstring says plainly that this milestone does not
enforce either.
"""

import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from ad_mcp import executor
from ad_mcp.gateway import Refused


def _no_tools(name, args):
    raise AssertionError(f"this test's code must not call a tool, got {name}")


_SIGKILL_MASK = 1 << (signal.SIGKILL - 1)
_PF_EXITING = 0x4  # task flag the Linux kernel sets as soon as a process starts exiting
_STOPPED_STATES = frozenset({"gone", "stopping"})
_STOP_BUDGET_S = 2.0
_STOP_POLL_S = 0.02


def _proc_state_from_text(stat_text: str, status_text: str) -> str:
    """Classify Linux /proc/<pid>/stat and /proc/<pid>/status text as 'stopping' or 'running'."""
    fields = stat_text.rsplit(")", 1)[1].split()  # comm may itself contain ')'
    state, flags = fields[0], int(fields[6])
    if state in ("Z", "X", "x") or flags & _PF_EXITING:
        return "stopping"
    for line in status_text.splitlines():
        key, _, value = line.partition(":")
        if key in ("SigPnd", "ShdPnd") and int(value.strip(), 16) & _SIGKILL_MASK:
            return "stopping"
    return "running"


def _read_text(path: str) -> str:
    with open(path) as f:
        return f.read()


def _process_state(pid: int, *, kill=os.kill, read_text=_read_text) -> str:
    """'gone', 'stopping' (exiting, zombie or SIGKILL pending) or 'running' for ``pid``."""
    try:
        kill(pid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "running"  # it exists under another owner: alive, never counted as stopped
    try:
        stat_text = read_text(f"/proc/{pid}/stat")
        status_text = read_text(f"/proc/{pid}/status")
        return _proc_state_from_text(stat_text, status_text)
    except FileNotFoundError:
        return "running"  # no /proc (macOS) or it just vanished: unknown, so ask again


def _assert_stopped(
    pid: int,
    *,
    probe=_process_state,
    sleep=time.sleep,
    monotonic=time.monotonic,
    budget_s: float = _STOP_BUDGET_S,
) -> None:
    """Pass once ``pid`` is gone or has been sent the stop, whoever reaps it and when.

    A process still running normally after ``budget_s`` fails: killing only the direct
    child leaves the background 'sleep 50' running far longer than that.
    """
    give_up = monotonic() + budget_s
    while True:
        if probe(pid) in _STOPPED_STATES:
            return
        if monotonic() >= give_up:
            raise AssertionError(f"process {pid} is still running {budget_s} s after the run")
        sleep(_STOP_POLL_S)


def test_the_project_package_is_not_importable_from_child_code():
    """Fails if -S stops being passed and ad_mcp becomes importable from generated code."""
    code = "def run(tools, args):\n    import ad_mcp\n    return {'ok': True}\n"
    result = executor.run(code, "run", {}, _no_tools, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "ModuleNotFoundError"


def test_a_parent_secret_is_not_visible_to_child_code(monkeypatch):
    """Fails if the child process stops getting a scrubbed environment."""
    monkeypatch.setenv("AD_MCP_TEST_SECRET", "leak-me-if-you-can")
    code = "import os\ndef run(tools, args):\n    return {'seen': os.environ.get('AD_MCP_TEST_SECRET')}\n"
    result = executor.run(code, "run", {}, _no_tools, timeout_s=5.0)
    assert result.outcome == "ok"
    assert result.value == {"seen": None}


def test_an_infinite_loop_is_killed_at_the_time_limit_and_the_process_is_gone():
    """Fails if the wall-clock limit stops killing a hung child process."""
    code = "def run(tools, args):\n    while True:\n        pass\n"
    started = time.monotonic()
    result = executor.run(code, "run", {}, _no_tools, timeout_s=1.0)
    elapsed = time.monotonic() - started
    assert result.outcome == "timeout"
    assert elapsed < 5.0  # well under a hang; proves the kill, not a slow machine
    with pytest.raises(OSError):
        os.kill(result.pid, 0)  # the process group was killed; nothing to signal


def test_cancel_from_another_thread_stops_a_running_child_and_cleans_up_its_temp_dir():
    """Fails if cancel() stops killing the child or stops removing its temp dir."""
    code = "def run(tools, args):\n    while True:\n        pass\n"
    cancel_event = threading.Event()
    holder = {}

    def _go():
        holder["result"] = executor.run(
            code, "run", {}, _no_tools, timeout_s=30.0, cancel_event=cancel_event
        )

    thread = threading.Thread(target=_go)
    thread.start()
    time.sleep(0.3)
    cancel_event.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    result = holder["result"]
    assert result.outcome == "cancelled"
    assert not os.path.exists(result.workdir)


def test_an_undeclared_tool_call_gets_a_refusal():
    """Fails if a tool_caller's Refused stops being turned into a child-visible refusal."""

    def _refuse(name, args):
        raise Refused("tool_not_in_capability")

    code = "def run(tools, args):\n    return tools.call('ledger/get_customer', {'customer_id': 'c-001'})\n"
    result = executor.run(code, "run", {}, _refuse, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "ToolRefused"
    assert result.error_message == "tool_not_in_capability"


@pytest.mark.skipif(
    sys.platform == "darwin", reason="RLIMIT_AS is accepted but not enforced on macOS"
)
def test_a_memory_hog_is_stopped_on_linux():
    """Fails if _child.py stops setting RLIMIT_AS before user code runs."""
    code = (
        "def run(tools, args):\n"
        "    blocks = []\n"
        "    while True:\n"
        "        blocks.append(bytearray(64 * 1024 * 1024))\n"
    )
    result = executor.run(code, "run", {}, _no_tools, timeout_s=10.0)
    assert result.outcome == "error"
    assert result.error_type == "MemoryError"


@pytest.mark.skipif(sys.platform == "darwin", reason="RLIMIT_CPU is set only on Linux in _child.py")
def test_a_cpu_hog_is_stopped_on_linux():
    """Fails if _child.py stops setting RLIMIT_CPU before user code runs."""
    code = "def run(tools, args):\n    x = 0\n    while True:\n        x += 1\n"
    result = executor.run(code, "run", {}, _no_tools, timeout_s=15.0)
    assert result.outcome == "error"
    assert result.error_type == "child_exited"  # SIGXCPU kills the child before it can report


def test_a_tool_exception_other_than_refused_becomes_a_tool_error_and_the_child_exits_cleanly():
    """Fails if _reply_to_tool_call stops catching anything but Refused."""

    def _raise(name, args):
        raise LookupError(f"unknown customer_id: {args['customer_id']}")

    code = "def run(tools, args):\n    return tools.call('ledger/get_customer', {'customer_id': 'c-999'})\n"
    result = executor.run(code, "run", {}, _raise, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "ToolExecutionError"
    assert "unknown customer_id: c-999" in result.error_message
    with pytest.raises(OSError):
        os.kill(result.pid, 0)  # the child is gone, not left hanging on the unhandled exception


def test_an_operation_that_prints_still_returns_ok():
    """Fails if a print() from user code corrupts the protocol channel.

    The print is explicitly flushed: a buffered, unflushed print would sit in
    Python's own stdio buffer until process exit and only reach the pipe after
    the final protocol message already did, which would let this test pass
    even if the fd redirect that keeps user output off the protocol channel
    were removed.
    """
    code = (
        "def run(tools, args):\n"
        "    print('hello from user code', flush=True)\n"
        "    return {'ok': True}\n"
    )
    result = executor.run(code, "run", {}, _no_tools, timeout_s=5.0)
    assert result.outcome == "ok"
    assert result.value == {"ok": True}


def test_an_unparseable_protocol_line_is_a_protocol_violation():
    """Fails if a protocol-channel line that is not valid JSON stops being
    reported as outcome 'error' / 'protocol_violation' and instead raises out
    of run() or hangs. There is no way to produce this from the normal
    Tools.call() API (that is the point of the fix _child.py's print
    redirect makes), so this writes straight to the duplicated protocol fd
    the way a broken implementation of that redirect might."""
    code = (
        "def run(tools, args):\n"
        "    tools._protocol_out.write('not json at all\\n')\n"
        "    tools._protocol_out.flush()\n"
        "    return {'ok': True}\n"
    )
    result = executor.run(code, "run", {}, _no_tools, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "protocol_violation"


def test_a_protocol_line_that_is_valid_json_but_not_an_object_is_a_protocol_violation():
    """Fails if a protocol-channel line that parses but is not a JSON object
    (for example a bare JSON array) stops being reported as a
    'protocol_violation' and instead raises a TypeError out of run()."""
    code = (
        "def run(tools, args):\n"
        "    tools._protocol_out.write('[1, 2, 3]\\n')\n"
        "    tools._protocol_out.flush()\n"
        "    return {'ok': True}\n"
    )
    result = executor.run(code, "run", {}, _no_tools, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "protocol_violation"


def test_a_protocol_message_with_no_type_is_a_protocol_violation():
    """Fails if a JSON object with no 'type' key stops being reported as a
    'protocol_violation' and instead raises a KeyError out of run()."""
    code = (
        "def run(tools, args):\n"
        "    tools._protocol_out.write('{\"value\": 1}\\n')\n"
        "    tools._protocol_out.flush()\n"
        "    return {'ok': True}\n"
    )
    result = executor.run(code, "run", {}, _no_tools, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "protocol_violation"


def test_a_protocol_message_with_an_unknown_type_is_a_protocol_violation():
    """Fails if a message with an unknown 'type' stops being reported as a
    'protocol_violation' and instead raises a ValueError out of run()."""
    code = (
        "def run(tools, args):\n"
        "    tools._protocol_out.write('{\"type\": \"not_a_real_message\"}\\n')\n"
        "    tools._protocol_out.flush()\n"
        "    return {'ok': True}\n"
    )
    result = executor.run(code, "run", {}, _no_tools, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "protocol_violation"


def test_a_final_result_missing_its_value_is_a_protocol_violation():
    """Fails if a 'final_result' with no 'value' stops being reported as a
    'protocol_violation' and instead raises a KeyError out of run()."""
    code = (
        "def run(tools, args):\n"
        "    tools._protocol_out.write('{\"type\": \"final_result\"}\\n')\n"
        "    tools._protocol_out.flush()\n"
        "    return {'ok': True}\n"
    )
    result = executor.run(code, "run", {}, _no_tools, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "protocol_violation"


def test_a_final_error_missing_its_message_is_a_protocol_violation():
    """Fails if a 'final_error' with no 'message' stops being reported as a
    'protocol_violation' and instead raises a KeyError out of run()."""
    code = (
        "def run(tools, args):\n"
        "    tools._protocol_out.write('{\"type\": \"final_error\", \"error_type\": \"X\"}\\n')\n"
        "    tools._protocol_out.flush()\n"
        "    return {'ok': True}\n"
    )
    result = executor.run(code, "run", {}, _no_tools, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "protocol_violation"


def test_a_background_process_does_not_outlive_a_successful_run():
    """Fails if a successful run stops killing the whole process group.

    ps and pgrep are blocked in this sandbox, so the test asks the child to report
    the background process's own pid over the tool channel instead. The elapsed-time
    bound makes sure a mutation that killed only the direct child's pid (leaving
    the background 'sleep 50' to die on its own schedule) cannot pass by sheer
    accident of this process also happening to wait that long.
    """
    holder = {}

    def _capture_pid(name, args):
        holder["pid"] = args["pid"]
        return {}

    code = (
        "import subprocess\n"
        "def run(tools, args):\n"
        "    p = subprocess.Popen(['sleep', '50'])\n"
        "    tools.call('report', {'pid': p.pid})\n"
        "    return {'ok': True}\n"
    )
    started = time.monotonic()
    result = executor.run(code, "run", {}, _capture_pid, timeout_s=5.0)
    elapsed = time.monotonic() - started
    assert result.outcome == "ok"
    assert elapsed < 3.0  # well under the background sleep's 50 s
    _assert_stopped(holder["pid"])  # killpg reached the background process too, not just the child


def test_a_background_process_does_not_outlive_a_timed_out_run():
    """Fails if the timeout kill stops reaching a descendant the child itself spawned.

    A mutation that replaces killpg with a kill of only the direct child pid would
    still pass the existing hung-child test (that process is gone either way) but
    would leave this background descendant running; the elapsed-time bound is what
    makes that mutation fail fast and visibly here instead of this test quietly
    taking 50 seconds (waiting for 'sleep 50' to die on its own) before the pid
    check happens to come out right regardless of whether the real kill worked.
    """
    holder = {}

    def _capture_pid(name, args):
        holder["pid"] = args["pid"]
        return {}

    code = (
        "import subprocess\n"
        "def run(tools, args):\n"
        "    p = subprocess.Popen(['sleep', '50'])\n"
        "    tools.call('report', {'pid': p.pid})\n"
        "    while True:\n"
        "        pass\n"
    )
    started = time.monotonic()
    result = executor.run(code, "run", {}, _capture_pid, timeout_s=1.0)
    elapsed = time.monotonic() - started
    assert result.outcome == "timeout"
    assert elapsed < 5.0  # well under the background sleep's 50 s
    _assert_stopped(holder["pid"])  # stopped or being stopped counts; still running fails


_STAT_SLEEPING = (
    "4242 (sleep) S 1 4240 4240 0 -1 4194560 120 0 0 0 0 0 0 0 20 0 1 0 900 5627904 200 "
    "18446744073709551615 0 0 0 0 0 0 0 0 0 0 0 0 17 3 0 0 0 0 0"
)
_STAT_ZOMBIE = (
    "4242 (sleep) Z 1 4240 4240 0 -1 4227332 120 0 0 0 0 0 0 0 20 0 1 0 900 5627904 200 "
    "18446744073709551615 0 0 0 0 0 0 0 0 0 0 0 0 17 3 0 0 0 0 0"
)
_STAT_EXITING = (
    "4242 (sleep) S 1 4240 4240 0 -1 4194564 120 0 0 0 0 0 0 0 20 0 1 0 900 5627904 200 "
    "18446744073709551615 0 0 0 0 0 0 0 0 0 0 0 0 17 3 0 0 0 0 0"
)
_STAT_TRICKY_COMM = (
    "4242 (a) Z (b) S 1 4240 4240 0 -1 4194560 120 0 0 0 0 0 0 0 20 0 1 0 900 5627904 200 "
    "18446744073709551615 0 0 0 0 0 0 0 0 0 0 0 0 17 3 0 0 0 0 0"
)
_STATUS_NONE = (
    "Name:\tsleep\nState:\tS (sleeping)\nSigPnd:\t0000000000000000\nShdPnd:\t0000000000000000\n"
)
_STATUS_KILL_PENDING = (
    "Name:\tsleep\nState:\tS (sleeping)\nSigPnd:\t0000000000000000\nShdPnd:\t0000000000000100\n"
)


def test_proc_state_reads_a_zombie_as_stopping():
    """Fails if a zombie (exited, not yet reaped) is counted as still running."""
    assert _proc_state_from_text(_STAT_ZOMBIE, _STATUS_NONE) == "stopping"


def test_proc_state_reads_an_exiting_process_as_stopping():
    """Fails if a process with the kernel's exiting flag set is counted as still running."""
    assert _proc_state_from_text(_STAT_EXITING, _STATUS_NONE) == "stopping"


def test_proc_state_reads_a_pending_sigkill_as_stopping():
    """Fails if a process with SIGKILL pending but not yet delivered is counted as running."""
    assert _proc_state_from_text(_STAT_SLEEPING, _STATUS_KILL_PENDING) == "stopping"


def test_proc_state_reads_a_normally_sleeping_process_as_running():
    """Fails if a process sleeping normally, with no stop sent, is counted as stopped."""
    assert _proc_state_from_text(_STAT_SLEEPING, _STATUS_NONE) == "running"


def test_proc_state_takes_the_state_after_the_last_parenthesis():
    """Fails if the state is read from inside a command name that itself contains ')'."""
    assert _proc_state_from_text(_STAT_TRICKY_COMM, _STATUS_NONE) == "running"


def test_process_state_seam_cases():
    """Fails if any kill or /proc read outcome maps to the wrong process state."""

    def _kill_gone(pid, sig):
        raise ProcessLookupError

    def _kill_other_owner(pid, sig):
        raise PermissionError

    def _kill_ok(pid, sig):
        return None

    def _read_never(path):
        raise AssertionError(f"read_text must not be called for a gone process, got {path}")

    def _read_missing(path):
        raise FileNotFoundError(path)

    zombie = {"/proc/7/stat": _STAT_ZOMBIE, "/proc/7/status": _STATUS_NONE}
    assert _process_state(7, kill=_kill_gone, read_text=_read_never) == "gone"
    assert _process_state(7, kill=_kill_other_owner, read_text=_read_never) == "running"
    assert _process_state(7, kill=_kill_ok, read_text=_read_missing) == "running"
    assert _process_state(7, kill=_kill_ok, read_text=zombie.__getitem__) == "stopping"


def test_the_verdict_passes_for_a_process_sent_the_stop_but_not_yet_collected():
    """Fails if a zombie that nobody has reaped yet is treated as still running."""
    zombie = {"/proc/7/stat": _STAT_ZOMBIE, "/proc/7/status": _STATUS_NONE}
    sleeps = []
    _assert_stopped(
        7,
        probe=lambda pid: _process_state(pid, kill=lambda p, s: None, read_text=zombie.__getitem__),
        sleep=sleeps.append,
        monotonic=iter([0.0]).__next__,
    )
    assert sleeps == []


def test_the_verdict_waits_through_the_seams_until_the_process_is_gone():
    """Fails if the verdict stops polling before the budget or polls at a different interval."""
    states = iter(["running", "running", "gone"])
    sleeps = []
    _assert_stopped(
        7,
        probe=lambda pid: next(states),
        sleep=sleeps.append,
        monotonic=iter([0.0, 0.5, 1.0]).__next__,
    )
    assert sleeps == [_STOP_POLL_S, _STOP_POLL_S]


def test_the_verdict_fails_when_a_group_member_is_still_running():
    """Fails if a process still running normally past the budget is counted as stopped."""
    sleeps = []
    with pytest.raises(AssertionError):
        _assert_stopped(
            7,
            probe=lambda pid: "running",
            sleep=sleeps.append,
            monotonic=iter([0.0, 99.0]).__next__,
        )
    assert sleeps == []


def test_the_verdict_fails_for_a_real_live_process():
    """Fails if the real default probe lets a live, unsignalled process count as stopped."""
    p = subprocess.Popen(["sleep", "50"])
    try:
        with pytest.raises(AssertionError):
            _assert_stopped(p.pid, sleep=lambda s: None, monotonic=iter([0.0, 99.0]).__next__)
    finally:
        p.kill()
        p.wait(timeout=5)


@pytest.mark.skipif(
    not os.path.exists("/proc/self/stat") or not hasattr(os, "waitid"),
    reason="needs Linux /proc and os.waitid",
)
def test_the_real_probe_reads_a_real_zombie_as_stopping():
    """Fails if the real probe reads a killed but unreaped process from /proc as running."""
    p = subprocess.Popen(["sleep", "50"])
    try:
        p.kill()
        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)  # zombie, not reaped
        assert _process_state(p.pid) == "stopping"
    finally:
        p.wait(timeout=5)


def test_run_returns_within_the_time_limit_even_when_a_descendant_escapes_the_process_group():
    """Fails if run() blocks past its time limit because a descendant that placed
    itself outside the child's own process group (its own new session, via
    os.setsid()) still holds the child's pipes open: closing a stream a reader
    thread is still blocked reading on would then block this function for as long
    as that descendant keeps the pipe's write end open. A probe without the fix
    this test guards took about 20 seconds to return against a 5 second timeout;
    this bounds it well below that.

    The escaped descendant is not reached by this module's kill (that gap is
    accepted and documented in executor.py), so it is cleaned up by the test
    itself rather than by the code under test.
    """
    holder = {}

    def _capture_pid(name, args):
        holder["pid"] = args["pid"]
        return {}

    code = (
        "import os, time\n"
        "def run(tools, args):\n"
        "    mid = os.fork()\n"
        "    if mid == 0:\n"
        "        os.setsid()\n"
        "        grand = os.fork()\n"
        "        if grand == 0:\n"
        "            time.sleep(30)\n"
        "            os._exit(0)\n"
        "        with open('escaped.pid', 'w') as f:\n"
        "            f.write(str(grand))\n"
        "        os._exit(0)\n"
        "    os.waitpid(mid, 0)\n"
        "    with open('escaped.pid') as f:\n"
        "        grand_pid = int(f.read())\n"
        "    tools.call('report', {'pid': grand_pid})\n"
        "    while True:\n"
        "        pass\n"
    )
    started = time.monotonic()
    try:
        result = executor.run(code, "run", {}, _capture_pid, timeout_s=2.0)
        elapsed = time.monotonic() - started
        assert result.outcome == "timeout"
        assert elapsed < 6.0  # well under the escaped descendant's 30 s sleep
    finally:
        pid = holder.get("pid")
        if pid is not None:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass  # already gone


def test_two_hundred_kb_to_stderr_does_not_deadlock():
    """Fails if stderr stops being drained and a big write hangs the run."""
    code = (
        "import sys\n"
        "def run(tools, args):\n"
        "    sys.stderr.write('x' * (200 * 1024))\n"
        "    return {'ok': True}\n"
    )
    result = executor.run(code, "run", {}, _no_tools, timeout_s=10.0)
    assert result.outcome == "ok"
    assert result.value == {"ok": True}
