"""Process-group-aware runner for the long-lived verify_fixture e2e.

``subprocess.run(..., timeout=...)`` kills only the direct child on
timeout. The runner keeps its vendor children in its own process group
(see ``verify_fixture.start_proc``), so the harness must start the runner
in its own session and kill the whole process group — otherwise a timed-out
run would leave the vendor stack orphaned.
"""

from __future__ import annotations

import os
import signal
import subprocess
from dataclasses import dataclass
from typing import Sequence

DEFAULT_TIMEOUT_S = 300


@dataclass
class GroupRunResult:
    argv: list
    pid: int
    returncode: int | None
    output: str
    timed_out: bool


def kill_process_group(proc: subprocess.Popen) -> None:
    """SIGKILL every process in the runner's group. The runner is a session
    leader (``start_new_session=True``), so its pgid equals its pid."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # group already gone
    except PermissionError:
        proc.kill()  # fall back to the direct child


def run_with_group_cleanup(
    argv: Sequence[str],
    timeout_s: float = DEFAULT_TIMEOUT_S,
    **popen_kwargs,
) -> GroupRunResult:
    """Run argv in its own session; on timeout SIGKILL the whole process
    group. The returned result carries whatever output was captured;
    ``returncode`` is None exactly when the group was killed, and the
    runner itself is always reaped (no zombies)."""
    argv = [str(a) for a in argv]
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
        **popen_kwargs,
    )
    try:
        output, _ = proc.communicate(timeout=timeout_s)
        return GroupRunResult(argv, proc.pid, proc.returncode, output, timed_out=False)
    except subprocess.TimeoutExpired:
        kill_process_group(proc)
        output, _ = proc.communicate()
        return GroupRunResult(argv, proc.pid, None, output, timed_out=True)
