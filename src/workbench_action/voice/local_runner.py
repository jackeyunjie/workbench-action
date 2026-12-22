"""Local text command runner and voice-bridge command daemon.

Both paths share VoiceWorkflowService (prepare -> explicit human confirmation
-> R2 approve -> execute -> independent readback -> redacted ledger). Nothing in
this module treats a voice transcript as authorization: R1/R2 run only after an
explicit confirmation callback, interactive 'y' answer, or explicit confirmed=True
from a human-invoked CLI flag. R3/R4 never execute.
"""

from __future__ import annotations

import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .bridge import VoiceBridgeError, VoiceClient
from .voice_messages import attach_message
from .workflow_router import VoiceWorkflowService

ConfirmFn = Callable[[Mapping[str, Any]], bool]
NotifyFn = Callable[[str, str], None]


def _applescript_quote(value: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", str(value or ""))
    cleaned = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{cleaned}"'


def macos_dialog_confirm(
    proposal: Mapping[str, Any],
    *,
    timeout_s: float = 120.0,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> bool:
    card = proposal.get("confirmation") or {}
    lines = [str(card.get("action") or "")]
    for warning in proposal.get("param_warnings") or []:
        lines.append(f"提示：{warning}")
    lines.append("R2 将在确认后签发仅本次有效的短期授权。" if proposal.get("grant_required") else "只读低风险动作。")
    body = "\n".join(line for line in lines if line)[:1200]
    title = str(card.get("title") or proposal.get("title") or "Workbench Voice 确认")[:200]
    script = (
        f"display dialog {_applescript_quote(body)} "
        f"with title {_applescript_quote('Workbench Voice · ' + title)} "
        'buttons {"取消", "确认执行"} default button "取消" giving up after '
        f"{int(max(5, timeout_s))}"
    )
    run = runner or subprocess.run
    try:
        proc = run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout_s + 15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    out = str(getattr(proc, "stdout", "") or "")
    return (
        getattr(proc, "returncode", 1) == 0
        and re.search(r"button\s+returned:确认执行", out) is not None
        and re.search(r"gave\s+up:\s*true", out) is None
    )


def macos_notify(
    title: str,
    message: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> None:
    script = (
        f"display notification {_applescript_quote(str(message)[:240])} "
        f"with title {_applescript_quote(str(title)[:120])}"
    )
    run = runner or subprocess.run
    try:
        run(["osascript", "-e", script], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _execute_after_confirmation(
    service: VoiceWorkflowService, proposal: Mapping[str, Any], grant_ttl_s: float
) -> dict[str, Any]:
    run_id = str(proposal["run_id"])
    confirm_token = str(proposal["confirm_token"])
    grant: dict[str, Any] | None = None
    if proposal.get("grant_required"):
        approved = service.approve(
            run_id=run_id,
            confirm_token=confirm_token,
            approved=True,
            ttl_s=grant_ttl_s,
        )
        if approved.get("status") not in ("grant_issued", "not_required"):
            return attach_message(approved)
        grant = approved.get("grant")
    result = service.execute(
        run_id=run_id,
        confirm_token=confirm_token,
        confirmed=True,
        grant=grant,
    )
    return attach_message(result)


def run_text_command(
    text: str,
    *,
    workflow_id: str | None = None,
    confirmed: bool = False,
    confirm_fn: ConfirmFn | None = None,
    interactive: bool | None = None,
    service: VoiceWorkflowService | None = None,
    draft_id: str | None = None,
    grant_ttl_s: float = 300.0,
) -> dict[str, Any]:
    svc = service or VoiceWorkflowService()
    proposal = attach_message(svc.prepare(text, draft_id=draft_id, workflow_id=workflow_id))
    status = proposal.get("status")
    if status != "needs_confirmation":
        return proposal

    is_confirmed = confirmed is True
    if not is_confirmed and confirm_fn is not None:
        try:
            is_confirmed = bool(confirm_fn(proposal))
        except Exception:  # noqa: BLE001 - confirmation errors fail closed
            is_confirmed = False
    if not is_confirmed and confirm_fn is None:
        use_interactive = (
            interactive if interactive is not None else sys.stdin.isatty()
        )
        if use_interactive:
            card = proposal.get("confirmation") or {}
            print(str(card.get("title") or proposal.get("title")))
            print(str(card.get("action") or ""))
            for warning in proposal.get("param_warnings") or []:
                print(f"提示：{warning}")
            try:
                answer = input(f"{card.get('question') or '确认执行？'} [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = ""
            is_confirmed = answer in ("y", "yes", "是", "确认")

    if not is_confirmed:
        out = {
            "status": "awaiting_confirmation",
            "code": "ERR_CONFIRMATION_REQUIRED",
            "run_id": proposal.get("run_id"),
            "workflow_id": proposal.get("workflow_id"),
            "proposal": proposal,
            "message": "尚未获得明确确认，未执行任何动作。",
        }
        return out

    return _execute_after_confirmation(svc, proposal, grant_ttl_s)


def default_reveal_artifact(path: str) -> None:
    """Reveal a finished artifact in Finder unless disabled by environment."""
    if os.environ.get("WORKBENCH_VOICE_REVEAL_ARTIFACT", "1") == "0":
        return
    if not path or not shutil.which("open"):
        return
    try:
        subprocess.run(
            ["open", "-R", str(path)],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class VoiceCommandDaemon:
    def __init__(
        self,
        *,
        client: VoiceClient | None = None,
        service: VoiceWorkflowService | None = None,
        confirm_fn: ConfirmFn | None = None,
        notify_fn: NotifyFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        async_execute: bool = False,
        reveal_fn: Callable[[str], None] | None = None,
    ):
        self._client = client
        self._service = service
        self._confirm_fn = confirm_fn or macos_dialog_confirm
        self._notify = notify_fn or macos_notify
        self._sleep = sleep_fn
        self._async_execute = bool(async_execute)
        self._reveal_fn = default_reveal_artifact if reveal_fn is None else reveal_fn
        self._pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._futures: list[concurrent.futures.Future] = []
        self._pool_lock = threading.RLock()
        self._closed = False

    def _svc(self) -> VoiceWorkflowService:
        if self._service is None:
            from .video_executor import MultiPackExecutor

            self._service = VoiceWorkflowService(executor=MultiPackExecutor())
        return self._service

    def _client_instance(self) -> VoiceClient:
        if self._client is None:
            self._client = VoiceClient()
        return self._client

    def _safe_notify(self, title: str, message: str) -> None:
        try:
            self._notify(title, message)
        except Exception:  # noqa: BLE001 - notifications never crash the daemon
            pass

    def process_draft(self, draft: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(draft, Mapping):
            return {"status": "error", "code": "invalid_transcript"}
        text = draft.get("text")
        draft_id = draft.get("draft_id")
        if not isinstance(text, str) or not text.strip():
            return {"status": "error", "code": "invalid_transcript"}
        proposal = attach_message(self._svc().prepare(
            text, draft_id=str(draft_id) if draft_id is not None else None
        ))
        status = proposal.get("status")
        if status != "needs_confirmation":
            message = str(proposal.get("message") or "未匹配可自动执行的工作流，未执行任何动作。")
            self._safe_notify("Workbench Voice 未自动执行", message)
            return proposal

        try:
            allowed = bool(self._confirm_fn(proposal))
        except Exception:  # noqa: BLE001 - confirmation failures fail closed
            allowed = False
        if not allowed:
            self._safe_notify("Workbench Voice 已取消", f"{proposal.get('title')} 未执行（未确认或超时）。")
            return {
                "status": "cancelled",
                "run_id": proposal.get("run_id"),
                "workflow_id": proposal.get("workflow_id"),
                "message": "用户取消、关闭弹窗或超时未确认，未执行任何动作。",
            }

        if self._async_execute:
            with self._pool_lock:
                if self._closed or self._pool is None:
                    if self._closed:
                        return self._run_and_report(proposal)
                    self._pool = concurrent.futures.ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="wbv-voice-exec"
                    )
                future = self._pool.submit(self._run_and_report, proposal)
                self._futures = [f for f in self._futures if not f.done()] + [future]
            self._safe_notify(
                f"{proposal.get('title')} 已受理",
                "已进入本地串行执行队列，完成后通知你；现在可以继续说下一句话。",
            )
            return {
                "status": "queued_for_execution",
                "run_id": proposal.get("run_id"),
                "workflow_id": proposal.get("workflow_id"),
                "message": "已加入本地串行执行队列，主循环继续监听下一句话。",
            }

        return self._run_and_report(proposal)

    def _run_and_report(self, proposal: Mapping[str, Any]) -> dict[str, Any]:
        result = _execute_after_confirmation(self._svc(), proposal, 300.0)
        title = str(proposal.get("title") or proposal.get("workflow_id"))
        if result.get("status") == "completed":
            detail = result.get("detail") or {}
            artifact = detail.get("artifact_path")
            message = f"回读验证通过。{('产物：' + str(artifact)) if artifact else ''}"
            self._safe_notify(f"{title} 已完成", message)
            if artifact and self._reveal_fn is not None:
                try:
                    self._reveal_fn(str(artifact))
                except Exception:  # noqa: BLE001 - reveal must never break reporting
                    pass
        else:
            message = str(result.get("message") or "执行未完成，未重试副作用。")
            self._safe_notify(f"{title} 未完成", message)
        return result

    def drain(self, timeout_s: float | None = None) -> int:
        with self._pool_lock:
            pending = [f for f in self._futures if not f.done()]
        if not pending:
            return 0
        concurrent.futures.wait(pending, timeout=timeout_s)
        return sum(1 for f in pending if not f.done())

    def close(self) -> None:
        with self._pool_lock:
            pool = self._pool
            self._closed = True
        if pool is not None:
            pool.shutdown(wait=True)
            with self._pool_lock:
                if self._pool is pool:
                    self._pool = None

    def run_forever(
        self,
        *,
        stop_event: Any = None,
        max_drafts: int | None = None,
        poll_timeout_s: float = 30.0,
        retry_sleep_s: float = 2.0,
    ) -> int:
        processed = 0
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                try:
                    draft = self._client_instance().listen(timeout_s=poll_timeout_s)
                except VoiceBridgeError:
                    self._sleep(retry_sleep_s)
                    continue
                if draft is None:
                    continue
                self.process_draft(draft)
                processed += 1
                if max_drafts is not None and processed >= max_drafts:
                    break
        finally:
            self.close()
        return processed
