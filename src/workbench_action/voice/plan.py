"""Multi-step voice plan orchestration on top of VoiceWorkflowService.

Every step's workflow, parameters, run_id and input_hash are frozen BEFORE the
user confirms the plan; `plan_hash` covers the ordered step bindings. Execution
reuses VoiceWorkflowService.approve/execute per step (issuing each R2 grant right
before that step runs), enforces fail-stop on the first failure or unverified
readback, cancels remaining pending proposals, and consumes each plan at most once.
R3/R4 workflows are refused in plans. Raw voice text is never written to ledger.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from .workflow_router import (
    CODE_FORBIDDEN,
    VOICE_WORKFLOW_BOUNDARY,
    RiskLevel,
    VoiceWorkflowService,
    match_workflow,
)

MAX_PLAN_STEPS = 6
DEFAULT_PLAN_GRANT_TTL_S = 900.0
_PLAN_ID_RE = re.compile(r"^plan-[0-9a-f]{16}$")
_ANAPHORA_RE = re.compile(
    r"这个文案|这段文案|该文案|同一文案|刚才的文案|上面的文案|这段文字|这段口播|该段文案|用刚才|用上面|照刚才"
)
_SEQ_WORDS = (
    "然后再帮我",
    "然后再做",
    "然后再",
    "再帮我",
    "接下来",
    "然后用",
    "然后",
    "接着",
    "随后",
    "最后再",
    "最后",
    "之后再",
    "之后",
)


def _canonical_hash(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_plan_clauses(text: str) -> list[str]:
    """Split an utterance on top-level sequence markers outside quotes and brackets."""
    s = (text or "").strip()
    if not s:
        return []
    segments: list[str] = []
    buf: list[str] = []
    quote_close: str | None = None
    depth = 0
    open_map = {"“": "”", "「": "」", "『": "』"}
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if quote_close is not None:
            buf.append(ch)
            if ch == quote_close:
                quote_close = None
            i += 1
            continue
        if ch in open_map:
            quote_close = open_map[ch]
            buf.append(ch)
            i += 1
            continue
        if ch in ('"', "'"):
            quote_close = ch
            buf.append(ch)
            i += 1
            continue
        if ch in ("（", "("):
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch in ("）", ")"):
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if depth == 0:
            if ch in ("；", ";", "\n", "。"):
                segments.append("".join(buf))
                buf = []
                i += 1
                continue
            matched_w = None
            for w in _SEQ_WORDS:
                if s.startswith(w, i):
                    matched_w = w
                    break
            if matched_w is not None:
                segments.append("".join(buf))
                buf = []
                i += len(matched_w)
                continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    cleaned = [seg.strip(" \t\r\n，,：:、") for seg in segments]
    return [seg for seg in cleaned if seg]


class VoicePlanService:
    def __init__(self, service: VoiceWorkflowService, plan_dir: Path | str | None = None):
        self.service = service
        self.plan_dir = Path(plan_dir).expanduser() if plan_dir else (service.pending_dir.parent / "plans")
        self.plan_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.plan_dir.chmod(0o700)
        except OSError:
            pass
        self._lock = threading.RLock()

    def _plan_path(self, plan_id: str) -> Path:
        if not isinstance(plan_id, str) or not _PLAN_ID_RE.fullmatch(plan_id):
            raise ValueError("invalid plan_id")
        return self.plan_dir / f"{plan_id}.json"

    def _persist_plan(self, rec: Mapping[str, Any]) -> None:
        dest = self._plan_path(str(rec["plan_id"]))
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=dest.name + ".", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(dict(rec), f, ensure_ascii=False, sort_keys=True, indent=2)
                f.write("\n")
            os.replace(tmp, dest)
            os.chmod(dest, 0o600)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _load_plan(self, plan_id: str) -> dict[str, Any] | None:
        try:
            p = self._plan_path(plan_id)
        except ValueError:
            return None
        if not p.is_file():
            return None
        try:
            obj = json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        return obj if isinstance(obj, dict) else None

    @staticmethod
    def _expected_plan_hash(rec: Mapping[str, Any]) -> str:
        return _canonical_hash({
            "plan_id": rec["plan_id"],
            "voice_text_sha256": rec["voice_text_sha256"],
            "steps": [
                {
                    "run_id": s["run_id"],
                    "workflow_key": s["workflow_key"],
                    "connector_version": s["connector_version"],
                    "input_hash": s["input_hash"],
                }
                for s in rec["steps"]
            ],
        })

    @staticmethod
    def _public_step(s: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "index": s["index"],
            "workflow_id": s["workflow_id"],
            "title": s["title"],
            "risk": s["risk"],
            "risk_code": s["risk_code"],
            "risk_allowed_automatically": s["risk"] <= RiskLevel.R1,
            "entry": s["entry"],
            "proposed_action": {"workflow_id": s["workflow_id"], "title": s["title"], "input": dict(s["input"])},
            "parsed_params": list(s["parsed_params"]),
            "param_warnings": list(s["param_warnings"]),
            "input_hash": s["input_hash"],
            "run_id": s["run_id"],
            "grant_required": bool(s["grant_required"]),
            "bindings": list(s["bindings"]),
            "confirmation": dict(s["confirmation"]),
        }

    def _drop_remaining_pendings(self, steps: list[Mapping[str, Any]], from_index: int) -> None:
        for s in steps[from_index:]:
            try:
                self.service._drop_pending(str(s["run_id"]))
            except Exception:  # noqa: BLE001 - best-effort cleanup of unused proposals
                pass

    def prepare_plan(
        self,
        text: str,
        draft_id: str | None = None,
        workflow_ids: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip() or len(text) > 16_000:
            return {"status": "error", "code": "invalid_transcript", "boundary": VOICE_WORKFLOW_BOUNDARY}
        clauses = split_plan_clauses(text)
        if len(clauses) < 2:
            return {
                "status": "single_step",
                "clause_count": len(clauses),
                "message": "未识别到多步指令（至少 2 个明确顺序步骤才走多步计划）；单步请用 prepare_voice_workflow。",
                "boundary": VOICE_WORKFLOW_BOUNDARY,
            }
        if len(clauses) > MAX_PLAN_STEPS:
            return {
                "status": "error",
                "code": "ERR_PLAN_TOO_MANY_STEPS",
                "max_steps": MAX_PLAN_STEPS,
                "clause_count": len(clauses),
                "message": f"一次计划最多 {MAX_PLAN_STEPS} 步（本次识别出 {len(clauses)} 步），请拆成两段分别确认执行。",
                "boundary": VOICE_WORKFLOW_BOUNDARY,
            }
        if workflow_ids is not None:
            if isinstance(workflow_ids, (str, bytes)) or len(workflow_ids) != len(clauses) \
                    or not all(isinstance(w, str) and w.strip() for w in workflow_ids):
                return {
                    "status": "error",
                    "code": "ERR_PLAN_WORKFLOW_IDS_MISMATCH",
                    "message": "workflow_ids 数量必须与识别出的步骤数一致且均为非空字符串。",
                    "clause_count": len(clauses),
                }

        internal_steps: list[dict[str, Any]] = []
        voice_text_sha256 = _sha256_text(text.strip())
        plan_id = f"plan-{secrets.token_hex(8)}"

        for i, clause in enumerate(clauses):
            wf = None
            if workflow_ids is not None:
                wf = self.service.catalog.get(workflow_ids[i].strip())
                if wf is None:
                    self._drop_remaining_pendings(internal_steps, 0)
                    return {
                        "status": "error",
                        "code": "unknown_workflow_id",
                        "workflow_id": workflow_ids[i].strip(),
                        "failed_step_index": i,
                        "boundary": VOICE_WORKFLOW_BOUNDARY,
                    }
            else:
                m = match_workflow(clause, self.service.catalog)
                if m.status != "matched" or not m.workflow_id:
                    self._drop_remaining_pendings(internal_steps, 0)
                    return {
                        "status": m.status,
                        "candidates": list(m.candidates),
                        "failed_step_index": i,
                        "clause_sha256": _sha256_text(clause),
                        "message": f"第 {i + 1} 段未能唯一匹配工作流（{m.status}），已取消本次计划；请把该步说得更具体或指定 workflow_ids。",
                        "boundary": VOICE_WORKFLOW_BOUNDARY,
                    }
                wf = self.service.catalog.workflows[m.workflow_id]

            if wf.risk >= RiskLevel.R3:
                self._drop_remaining_pendings(internal_steps, 0)
                return {
                    "status": "manual_takeover" if wf.risk == RiskLevel.R3 else "forbidden",
                    "code": CODE_FORBIDDEN,
                    "failed_step_index": i,
                    "workflow_id": wf.workflow_id,
                    "title": wf.title,
                    "risk": int(wf.risk),
                    "risk_code": f"R{int(wf.risk)}",
                    "requires_human": wf.risk == RiskLevel.R3,
                    "executable": False,
                    "message": f"第 {i + 1} 步「{wf.title}」属于 R{int(wf.risk)}，多步自动编排绝不包含 R3/R4 步骤；已取消本次计划，请把安全步骤单独执行后人工处理该步。",
                    "boundary": VOICE_WORKFLOW_BOUNDARY,
                }

            overrides: dict[str, Any] = {}
            bindings: list[dict[str, Any]] = []
            template_input = wf.workflow_input or {}
            if i > 0 and "text" in template_input and _ANAPHORA_RE.search(clause):
                for prev in reversed(internal_steps):
                    prev_text = str(prev["input"].get("text") or "").strip()
                    if prev_text:
                        overrides["text"] = prev_text
                        bindings.append({
                            "from_step": prev["index"],
                            "from_param": "text",
                            "to_param": "text",
                            "label": f"文案继承自第 {prev['index'] + 1} 步",
                        })
                        break

            prop = self.service.prepare(
                clause,
                draft_id=draft_id,
                workflow_id=wf.workflow_id,
                param_overrides=overrides or None,
            )
            if prop.get("status") != "needs_confirmation":
                self._drop_remaining_pendings(internal_steps, 0)
                out = dict(prop)
                out["failed_step_index"] = i
                out["boundary"] = VOICE_WORKFLOW_BOUNDARY
                return out

            expires_at_wall = time.time() + float(prop.get("expires_in_s") or self.service._proposal_ttl_s)
            internal_steps.append({
                "index": i,
                "clause_sha256": _sha256_text(clause),
                "workflow_id": wf.workflow_id,
                "title": wf.title,
                "risk": int(wf.risk),
                "risk_code": f"R{int(wf.risk)}",
                "entry": wf.entry,
                "workflow_key": prop["workflow_key"],
                "connector_version": prop["connector_version"],
                "run_id": prop["run_id"],
                "confirm_token": prop["confirm_token"],
                "input_hash": prop["input_hash"],
                "input": dict(prop["proposed_action"]["input"]),
                "parsed_params": list(prop["parsed_params"]),
                "param_warnings": list(prop["param_warnings"]),
                "grant_required": bool(prop["grant_required"]),
                "bindings": bindings,
                "confirmation": prop["confirmation"],
                "expires_at_wall": expires_at_wall,
            })

        expires_at_wall = min(s["expires_at_wall"] for s in internal_steps)
        confirm_token = secrets.token_urlsafe(24)
        rec = {
            "schema_version": 1,
            "plan_id": plan_id,
            "status": "pending",
            "voice_draft_id": draft_id,
            "voice_text_sha256": voice_text_sha256,
            "created_wall": time.time(),
            "expires_at_wall": expires_at_wall,
            "grant_ttl_s": DEFAULT_PLAN_GRANT_TTL_S,
            "confirm_token": confirm_token,
            "steps": internal_steps,
        }
        rec["plan_hash"] = self._expected_plan_hash(rec)

        public_steps = [self._public_step(s) for s in internal_steps]
        max_risk = max(s["risk"] for s in internal_steps)
        any_grant = any(s["grant_required"] for s in internal_steps)
        all_warnings = [
            f"第 {s['index'] + 1} 步：{w}" for s in internal_steps for w in s["param_warnings"]
        ]

        try:
            self.service.ledger.append(plan_id, "voice_plan_proposed", {
                "plan_hash": rec["plan_hash"],
                "step_count": len(internal_steps),
                "workflow_ids": [s["workflow_id"] for s in internal_steps],
                "max_risk": max_risk,
                "grant_required": any_grant,
                "voice_draft_id": draft_id,
                "voice_text_sha256": voice_text_sha256,
            })
        except Exception:  # noqa: BLE001
            pass
        self._persist_plan(rec)

        summary_lines = [
            f"第 {s['index'] + 1} 步 [{s['risk_code']}] {s['title']}"
            + (f"（文案继承自第 {s['bindings'][0]['from_step'] + 1} 步）" if s["bindings"] else "")
            for s in internal_steps
        ]
        return {
            "status": "needs_confirmation",
            "plan_id": plan_id,
            "plan_hash": rec["plan_hash"],
            "confirm_token": confirm_token,
            "step_count": len(internal_steps),
            "max_risk": max_risk,
            "max_risk_code": f"R{max_risk}",
            "grant_required": any_grant,
            "expires_in_s": max(0.0, expires_at_wall - time.time()),
            "steps": public_steps,
            "param_warnings": all_warnings,
            "confirmation": {
                "title": f"多步语音方案（共 {len(internal_steps)} 步）",
                "action": "\n".join(summary_lines),
                "risk": f"最高风险等级 R{max_risk}；共 {sum(1 for s in internal_steps if s['grant_required'])} 个 R2 步骤（确认后按计划逐步签发精确绑定授权）；绝不包含 R3/R4",
                "what_to_confirm": [
                    f"顺序执行：{'; '.join(f'{s['index'] + 1}.{s['title']}' for s in internal_steps)}",
                    "每一步的参数与文案均已按确认页展示的值锁定（含上一步文案继承项）",
                    "任一步失败或独立回读未通过会立即停止，未执行的后续步骤全部取消",
                    "整个计划只能执行一次，重复提交不会重复执行",
                ],
                "question": f"请确认是否按上述 {len(internal_steps)} 步顺序连续执行？",
            },
            "boundary": VOICE_WORKFLOW_BOUNDARY,
        }

    def approve_plan(
        self,
        plan_id: str,
        confirm_token: str,
        approved: bool = False,
        ttl_s: float = DEFAULT_PLAN_GRANT_TTL_S,
    ) -> dict[str, Any]:
        with self._lock:
            rec = self._load_plan(plan_id) if isinstance(plan_id, str) and _PLAN_ID_RE.fullmatch(plan_id) else None
            if rec is None:
                return {"status": "error", "code": "ERR_PLAN_NOT_FOUND"}
            if approved is not True:
                return {"status": "awaiting_confirmation", "code": "ERR_CONFIRMATION_REQUIRED", "plan_id": plan_id}
            if not isinstance(confirm_token, str) or not hmac.compare_digest(confirm_token, str(rec["confirm_token"])):
                return {"status": "error", "code": "ERR_PLAN_CONFIRMATION_TOKEN"}
            if rec["status"] == "approved":
                return {"status": "plan_approved", "already_approved": True, "plan_id": plan_id, "plan_hash": rec["plan_hash"]}
            if rec["status"] != "pending":
                return {"status": "error", "code": "ERR_PLAN_STATE_INVALID", "plan_status": rec["status"]}
            if time.time() > float(rec["expires_at_wall"]):
                rec["status"] = "expired"
                self._persist_plan(rec)
                return {"status": "error", "code": "ERR_PLAN_EXPIRED", "message": "多步计划已过期，请重新生成并确认。"}
            if self._expected_plan_hash(rec) != rec.get("plan_hash"):
                return {"status": "error", "code": "ERR_PLAN_INTEGRITY"}

            for s in rec["steps"]:
                summary = self.service.describe_pending(s["run_id"])
                if summary.get("status") != "pending":
                    return {
                        "status": "error",
                        "code": "ERR_PLAN_STEP_UNAVAILABLE",
                        "failed_step_index": s["index"],
                        "step_result": summary,
                        "message": f"第 {s['index'] + 1} 步的方案已过期或被其它操作消费，请重新准备整个计划。",
                    }

            grant_ttl = DEFAULT_PLAN_GRANT_TTL_S
            if isinstance(ttl_s, (int, float)) and not isinstance(ttl_s, bool) and ttl_s > 0:
                grant_ttl = max(60.0, min(3600.0, float(ttl_s)))
            rec["grant_ttl_s"] = grant_ttl
            rec["status"] = "approved"
            rec["approved_at_wall"] = time.time()
            self._persist_plan(rec)
            try:
                self.service.ledger.append(str(rec["plan_id"]), "voice_plan_approved", {
                    "plan_hash": rec["plan_hash"],
                    "step_count": len(rec["steps"]),
                    "grant_ttl_s": grant_ttl,
                    "r2_step_count": sum(1 for s in rec["steps"] if s["grant_required"]),
                })
            except Exception:  # noqa: BLE001
                pass
            return {
                "status": "plan_approved",
                "plan_id": plan_id,
                "plan_hash": rec["plan_hash"],
                "step_count": len(rec["steps"]),
                "grant_ttl_s": grant_ttl,
                "note": "计划已获确认；各步 R2 授权将在对应步骤临执行前按其已冻结的 run_id/input_hash 签发。",
            }

    def execute_plan(
        self,
        plan_id: str,
        confirm_token: str,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            rec = self._load_plan(plan_id) if isinstance(plan_id, str) and _PLAN_ID_RE.fullmatch(plan_id) else None
            if rec is None:
                return {"status": "error", "code": "ERR_PLAN_NOT_FOUND"}
            if confirmed is not True:
                return {"status": "awaiting_confirmation", "code": "ERR_CONFIRMATION_REQUIRED", "plan_id": plan_id}
            if not isinstance(confirm_token, str) or not hmac.compare_digest(confirm_token, str(rec["confirm_token"])):
                return {"status": "error", "code": "ERR_PLAN_CONFIRMATION_TOKEN"}
            status = rec["status"]
            if status == "pending":
                return {
                    "status": "awaiting_grant",
                    "code": "ERR_PLAN_GRANT_REQUIRED",
                    "plan_id": plan_id,
                    "message": "该多步计划尚未确认授权，请先在用户明确确认后调用 approve_voice_plan。",
                }
            if status != "approved":
                return {"status": "error", "code": "ERR_PLAN_CONSUMED", "plan_status": status}
            if time.time() > float(rec["expires_at_wall"]):
                rec["status"] = "expired"
                self._persist_plan(rec)
                return {"status": "error", "code": "ERR_PLAN_EXPIRED", "message": "多步计划已过期，未执行任何步骤。"}
            if self._expected_plan_hash(rec) != rec.get("plan_hash"):
                return {"status": "error", "code": "ERR_PLAN_INTEGRITY"}

            claim_path = self.plan_dir / f"{plan_id}.executing"
            try:
                claim_fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                return {"status": "error", "code": "ERR_PLAN_CONSUMED"}
            os.close(claim_fd)

        completed_out: list[dict[str, Any]] = []
        try:
            rec["status"] = "executing"
            self._persist_plan(rec)
            try:
                self.service.ledger.append(plan_id, "voice_plan_started", {
                    "plan_hash": rec["plan_hash"],
                    "step_count": len(rec["steps"]),
                    "run_ids": [s["run_id"] for s in rec["steps"]],
                })
            except Exception:  # noqa: BLE001
                pass

            total = len(rec["steps"])
            for idx, s in enumerate(rec["steps"]):
                grant = None
                if s["grant_required"]:
                    g = self.service.approve(
                        run_id=s["run_id"],
                        confirm_token=s["confirm_token"],
                        approved=True,
                        ttl_s=float(rec.get("grant_ttl_s") or DEFAULT_PLAN_GRANT_TTL_S),
                    )
                    if g.get("status") == "grant_issued":
                        grant = g["grant"]
                    else:
                        res = {
                            "status": g.get("status", "error"),
                            "code": g.get("code", "ERR_PLAN_GRANT_ISSUE_FAILED"),
                        }
                        return self._finish_aborted(rec, idx, completed_out, s, res, total)

                res = self.service.execute(
                    run_id=s["run_id"],
                    confirm_token=s["confirm_token"],
                    confirmed=True,
                    grant=grant,
                )
                if res.get("status") == "completed" and isinstance(res.get("readback"), Mapping) \
                        and res["readback"].get("verified") is True:
                    detail = dict(res.get("detail") or {})
                    completed_out.append({
                        "index": idx,
                        "workflow_id": s["workflow_id"],
                        "title": s["title"],
                        "run_id": s["run_id"],
                        "input_hash": s["input_hash"],
                        "status": "completed",
                        "detail": detail,
                        "artifact_path": detail.get("artifact_path"),
                        "readback": dict(res["readback"]),
                    })
                    continue
                return self._finish_aborted(rec, idx, completed_out, s, res, total)

            rec["status"] = "completed"
            rec["completed_at_wall"] = time.time()
            self._persist_plan(rec)
            try:
                self.service.ledger.append(plan_id, "voice_plan_finished", {
                    "plan_hash": rec["plan_hash"],
                    "completed_count": len(completed_out),
                    "run_ids": [s["run_id"] for s in rec["steps"]],
                })
            except Exception:  # noqa: BLE001
                pass
            return {
                "status": "completed",
                "plan_id": plan_id,
                "plan_hash": rec["plan_hash"],
                "completed_count": len(completed_out),
                "total_steps": total,
                "steps": completed_out,
                "readback": {"verified": True, "steps_verified": len(completed_out)},
                "evidence_logged": True,
            }
        finally:
            claim_path.unlink(missing_ok=True)

    def _finish_aborted(
        self,
        rec: dict[str, Any],
        idx: int,
        completed_out: list[dict[str, Any]],
        failed_s: Mapping[str, Any],
        res: Mapping[str, Any],
        total: int,
    ) -> dict[str, Any]:
        steps = rec["steps"]
        self._drop_remaining_pendings(steps, idx + 1)
        skipped = [
            {"index": s["index"], "workflow_id": s["workflow_id"], "title": s["title"], "status": "skipped"}
            for s in steps[idx + 1:]
        ]
        code = str(res.get("code") or "ERR_PLAN_STEP_FAILED")
        rec["status"] = "aborted"
        rec["aborted_at_step"] = idx
        self._persist_plan(rec)
        try:
            self.service.ledger.append(str(rec["plan_id"]), "voice_plan_aborted", {
                "plan_hash": rec["plan_hash"],
                "aborted_at_step": idx,
                "completed_count": len(completed_out),
                "failed_code": code,
            })
        except Exception:  # noqa: BLE001
            pass
        return {
            "status": "aborted",
            "plan_id": rec["plan_id"],
            "plan_hash": rec["plan_hash"],
            "aborted_at_step": idx,
            "completed_count": len(completed_out),
            "total_steps": total,
            "completed_steps": completed_out,
            "failed_step": {
                "index": idx,
                "workflow_id": failed_s["workflow_id"],
                "title": failed_s["title"],
                "run_id": failed_s["run_id"],
                "status": res.get("status"),
                "code": code,
            },
            "skipped_steps": skipped,
            "message": f"多步计划在第 {idx + 1} 步（{failed_s['title']}）停止，错误码 {code}；后续 {len(skipped)} 步已取消且不会执行，已完成步骤的结果如上。",
        }
