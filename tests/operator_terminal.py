"""Run ``ad-mcp`` in a child process on a pseudo-terminal and type answers at its prompts.

The child starts its own session, so it has no controlling terminal and getpass reads the
pseudo-terminal given as standard input, never the developer's own. Its homes are the ones
tests/conftest.py pins, under tmp_path.
"""

from __future__ import annotations

import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
_DRIVER = """
import sys
from pathlib import Path
from ad_mcp import cli, cs_task_replay, kept_approval
home, repo = Path(sys.argv[1]), sys.argv[2]
kept_approval._home = lambda: home
if repo:
    cs_task_replay._REPO_ROOT = Path(repo)
cli.main(sys.argv[3:])
"""


def command(tmp_path: Path, argv: list[str], repo: Path | None = None) -> dict:
    """The Popen arguments that run ``ad-mcp argv`` with the test's homes."""
    env = {**os.environ, "HOME": str(tmp_path / "home"), "PYTHONPATH": str(_SRC)}
    home = str(tmp_path / "operator-home")
    args = [sys.executable, "-c", _DRIVER, home, str(repo or ""), *argv]
    return {"args": args, "env": env, "cwd": tmp_path, "start_new_session": True}


def run(
    tmp_path: Path,
    argv: list[str],
    answers: list[str],
    repo: Path | None = None,
    prompts: list[str] | None = None,
) -> tuple[int, str]:
    """Type each answer after its next prompt; return the exit code and everything the
    terminal showed. ``prompts`` holds the text each answer waits for, in order; None means
    ``passphrase: `` for every answer. Fails if a prompt is left unanswered or never comes."""
    master, slave = pty.openpty()
    shown, answered = b"", 0
    waits = [p.encode() for p in (prompts or ["passphrase: "] * len(answers))]
    seen = 0
    try:
        proc = subprocess.Popen(
            **command(tmp_path, argv, repo), stdin=slave, stdout=slave, stderr=slave
        )
        deadline = time.monotonic() + 60
        while True:
            ended = proc.poll() is not None
            if select.select([master], [], [], 0.05)[0]:
                shown += os.read(master, 65536)
            elif ended:
                break
            if answered < len(answers) and waits[answered] in shown[seen:]:
                os.write(master, answers[answered].encode() + b"\n")
                answered += 1
                seen = len(shown)
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait()
                raise AssertionError(f"no end: {shown!r}")
    finally:
        os.close(master)
        os.close(slave)
    assert answered == len(answers), shown
    return proc.returncode, shown.decode().replace("\r\n", "\n")
