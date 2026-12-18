"""Focused lifecycle coverage for the e2e runner harness (runner_support).

A timed-out verify_fixture run must not leave its process group behind.
These tests use throwaway python children only — no vendor stack — and
every probe process is confirmed dead (or killed) before its test returns.
"""

import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

_SUPPORT_PATH = Path(__file__).resolve().parent / "e2e" / "runner_support.py"
_spec = importlib.util.spec_from_file_location("runner_support", _SUPPORT_PATH)
runner_support = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = runner_support
_spec.loader.exec_module(runner_support)


def _pid_state(pid: int) -> str | None:
    """ps stat for pid, or None when the pid no longer exists. A zombie is
    returned as its stat (starts with 'Z') so callers can treat it as dead
    but distinguishable."""
    proc = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _wait_gone(pid: int, timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        state = _pid_state(pid)
        if state is None or state.startswith("Z"):
            return True
        time.sleep(0.1)
    return False


def _silence(pid: int) -> None:
    """Best-effort backstop so a failed assertion never leaves a process."""
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def test_successful_run_reports_exit_code_and_output():
    result = runner_support.run_with_group_cleanup(
        [sys.executable, "-c", "print('hello-from-runner')"], timeout_s=30
    )
    assert result.timed_out is False
    assert result.returncode == 0
    assert "hello-from-runner" in result.output


def test_failing_run_reports_nonzero_exit_code():
    result = runner_support.run_with_group_cleanup(
        [sys.executable, "-c", "import sys; sys.exit(3)"], timeout_s=30
    )
    assert result.timed_out is False
    assert result.returncode == 3


def test_timeout_kills_the_runner_and_its_group():
    """The fake runner spawns a same-group child (like brain/client spawned
    by verify_fixture) and blocks; the timeout cleanup must kill both."""
    child_pid_file = Path(os.environ.get("TMPDIR", "/tmp")) / (
        f"runner-support-child-{os.getpid()}.pid"
    )
    child_pid_file.unlink(missing_ok=True)
    runner_src = (
        "import subprocess, sys, time;"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']);"
        f"open({str(child_pid_file)!r}, 'w').write(str(child.pid));"
        "print('child-ready', flush=True);"
        "time.sleep(120)"
    )
    result = runner_support.run_with_group_cleanup(
        [sys.executable, "-c", runner_src], timeout_s=10
    )
    assert result.timed_out is True
    assert result.returncode is None
    assert "child-ready" in result.output

    child_pid = int(child_pid_file.read_text().strip())
    child_pid_file.unlink(missing_ok=True)
    try:
        assert _wait_gone(child_pid), (
            f"same-group child {child_pid} survived the group kill"
        )
        assert _wait_gone(result.pid), (
            f"killed runner {result.pid} was not reaped"
        )
    finally:
        _silence(child_pid)
        _silence(result.pid)


def test_killed_runner_leaves_no_zombie():
    result = runner_support.run_with_group_cleanup(
        [sys.executable, "-c", "import time; time.sleep(120)"], timeout_s=10
    )
    assert result.timed_out is True
    try:
        assert _wait_gone(result.pid), (
            f"killed runner {result.pid} still present (zombie or alive)"
        )
    finally:
        _silence(result.pid)


def test_kill_process_group_tolerates_an_exited_runner():
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"], start_new_session=True
    )
    proc.wait()
    runner_support.kill_process_group(proc)  # must not raise
