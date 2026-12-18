"""Focused unit coverage for scripts/verify_fixture.py failure paths.

These tests import the runner as a module and drive its small decision
units (execute_once, shutdown helpers, main's error mapping) with throwaway
fakes only: no vendor stack, no real processes.
"""

import asyncio
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from workbench_action import (
    Action,
    DuplicateRunError,
    EvidenceWriter,
    RiskLevel,
    StaleTargetError,
)


def _load_verify_fixture():
    path = Path(__file__).resolve().parents[1] / "scripts" / "verify_fixture.py"
    spec = importlib.util.spec_from_file_location("verify_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def vf():
    return _load_verify_fixture()


class _Kernel:
    """Minimal stand-in for McpExecutionClient with scripted outcomes."""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.act_calls = []

    async def act(self, action, expected_frame=None):
        self.act_calls.append((action, expected_frame))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _action(run_id="run-a"):
    return Action(("click 1 1",), RiskLevel.R1, run_id, "sha256:x")


# ---- execute_once: audit-honest ledger across vendor outcomes ----------


def test_execute_once_records_failed_not_acted_on_vendor_rejection(vf, tmp_path):
    ledger = EvidenceWriter(tmp_path / "evidence.jsonl")
    kernel = _Kernel([StaleTargetError("vendor rejected the command batch as stale")])
    with pytest.raises(StaleTargetError):
        asyncio.run(vf.execute_once(kernel, ledger, _action(), None))
    events = [row["event"] for row in ledger._rows]
    assert events == ["started", "failed"]
    text = (tmp_path / "evidence.jsonl").read_text(encoding="utf-8")
    assert '"acted"' not in text


def test_execute_once_records_started_then_acted_on_success(vf, tmp_path):
    ledger = EvidenceWriter(tmp_path / "evidence.jsonl")
    kernel = _Kernel([["click 1 1 (ok)"]])
    acked = asyncio.run(vf.execute_once(kernel, ledger, _action(), (100, 100)))
    assert acked == ["click 1 1 (ok)"]
    assert [row["event"] for row in ledger._rows] == ["started", "acted"]
    assert kernel.act_calls[0][1] == (100, 100)


def test_execute_once_refuses_duplicate_before_second_vendor_call(vf, tmp_path):
    ledger = EvidenceWriter(tmp_path / "evidence.jsonl")
    kernel = _Kernel([["ok"], ["must not run"]])
    action = _action()
    asyncio.run(vf.execute_once(kernel, ledger, action, None))
    with pytest.raises(DuplicateRunError):
        asyncio.run(vf.execute_once(kernel, ledger, action, None))
    assert len(kernel.act_calls) == 1
    assert [row["event"] for row in ledger._rows] == ["started", "acted"]


def test_execute_once_failure_does_not_poison_recovery_of_a_new_run(vf, tmp_path):
    ledger = EvidenceWriter(tmp_path / "evidence.jsonl")
    rejecting = _Kernel([StaleTargetError("stale")])
    with pytest.raises(StaleTargetError):
        asyncio.run(vf.execute_once(rejecting, ledger, _action("run-bad"), None))
    fresh = _Kernel([["click 1 1 (ok)"]])
    acked = asyncio.run(vf.execute_once(fresh, ledger, _action("run-retry"), None))
    assert acked == ["click 1 1 (ok)"]
    by_run = {}
    for row in ledger._rows:
        by_run.setdefault(row["run_id"], []).append(row["event"])
    assert by_run == {
        "run-bad": ["started", "failed"],
        "run-retry": ["started", "acted"],
    }


# ---- shutdown_processes / cleanup_or_raise: no masking -----------------


class _Handle:
    """Popen-compatible fake: dies on terminate, survives terminate (dies on
    kill), or survives everything when stubborn."""

    def __init__(self, pid=4242, die=True, stubborn=False):
        self.pid = pid
        self.die = die
        self.stubborn = stubborn
        self.killed = False

    def poll(self):
        # die=True: exit confirmable; otherwise the exit can never be
        # confirmed (even after kill — e.g. a reaped or unsignalable pid)
        return 0 if self.die else None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        if self.die or (self.killed and not self.stubborn):
            return 0
        raise subprocess.TimeoutExpired("fake", timeout)

    def kill(self):
        self.killed = True


def _proc(vf, name, **handle_kwargs):
    handle = _Handle(**handle_kwargs)
    proc = vf.ManagedProc(name, handle, Path("/nonexistent.log"))
    return proc, handle


def test_shutdown_processes_marks_every_confirmed_exit(vf):
    report = {"processes": {}}
    procs = [_proc(vf, "a"), _proc(vf, "b")]
    assert vf.shutdown_processes([p for p, _ in procs], report) is None
    assert report["processes"] == {"a": "stopped", "b": "stopped"}


def test_shutdown_processes_reports_survivor_as_error(vf):
    report = {"processes": {}}
    survivor, _ = _proc(vf, "stuck", die=False)
    error = vf.shutdown_processes([survivor], report)
    assert isinstance(error, vf.VerifyError)
    assert error.code == vf.ERR_PROCESS_SHUTDOWN
    assert "stuck" in error.message
    assert report["processes"] == {"stuck": "running"}


def test_shutdown_processes_reports_cleanup_exception_per_process(vf):
    report = {"processes": {}}
    stubborn, _ = _proc(vf, "wedged", die=False, stubborn=True)
    ok, _ = _proc(vf, "fine")
    error = vf.shutdown_processes([stubborn, ok], report)
    assert error is not None and error.code == vf.ERR_PROCESS_SHUTDOWN
    assert "wedged" in error.message
    assert report["processes"]["wedged"] == "running"
    assert report["processes"]["fine"] == "stopped"


def test_cleanup_or_raise_raises_shutdown_error_on_success_path(vf):
    report = {"processes": {}}
    survivor, _ = _proc(vf, "stuck", die=False)
    with pytest.raises(vf.VerifyError) as info:
        vf.cleanup_or_raise([survivor], report)
    assert info.value.code == vf.ERR_PROCESS_SHUTDOWN
    assert "cleanup_error" not in report["processes"]


def test_cleanup_or_raise_never_masks_the_phase_error(vf):
    report = {"processes": {}}
    survivor, _ = _proc(vf, "stuck", die=False)
    phase_error = vf.VerifyError(vf.ERR_LABEL_MISMATCH, "label wrong")
    try:
        try:
            raise phase_error
        finally:
            vf.cleanup_or_raise([survivor], report)
    except vf.VerifyError as exc:
        assert exc is phase_error
    else:  # pragma: no cover - the phase error must propagate
        pytest.fail("phase error was masked by cleanup")
    assert report["processes"]["cleanup_error"]["code"] == vf.ERR_PROCESS_SHUTDOWN
    assert "stuck" in report["processes"]["cleanup_error"]["message"]


# ---- main: error.code on every failure path ----------------------------


def _fake_vendor_tree(root: Path) -> Path:
    """Vendor-shaped dir that passes vendor_preflight's existence checks
    (revision/git checks are allowed to fail softly)."""
    vendor = root / "vendor"
    (vendor / "app" / "build" / "FixtureApp.app" / "Contents" / "MacOS").mkdir(
        parents=True
    )
    (vendor / "app" / "build" / "openskydive-client").write_text("")
    (vendor / "app" / "build" / "FixtureApp.app" / "Contents" / "MacOS" / "FixtureApp").write_text("")
    (vendor / ".venv" / "bin").mkdir(parents=True)
    (vendor / ".venv" / "bin" / "python").write_text("")
    return vendor


def test_main_writes_err_unexpected_for_unhandled_exceptions(vf, tmp_path):
    vendor = _fake_vendor_tree(tmp_path)
    lock = tmp_path / "lock.json"
    lock.write_text("{ not json", encoding="utf-8")
    report_path = tmp_path / "report.json"
    rc = vf.main(
        ["--vendor", str(vendor), "--lock", str(lock), "--json", str(report_path)]
    )
    assert rc == 1
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["error"]["code"] == vf.ERR_UNEXPECTED
    assert "JSONDecodeError" in report["error"]["message"]


def test_main_keeps_specific_code_for_known_failures(vf, tmp_path):
    rc = vf.main(
        ["--vendor", str(tmp_path / "missing"), "--lock", str(tmp_path / "lock.json")]
    )
    assert rc == 1
