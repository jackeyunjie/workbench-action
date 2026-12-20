"""Foreground broker and local operator commands for voice ingress."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .bridge import (
    VoiceBridgeError,
    VoiceBroker,
    VoiceClient,
    default_runtime_dir,
    default_socket_path,
    ensure_private_dir,
)
from .voice_messages import attach_message
from .workflow_router import VoiceWorkflowService


def _pid_file() -> Path:
    return default_runtime_dir() / "broker.pid"


def _log_file() -> Path:
    return default_runtime_dir() / "broker.log"


def cmd_serve(_args: argparse.Namespace) -> int:
    async def run() -> None:
        broker = VoiceBroker()
        await broker.start()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, broker.closed.set)
            except NotImplementedError:
                pass
        print(f"workbench-voice listening: {broker.socket_path}", flush=True)
        await broker.wait_closed()
        await broker.close()

    asyncio.run(run())
    return 0


def _is_our_broker(pid: int) -> bool:
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    command = completed.stdout.strip()
    return (
        "workbench_action.voice.cli" in command
        and "serve" in command
    )


def cmd_status(_args: argparse.Namespace) -> int:
    try:
        info = VoiceClient().status()
    except VoiceBridgeError as exc:
        print(f"status: stopped ({exc.code})")
        return 1
    print(
        f"status: running; service={info.get('service')}; "
        f"version={info.get('version')}; pending={info.get('pending')}"
    )
    return 0


def cmd_listen(args: argparse.Namespace) -> int:
    try:
        draft = VoiceClient().listen(timeout_s=args.timeout)
    except VoiceBridgeError as exc:
        print(f"error: {exc.code}", file=sys.stderr)
        return 1
    if draft is None:
        print("timeout", file=sys.stderr)
        return 124
    print(draft["text"])
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    text = args.text
    if args.stdin:
        text = sys.stdin.read()
    if text is None:
        print("error: pass --text or --stdin", file=sys.stderr)
        return 2
    try:
        result = VoiceClient().publish(text)
    except VoiceBridgeError as exc:
        print(f"error: {exc.code}", file=sys.stderr)
        return 1
    print(f"queued: {result.get('draft_id')}")
    return 0


def cmd_start(_args: argparse.Namespace) -> int:
    try:
        if VoiceClient().status():
            print("already running")
            return 0
    except VoiceBridgeError:
        pass
    ensure_private_dir(default_runtime_dir())
    log = _log_file()
    log.touch(mode=0o600, exist_ok=True)
    log.chmod(0o600)
    with log.open("a", encoding="utf-8") as stream:
        proc = subprocess.Popen(
            [sys.executable, "-m", "workbench_action.voice.cli", "serve"],
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=stream,
            start_new_session=True,
            close_fds=True,
        )
    pid_file = _pid_file()
    pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
    pid_file.chmod(0o600)
    for _ in range(30):
        try:
            info = VoiceClient().status()
            print(f"started: pid={proc.pid}; pending={info.get('pending', 0)}")
            return 0
        except VoiceBridgeError:
            if proc.poll() is not None:
                break
            time.sleep(0.1)
    print("error: broker did not become ready", file=sys.stderr)
    return 1


def cmd_stop(_args: argparse.Namespace) -> int:
    pid_file = _pid_file()
    if not pid_file.is_file():
        print("already stopped")
        return 0
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        print("error: invalid pid file", file=sys.stderr)
        return 1
    if not _is_our_broker(pid):
        print("error: pid does not belong to voice broker; refusing to signal", file=sys.stderr)
        return 1
    os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pid_file.unlink(missing_ok=True)
            print("stopped")
            return 0
        time.sleep(0.1)
    print("error: broker did not stop", file=sys.stderr)
    return 1


def cmd_pending(args: argparse.Namespace) -> int:
    try:
        items = VoiceWorkflowService().list_pending()
    except Exception:  # noqa: BLE001 - fail closed with stable code
        print("error: pending_unavailable", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    if not items:
        print("no pending proposals")
        return 0
    for item in items:
        print(
            f"{item['run_id']}  {item['risk_code']}  {item['workflow_id']}  "
            f"{item['title']}  expires_in={int(item['expires_in_s'])}s  "
            f"grant_required={item['grant_required']}  "
            f"grant_issued={item['grant_issued']}"
        )
    return 0


def cmd_mismatches(args: argparse.Namespace) -> int:
    try:
        items = VoiceWorkflowService().list_mismatches(limit=args.limit)
    except Exception:  # noqa: BLE001 - fail closed with stable code
        print("error: mismatches_unavailable", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    if not items:
        print("no mismatch samples")
        return 0
    for item in items:
        candidates = ",".join(item.get("candidates") or []) or "-"
        print(
            f"{item.get('created_at') or '-'}  {item.get('status')}  "
            f"candidates={candidates}  len={item.get('text_length')}  "
            f"sample={item.get('sample_excerpt') or ''}"
        )
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    try:
        service = VoiceWorkflowService()
        if not args.approved:
            summary = service.describe_pending(args.run_id)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            if summary.get("status") == "error":
                return 1
            print(
                "确认上面这份方案后，请加 --approved 重新运行以签发与 "
                "workflow_key/connector_version/run_id/input_hash 绑定的短期授权。",
                file=sys.stderr,
            )
            return 3
        result = attach_message(service.approve(
            run_id=args.run_id,
            confirm_token=args.confirm_token or "",
            approved=True,
            ttl_s=args.ttl,
        ))
    except Exception:  # noqa: BLE001 - fail closed with stable code
        print("error: approve_unavailable", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") in {"grant_issued", "not_required"}:
        return 0
    if result.get("status") == "awaiting_confirmation":
        return 3
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="workbench-voice")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run broker in foreground")
    serve.set_defaults(func=cmd_serve)
    status = sub.add_parser("status")
    status.set_defaults(func=cmd_status)
    listen = sub.add_parser("listen")
    listen.add_argument("--timeout", type=float, default=60.0)
    listen.set_defaults(func=cmd_listen)
    publish = sub.add_parser("publish")
    publish.add_argument("--text")
    publish.add_argument("--stdin", action="store_true")
    publish.set_defaults(func=cmd_publish)
    start = sub.add_parser("start")
    start.set_defaults(func=cmd_start)
    stop = sub.add_parser("stop")
    stop.set_defaults(func=cmd_stop)
    pending = sub.add_parser("pending", help="list pending voice workflow proposals")
    pending.add_argument("--json", action="store_true")
    pending.set_defaults(func=cmd_pending)
    mismatches = sub.add_parser(
        "mismatches", help="review redacted voice mismatch samples for alias tuning"
    )
    mismatches.add_argument("--limit", type=int, default=20)
    mismatches.add_argument("--json", action="store_true")
    mismatches.set_defaults(func=cmd_mismatches)
    approve = sub.add_parser(
        "approve", help="show a pending proposal or issue its short-lived R2 grant"
    )
    approve.add_argument("--run-id", required=True)
    approve.add_argument("--confirm-token")
    approve.add_argument("--ttl", type=float, default=300.0)
    approve.add_argument("--approved", action="store_true")
    approve.set_defaults(func=cmd_approve)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
