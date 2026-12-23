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
from .transcript_postprocess import clean_transcript
from .voice_messages import attach_message
from .workflow_router import VoiceWorkflowService

_VOICE_STOP_COMMAND_RE = re.compile(r"^(?:停止剩余步骤|取消当前计划|停止当前计划|全部停下|取消剩余任务)$")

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
    cleaned = clean_transcript(text or "")
    if cleaned.get("discarded") or not str(cleaned.get("text") or "").strip():
        return attach_message({
            "status": "discarded", "code": "ERR_VOICE_SELF_DISCARD",
            "message": "已按你的语音撤销丢弃这句草稿，未执行任何动作。",
        })
    text = str(cleaned["text"])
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


def _execute_plan_after_confirmation(
    plans, plan: Mapping[str, Any], grant_ttl_s: float = 900.0
) -> dict[str, Any]:
    from .plan import VoicePlanService

    assert isinstance(plans, VoicePlanService)
    plan_id = str(plan["plan_id"])
    confirm_token = str(plan["confirm_token"])
    approved = plans.approve_plan(
        plan_id=plan_id,
        confirm_token=confirm_token,
        approved=True,
        ttl_s=grant_ttl_s,
    )
    if approved.get("status") != "plan_approved":
        return attach_message(approved)
    result = plans.execute_plan(plan_id=plan_id, confirm_token=confirm_token, confirmed=True)
    return attach_message(result)


