"""Deterministic voice-draft -> registered workflow routing and execution gate.

Voice transcripts are untrusted drafts. This module maps a draft to one
registered workflow in the signed manifest, shows the exact proposed
action, binds the run to a run_id and input hash, and requires an explicit
confirmation token (plus a matching WorkflowGrant for R2) before any
executor is called. After execution the executor's independent readback is
recorded in the redacted JSONL evidence ledger alongside voice provenance
(hashes and draft id only; raw transcript text is never persisted here).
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
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ..actions import Action, RiskLevel
from ..errors import DuplicateRunError
from ..evidence import EvidenceWriter
from ..grants import CODE_FORBIDDEN, CODE_WORKFLOW_GRANT, PolicyEngine, WorkflowGrant

DEFAULT_MANIFEST = Path(__file__).resolve().parents[3] / "workflows" / "hermass" / "v1" / "manifest.json"
DEFAULT_VIDEO_MANIFEST = Path(__file__).resolve().parents[3] / "workflows" / "video" / "v1" / "manifest.json"
DEFAULT_MEETING_MANIFEST = Path(__file__).resolve().parents[3] / "workflows" / "meeting" / "v1" / "manifest.json"
DEFAULT_PROPOSAL_TTL_S = 600.0
_STRATEGY_INPUT_WORKFLOWS = frozenset({"H04", "H05", "H06", "H07", "H08", "H10"})
VOICE_WORKFLOW_BOUNDARY = (
    "Voice transcript is an untrusted user draft and never authorizes a side "
    "effect by itself. The proposed workflow, run_id and input_hash must be "
    "shown to the user; execution requires explicit confirmed=true plus the "
    "confirmation token, and R2 additionally requires an exact WorkflowGrant. "
    "R3/R4 remain prohibited."
)

WORKFLOW_ALIASES: dict[str, tuple[str, ...]] = {
    "H01": ("打开模板库", "模板库", "策略模板", "模板列表", "open templates"),
    "H02": ("打开新手指南", "新手指南", "入门指南", "新手引导", "getting started"),
    "H03": ("冻结样例输入", "样例输入", "浏览器输入", "不发送", "冻结输入"),
    "H04": ("确定性编译", "编译策略", "编译", "compile"),
    "H05": ("红线校验", "红线", "校验", "validate"),
    "H06": ("条件命中预览", "条件命中", "命中预览", "预览", "preview"),
    "H07": ("轻量回测", "回测", "backtest"),
    "H08": ("独立证据回放", "独立证据", "证据回放", "回放证据", "evidence"),
    "H09": ("模板对比报告", "模板对比", "对比报告", "compare"),
    "H10": ("报告本地导出", "本地导出", "导出报告", "export report"),
}


def _canonical_hash(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def _redact_mismatch_sample(text: str) -> str:
    sample = re.sub(
        r"(?:密码|口令|验证码|身份证|银行卡|手机号|账号|token|password|secret|api[_-]?key)"
        r"\s*[:：=是为]?\s*\S+",
        "[REDACTED]",
        text,
        flags=re.IGNORECASE,
    )
    sample = re.sub(r"\d{6,}", "[NUM]", sample)
    sample = re.sub(r"[A-Za-z0-9_-]{20,}", "[TOKEN]", sample)
    sample = re.sub(r"\s+", " ", sample).strip()
    return sample[:80]


def default_manifest_paths() -> list[Path]:
    env_multi = os.environ.get("WORKBENCH_ACTION_MANIFESTS", "").strip()
    if env_multi:
        return [Path(part).expanduser() for part in env_multi.split(":") if part.strip()]
    env_single = os.environ.get("WORKBENCH_ACTION_MANIFEST", "").strip()
    if env_single:
        return [Path(env_single).expanduser()]
    return [path for path in (DEFAULT_MANIFEST, DEFAULT_VIDEO_MANIFEST, DEFAULT_MEETING_MANIFEST) if path.is_file()]


@dataclass(frozen=True)
class RegisteredWorkflow:
    workflow_id: str
    title: str
    risk: RiskLevel
    entry: str
    workflow_input: Mapping[str, Any]
    workflow_key: str
    connector_version: str
    manifest_digest: str
    aliases: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    negative_patterns: tuple[str, ...] = ()


def _validate_patterns(values: Any, field: str) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = (values,)
    if not isinstance(values, (list, tuple)) or len(values) > 32:
        raise ValueError(f"manifest {field} must be a list of up to 32 regex strings")
    out: list[str] = []
    for value in values:
        text = str(value)
        if not text or len(text) > 300:
            raise ValueError(f"manifest {field} pattern empty or too long")
        try:
            re.compile(text)
        except re.error as exc:
            raise ValueError(f"invalid {field} regex: {exc}") from exc
        out.append(text)
    return tuple(out)


class WorkflowCatalog:
    def __init__(
        self,
        manifest_path: Path | str | None = None,
        manifest_paths: list[Path | str] | tuple[Path | str, ...] | None = None,
    ):
        if manifest_path is not None:
            paths = [Path(manifest_path)]
        elif manifest_paths is not None:
            paths = [Path(p) for p in manifest_paths]
        else:
            paths = default_manifest_paths()
        if not paths:
            raise ValueError("no manifest paths configured")
        self.manifest_paths = paths
        self.manifest_path = paths[0]
        workflows: dict[str, RegisteredWorkflow] = {}
        first_meta: tuple[str, str, str] | None = None
        for path in paths:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("schema_version") != 1:
                raise ValueError("unsupported manifest schema_version")
            pack_key = str(raw.get("workflow_id") or "")
            pack_version = str(raw.get("connector_version") or "")
            if not pack_key or not pack_version:
                raise ValueError("manifest missing workflow_id or connector_version")
            pack_digest = _canonical_hash(raw)
            if first_meta is None:
                first_meta = (pack_key, pack_version, pack_digest)
            for item in raw.get("workflows", []):
                workflow_id = str(item["id"])
                if workflow_id in workflows:
                    raise ValueError(f"duplicate workflow id across manifests: {workflow_id}")
                risk_value = int(item["risk"])
                if risk_value < 0 or risk_value > 4:
                    raise ValueError("workflow risk out of range")
                manifest_aliases = item.get("aliases") or ()
                if isinstance(manifest_aliases, str):
                    manifest_aliases = (manifest_aliases,)
                aliases = tuple(dict.fromkeys(
                    str(alias).strip()
                    for alias in (*manifest_aliases, *WORKFLOW_ALIASES.get(workflow_id, ()))
                    if str(alias).strip()
                ))
                workflows[workflow_id] = RegisteredWorkflow(
                    workflow_id=workflow_id,
                    title=str(item["title"]),
                    risk=RiskLevel(risk_value),
                    entry=str(item.get("entry", "")),
                    workflow_input=dict(item.get("input", {})),
                    workflow_key=pack_key,
                    connector_version=pack_version,
                    manifest_digest=pack_digest,
                    aliases=aliases,
                    patterns=_validate_patterns(item.get("patterns"), "patterns"),
                    negative_patterns=_validate_patterns(
                        item.get("negative_patterns"), "negative_patterns"
                    ),
                )
        if not workflows:
            raise ValueError("manifest has no workflows")
        assert first_meta is not None
        self.workflow_key, self.connector_version, self.manifest_digest = first_meta
        self.workflows = workflows

    def get(self, workflow_id: str) -> RegisteredWorkflow | None:
        return self.workflows.get(workflow_id)


@dataclass(frozen=True)
class MatchResult:
    status: str  # matched | no_match | ambiguous
    workflow_id: str | None
    candidates: tuple[str, ...]
    score: int


_GENERIC_ENTRY_TOKENS = frozenset({
    "api", "strategy", "lab", "v1", "id", "get", "post", "put", "delete",
})


def _derived_terms(workflow: RegisteredWorkflow) -> tuple[str, ...]:
    terms: list[str] = []
    title = _normalize_text(workflow.title)
    if len(title) >= 2:
        terms.append(title)
    for part in re.split(r"[（）()/、,，:：\s]+", title):
        if len(part) >= 2:
            terms.append(part)
    for remainder in re.sub(
        r"^(?:打开|导出|查看|生成|进行|获取|显示|创建|运行|启动|执行|冻结|做)",
        "",
        title,
    ).split("|"):
        if len(remainder) >= 2:
            terms.append(remainder)
    entry = workflow.entry
    for token in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", entry):
        lowered = token.lower()
        if lowered in _GENERIC_ENTRY_TOKENS:
            continue
        terms.append(lowered)
    return tuple(dict.fromkeys(terms))


_DIGIT_CN_FORMS = {
    "0": ("0", "零", "〇"),
    "1": ("1", "一"),
    "2": ("2", "二", "两"),
    "3": ("3", "三"),
    "4": ("4", "四"),
    "5": ("5", "五"),
    "6": ("6", "六"),
    "7": ("7", "七"),
    "8": ("8", "八"),
    "9": ("9", "九"),
}
_NUM_CN_WORDS = {
    1: "一", 2: "二", 3: "三", 4: "四", 5: "五",
    6: "六", 7: "七", 8: "八", 9: "九", 10: "十",
}
_SPOKEN_ID_CACHE: dict[str, re.Pattern[str]] = {}


def _workflow_id_pattern(workflow_id: str) -> re.Pattern[str]:
    cached = _SPOKEN_ID_CACHE.get(workflow_id)
    if cached is not None:
        return cached
    lowered = workflow_id.lower()
    m = re.fullmatch(r"([A-Za-z]+)(\d{1,3})", workflow_id)
    variants: set[str] = {lowered}
    if m:
        letters = m.group(1).lower()
        raw_digits = m.group(2)
        num = int(raw_digits)
        variants.add(f"{letters}{num}")
        per_digit = [_DIGIT_CN_FORMS[ch] for ch in raw_digits]
        import itertools

        for combo in itertools.product(*per_digit):
            variants.add(letters + "".join(combo))
            if "零" in combo:
                variants.add(letters + "".join(combo).replace("零", "〇"))
        if num in _NUM_CN_WORDS:
            variants.add(f"{letters}{_NUM_CN_WORDS[num]}")
        if num == 2:
            variants.add(f"{letters}两")
    ordered = sorted((v for v in variants if len(v) >= 2), key=lambda s: (-len(s), s))
    body = "|".join(re.escape(v) for v in ordered)
    pattern = re.compile(rf"(?<![a-z0-9])(?:{body})(?![a-z0-9])")
    _SPOKEN_ID_CACHE[workflow_id] = pattern
    return pattern


def match_workflow(text: str, catalog: WorkflowCatalog) -> MatchResult:
    normalized = _normalize_text(text or "")
    scores: dict[str, int] = {}
    for workflow_id, workflow in catalog.workflows.items():
        score = 0
        if _workflow_id_pattern(workflow_id).search(normalized):
            score += 10
        title = _normalize_text(workflow.title)
        if len(title) >= 2 and title in normalized:
            score += 5
        for alias in workflow.aliases:
            alias_n = _normalize_text(alias)
            if alias_n and alias_n in normalized:
                score += 2 if " " in alias_n or len(alias_n) >= 5 else 1
        for term in _derived_terms(workflow):
            if term == title:
                continue
            if len(term) >= 2 and term in normalized:
                score += 2 if len(term) >= 4 else 1
        if workflow.patterns:
            negated = any(re.search(p, normalized) for p in workflow.negative_patterns)
            if not negated and any(re.search(p, normalized) for p in workflow.patterns):
                score += 5
        if score:
            scores[workflow_id] = score
    if not scores:
        return MatchResult("no_match", None, (), 0)
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    top_id, top_score = ranked[0]
    tied = [workflow_id for workflow_id, score in ranked if score == top_score]
    if len(tied) > 1:
        return MatchResult("ambiguous", None, tuple(tied), top_score)
    return MatchResult("matched", top_id, (top_id,), top_score)


@dataclass
class _PendingProposal:
    workflow: RegisteredWorkflow
    run_id: str
    input_hash: str
    confirm_token: str
    voice_draft_id: str | None
    voice_text_sha256: str
    created_monotonic: float | None
    expires_at_wall: float
    issued_grant: dict[str, Any] | None = None

    def summary(self, *, expires_in_s: float) -> dict[str, Any]:
        workflow = self.workflow
        return {
            "status": "pending",
            "run_id": self.run_id,
            "workflow_id": workflow.workflow_id,
            "title": workflow.title,
            "risk": int(workflow.risk),
            "risk_code": f"R{int(workflow.risk)}",
            "workflow_key": workflow.workflow_key,
            "connector_version": workflow.connector_version,
            "entry": workflow.entry,
            "proposed_action": {
                "workflow_id": workflow.workflow_id,
                "title": workflow.title,
                "entry": workflow.entry,
                "input": dict(workflow.workflow_input),
            },
            "input_hash": self.input_hash,
            "voice_draft_id": self.voice_draft_id,
            "voice_text_sha256": self.voice_text_sha256,
            "expires_in_s": max(0.0, expires_in_s),
            "grant_required": workflow.risk >= RiskLevel.R2,
            "grant_issued": self.issued_grant is not None,
        }


class VoiceWorkflowService:
    def __init__(
        self,
        *,
        manifest_path: Path | str | None = None,
        manifest_paths: list[Path | str] | tuple[Path | str, ...] | None = None,
        ledger_path: Path | str | None = None,
        pending_dir: Path | str | None = None,
        mismatch_path: Path | str | None = None,
        executor: Callable[[RegisteredWorkflow, str, str], Mapping[str, Any]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        proposal_ttl_s: float = DEFAULT_PROPOSAL_TTL_S,
        ledger_max_bytes: int | None = None,
    ):
        self.catalog = WorkflowCatalog(manifest_path, manifest_paths=manifest_paths)
        self.ledger_path = Path(ledger_path or default_voice_ledger_path()).expanduser()
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.ledger_path.parent.chmod(0o700)
        except OSError:
            pass
        try:
            self.ledger_path.chmod(0o600)
        except OSError:
            pass
        if ledger_max_bytes is not None:
            self.ledger_max_bytes = max(1024, int(ledger_max_bytes))
        else:
            raw_limit = os.environ.get("WORKBENCH_VOICE_EVIDENCE_MAX_BYTES", "")
            try:
                self.ledger_max_bytes = max(1024, int(raw_limit)) if raw_limit else 5_000_000
            except ValueError:
                self.ledger_max_bytes = 5_000_000
        self._rotate_ledger_if_needed()
        self.ledger = EvidenceWriter(self.ledger_path)
        if mismatch_path is not None:
            self.mismatch_path = Path(mismatch_path)
        elif ledger_path is not None:
            self.mismatch_path = self.ledger_path.parent / "mismatches.jsonl"
        else:
            self.mismatch_path = default_mismatch_path()
        self.mismatch_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.mismatches = EvidenceWriter(self.mismatch_path)
        if pending_dir is not None:
            self.pending_dir = Path(pending_dir).expanduser()
        elif ledger_path is not None:
            self.pending_dir = self.ledger_path.parent / "pending"
        else:
            self.pending_dir = default_pending_dir()
        self.pending_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.pending_dir.chmod(0o700)
        except OSError:
            pass
        self._executor = executor
        self._clock = clock
        self._proposal_ttl_s = float(proposal_ttl_s)
        self._pending: dict[str, _PendingProposal] = {}
        self._lock = threading.RLock()

    def _rotate_ledger_if_needed(self) -> bool:
        if not self.ledger_path.is_file():
            return False
        try:
            if self.ledger_path.stat().st_size <= self.ledger_max_bytes:
                return False
        except OSError:
            return False
        backup = self.ledger_path.with_name(self.ledger_path.name + ".1")
        try:
            os.replace(self.ledger_path, backup)
            os.chmod(backup, 0o600)
            return True
        except OSError:
            return False

    @staticmethod
    def _valid_run_id(run_id: Any) -> bool:
        return isinstance(run_id, str) and bool(
            re.fullmatch(r"[A-Za-z0-9_-]{4,80}", run_id)
        )

    def _pending_file(self, run_id: str) -> Path:
        return self.pending_dir / f"{run_id}.json"

    def _persist_pending(self, pending: _PendingProposal) -> None:
        payload = {
            "schema_version": 1,
            "run_id": pending.run_id,
            "workflow_id": pending.workflow.workflow_id,
            "workflow_key": pending.workflow.workflow_key,
            "connector_version": pending.workflow.connector_version,
            "workflow_input": dict(pending.workflow.workflow_input),
            "input_hash": pending.input_hash,
            "confirm_token": pending.confirm_token,
            "voice_draft_id": pending.voice_draft_id,
            "voice_text_sha256": pending.voice_text_sha256,
            "expires_at_wall": pending.expires_at_wall,
            "issued_grant": pending.issued_grant,
        }
        fd, tmp = tempfile.mkstemp(
            dir=self.pending_dir, prefix=f"{pending.run_id}.", suffix=".tmp"
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, self._pending_file(pending.run_id))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _proposal_from_payload(self, raw: Mapping[str, Any]) -> _PendingProposal | None:
        if raw.get("schema_version") != 1:
            return None
        workflow_id = str(raw.get("workflow_id") or "")
        workflow = self.catalog.get(workflow_id)
        if workflow is None:
            return None
        run_id = str(raw.get("run_id") or "")
        input_hash = str(raw.get("input_hash") or "")
        confirm_token = str(raw.get("confirm_token") or "")
        voice_text_sha256 = str(raw.get("voice_text_sha256") or "")
        if not self._valid_run_id(run_id) or not confirm_token or len(confirm_token) < 16:
            return None
        if workflow.workflow_key != raw.get("workflow_key"):
            return None
        if workflow.connector_version != raw.get("connector_version"):
            return None
        stored_input = raw.get("workflow_input", dict(workflow.workflow_input))
        if not isinstance(stored_input, dict):
            return None
        allowed_keys = set(workflow.workflow_input)
        if workflow.workflow_id in _STRATEGY_INPUT_WORKFLOWS:
            allowed_keys.add("message")
        if not set(stored_input) <= allowed_keys:
            return None
        if "message" in stored_input and (
            not isinstance(stored_input["message"], str)
            or not stored_input["message"].strip()
            or len(stored_input["message"]) > 4000
        ):
            return None
        if "template_ids" in stored_input and (
            not isinstance(stored_input["template_ids"], list)
            or not all(isinstance(item, str) for item in stored_input["template_ids"])
        ):
            return None
        for date_key in ("start_date", "end_date"):
            if date_key in stored_input and (
                not isinstance(stored_input[date_key], str)
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", stored_input[date_key])
            ):
                return None
        if workflow.workflow_key == "video-v1":
            for text_key in ("prompt", "text"):
                if text_key in stored_input and (
                    not isinstance(stored_input[text_key], str)
                    or not stored_input[text_key].strip()
                    or len(stored_input[text_key]) > 2000
                ):
                    return None
            if "duration_s" in stored_input and (
                isinstance(stored_input["duration_s"], bool)
                or not isinstance(stored_input["duration_s"], int)
                or not 2 <= stored_input["duration_s"] <= 7
            ):
                return None
            if "ratio" in stored_input and stored_input["ratio"] not in ("16:9", "9:16", "1:1"):
                return None
            if "quality" in stored_input and stored_input["quality"] not in ("quick", "balanced"):
                return None
            if "voice" in stored_input and stored_input["voice"] not in (
                "ryan", "aiden", "serena", "vivian", "uncle_fu",
                "dylan", "eric", "ono_anna", "sohee",
            ):
                return None
            if "style" in stored_input and stored_input["style"] not in (
                "natural", "warm", "excited", "deadpan",
                "dramatic", "whisper", "sad", "angry",
            ):
                return None
        expected_hash = _canonical_hash({
            "workflow_key": workflow.workflow_key,
            "workflow_id": workflow.workflow_id,
            "connector_version": workflow.connector_version,
            "input": stored_input,
        })
        if input_hash != expected_hash:
            return None
        if len(voice_text_sha256) != 64:
            return None
        try:
            expires_at_wall = float(raw.get("expires_at_wall"))
        except (TypeError, ValueError):
            return None
        issued_grant = raw.get("issued_grant")
        if issued_grant is not None and not isinstance(issued_grant, dict):
            return None
        draft_id = raw.get("voice_draft_id")
        return _PendingProposal(
            workflow=replace(workflow, workflow_input=stored_input),
            run_id=run_id,
            input_hash=input_hash,
            confirm_token=confirm_token,
            voice_draft_id=str(draft_id) if draft_id is not None else None,
            voice_text_sha256=voice_text_sha256,
            created_monotonic=None,
            expires_at_wall=expires_at_wall,
            issued_grant=issued_grant,
        )

    def _is_expired(self, pending: _PendingProposal) -> bool:
        if pending.created_monotonic is not None and (
            self._clock() - pending.created_monotonic > self._proposal_ttl_s
        ):
            return True
        return time.time() > pending.expires_at_wall

    def _drop_pending(self, run_id: str) -> None:
        self._pending.pop(run_id, None)
        self._pending_file(run_id).unlink(missing_ok=True)

    def _resolve_pending(self, run_id: str) -> tuple[_PendingProposal | None, bool]:
        if not self._valid_run_id(run_id):
            return None, False
        pending = self._pending.get(run_id)
        if pending is not None:
            if self._is_expired(pending):
                self._drop_pending(run_id)
                return None, True
            return pending, False
        path = self._pending_file(run_id)
        if not path.is_file():
            return None, False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, False
        if not isinstance(raw, Mapping):
            return None, False
        try:
            expired = float(raw.get("expires_at_wall")) < time.time()
        except (TypeError, ValueError):
            expired = False
        if expired:
            path.unlink(missing_ok=True)
            return None, True
        loaded = self._proposal_from_payload(raw)
        if loaded is None:
            return None, False
        return loaded, False

    def list_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            results: dict[str, dict[str, Any]] = {}
            for run_id in list(self._pending):
                pending, _ = self._resolve_pending(run_id)
                if pending is not None:
                    results[run_id] = self._summary(pending)
            if self.pending_dir.is_dir():
                for path in sorted(self.pending_dir.glob("*.json")):
                    run_id = path.stem
                    if run_id in results:
                        continue
                    pending, _ = self._resolve_pending(run_id)
                    if pending is not None:
                        results[run_id] = self._summary(pending)
            return list(results.values())

    def describe_pending(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            pending, expired = self._resolve_pending(run_id)
            if pending is None:
                return {
                    "status": "error",
                    "code": "ERR_VOICE_PROPOSAL_EXPIRED" if expired
                    else "ERR_VOICE_PROPOSAL_NOT_FOUND",
                }
            return self._summary(pending)

    def _summary(self, pending: _PendingProposal) -> dict[str, Any]:
        remaining = pending.expires_at_wall - time.time()
        if pending.created_monotonic is not None:
            remaining = min(
                remaining,
                self._proposal_ttl_s - (self._clock() - pending.created_monotonic),
            )
        return pending.summary(expires_in_s=remaining)

    def prepare(
        self,
        text: str,
        draft_id: str | None = None,
        workflow_id: str | None = None,
        param_overrides: Mapping[str, Any] | None = None,
        override_sources: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        if workflow_id is not None:
            if not isinstance(workflow_id, str) or not workflow_id.strip():
                return {"status": "error", "code": "unknown_workflow_id"}
            explicit_id = workflow_id.strip()
            workflow = self.catalog.get(explicit_id)
            if workflow is None:
                self._log_mismatch(
                    status="no_match", candidates=[], text=str(text or ""), draft_id=draft_id
                )
                return {
                    "status": "error",
                    "code": "unknown_workflow_id",
                    "workflow_id": explicit_id,
                    "boundary": VOICE_WORKFLOW_BOUNDARY,
                }
            if text is not None and not isinstance(text, str):
                return {"status": "error", "code": "invalid_transcript"}
            normalized_text = (text or "").strip()
            if len(normalized_text) > 16_000:
                return {"status": "error", "code": "invalid_transcript"}
            match_status = "explicit_workflow_id"
        else:
            if not isinstance(text, str) or not text.strip():
                return {"status": "error", "code": "invalid_transcript"}
            if len(text) > 16_000:
                return {"status": "error", "code": "invalid_transcript"}
            normalized_text = text.strip()
            match = match_workflow(normalized_text, self.catalog)
            if match.status != "matched":
                self._log_mismatch(
                    status=match.status,
                    candidates=list(match.candidates),
                    text=normalized_text,
                    draft_id=draft_id,
                )
                return {
                    "status": match.status,
                    "candidates": list(match.candidates),
                    "boundary": VOICE_WORKFLOW_BOUNDARY,
                }
            assert match.workflow_id is not None
            workflow = self.catalog.workflows[match.workflow_id]
            match_status = "matched"
        if workflow.risk >= RiskLevel.R3:
            return {
                "status": "manual_takeover" if workflow.risk == RiskLevel.R3 else "forbidden",
                "workflow_id": workflow.workflow_id,
                "title": workflow.title,
                "risk": int(workflow.risk),
                "risk_code": f"R{int(workflow.risk)}",
                "code": CODE_FORBIDDEN,
                "requires_human": workflow.risk == RiskLevel.R3,
                "executable": False,
                "boundary": VOICE_WORKFLOW_BOUNDARY,
            }
        from .param_extraction import extract_workflow_params

        extraction = extract_workflow_params(workflow, normalized_text)
        effective_input = dict(extraction["input"])
        parsed_params = list(extraction["parsed_params"])
        param_warnings = list(extraction["warnings"])
        if param_overrides:
            allowed_keys = set(workflow.workflow_input.keys())
            unknown = sorted(str(k) for k in param_overrides if k not in allowed_keys)
            if unknown:
                return {"status": "error", "code": "ERR_PARAM_OVERRIDE_UNKNOWN", "fields": unknown}
            override_set = {str(k) for k in param_overrides}
            for k in override_set:
                effective_input[k] = param_overrides[k]
            replaced_params: list[dict[str, Any]] = []
            seen_fields: set[str] = set()
            for item in parsed_params:
                fld = str(item.get("field"))
                if fld in override_set:
                    val = effective_input[fld]
                    replaced_params.append({
                        "field": fld, "label": item.get("label", fld),
                        "value": val, "display": str(val),
                        "source": str((override_sources or {}).get(fld) or "plan_inherited"),
                    })
                    seen_fields.add(fld)
                else:
                    replaced_params.append(item)
            for fld in sorted(override_set - seen_fields):
                val = effective_input[fld]
                replaced_params.append({
                    "field": fld, "label": fld, "value": val, "display": str(val),
                    "source": str((override_sources or {}).get(fld) or "plan_inherited"),
                })
            parsed_params = replaced_params
        workflow = replace(workflow, workflow_input=effective_input)
        run_id = f"voice-{secrets.token_hex(8)}"
        input_hash = _canonical_hash({
            "workflow_key": workflow.workflow_key,
            "workflow_id": workflow.workflow_id,
            "connector_version": workflow.connector_version,
            "input": dict(workflow.workflow_input),
        })
        voice_text_sha256 = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
        confirm_token = "ct_" + secrets.token_urlsafe(24)
        with self._lock:
            if not self._pending and not any(self.pending_dir.glob("*.json")):
                if self._rotate_ledger_if_needed():
                    self.ledger = EvidenceWriter(self.ledger_path)
        pending = _PendingProposal(
            workflow=workflow,
            run_id=run_id,
            input_hash=input_hash,
            confirm_token=confirm_token,
            voice_draft_id=draft_id,
            voice_text_sha256=voice_text_sha256,
            created_monotonic=self._clock(),
            expires_at_wall=time.time() + self._proposal_ttl_s,
        )
        with self._lock:
            self._pending[run_id] = pending
            self._persist_pending(pending)
        self.ledger.append(run_id, "voice_draft_received", {
            "voice_draft_id": draft_id,
            "voice_text_sha256": voice_text_sha256,
            "match_status": match_status,
        })
        self.ledger.append(run_id, "voice_workflow_proposed", {
            "workflow_id": workflow.workflow_id,
            "title": workflow.title,
            "risk": int(workflow.risk),
            "risk_code": f"R{int(workflow.risk)}",
            "workflow_key": workflow.workflow_key,
            "connector_version": workflow.connector_version,
            "input_hash": input_hash,
            "voice_draft_id": draft_id,
            "voice_text_sha256": voice_text_sha256,
            "param_sources": [
                {"field": item.get("field"), "source": item.get("source")}
                for item in parsed_params
            ],
            "param_warning_count": len(param_warnings),
        })
        params_from_voice = any(
            str(item.get("source", "")).startswith("voice") for item in parsed_params
        )
        proposal = {
            "status": "needs_confirmation",
            "workflow_id": workflow.workflow_id,
            "title": workflow.title,
            "risk": int(workflow.risk),
            "risk_code": f"R{int(workflow.risk)}",
            "risk_allowed_automatically": workflow.risk <= RiskLevel.R1,
            "workflow_key": workflow.workflow_key,
            "connector_version": workflow.connector_version,
            "entry": workflow.entry,
            "proposed_action": {
                "workflow_id": workflow.workflow_id,
                "title": workflow.title,
                "entry": workflow.entry,
                "input": dict(workflow.workflow_input),
            },
            "parsed_params": parsed_params,
            "param_warnings": param_warnings,
            "params_source": "voice" if params_from_voice else "manifest_default",
            "input_hash": input_hash,
            "run_id": run_id,
            "confirm_token": confirm_token,
            "confirmation_required": True,
            "grant_required": workflow.risk >= RiskLevel.R2,
            "voice_draft_id": draft_id,
            "voice_text_sha256": voice_text_sha256,
            "expires_in_s": self._proposal_ttl_s,
            "boundary": VOICE_WORKFLOW_BOUNDARY,
        }
        from .voice_messages import build_confirmation_card

        proposal["confirmation"] = build_confirmation_card(proposal)
        return proposal

    def _log_mismatch(
        self, *, status: str, candidates: list[str], text: str, draft_id: str | None
    ) -> None:
        sample = _redact_mismatch_sample(text)
        payload = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "candidates": candidates,
            "voice_draft_id": draft_id,
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "text_length": len(text),
            "sample_excerpt": sample,
        }
        try:
            self.mismatches.append(f"mismatch-{secrets.token_hex(8)}", "voice_mismatch", payload)
        except Exception:  # noqa: BLE001 - mismatch logging must not break matching
            pass

    def list_mismatches(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self.mismatch_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.mismatch_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("event") != "voice_mismatch":
                continue
            payload = row.get("payload") or {}
            rows.append({
                "created_at": payload.get("created_at"),
                "status": payload.get("status"),
                "candidates": payload.get("candidates") or [],
                "voice_draft_id": payload.get("voice_draft_id"),
                "text_sha256": payload.get("text_sha256"),
                "text_length": payload.get("text_length"),
                "sample_excerpt": payload.get("sample_excerpt"),
            })
        return rows[-max(1, int(limit)):]

    def execute(
        self,
        *,
        run_id: str,
        confirm_token: str,
        confirmed: bool = False,
        grant: WorkflowGrant | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        claim_path = self.pending_dir / f"{run_id}.executing"
        with self._lock:
            pending, expired = self._resolve_pending(run_id)
            if pending is None:
                return {
                    "status": "error",
                    "code": "ERR_VOICE_PROPOSAL_EXPIRED" if expired
                    else "ERR_VOICE_PROPOSAL_NOT_FOUND",
                }
            if confirmed is not True:
                return {"status": "awaiting_confirmation", "code": "ERR_CONFIRMATION_REQUIRED", "run_id": run_id}
            if not isinstance(confirm_token, str) or not hmac.compare_digest(confirm_token, pending.confirm_token):
                return {"status": "error", "code": "ERR_CONFIRMATION_TOKEN"}
            workflow = pending.workflow
            action = Action(
                lines=(f"workflow:{workflow.workflow_id}",),
                risk=workflow.risk,
                run_id=run_id,
                input_hash=pending.input_hash,
            )
            parsed_grant = _coerce_grant(grant)
            decision = PolicyEngine(workflow.workflow_key, workflow.connector_version).authorize(
                action, grant=parsed_grant
            )
            if not decision.allowed:
                try:
                    self.ledger.append(run_id, "voice_policy_denied", {
                        "workflow_id": workflow.workflow_id,
                        "code": decision.code,
                        "requires_human": decision.requires_human,
                        "input_hash": pending.input_hash,
                    })
                except DuplicateRunError:
                    pass
                status = "forbidden" if decision.code == CODE_FORBIDDEN else "awaiting_grant"
                return {
                    "status": status,
                    "code": decision.code,
                    "requires_human": decision.requires_human,
                    "run_id": run_id,
                    "workflow_id": workflow.workflow_id,
                    "input_hash": pending.input_hash,
                }
            if self._executor is None:
                from . import video_executor as _ve

                self._executor = _ve.MultiPackExecutor()
            if self._executor is None:
                return {
                    "status": "error",
                    "code": "ERR_VOICE_EXECUTOR_UNAVAILABLE",
                    "run_id": run_id,
                    "workflow_id": workflow.workflow_id,
                }
            try:
                claim_fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                return {"status": "error", "code": "ERR_VOICE_PROPOSAL_NOT_FOUND"}
            else:
                os.close(claim_fd)
            self._pending.pop(run_id, None)
            self._pending_file(run_id).unlink(missing_ok=True)
        try:
            return self._execute_claimed(
                pending=pending,
                workflow=workflow,
                run_id=run_id,
                parsed_grant=parsed_grant,
            )
        finally:
            claim_path.unlink(missing_ok=True)

    def _execute_claimed(
        self,
        *,
        pending: _PendingProposal,
        workflow: RegisteredWorkflow,
        run_id: str,
        parsed_grant: WorkflowGrant | None,
    ) -> dict[str, Any]:
        self.ledger.append(run_id, "started", {
            "workflow_id": workflow.workflow_id,
            "risk": int(workflow.risk),
            "workflow_key": workflow.workflow_key,
            "connector_version": workflow.connector_version,
            "input_hash": pending.input_hash,
            "voice_draft_id": pending.voice_draft_id,
            "voice_text_sha256": pending.voice_text_sha256,
            "grant_binding": _grant_binding(parsed_grant),
        })
        try:
            outcome = self._executor(workflow, run_id, pending.input_hash)
        except Exception as exc:  # noqa: BLE001 - fail closed, never retry
            code = getattr(exc, "code", type(exc).__name__)
            self.ledger.append(run_id, "failed", {
                "workflow_id": workflow.workflow_id,
                "error": code,
            })
            return {
                "status": "failed",
                "code": code,
                "run_id": run_id,
                "workflow_id": workflow.workflow_id,
            }
        detail = outcome.get("detail") if isinstance(outcome, Mapping) else None
        readback = outcome.get("readback") if isinstance(outcome, Mapping) else None
        if not isinstance(detail, Mapping) or not isinstance(readback, Mapping) \
                or readback.get("verified") is not True:
            self.ledger.append(run_id, "failed", {
                "workflow_id": workflow.workflow_id,
                "error": "ERR_READBACK_FAILED",
            })
            return {
                "status": "failed",
                "code": "ERR_READBACK_FAILED",
                "run_id": run_id,
                "workflow_id": workflow.workflow_id,
            }
        self.ledger.append(run_id, "readback", {
            "workflow_id": workflow.workflow_id,
            "input_hash": pending.input_hash,
            "readback": dict(readback),
        })
        self.ledger.append(run_id, "finished", {
            "workflow_id": workflow.workflow_id,
            "input_hash": pending.input_hash,
            "detail": dict(detail),
            "readback_verified": True,
        })
        return {
            "status": "completed",
            "run_id": run_id,
            "workflow_id": workflow.workflow_id,
            "input_hash": pending.input_hash,
            "detail": dict(detail),
            "readback": dict(readback),
            "evidence_logged": True,
        }

    def approve(
        self,
        *,
        run_id: str,
        confirm_token: str,
        approved: bool = False,
        ttl_s: float = 300.0,
    ) -> dict[str, Any]:
        """Issue a short-lived WorkflowGrant after explicit user approval.

        This only exists for R2 proposals bound to the exact proposal
        run_id/input_hash; R0/R1 need no grant and R3/R4 are always refused.
        Callers must present this to the human and use approved=true only
        after the user explicitly confirms the displayed proposal.
        """
        with self._lock:
            pending, expired = self._resolve_pending(run_id)
            if pending is None:
                return {
                    "status": "error",
                    "code": "ERR_VOICE_PROPOSAL_EXPIRED" if expired
                    else "ERR_VOICE_PROPOSAL_NOT_FOUND",
                }
            if approved is not True:
                return {
                    "status": "awaiting_confirmation",
                    "code": "ERR_CONFIRMATION_REQUIRED",
                    "run_id": run_id,
                }
            if not isinstance(confirm_token, str) or not hmac.compare_digest(
                confirm_token, pending.confirm_token
            ):
                return {"status": "error", "code": "ERR_CONFIRMATION_TOKEN"}
            workflow = pending.workflow
            if workflow.risk >= RiskLevel.R3:
                return {
                    "status": "forbidden",
                    "code": CODE_FORBIDDEN,
                    "requires_human": workflow.risk == RiskLevel.R3,
                    "run_id": run_id,
                    "workflow_id": workflow.workflow_id,
                }
            if workflow.risk <= RiskLevel.R1:
                return {
                    "status": "not_required",
                    "grant_required": False,
                    "run_id": run_id,
                    "workflow_id": workflow.workflow_id,
                    "input_hash": pending.input_hash,
                }
            if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or ttl_s <= 0:
                return {"status": "error", "code": "ERR_VOICE_GRANT_TTL"}
            ttl = max(30.0, min(3600.0, float(ttl_s)))
            if pending.issued_grant is not None:
                return {
                    "status": "grant_issued",
                    "grant_required": True,
                    "run_id": run_id,
                    "workflow_id": workflow.workflow_id,
                    "input_hash": pending.input_hash,
                    "grant": dict(pending.issued_grant),
                }
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
            grant = WorkflowGrant(
                workflow_id=workflow.workflow_key,
                connector_version=workflow.connector_version,
                run_id=run_id,
                input_hash=pending.input_hash,
                expires_at=expires_at,
            )
            grant_payload = {
                "workflow_id": grant.workflow_id,
                "connector_version": grant.connector_version,
                "run_id": grant.run_id,
                "input_hash": grant.input_hash,
                "expires_at": grant.expires_at.isoformat(),
            }
            self.ledger.append(run_id, "grant_issued", {
                "workflow_id": workflow.workflow_id,
                "workflow_key": workflow.workflow_key,
                "connector_version": workflow.connector_version,
                "input_hash": pending.input_hash,
                "expires_at": grant_payload["expires_at"],
                "voice_draft_id": pending.voice_draft_id,
            })
            pending.issued_grant = grant_payload
            self._persist_pending(pending)
            return {
                "status": "grant_issued",
                "grant_required": True,
                "run_id": run_id,
                "workflow_id": workflow.workflow_id,
                "input_hash": pending.input_hash,
                "expires_in_s": ttl,
                "grant": grant_payload,
            }


def _coerce_grant(grant: WorkflowGrant | Mapping[str, Any] | None) -> WorkflowGrant | None:
    if grant is None or isinstance(grant, WorkflowGrant):
        return grant
    if not isinstance(grant, Mapping):
        return None
    try:
        expires = grant["expires_at"]
        if isinstance(expires, str):
            expires_at = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        elif isinstance(expires, datetime):
            expires_at = expires
        else:
            return None
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        return WorkflowGrant(
            workflow_id=str(grant["workflow_id"]),
            connector_version=str(grant["connector_version"]),
            run_id=str(grant["run_id"]),
            input_hash=str(grant["input_hash"]),
            expires_at=expires_at,
        )
    except (KeyError, TypeError, ValueError):
        return None


def _grant_binding(grant: WorkflowGrant | None) -> Mapping[str, Any] | None:
    if grant is None:
        return None
    return {
        "workflow_id": grant.workflow_id,
        "connector_version": grant.connector_version,
        "run_id": grant.run_id,
        "input_hash": grant.input_hash,
        "expires_at": grant.expires_at.isoformat(),
    }


def default_voice_ledger_path() -> Path:
    override = os.environ.get("WORKBENCH_VOICE_EVIDENCE")
    if override:
        return Path(override)
    return Path.home() / ".local" / "state" / "workbench-voice" / "evidence.jsonl"


def default_pending_dir() -> Path:
    override = os.environ.get("WORKBENCH_VOICE_PENDING_DIR")
    if override:
        return Path(override)
    return Path.home() / ".local" / "state" / "workbench-voice" / "pending"


def default_mismatch_path() -> Path:
    override = os.environ.get("WORKBENCH_VOICE_MISMATCHES")
    if override:
        return Path(override)
    return Path.home() / ".local" / "state" / "workbench-voice" / "mismatches.jsonl"
