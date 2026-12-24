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
from typing import Any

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
        result = VoiceClient().publish(text, bundle_id=getattr(args, "bundle_id", None))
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


def _daemon_pid_file() -> Path:
    return default_runtime_dir() / "daemon.pid"


def _daemon_log_file() -> Path:
    return default_runtime_dir() / "daemon.log"


def _is_our_daemon(pid: int) -> bool:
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
        and "daemon" in command
        and "--foreground" in command
    )


def _print_card_summary_to(proposal: dict, stream) -> None:
    def emit(line: str) -> None:
        print(line, file=stream)

    card = proposal.get("confirmation") or {}
    if card:
        emit(f"① {card.get('title')}")
        emit(f"② 动作与参数：{card.get('action')}")
        emit(f"③ 风险：{card.get('risk')}")
        for item in card.get("what_to_confirm") or []:
            emit(f"④ - {item}")
        emit(f"⑤ {card.get('question')}")
    for warning in proposal.get("param_warnings") or []:
        emit(f"参数提示：{warning}")
    emit(f"run_id={proposal.get('run_id')} input_hash={proposal.get('input_hash')}")


def _print_card_summary(proposal: dict) -> None:
    _print_card_summary_to(proposal, sys.stdout)


def cmd_prepare(args: argparse.Namespace) -> int:
    text = args.text
    if args.stdin:
        text = sys.stdin.read()
    service = VoiceWorkflowService()
    result = attach_message(service.prepare(text or "", workflow_id=args.workflow))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") in ("needs_confirmation", "manual_takeover") else 1
    _print_card_summary(result)
    if result.get("status") != "needs_confirmation":
        print(f"结果：{result.get('status')} {result.get('message') or ''}")
    return 0 if result.get("status") == "needs_confirmation" else 1