def run_plan_command(
    text: str,
    *,
    workflow_ids: list[str] | tuple[str, ...] | None = None,
    confirmed: bool = False,
    confirm_fn: ConfirmFn | None = None,
    interactive: bool | None = None,
    service: VoiceWorkflowService | None = None,
    plan_service=None,
    draft_id: str | None = None,
    grant_ttl_s: float = 900.0,
) -> dict[str, Any]:
    from .plan import VoicePlanService

    svc = service or VoiceWorkflowService()
    plans = plan_service if isinstance(plan_service, VoicePlanService) else VoicePlanService(svc)
    cleaned = clean_transcript(text or "")
    if cleaned.get("discarded") or not str(cleaned.get("text") or "").strip():
        return attach_message({
            "status": "discarded", "code": "ERR_VOICE_SELF_DISCARD",
            "message": "已按你的语音撤销丢弃这句草稿，未执行任何步骤。",
        })
    text = str(cleaned["text"])
    proposal = attach_message(plans.prepare_plan(text, draft_id=draft_id, workflow_ids=workflow_ids))
    if proposal.get("status") != "needs_confirmation":
        return proposal

    is_confirmed = confirmed is True
    if not is_confirmed and confirm_fn is not None:
        try:
            is_confirmed = bool(confirm_fn(proposal))
        except Exception:  # noqa: BLE001 - confirmation errors fail closed
            is_confirmed = False
    if not is_confirmed and confirm_fn is None:
        use_interactive = interactive if interactive is not None else sys.stdin.isatty()
        if use_interactive:
            card = proposal.get("confirmation") or {}
            print(str(card.get("title") or "多步计划"))
            print(str(card.get("action") or ""))
            for warning in proposal.get("param_warnings") or []:
                print(f"提示：{warning}")
            try:
                answer = input(f"{card.get('question') or '确认按顺序执行？'} [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = ""
            is_confirmed = answer in ("y", "yes", "是", "确认")

    if not is_confirmed:
        return {
            "status": "awaiting_confirmation",
            "code": "ERR_CONFIRMATION_REQUIRED",
            "plan_id": proposal.get("plan_id"),
            "proposal": proposal,
            "message": "尚未获得明确确认，未执行任何步骤。",
        }

    return _execute_plan_after_confirmation(plans, proposal, grant_ttl_s)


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
        auto_plan: bool = True,
        plan_service=None,
    ):
        self._client = client
        self._service = service
        self._confirm_fn = confirm_fn or macos_dialog_confirm
        self._notify = notify_fn or macos_notify
        self._sleep = sleep_fn
        self._async_execute = bool(async_execute)
        self._reveal_fn = default_reveal_artifact if reveal_fn is None else reveal_fn
        self._auto_plan = bool(auto_plan)
        self._plan_service = plan_service
        self._active_plan_ids: set[str] = set()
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

    def _plans(self):
        from .plan import VoicePlanService

        if self._plan_service is None:
            self._plan_service = VoicePlanService(self._svc())
        return self._plan_service

    def track_active_plan(self, plan_id: str) -> None:
        with self._pool_lock:
            self._active_plan_ids.add(str(plan_id))

    def untrack_active_plan(self, plan_id: str) -> None:
        with self._pool_lock:
            self._active_plan_ids.discard(str(plan_id))

    def _submit_job(self, fn: Callable[[Mapping[str, Any]], dict[str, Any]], payload: Mapping[str, Any], title: str, extra: Mapping[str, Any]) -> dict[str, Any]:
        track_pid = str(extra.get("plan_id")) if extra.get("kind") == "plan" and extra.get("plan_id") else None
        runner = fn
        if track_pid:
            self.track_active_plan(track_pid)

            def runner(p):
                try:
                    return fn(p)
                finally:
                    self.untrack_active_plan(track_pid)

        if self._async_execute:
            with self._pool_lock:
                if self._closed or self._pool is None:
                    if self._closed:
                        return runner(payload)
                    self._pool = concurrent.futures.ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="wbv-voice-exec"
                    )
                future = self._pool.submit(runner, payload)
                self._futures = [f for f in self._futures if not f.done()] + [future]
            self._safe_notify(
                f"{title} 已受理",
                "已进入本地串行执行队列，完成后通知你；现在可以继续说下一句话。",
            )
            return {
                "status": "queued_for_execution",
                **dict(extra),
                "message": "已加入本地串行执行队列，主循环继续监听下一句话。",
            }
        return runner(payload)

    def process_draft(self, draft: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(draft, Mapping):
            return {"status": "error", "code": "invalid_transcript"}
        raw_text = draft.get("text")
        draft_id = draft.get("draft_id")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return {"status": "error", "code": "invalid_transcript"}

        cleaned0 = clean_transcript(raw_text)
        cmd_norm = str(cleaned0.get("text") or raw_text).strip(" 。！!")
        if _VOICE_STOP_COMMAND_RE.fullmatch(cmd_norm):
            ids = set()
            with self._pool_lock:
                ids.update(self._active_plan_ids)
            plans = self._plans()
            for f in plans.plan_dir.glob("plan-*.json"):
                rec = plans._load_plan(f.stem)
                if rec and rec.get("status") == "executing":
                    ids.add(str(rec["plan_id"]))
            for pid in sorted(ids):
                try:
                    plans.cancel_plan(pid)
                except Exception:  # noqa: BLE001
                    pass
            self._safe_notify("Workbench Voice 已停止后续步骤", "已请求停机：当前正在执行的一步完成后立即停止。")
            return {
                "status": "cancel_requested", "plan_ids": sorted(ids),
                "message": "已请求停止当前/剩余步骤（保护性停机无需确认授权）。",
            }

        if cleaned0.get("discarded") or not str(cleaned0.get("text") or "").strip():
            self._safe_notify("Workbench Voice 已忽略撤销", "你说了“重来/算了”，这句草稿已丢弃，未执行任何动作。")
            return {
                "status": "discarded", "code": "ERR_VOICE_SELF_DISCARD",
                "message": "已按语音改口撤销丢弃这句草稿，未执行任何动作。",
            }
        text = str(cleaned0["text"])

        if self._auto_plan and os.environ.get("WORKBENCH_VOICE_AUTO_PLAN", "1") != "0":
            from .plan import split_plan_clauses

            if len(split_plan_clauses(text)) >= 2:
                prep = attach_message(self._plans().prepare_plan(
                    text, draft_id=str(draft_id) if draft_id is not None else None
                ))
                if prep.get("status") != "needs_confirmation":
                    message = str(prep.get("message") or "多步计划未通过匹配或安全校验，未执行任何步骤（不退化为只执行部分步骤）。")
                    self._safe_notify("Workbench Voice 多步未自动执行", message)
                    return prep
                try:
                    allowed = bool(self._confirm_fn(prep))
                except Exception:  # noqa: BLE001
                    allowed = False
                if not allowed:
                    self._safe_notify("Workbench Voice 已取消", f"多步计划（共 {prep.get('step_count')} 步）未执行。")
                    return {
                        "status": "cancelled",
                        "kind": "plan",
                        "plan_id": prep.get("plan_id"),
                        "message": "用户取消、关闭弹窗或超时未确认，未执行任何步骤。",
                    }
                card = prep.get("confirmation") or {}
                return self._submit_job(
                    self._run_plan_and_report, prep,
                    str(card.get("title") or "多步计划"),
                    {"kind": "plan", "plan_id": prep.get("plan_id"), "step_count": prep.get("step_count")},
                )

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

        return self._submit_job(
            self._run_and_report, proposal, str(proposal.get("title")),
            {"run_id": proposal.get("run_id"), "workflow_id": proposal.get("workflow_id"), "kind": "workflow"},
        )

    def _run_plan_and_report(self, prep: Mapping[str, Any]) -> dict[str, Any]:
        result = _execute_plan_after_confirmation(self._plans(), prep, 900.0)
        if result.get("status") == "completed":
            steps = result.get("steps") or []
            artifacts = [str(s["artifact_path"]) for s in steps if s.get("artifact_path")]
            message = f"全部 {result.get('completed_count')} 步独立回读验证通过。" + (
                f"最终产物：{artifacts[-1]}" if artifacts else ""
            )
            self._safe_notify(f"多步计划已完成（{result.get('completed_count')} 步）", message)
            if artifacts and self._reveal_fn is not None:
                try:
                    self._reveal_fn(artifacts[-1])
                except Exception:  # noqa: BLE001
                    pass
        else:
            message = str(result.get("message") or "多步计划未完成或部分步骤被取消，未自动重试。")
            self._safe_notify("多步计划未完成", message)
        return result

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
