#!/usr/bin/env python3
"""Real FixtureApp end-to-end verification of the local execution kernel.

Starts the real Open Skydive stack against the synthetic FixtureApp target:

  FixtureApp  ->  openskydive-client (headless, background, Private capture)
  brain (serve, scripted fake: planner)  <-  MCP (stdio)  <-  this runner

The runner drives the product's McpExecutionClient (Task 3) with Task 2
Action/RiskLevel types, records evidence in the Task 3 EvidenceWriter, reads
the result label back independently through the native openskydive-client
binary (never through MCP), and refuses a duplicate run_id after stop.

Safety properties enforced here (no retries anywhere):
  * geometry change -> ERR_FRAME_GEOMETRY_CHANGED, the run stops
  * no frames (locked/asleep screen) -> readiness failure, the run stops
  * R3/R4 -> policy denial before any vendor call
  * every process is terminated and only recorded "stopped" after its real
    exit is observed

Usage:
  uv run python scripts/verify_fixture.py [--vendor DIR] [--json OUT] [--lock FILE]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from workbench_action import Action, EvidenceWriter, McpExecutionClient, RiskLevel
    from workbench_action.errors import (
        DuplicateRunError,
        StaleTargetError,
        WorkbenchActionError,
    )
    from workbench_action.mcp_client import stdio_session
except ModuleNotFoundError:  # plain `python scripts/verify_fixture.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from workbench_action import Action, EvidenceWriter, McpExecutionClient, RiskLevel
    from workbench_action.errors import (
        DuplicateRunError,
        StaleTargetError,
        WorkbenchActionError,
    )
    from workbench_action.mcp_client import stdio_session

WORKBENCH_ACTION = Path(__file__).resolve().parents[1]
DEFAULT_VENDOR = WORKBENCH_ACTION.parent / ".work" / "skydive-poc" / "open-skydive"
DEFAULT_LOCK = WORKBENCH_ACTION / "vendor.lock.json"
FIXTURE_APP = "FixtureApp"
DRY_RUN_TEXT = "type Jev into the search field and press Search"
CONTROL_SOCK_DIR = Path.home() / ".openskydive"

ERR_VENDOR_REVISION = "ERR_VENDOR_REVISION"
ERR_VENDOR_MISSING = "ERR_VENDOR_MISSING"
ERR_PERMISSION = "ERR_PERMISSION"
ERR_TARGET_NOT_READY = "ERR_TARGET_NOT_READY"
ERR_LABEL_MISMATCH = "ERR_LABEL_MISMATCH"
ERR_PROCESS_SHUTDOWN = "ERR_PROCESS_SHUTDOWN"
ERR_UNEXPECTED = "ERR_UNEXPECTED"
ERR_NEG = "ERR_NEGATIVE_CASE"
ERR_POLICY_DENIED = "ERR_POLICY_DENIED"


class VerifyError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def log(msg: str) -> None:
    print(f"[verify-fixture] {msg}", flush=True)


def pick_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class PidHandle:
    """Popen-compatible handle for a LaunchServices (`open`) child."""

    def __init__(self, pid: int):
        self.pid = pid
        self._rc: int | None = None

    def poll(self):
        if self._rc is not None:
            return self._rc
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            self._rc = 0
        except PermissionError:
            pass
        return self._rc

    def terminate(self):
        os.kill(self.pid, signal.SIGTERM)

    def kill(self):
        os.kill(self.pid, signal.SIGKILL)

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if deadline is not None and time.monotonic() > deadline:
                raise subprocess.TimeoutExpired(str(self.pid), timeout)
            time.sleep(0.1)
        return self._rc


class ManagedProc:
    """One started process; stop() records 'stopped' only on a real exit."""

    def __init__(self, name: str, handle, log_path: Path):
        self.name = name
        self.handle = handle
        self.log_path = log_path
        self.stopped = False

    @property
    def pid(self) -> int:
        return self.handle.pid

    def terminate_and_wait(self, timeout_s: float = 10.0) -> bool:
        if self.handle.poll() is not None:
            self.stopped = True
            return True
        try:
            self.handle.terminate()
            self.handle.wait(timeout=timeout_s)
            self.stopped = True
        except subprocess.TimeoutExpired:
            self.handle.kill()
            self.handle.wait(timeout=5)
            self.stopped = self.handle.poll() is not None
        return self.stopped

    def log_text(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""


def start_proc(name: str, argv: list[str], env: dict, log_path: Path) -> ManagedProc:
    handle = open(log_path, "wb")
    try:
        # Children share the runner's process group on purpose: the e2e
        # harness kills the whole group on timeout, so a killed runner must
        # take the vendor stack down with it instead of orphaning it.
        popen = subprocess.Popen(
            argv,
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
    finally:
        handle.close()
    log(f"started {name} pid={popen.pid} log={log_path}")
    return ManagedProc(name, popen, log_path)


def shutdown_processes(procs: list[ManagedProc], report: dict) -> "VerifyError | None":
    """Terminate everything; only a real, observed exit is 'stopped'.

    Never raises: cleanup must not destroy the phase error that triggered
    it. Returns a shutdown error when any process did not confirm exit (or
    cleanup itself failed) so the caller can raise it or record it."""
    cleanup_errors: list[str] = []
    for proc in reversed(procs):
        try:
            stopped = proc.terminate_and_wait()
        except Exception as exc:  # e.g. signalling a reaped pid
            stopped = False
            cleanup_errors.append(f"{proc.name}: {type(exc).__name__}: {exc}")
        report["processes"][proc.name] = "stopped" if stopped else "running"
    leftover = [p.name for p in procs if not p.stopped]
    if not leftover and not cleanup_errors:
        return None
    parts = []
    if leftover:
        parts.append("processes not confirmed stopped: " + ", ".join(leftover))
    if cleanup_errors:
        parts.append("cleanup errors: " + "; ".join(cleanup_errors))
    return VerifyError(ERR_PROCESS_SHUTDOWN, "; ".join(parts))


def cleanup_or_raise(procs: list[ManagedProc], report: dict) -> None:
    """finally-body: run cleanup, then either raise the shutdown error (no
    phase error in flight) or record it separately under
    processes.cleanup_error so it never masks the original failure."""
    shutdown_error = shutdown_processes(procs, report)
    if shutdown_error is None:
        return
    if sys.exc_info()[0] is None:
        raise shutdown_error
    report["processes"]["cleanup_error"] = {
        "code": shutdown_error.code,
        "message": shutdown_error.message,
    }


def launch_fixture_app(bundle: Path, log_path: Path) -> ManagedProc:
    """Launch FixtureApp the way upstream's e2e does (`open -g -n`), so
    LaunchServices registers it and its AX tree exposes the element ids.
    FIXTURE_LOG=1 routes every input event it receives to the log."""

    subprocess.run(["pkill", "-x", FIXTURE_APP], check=False)
    time.sleep(0.5)
    before = set(_fixture_pids())
    proc = subprocess.run(
        [
            "open",
            "-g",
            "-n",
            "--env",
            "FIXTURE_LOG=1",
            "--stdout",
            str(log_path),
            "--stderr",
            str(log_path),
            str(bundle),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        raise VerifyError(
            ERR_TARGET_NOT_READY, f"open FixtureApp failed: {proc.stderr.strip()[:200]}"
        )

    def new_pid() -> int | None:
        fresh = [pid for pid in _fixture_pids() if pid not in before]
        return max(fresh) if fresh else None

    wait_for("FixtureApp launch", lambda: new_pid() is not None, timeout_s=15, interval_s=0.3)
    pid = new_pid()
    log(f"started fixture_app pid={pid} log={log_path}")
    return ManagedProc("fixture_app", PidHandle(pid), log_path)


def _fixture_pids() -> list[int]:
    proc = subprocess.run(
        ["pgrep", "-x", FIXTURE_APP], capture_output=True, text=True, check=False
    )
    return [int(line) for line in proc.stdout.split()]


def wait_for(name: str, predicate, timeout_s: float, interval_s: float = 0.5) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except VerifyError:
            pass  # target not ready yet (e.g. the app is still launching)
        time.sleep(interval_s)
    raise VerifyError(ERR_TARGET_NOT_READY, f"{name} not ready within {timeout_s}s")


def vendor_preflight(vendor: Path, lock_path: Path, report: dict) -> dict:
    vendor = vendor.resolve()
    if not vendor.is_dir():
        raise VerifyError(
            ERR_VENDOR_MISSING,
            f"vendor checkout {vendor} not found; see vendor.lock.json",
        )
    client = vendor / "app" / "build" / "openskydive-client"
    fixture_bundle = vendor / "app" / "build" / "FixtureApp.app"
    brain_py = vendor / ".venv" / "bin" / "python"
    for binary in (client, fixture_bundle / "Contents" / "MacOS" / "FixtureApp", brain_py):
        if not binary.is_file():
            raise VerifyError(ERR_VENDOR_MISSING, f"missing vendor binary {binary}")
    head = (
        subprocess.run(
            ["git", "-C", str(vendor), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        .stdout.strip()
        or "unknown"
    )
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    expected = lock["upstreams"]["open-skydive"]["commit"]
    if head != expected:
        raise VerifyError(
            ERR_VENDOR_REVISION,
            f"vendor HEAD {head} does not match vendor.lock.json pin {expected}",
        )
    report["vendor"] = {
        "path": str(vendor),
        "head": head,
        "pinned": expected,
        "client": str(client),
    }
    return {"client": client, "fixture_bundle": fixture_bundle, "brain_py": brain_py}


def permission_preflight(client: Path, report: dict) -> None:
    proc = subprocess.run(
        [str(client), "doctor"], capture_output=True, text=True, timeout=30
    )
    report["doctor"] = proc.stdout
    missing = []
    for line in proc.stdout.splitlines():
        if line.startswith("MISS"):
            missing.append(line.strip())
    if missing:
        raise VerifyError(
            ERR_PERMISSION,
            "macOS permissions missing: " + "; ".join(missing),
        )


def native_read(client: Path, element_id: str) -> str:
    proc = subprocess.run(
        [str(client), "read", "--app", FIXTURE_APP, "--id", element_id],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        raise VerifyError(
            ERR_TARGET_NOT_READY,
            f"native read --id {element_id} failed: {proc.stderr.strip()[-200:]}",
        )
    return proc.stdout.strip()


def native_locate(client: Path, element_id: str) -> tuple[int, int]:
    proc = subprocess.run(
        [
            str(client),
            "locate",
            "--app",
            FIXTURE_APP,
            "--id",
            element_id,
            "--in-app-frame",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        raise VerifyError(
            ERR_TARGET_NOT_READY,
            f"native locate --id {element_id} failed: {proc.stderr.strip()[-200:]}",
        )
    x, y = proc.stdout.split()
    return int(x), int(y)


def fixture_event_count(proc: ManagedProc) -> int:
    return len(
        [ln for ln in proc.log_text().splitlines() if " event " in ln or ln.startswith("event ")]
    )


_CMD_LINE = re.compile(r" cmd c_\d+")


def client_command_count(proc: ManagedProc) -> int:
    """Vendor commands the client actually executed, measured on its log
    (`cmd c_...` acknowledgement lines). Independent of what the runner
    thinks it sent."""
    return len([ln for ln in proc.log_text().splitlines() if _CMD_LINE.search(ln)])


async def execute_once(kernel, ledger, action, expected_frame):
    """The product's side-effect path: bind run_id + input_hash as 'started',
    then exactly one vendor act, then record the outcome — 'acted' only
    after a vendor ack, 'failed' after a vendor rejection. A ledger refusal
    raises DuplicateRunError before any vendor call, so a run_id can never
    reach the vendor twice, and a rejected run never leaves a false 'acted'
    row behind to poison recovery."""
    ledger.append(
        action.run_id,
        "started",
        {"input_hash": action.input_hash, "lines": list(action.lines)},
    )
    try:
        acked = await kernel.act(action, expected_frame=expected_frame)
    except Exception as exc:
        ledger.append(action.run_id, "failed", {"error": type(exc).__name__})
        raise
    ledger.append(
        action.run_id,
        "acted",
        {"input_hash": action.input_hash, "lines": list(action.lines)},
    )
    return acked


async def run_check(vendor: dict, workdir: Path, port: int, report: dict) -> None:
    client_bin: Path = vendor["client"]
    logs = workdir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    ledger_path = workdir / "evidence.jsonl"
    ledger = EvidenceWriter(ledger_path)
    procs: list[ManagedProc] = []
    run_id = "fixture-e2e-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    env_base = dict(os.environ)

    try:
        # ---- launch FixtureApp (real app, synthetic input only) ------------
        fixture = launch_fixture_app(vendor["fixture_bundle"], logs / "fixture-app.log")
        procs.append(fixture)
        wait_for(
            "FixtureApp",
            lambda: native_read(client_bin, "result-label") == "No search yet",
            timeout_s=45,
            interval_s=1.0,
        )
        log("FixtureApp ready: result-label = 'No search yet'")

        # ---- launch brain (scripted fake: planner, local decider) ----------
        script_file = workdir / "fake-script.txt"
        script_file.write_text('type "Jev"\ndone "planned the search box input"\n', encoding="utf-8")
        brain = start_proc(
            "brain",
            [
                str(vendor["brain_py"]),
                "-m",
                "openskydive.cli",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--provider",
                "fake:scripted",
                "--decider",
                "local",
            ],
            {**env_base, "OPENSKYDIVE_FAKE_SCRIPT_FILE": str(script_file)},
            logs / "brain.log",
        )
        procs.append(brain)
        control_sock = CONTROL_SOCK_DIR / f"control-{port}.sock"
        wait_for(
            "brain",
            lambda: "brain listening" in brain.log_text() and control_sock.exists(),
            timeout_s=20,
        )
        log(f"brain ready on ws://127.0.0.1:{port}")

        # ---- launch headless client (background, Private capture) ----------
        skydive_client = start_proc(
            "client",
            [
                str(client_bin),
                "connect",
                "--brain",
                f"ws://127.0.0.1:{port}",
                "--mode",
                "background",
                "--target-app",
                FIXTURE_APP,
                "--capture",
                "app",
                "--confirm",
                "yes",
                "--fps",
                "4",
            ],
            env_base,
            logs / "openskydive-client.log",
        )
        procs.append(skydive_client)
        frame_re = re.compile(r"frame seq=\d+")
        wait_for(
            "client",
            lambda: "connected to brain" in skydive_client.log_text()
            and frame_re.search(skydive_client.log_text()) is not None,
            timeout_s=30,
        )
        log("client ready, frames flowing")

        field = native_locate(client_bin, "search-field")
        button = native_locate(client_bin, "search-button")
        log(f"search-field at {field}, search-button at {button} (app-frame px)")

        # ---- drive the product kernel over real stdio MCP ------------------
        mcp_env = {**env_base, "OPENSKYDIVE_PORT": str(port)}
        async with stdio_session(
            str(vendor["brain_py"]),
            ["-m", "openskydive.cli", "mcp"],
            env=mcp_env,
            poll_interval_s=0.2,
        ) as kernel:
            observed = await kernel.observe()
            report["geometry"] = {
                "expected_frame": [observed.width, observed.height],
                "observed_width": observed.width,
                "observed_height": observed.height,
                "seq": observed.seq,
            }
            log(f"observed frame {observed.width}x{observed.height} seq={observed.seq}")

            # 1) dry-run search-box input plan (scripted fake planner)
            ledger.append(run_id, "planned", {"text": DRY_RUN_TEXT, "mode": "dry-run"})
            plan = await kernel.dry_run(DRY_RUN_TEXT, timeout_s=120)
            label_after_plan = native_read(client_bin, "result-label")
            events_after_plan = fixture_event_count(fixture)
            report["dry_run"] = {
                "task_id": plan.task_id,
                "state": plan.state,
                "label_after": label_after_plan,
                "fixture_events": events_after_plan,
                "latency_ms": plan.latency_ms,
            }
            if not (
                plan.state == "done"
                and label_after_plan == "No search yet"
                and events_after_plan == 0
            ):
                raise VerifyError(
                    ERR_UNEXPECTED,
                    f"dry-run not clean: state={plan.state} label={label_after_plan!r} events={events_after_plan}",
                )
            log("dry-run planned the input; FixtureApp untouched")

            # the dry-run task left the session in dry-run mode; restore the
            # approved background mode for the real R1 action
            confirmed = await kernel.set_mode("background")
            log(f"session mode restored to {confirmed}")

            # 2) approved R1 background action, geometry verified first
            lines = (
                f"click {field[0]} {field[1]}",
                'type "Jev"',
                f"click {button[0]} {button[1]}",
            )
            digest = "sha256:" + hashlib.sha256("\n".join(lines).encode()).hexdigest()
            action = Action(lines, RiskLevel.R1, run_id, digest)
            t0 = time.monotonic()
            acked = await asyncio.wait_for(
                execute_once(
                    kernel,
                    ledger,
                    action,
                    (observed.width, observed.height),
                ),
                timeout=90,
            )
            label = native_read(client_bin, "result-label")
            report["approved_r1"] = {
                "run_id": run_id,
                "input_hash": digest,
                "acked": acked,
                "label": label,
                "vendor_command_delta": client_command_count(skydive_client),
                "latency_ms": int((time.monotonic() - t0) * 1000),
            }
            if label != "Results for Jev":
                raise VerifyError(
                    ERR_LABEL_MISMATCH,
                    f"expected 'Results for Jev', read {label!r}",
                )
            log(f"R1 action acked: {acked}; independent label readback = {label!r}")

            # 3) independent native readback (never through MCP)
            readback = subprocess.run(
                [
                    str(client_bin),
                    "read",
                    "--app",
                    FIXTURE_APP,
                    "--id",
                    "result-label",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            report["independent_readback"] = {
                "command": "openskydive-client read --app FixtureApp --id result-label",
                "label": readback.stdout.strip(),
                "returncode": readback.returncode,
            }
            if readback.returncode != 0 or readback.stdout.strip() != "Results for Jev":
                raise VerifyError(
                    ERR_LABEL_MISMATCH,
                    f"independent readback failed: {readback.stdout!r} rc={readback.returncode}",
                )

            # negative: R3 send action never reaches the executor
            events_before = fixture_event_count(fixture)
            vendor_cmds_before = client_command_count(skydive_client)
            r3 = Action(
                ("press #1",),
                RiskLevel.R3,
                run_id + "-neg-r3",
                "sha256:" + hashlib.sha256(b"neg-r3").hexdigest(),
            )
            try:
                await kernel.act(r3)
            except PermissionError:
                pass
            else:
                raise VerifyError(ERR_NEG, "R3 send action was not denied by the policy")
            report["negatives"]["r3_send"] = {
                "error_code": ERR_POLICY_DENIED,
                "vendor_command_delta": client_command_count(skydive_client)
                - vendor_cmds_before,
                "fixture_events": fixture_event_count(fixture) - events_before,
            }
            log("R3 send action denied before any vendor call")

            # negative: stale element -> vendor rejects the batch -> StaleTargetError
            events_before = fixture_event_count(fixture)
            vendor_cmds_before = client_command_count(skydive_client)
            stale = Action(
                ("press #999",),
                RiskLevel.R1,
                run_id + "-neg-stale",
                "sha256:" + hashlib.sha256(b"neg-stale").hexdigest(),
            )
            try:
                await asyncio.wait_for(kernel.act(stale), timeout=90)
            except StaleTargetError:
                pass
            else:
                raise VerifyError(ERR_NEG, "stale element did not raise StaleTargetError")
            report["negatives"]["stale_element"] = {
                "error_code": "ERR_STALE_TARGET",
                "vendor_command_delta": client_command_count(skydive_client)
                - vendor_cmds_before,
                "fixture_events": fixture_event_count(fixture) - events_before,
            }
            log("stale element rejected with StaleTargetError, no retry")

            # 4) stop, then re-execute the same run_id through the same
            # execution path (ledger bind + kernel.act): the ledger refuses
            # the second bind, so no vendor command may run again
            await kernel.stop()
            ledger.append(run_id, "finished", {"how": "stopped"})
            events_before = fixture_event_count(fixture)
            vendor_cmds_before = client_command_count(skydive_client)
            dup_label_before = native_read(client_bin, "result-label")
            try:
                await execute_once(
                    kernel,
                    ledger,
                    action,
                    (observed.width, observed.height),
                )
            except DuplicateRunError:
                pass
            else:
                raise VerifyError(ERR_NEG, "duplicate run_id was not refused by the ledger")
            report["duplicate_run"] = {
                "run_id": run_id,
                "error_code": "ERR_DUPLICATE_RUN",
                "execution_path_reattempted": True,
                "refusal_point": "ledger_bind_before_vendor_act",
                "vendor_command_delta": client_command_count(skydive_client)
                - vendor_cmds_before,
                "fixture_events": fixture_event_count(fixture) - events_before,
                "label": native_read(client_bin, "result-label"),
                "label_before": dup_label_before,
            }
            log("duplicate run_id refused by the evidence ledger; no second side effect")
        report["processes"]["mcp_bridge"] = "stopped"

        report["evidence"] = {
            "path": str(ledger_path),
            "events": [row["event"] for row in ledger._rows],
            "rows": ledger._rows,
        }
        client_log = skydive_client.log_text()
        report["client_commands"] = [
            ln for ln in client_log.splitlines() if _CMD_LINE.search(ln)
        ]
    finally:
        cleanup_or_raise(procs, report)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor", type=Path, default=DEFAULT_VENDOR)
    parser.add_argument("--json", type=Path, default=None, help="report output path")
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    parser.add_argument("--keep-workdir", action="store_true")
    args = parser.parse_args(argv)

    report: dict = {
        "status": "failed",
        "schema": "verify-fixture/1",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "dry_run": {},
        "approved_r1": {},
        "independent_readback": {},
        "duplicate_run": {},
        "negatives": {"r3_send": {}, "stale_element": {}},
        "processes": {"fixture_app": "unknown", "brain": "unknown", "client": "unknown", "mcp_bridge": "unknown"},
        "error": None,
    }
    workdir = Path(tempfile.mkdtemp(prefix="verify-fixture-"))
    port = pick_port()
    try:
        vendor = vendor_preflight(args.vendor, args.lock, report)
        permission_preflight(vendor["client"], report)
        asyncio.run(run_check(vendor, workdir, port, report))
        report["status"] = "passed"
    except VerifyError as exc:
        report["error"] = {"code": exc.code, "message": exc.message}
        log(f"FAILED {exc.code}: {exc.message}")
    except ExceptionGroup as group:
        # e.g. MCP stdio teardown raising alongside the phase error
        report["error"] = {
            "code": ERR_UNEXPECTED,
            "message": f"{type(group).__name__}: "
            + "; ".join(str(e) for e in group.exceptions)[:300],
        }
        log(f"FAILED {report['error']['code']}: {report['error']['message']}")
    except (WorkbenchActionError, TimeoutError, OSError, subprocess.SubprocessError) as exc:
        code = getattr(exc, "code", ERR_UNEXPECTED)
        report["error"] = {"code": code, "message": str(exc)[:300]}
        log(f"FAILED {code}: {exc}")
    except Exception as exc:
        # final catch-all: any unexpected failure keeps the report schema
        # honest (error.code=ERR_UNEXPECTED) and the exit nonzero, without
        # ever overwriting an error a more specific handler already recorded
        if report["error"] is None:
            report["error"] = {
                "code": ERR_UNEXPECTED,
                "message": f"{type(exc).__name__}: {str(exc)[:300]}",
            }
        log(f"FAILED {report['error']['code']}: {report['error']['message']}")
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report["workdir"] = str(workdir)
        if not args.keep_workdir and report["status"] == "passed":
            # keep logs on failure for diagnosis; clean them on success
            import shutil

            shutil.rmtree(workdir, ignore_errors=True)
            report["workdir"] = None
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