def cmd_run(args: argparse.Namespace) -> int:
    from .local_runner import run_text_command

    text = args.text
    if args.stdin:
        text = sys.stdin.read()
    service = VoiceWorkflowService()

    def confirm(proposal: dict) -> bool:
        _print_card_summary_to(proposal, sys.stderr if args.json else sys.stdout)
        if args.yes:
            return True
        if not sys.stdin.isatty():
            return False
        try:
            answer = input("确认执行上述方案？[y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return answer in ("y", "yes", "是", "确认")

    result = run_text_command(
        text or "",
        workflow_id=args.workflow,
        service=service,
        confirm_fn=confirm,
        interactive=False,
    )
    if result.get("status") == "awaiting_confirmation" and not args.json:
        proposal = result.get("proposal") or {}
        if proposal.get("confirmation"):
            _print_card_summary(proposal)
        print("未确认，未执行。人类操作者可加 --yes 或在交互终端输入 y 明确确认。")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "completed" else 1


def _print_plan_summary(plan: dict, stream=None) -> None:
    out = stream or sys.stdout
    card = plan.get("confirmation") or {}
    if card:
        print(f"① {card.get('title')}", file=out)
        for line in str(card.get("action") or "").splitlines():
            print(f"  {line}", file=out)
        print(f"③ {card.get('risk')}", file=out)
        for item in card.get("what_to_confirm") or []:
            print(f"④ - {item}", file=out)
        print(f"⑤ {card.get('question')}", file=out)
    for w in plan.get("param_warnings") or []:
        print(f"参数提示：{w}", file=out)


def cmd_plan_prepare(args: argparse.Namespace) -> int:
    from .plan import VoicePlanService

    text = sys.stdin.read() if args.stdin else (args.text or "")
    wf_ids = [w.strip() for w in args.workflows.split(",") if w.strip()] if args.workflows else None
    plans = VoicePlanService(VoiceWorkflowService())
    result = attach_message(plans.prepare_plan(text, workflow_ids=wf_ids))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_plan_summary(result)
        print(json.dumps({k: result.get(k) for k in ("status", "plan_id", "plan_hash", "confirm_token", "step_count", "message") if k in result}, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "needs_confirmation" else 1


def cmd_plan_approve(args: argparse.Namespace) -> int:
    from .plan import VoicePlanService

    plans = VoicePlanService(VoiceWorkflowService())
    if not args.approved:
        print("确认多步方案所有步骤与参数后，加 --approved 并带 --plan-id/--confirm-token 再运行以确认整份计划。")
        return 3
    result = attach_message(plans.approve_plan(
        plan_id=args.plan_id, confirm_token=args.confirm_token, approved=True, ttl_s=args.ttl,
    ))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "plan_approved" else (3 if result.get("status") == "awaiting_confirmation" else 1)


def cmd_plan_execute(args: argparse.Namespace) -> int:
    from .plan import VoicePlanService

    plans = VoicePlanService(VoiceWorkflowService())
    result = attach_message(plans.execute_plan(
        plan_id=args.plan_id, confirm_token=args.confirm_token, confirmed=args.confirmed,
    ))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "completed" else (3 if result.get("status") in ("awaiting_grant", "awaiting_confirmation") else 1)


def cmd_run_plan(args: argparse.Namespace) -> int:
    from .local_runner import run_plan_command

    text = sys.stdin.read() if args.stdin else (args.text or "")
    wf_ids = [w.strip() for w in args.workflows.split(",") if w.strip()] if args.workflows else None

    def confirm(plan: dict) -> bool:
        _print_plan_summary_to(plan, sys.stderr if args.json else sys.stdout)
        if args.yes:
            return True
        if not sys.stdin.isatty():
            return False
        try:
            answer = input("确认按上述顺序连续执行全部步骤？[y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return answer in ("y", "yes", "是", "确认")

    result = run_plan_command(
        text,
        workflow_ids=wf_ids,
        confirm_fn=confirm,
        confirmed=False,
        interactive=False,
    )
    if result.get("status") == "awaiting_confirmation":
        print("未确认，未执行任何步骤。人类操作者可加 --yes 或在交互终端输入 y 明确确认。", file=sys.stderr if args.json else sys.stdout)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") == "completed":
        return 0
    return 3 if result.get("status") in ("awaiting_confirmation", "awaiting_grant") else 1


def _print_plan_summary_to(plan: dict, stream) -> None:
    card = plan.get("confirmation") or {}
    if card:
        print(f"① {card.get('title')}", file=stream)
        for line in str(card.get("action") or "").splitlines():
            print(f"  {line}", file=stream)
        print(f"③ {card.get('risk')}", file=stream)
        for item in card.get("what_to_confirm") or []:
            print(f"④ - {item}", file=stream)
        print(f"⑤ {card.get('question')}", file=stream)
    for w in plan.get("param_warnings") or []:
        print(f"参数提示：{w}", file=stream)


def cmd_plan_status(args: argparse.Namespace) -> int:
    from .plan import VoicePlanService

    plans = VoicePlanService(VoiceWorkflowService())
    result = plans.get_plan_status(args.plan_id or None, limit=args.limit)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if result.get("status") == "error":
            print(f"查询失败：{result.get('code')}")
        elif args.plan_id:
            cur = result.get("current_step_index")
            cur_s = f"第 {int(cur) + 1} 步" if isinstance(cur, int) else "-"
            print(f"计划 {result.get('plan_id')}：状态={result.get('status')}，当前={cur_s}，已完成={result.get('completed_count')}/{result.get('step_count')}")
            for p in result.get("progress") or []:
                d = f"（耗时 {p['duration_s']}s）" if p.get("duration_s") is not None else ""
                print(f"  - 第 {int(p['index']) + 1} 步 [{p['workflow_id']}] {p['title']}：{p['state']}{d}")
        else:
            for item in result.get("plans") or []:
                print(f"{item['plan_id']}  状态={item['status']}  完成 {item.get('completed_count')}/{item.get('step_count')}")
    if result.get("status") == "error":
        return 1
    if not args.plan_id:
        return 0
    return 0


def cmd_clean_preview(args: argparse.Namespace) -> int:
    from .transcript_postprocess import clean_transcript

    text = sys.stdin.read() if args.stdin else (args.text or "")
    result = clean_transcript(text, mode=args.mode or None)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_scene(args: argparse.Namespace) -> int:
    from .modes import apply_scene

    text = sys.stdin.read() if args.stdin else (args.text or "")
    if not text.strip():
        print("error: pass text or --stdin", file=sys.stderr)
        return 2
    result = apply_scene(
        text,
        mode=args.mode or "auto",
        bundle_id=args.app,
        config_path=args.config,
        hotwords_path=args.hotwords,
        llm=bool(args.llm),
        llm_url=args.llm_url,
        llm_model=args.llm_model,
        timeout_s=float(args.timeout),
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result["text"])
    return 0


def cmd_ui_precheck(args: argparse.Namespace) -> int:
    from ..ui_guard import HumanActivityMonitor, UIActionGuard

    guard = UIActionGuard()
    texts = ([args.text] if args.text else []) + list(args.label or [])
    verdict = guard.check_labels((), texts, workflow_grant=bool(args.grant))
    out: dict[str, Any] = {
        "allowed": verdict.allowed,
        "code": verdict.code,
        "payment_trade_hits": list(verdict.payment_hits),
        "risky_hits": list(verdict.risky_hits),
    }
    if args.human_check:
        out["human_idle_s"] = HumanActivityMonitor().idle_seconds()
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("ALLOW" if verdict.allowed else f"BLOCK ({verdict.code})", end="")
        if args.human_check:
            print(f" · 物理键鼠空闲 {out.get('human_idle_s')}s", end="")
        print()
    return 0


def cmd_plan_cancel(args: argparse.Namespace) -> int:
    from .plan import VoicePlanService

    plans = VoicePlanService(VoiceWorkflowService())
    result = plans.cancel_plan(args.plan_id)
    print(json.dumps(attach_message(result), ensure_ascii=False, indent=2))
    return 1 if result.get("status") == "error" else 0


def cmd_video_status(args: argparse.Namespace) -> int:
    from .local_runner import run_text_command

    service = VoiceWorkflowService()
    result = run_text_command(
        "本地视频引擎体检",
        workflow_id="V01",
        confirmed=True,
        service=service,
        interactive=False,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "completed" else 1


def cmd_daemon(args: argparse.Namespace) -> int:
    pid_file = _daemon_pid_file()
    if args.daemon_action == "start":
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text("utf-8").strip())
            except ValueError:
                pid = 0
            if pid and _is_our_daemon(pid):
                print(f"daemon already running: pid={pid}")
                return 0
            pid_file.unlink(missing_ok=True)
        ensure_private_dir(default_runtime_dir())
        log = _daemon_log_file()
        log.touch(mode=0o600, exist_ok=True)
        log.chmod(0o600)
        with log.open("a", encoding="utf-8") as stream:
            proc = subprocess.Popen(
                [sys.executable, "-m", "workbench_action.voice.cli", "daemon", "foreground"],
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=stream,
                start_new_session=True,
                close_fds=True,
            )
        pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
        pid_file.chmod(0o600)
        time.sleep(0.5)
        if proc.poll() is not None:
            print("error: daemon exited immediately; see daemon.log", file=sys.stderr)
            return 1
        print(f"started daemon: pid={proc.pid}（确认弹窗为 macOS 原生对话框，默认按钮为取消）")
        return 0

    if args.daemon_action == "stop":
        if not pid_file.is_file():
            print("daemon already stopped")
            return 0
        try:
            pid = int(pid_file.read_text("utf-8").strip())
        except (OSError, ValueError):
            print("error: invalid daemon pid file", file=sys.stderr)
            return 1
        if not _is_our_daemon(pid):
            print("error: pid does not belong to voice daemon; refusing to signal", file=sys.stderr)
            return 1
        os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pid_file.unlink(missing_ok=True)
                print("daemon stopped")
                return 0
            time.sleep(0.1)
        print("error: daemon did not stop", file=sys.stderr)
        return 1

    if args.daemon_action == "status":
        if not pid_file.is_file():
            print("daemon: stopped")
            return 1
        try:
            pid = int(pid_file.read_text("utf-8").strip())
        except ValueError:
            print("daemon: invalid pid file")
            return 1
        if _is_our_daemon(pid):
            print(f"daemon: running pid={pid}")
            return 0
        print("daemon: stale pid file")
        return 1

    # foreground
    from .local_runner import VoiceCommandDaemon

    daemon = VoiceCommandDaemon(
        async_execute=not args.sync,
        reveal_fn=(lambda _p: None) if args.no_reveal else None,
    )
    print("workbench-voice daemon listening（单草稿单消费者；请勿同时运行 /workbench-action-voice:listen）", flush=True)
    daemon.run_forever(max_drafts=1 if args.once else None)
    return 0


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
    publish.add_argument("--bundle-id", default=None)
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

    prepare = sub.add_parser("prepare", help="match text to a workflow and print the confirmation card (read-only)")
    prepare.add_argument("text", nargs="?")
    prepare.add_argument("--stdin", action="store_true")
    prepare.add_argument("--workflow", help="explicit workflow id (e.g. V02), skips fuzzy matching")
    prepare.add_argument("--json", action="store_true")
    prepare.set_defaults(func=cmd_prepare)

    run = sub.add_parser("run", help="prepare + confirm + R2 grant + execute + readback locally (no Kimi Code needed)")
    run.add_argument("text", nargs="?")
    run.add_argument("--stdin", action="store_true")
    run.add_argument("--workflow", help="explicit workflow id (e.g. V02), skips fuzzy matching")
    run.add_argument("--yes", action="store_true", help="operator explicitly confirms the action typed on this command line")
    run.add_argument("--json", action="store_true", help="stdout only JSON; confirmation card goes to stderr")
    run.set_defaults(func=cmd_run)

    rp = sub.add_parser("run-plan", help="prepare + one confirmation + sequential fail-stop execution of a 2-6 step plan")
    rp.add_argument("text", nargs="?")
    rp.add_argument("--stdin", action="store_true")
    rp.add_argument("--workflows", default="", help="comma-separated explicit workflow ids, e.g. V03,V04")
    rp.add_argument("--yes", action="store_true", help="operator explicitly confirms the plan typed on this command line")
    rp.add_argument("--json", action="store_true", help="stdout only JSON; confirmation card goes to stderr")
    rp.set_defaults(func=cmd_run_plan)

    video_status = sub.add_parser("video-status", help="run V01 local video engine health check (R1, read-only)")
    video_status.set_defaults(func=cmd_video_status)

    pp = sub.add_parser("plan-prepare", help="prepare a 2-6 step voice plan (read-only, R3/R4 excluded)")
    pp.add_argument("text", nargs="?")
    pp.add_argument("--stdin", action="store_true")
    pp.add_argument("--workflows", default="", help="comma-separated explicit workflow ids matching clause count, e.g. V03,V04")
    pp.add_argument("--json", action="store_true")
    pp.set_defaults(func=cmd_plan_prepare)

    pa = sub.add_parser("plan-approve", help="confirm an approved multi-step plan after human review")
    pa.add_argument("--plan-id", required=True)
    pa.add_argument("--confirm-token", default="")
    pa.add_argument("--ttl", type=float, default=900.0)
    pa.add_argument("--approved", action="store_true")
    pa.set_defaults(func=cmd_plan_approve)

    pe = sub.add_parser("plan-execute", help="execute an approved plan sequentially (fail-stop, once only)")
    pe.add_argument("--plan-id", required=True)
    pe.add_argument("--confirm-token", required=True)
    pe.add_argument("--confirmed", action="store_true")
    pe.set_defaults(func=cmd_plan_execute)

    ps = sub.add_parser("plan-status", help="read-only plan progress query (never prints confirm tokens)")
    ps.add_argument("--plan-id", default="")
    ps.add_argument("--limit", type=int, default=10)
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(func=cmd_plan_status)

    pc = sub.add_parser("plan-cancel", help="cancel a plan now (before start) or stop it safely between steps")
    pc.add_argument("--plan-id", required=True)
    pc.set_defaults(func=cmd_plan_cancel)

    cp = sub.add_parser("clean-preview", help="preview transcript post-processing (correction/fillers/case) read-only")
    cp.add_argument("text", nargs="?")
    cp.add_argument("--stdin", action="store_true")
    cp.add_argument("--mode", default="auto")
    cp.add_argument("--json", action="store_true")
    cp.set_defaults(func=cmd_clean_preview)

    sc = sub.add_parser("scene", help="apply safe scene Modes (message/code/email/prompt) and optional loopback-only LLM polish")
    sc.add_argument("text", nargs="?")
    sc.add_argument("--stdin", action="store_true")
    sc.add_argument("--mode", default="auto")
    sc.add_argument("--app", default=None, help="frontmost app bundle id for auto scene routing")
    sc.add_argument("--config", default=None, help="modes.json path (default ~/.config/workbench-voice/modes.json)")
    sc.add_argument("--hotwords", default=None)
    sc.add_argument("--llm", action="store_true", help="opt-in local loopback LLM polish with anti-drift guard")
    sc.add_argument("--llm-url", default=None)
    sc.add_argument("--llm-model", default=None)
    sc.add_argument("--timeout", type=float, default=8.0)
    sc.add_argument("--json", action="store_true")
    sc.set_defaults(func=cmd_scene)

    up = sub.add_parser("ui-precheck", help="read-only UI label risk precheck and physical HID idle check")
    up.add_argument("--text", default="")
    up.add_argument("--label", action="append", default=[])
    up.add_argument("--grant", action="store_true")
    up.add_argument("--human-check", action="store_true")
    up.add_argument("--json", action="store_true")
    up.set_defaults(func=cmd_ui_precheck)

    daemon = sub.add_parser("daemon", help="local voice-bridge consumer with macOS native confirmation dialog")
    daemon.add_argument("daemon_action", choices=["start", "stop", "status", "foreground"])
    daemon.add_argument("--once", action="store_true", help="foreground mode: exit after processing one draft")
    daemon.add_argument("--sync", action="store_true", help="foreground: block listening while each job runs")
    daemon.add_argument("--no-reveal", action="store_true", help="do not reveal finished artifacts in Finder")
    daemon.set_defaults(func=cmd_daemon)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
