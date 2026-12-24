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
_SUMMARY_ANAPHORA_RE = re.compile(
    r"这个摘要|这段摘要|该摘要|这份摘要|刚才的摘要|上面的摘要|这段结论|刚才的总结|这段总结|摘要配音|摘要成片"
)
_SCRIPT_ANAPHORA_RE = re.compile(
    r"这个口播稿|这段口播稿|该口播稿|这份口播稿|刚才的口播稿|口播稿配音|口播稿成片|这段讲稿|讲稿配音|刚才的稿子"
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
    def __init__(
        self,
        service: VoiceWorkflowService,
        plan_dir: Path | str | None = None,
        meeting_store_root: Path | str | None = None,
    ):
        self.service = service
        self.meeting_store_root = Path(meeting_store_root).expanduser() if meeting_store_root else None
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
            **({"preview": dict(s["preview"])} if s.get("preview") else {}),
        }

    def _preview_store_root(self) -> Path | None:
        if self.meeting_store_root is not None:
            return self.meeting_store_root
        env_root = os.environ.get("AISI_MEETINGS_HOME")
        if env_root:
            return Path(env_root).expanduser()
        ex = getattr(self.service, "_executor", None)
        sr = getattr(ex, "store_root", None)
        if sr is None:
            sr = getattr(getattr(ex, "_meeting_executor", None), "store_root", None)
        return Path(sr).expanduser() if sr else None

    def _preview_meeting_bundle(self, mid: str) -> dict[str, Any] | None:
        from ..meeting.store import MeetingStore

        store = MeetingStore(root_dir=self._preview_store_root())
        try:
            return store.get_meeting_bundle(mid)
        finally:
            store.close()

    def _compute_step_preview(self, workflow_id: str, input_dict: Mapping[str, Any]) -> dict[str, Any] | None:
        if workflow_id == "M03":
            from ..meeting.summary import build_deterministic_summary

            if str(input_dict.get("llm_url") or "").strip():
                return None
            mid = str(input_dict.get("meeting_id") or "").strip()
            if not mid:
                return None
            bundle = self._preview_meeting_bundle(mid)
            if not bundle or bundle["meeting"]["status"] != "ready":
                return None
            summ = build_deterministic_summary(bundle["segments"], bundle["speaker_names"])
            text = summ["summary_text"]
            sha = _sha256_text(text)
            return {
                "kind": "meeting_offline_summary", "summary_text": text, "summary_text_sha256": sha,
                "text": text, "text_sha256": sha, "source_meeting_id": mid,
            }
        if workflow_id == "M05":
            return self._compute_m05_script_preview(input_dict)
        return None

    def _compute_m05_script_preview(self, input_dict: Mapping[str, Any]) -> dict[str, Any] | None:
        from ..meeting.speech_script import build_speech_script

        mid = str(input_dict.get("meeting_id") or "").strip()
        if not mid:
            return None
        try:
            max_chars = int(input_dict.get("max_chars") or 260)
        except (TypeError, ValueError):
            max_chars = 260
        bundle = self._preview_meeting_bundle(mid)
        if not bundle or bundle["meeting"]["status"] != "ready":
            return None
        out = build_speech_script(bundle["segments"], speaker_names=bundle["speaker_names"], max_chars=max_chars)
        return {
            "kind": "meeting_speech_script",
            "text": out["script_text"],
            "text_sha256": out["text_sha256"],
            "char_count": out["char_count"],
            "max_chars": out["max_chars"],
            "source_meeting_id": mid,
        }

    @staticmethod
    def _compute_m03_offline_preview(input_dict: Mapping[str, Any]) -> dict[str, Any] | None:
        from ..meeting.store import MeetingStore
        from ..meeting.summary import build_deterministic_summary

        llm_url = str(input_dict.get("llm_url") or "").strip()
        if llm_url:
            return None
        mid = str(input_dict.get("meeting_id") or "").strip()
        if not mid:
            return None
        store = MeetingStore()
        try:
            bundle = store.get_meeting_bundle(mid)
        finally:
            store.close()
        if not bundle or bundle["meeting"]["status"] != "ready":
            return None
        summ = build_deterministic_summary(bundle["segments"], bundle["speaker_names"])
        text = summ["summary_text"]
        return {
            "kind": "meeting_offline_summary",
            "summary_text": text,
            "summary_text_sha256": _sha256_text(text),
            "source_meeting_id": mid,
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
        step_param_overrides: list[Mapping[str, Any]] | None = None,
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

        if step_param_overrides is not None:
            if isinstance(step_param_overrides, (str, bytes)) or len(step_param_overrides) != len(clauses) \
                    or not all(isinstance(x, Mapping) for x in step_param_overrides):
                return {
                    "status": "error",
                    "code": "ERR_PLAN_WORKFLOW_IDS_MISMATCH",
                    "message": "step_param_overrides 必须是与步骤数等长的对象列表。",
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
            override_sources: dict[str, str] = {}
            bindings: list[dict[str, Any]] = []
            template_input = wf.workflow_input or {}
            if i > 0 and "text" in template_input and (_SUMMARY_ANAPHORA_RE.search(clause) or _SCRIPT_ANAPHORA_RE.search(clause)):
                prev_pv = next((p for p in reversed(internal_steps) if p.get("preview")), None)
                if prev_pv is None:
                    self._drop_remaining_pendings(internal_steps, 0)
                    return {
                        "status": "error",
                        "code": "ERR_PLAN_PREVIEW_UNAVAILABLE",
                        "failed_step_index": i,
                        "message": (
                            f"第 {i + 1} 步要引用上游摘要/口播稿预览，但前序没有可在确认前预算的确定性预览"
                            "（上游未转写完成、会议不存在或用了非确定性 LLM）。已取消整个计划，绝不执行时用未确认文案顶替。"
                            "请先完成转写并用离线口播稿（M05）或离线摘要（M03）模式，或把文案明确说出来。"
                        ),
                    }
                pv_obj = prev_pv["preview"]
                pv_text = str(pv_obj.get("text") or pv_obj.get("summary_text") or "")
                pv_sha = str(pv_obj.get("text_sha256") or pv_obj.get("summary_text_sha256") or "")
                kind_label = "离线口播稿预览" if pv_obj.get("kind") == "meeting_speech_script" else "离线摘要预览"
                overrides["text"] = pv_text
                override_sources["text"] = "plan_preview"
                bindings.append({
                    "from_step": prev_pv["index"],
                    "from_param": "preview.text",
                    "to_param": "text",
                    "label": f"文案来自第 {prev_pv['index'] + 1} 步{kind_label}（已预算并锁哈希）",
                    "preview_text_sha256": pv_sha,
                })
            elif i > 0 and "text" in template_input and _ANAPHORA_RE.search(clause):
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
                    if prev.get("preview"):
                        pv_obj = prev["preview"]
                        kind_label = "离线口播稿预览" if pv_obj.get("kind") == "meeting_speech_script" else "离线摘要预览"
                        overrides["text"] = str(pv_obj.get("text") or pv_obj.get("summary_text") or "")
                        override_sources["text"] = "plan_preview"
                        bindings.append({
                            "from_step": prev["index"],
                            "from_param": "preview.text",
                            "to_param": "text",
                            "label": f"文案来自第 {prev['index'] + 1} 步{kind_label}（已预算并锁哈希）",
                            "preview_text_sha256": pv_obj.get("text_sha256") or pv_obj.get("summary_text_sha256"),
                        })
                        break

            if i > 0 and wf.workflow_id == "V04" and "speech_run_id" in template_input:
                from .param_extraction import extract_workflow_params

                peek = extract_workflow_params(wf, clause)
                explicit_fields = {
                    str(p.get("field")) for p in peek.get("parsed_params", [])
                    if str(p.get("source", "")).startswith("voice")
                }
                planned_input = peek.get("input") or {}
                planned_text = str(overrides.get("text") or planned_input.get("text") or "").strip()
                planned_voice = str(planned_input.get("voice") or "serena")
                planned_style = str(planned_input.get("style") or "natural")
                for prev in reversed(internal_steps):
                    if prev["workflow_id"] != "V03":
                        continue
                    prev_in = prev["input"]
                    prev_text = str(prev_in.get("text") or "").strip()
                    if not prev_text or planned_text != prev_text:
                        break
                    prev_voice = str(prev_in.get("voice") or "serena")
                    prev_style = str(prev_in.get("style") or "natural")
                    voice_ok = prev_voice == planned_voice if "voice" in explicit_fields else True
                    style_ok = prev_style == planned_style if "style" in explicit_fields else True
                    if voice_ok and style_ok:
                        if "voice" not in explicit_fields:
                            overrides["voice"] = prev_voice
                        if "style" not in explicit_fields:
                            overrides["style"] = prev_style
                        overrides["speech_run_id"] = prev["run_id"]
                        bindings.append({
                            "from_step": prev["index"],
                            "from_param": "artifact_path",
                            "to_param": "speech_run_id",
                            "label": f"音频复用第 {prev['index'] + 1} 步配音（不重复合成）",
                        })
                    break

            if i >= 0 and wf.workflow_id == "M02" and "meeting_id" in template_input:
                overrides["meeting_id"] = f"mtg-{secrets.token_hex(6)}"

            if i > 0 and wf.workflow_id in ("M03", "M04") and "meeting_id" in template_input:
                if not re.search(r"mtg-[0-9a-fA-F]{12}\b", clause):
                    for prev in reversed(internal_steps):
                        prev_mid = str(prev["input"].get("meeting_id") or "").strip()
                        if prev_mid:
                            overrides["meeting_id"] = prev_mid
                            bindings.append({
                                "from_step": prev["index"],
                                "from_param": "meeting_id",
                                "to_param": "meeting_id",
                                "label": f"会议继承自第 {prev['index'] + 1} 步（{prev_mid}）",
                            })
                            break

            if step_param_overrides is not None:
                user_ov = {str(k): v for k, v in step_param_overrides[i].items()}
                if user_ov:
                    overrides.update(user_ov)
                    for k in user_ov:
                        override_sources.pop(str(k), None)
                    bindings = [b for b in bindings if b["to_param"] not in user_ov]

            prop = self.service.prepare(
                clause,
                draft_id=draft_id,
                workflow_id=wf.workflow_id,
                param_overrides=overrides or None,
                override_sources=override_sources or None,
            )
            if prop.get("status") != "needs_confirmation":
                self._drop_remaining_pendings(internal_steps, 0)
                out = dict(prop)
                out["failed_step_index"] = i
                out["boundary"] = VOICE_WORKFLOW_BOUNDARY
                return out

            expires_at_wall = time.time() + float(prop.get("expires_in_s") or self.service._proposal_ttl_s)
            step_rec = {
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
            }
            pv = self._compute_step_preview(wf.workflow_id, step_rec["input"])
            if pv is not None:
                step_rec["preview"] = pv
            internal_steps.append(step_rec)

        expires_at_wall = min(s["expires_at_wall"] for s in internal_steps)
        confirm_token = "ct_" + secrets.token_urlsafe(24)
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
                "preview_sha256s": [
                    s["preview"].get("text_sha256") or s["preview"]["summary_text_sha256"]
                    for s in internal_steps if s.get("preview")
                ],
            })
        except Exception:  # noqa: BLE001
            pass
        self._persist_plan(rec)

        summary_lines = [
            f"第 {s['index'] + 1} 步 [{s['risk_code']}] {s['title']}"
            + (f"（{'；'.join(b['label'] for b in s['bindings'])}）" if s["bindings"] else "")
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

    def _cancel_flag_path(self, plan_id: str) -> Path:
        self._plan_path(plan_id)  # validates strict plan_id format
        return self.plan_dir / f"{plan_id}.cancel"

    def cancel_plan(self, plan_id: str) -> dict[str, Any]:
        if not isinstance(plan_id, str) or not _PLAN_ID_RE.fullmatch(plan_id):
            return {"status": "error", "code": "ERR_PLAN_ID_INVALID"}
        with self._lock:
            rec = self._load_plan(plan_id)
            if rec is None:
                return {"status": "error", "code": "ERR_PLAN_NOT_FOUND"}
            st = str(rec.get("status"))
            flag = self._cancel_flag_path(plan_id)
            if st in ("completed", "aborted", "cancelled", "expired"):
                flag.unlink(missing_ok=True)
                return {"status": "already_finished", "plan_id": plan_id, "plan_status": st, "cancel_requested": False}

            if st == "executing":
                # Only write flag file (executor owns plan JSON writes -> zero write race).
                fd = os.open(str(flag), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(f"cancel requested at {time.time()}\n")
                os.chmod(flag, 0o600)
                try:
                    self.service.ledger.append(plan_id, "voice_plan_cancel_requested", {
                        "plan_hash": rec["plan_hash"], "status_at_request": st,
                    })
                except Exception:  # noqa: BLE001
                    pass
                return {
                    "status": "cancel_requested", "cancel_requested": True, "plan_id": plan_id,
                    "message": "已发出停机指令：当前正在执行的一步会安全完成后停止，后续步骤立即取消。",
                }

            # Not started yet (pending/approved): drop all pending proposals and mark cancelled immediately.
            flag.unlink(missing_ok=True)
            self._drop_remaining_pendings(rec["steps"], 0)
            rec["status"] = "cancelled"
            rec["cancelled_at_wall"] = time.time()
            rec["completed_count"] = 0
            if isinstance(rec.get("progress"), list) and rec["progress"]:
                for p in rec["progress"]:
                    p.update({"state": "cancelled", "finished_at_wall": time.time()})
            else:
                rec["progress"] = [
                    {"index": s["index"], "workflow_id": s["workflow_id"], "title": s["title"],
                     "state": "cancelled", "started_at_wall": None, "finished_at_wall": time.time(), "duration_s": None}
                    for s in rec["steps"]
                ]
            self._persist_plan(rec)
            try:
                self.service.ledger.append(plan_id, "voice_plan_cancelled", {
                    "plan_hash": rec["plan_hash"], "before_start": True, "code": "ERR_PLAN_CANCELLED_BY_USER",
                })
            except Exception:  # noqa: BLE001
                pass
            return {
                "status": "cancelled", "plan_id": plan_id, "cancelled_before_start": True,
                "message": "计划尚未开始执行，已全部取消并清理待确认项。",
            }

    def _check_cancel_before_step(self, rec: dict[str, Any], idx: int, completed_out: list[dict[str, Any]], total: int) -> dict[str, Any] | None:
        plan_id = str(rec["plan_id"])
        if not self._cancel_flag_path(plan_id).is_file():
            return None
        steps = rec["steps"]
        self._drop_remaining_pendings(steps, idx)
        if isinstance(rec.get("progress"), list):
            for j in range(idx, len(rec["progress"])):
                rec["progress"][j].update({"state": "cancelled", "finished_at_wall": time.time()})
        rec["status"] = "aborted"
        rec["aborted_at_step"] = idx
        rec["cancelled_by_user"] = True
        rec["completed_count"] = len(completed_out)
        self._persist_plan(rec)
        try:
            self.service.ledger.append(plan_id, "voice_plan_cancelled", {
                "plan_hash": rec["plan_hash"], "before_start": False, "stopped_at_step": idx,
                "completed_count": len(completed_out), "code": "ERR_PLAN_CANCELLED_BY_USER",
            })
        except Exception:  # noqa: BLE001
            pass
        skipped = [
            {"index": s["index"], "workflow_id": s["workflow_id"], "title": s["title"], "status": "cancelled"}
            for s in steps[idx:]
        ]
        return {
            "status": "aborted",
            "code": "ERR_PLAN_CANCELLED_BY_USER",
            "cancel_code": "ERR_PLAN_CANCELLED_BY_USER",
            "plan_id": plan_id,
            "plan_hash": rec["plan_hash"],
            "aborted_at_step": idx,
            "completed_count": len(completed_out),
            "total_steps": total,
            "completed_steps": completed_out,
            "skipped_steps": skipped,
            "message": f"已按停机指令取消：前 {len(completed_out)} 步已完成并保留记录，从第 {idx + 1} 步起的 {len(skipped)} 步已取消不再执行。",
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
            rec["current_step_index"] = None
            rec["progress"] = [
                {
                    "index": s["index"], "workflow_id": s["workflow_id"], "title": s["title"],
                    "state": "pending", "started_at_wall": None, "finished_at_wall": None, "duration_s": None,
                }
                for s in rec["steps"]
            ]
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
                cancelled_res = self._check_cancel_before_step(rec, idx, completed_out, total)
                if cancelled_res is not None:
                    return cancelled_res
                rec["current_step_index"] = idx
                rec["progress"][idx].update({"state": "running", "started_at_wall": time.time()})
                self._persist_plan(rec)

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
                        self._mark_step_done(rec, idx, "failed", code=str(res["code"]))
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
                    pv = s.get("preview") if isinstance(s.get("preview"), Mapping) else None
                    if pv and (pv.get("text_sha256") or pv.get("summary_text_sha256")):
                        expected_pv_sha = str(pv.get("text_sha256") or pv.get("summary_text_sha256") or "")
                        actual_sha = str(detail.get("text_sha256") or detail.get("summary_text_sha256") or "")
                        if actual_sha != expected_pv_sha:
                            self._mark_step_done(rec, idx, "failed", code="ERR_PLAN_PREVIEW_DRIFT")
                            drift_res = {"status": "failed", "code": "ERR_PLAN_PREVIEW_DRIFT"}
                            try:
                                self.service.ledger.append(str(rec["plan_id"]), "voice_plan_preview_drift", {
                                    "step_index": idx, "expected_sha256": expected_pv_sha, "actual_sha256": actual_sha,
                                })
                            except Exception:  # noqa: BLE001
                                pass
                            return self._finish_aborted(rec, idx, completed_out, s, drift_res, total)
                    self._mark_step_done(rec, idx, "completed")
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
                self._mark_step_done(rec, idx, "failed", code=str(res.get("code") or "ERR_PLAN_STEP_FAILED"))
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
            try:
                self._cancel_flag_path(plan_id).unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass

    def _mark_step_done(self, rec: dict[str, Any], idx: int, state: str, code: str | None = None) -> None:
        prog = rec.get("progress")
        if not isinstance(prog, list) or idx >= len(prog):
            return
        now = time.time()
        started = prog[idx].get("started_at_wall")
        prog[idx].update({
            "state": state,
            "finished_at_wall": now,
            "duration_s": round(max(0.0, now - float(started)), 3) if started else None,
        })
        if code:
            prog[idx]["code"] = code
        self._persist_plan(rec)

    @staticmethod
    def _status_view(rec: Mapping[str, Any]) -> dict[str, Any]:
        prog = rec.get("progress") if isinstance(rec.get("progress"), list) else []
        safe_progress = []
        for p in prog:
            if not isinstance(p, Mapping):
                continue
            safe_progress.append({
                "index": p.get("index"),
                "workflow_id": p.get("workflow_id"),
                "title": p.get("title"),
                "state": p.get("state", "pending"),
                "started_at_wall": p.get("started_at_wall"),
                "finished_at_wall": p.get("finished_at_wall"),
                "duration_s": p.get("duration_s"),
                **({"code": p["code"]} if p.get("code") else {}),
            })
        done_count = sum(1 for p in safe_progress if p["state"] == "completed")
        completed_out_len = rec.get("completed_count")
        completed_count = int(completed_out_len) if isinstance(completed_out_len, int) else done_count
        return {
            "status": rec.get("status"),
            "plan_id": rec.get("plan_id"),
            "plan_hash": rec.get("plan_hash"),
            "step_count": len(rec.get("steps") or []),
            "current_step_index": rec.get("current_step_index"),
            "completed_count": completed_count,
            "created_at": rec.get("created_wall"),
            "expires_at_wall": rec.get("expires_at_wall"),
            "completed_at": rec.get("completed_at_wall"),
            "aborted_at_step": rec.get("aborted_at_step"),
            "progress": safe_progress,
        }

    def get_plan_status(self, plan_id: str | None = None, limit: int = 10) -> dict[str, Any]:
        if plan_id is not None:
            if not isinstance(plan_id, str) or not _PLAN_ID_RE.fullmatch(plan_id):
                return {"status": "error", "code": "ERR_PLAN_ID_INVALID"}
            rec = self._load_plan(plan_id)
            if rec is None:
                return {"status": "error", "code": "ERR_PLAN_NOT_FOUND"}
            return self._status_view(rec)
        files = sorted(self.plan_dir.glob("plan-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        out = []
        seen = set()
        for f in files:
            if len(out) >= max(1, min(100, int(limit or 10))):
                break
            rec = self._load_plan(f.stem)
            if rec is None or rec.get("plan_id") in seen:
                continue
            seen.add(rec["plan_id"])
            view = self._status_view(rec)
            view["created_at"] = rec.get("created_wall")
            out.append(view)
        out.sort(key=lambda x: float(x.get("created_at") or 0), reverse=True)
        return {"status": "ok", "plans": out}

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
        if isinstance(rec.get("progress"), list):
            for j in range(idx + 1, len(rec["progress"])):
                rec["progress"][j].update({"state": "skipped", "finished_at_wall": time.time()})
        rec["completed_count"] = len(completed_out)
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
