"""Read-only bridge to AISI SQLite and candidate archive export.

Opens AISI database with URI mode=ro and PRAGMA query_only=ON. Never creates
missing databases, never writes tables, never modifies AISI schema or files.
Archive exports go to an isolated directory with clear 'candidate, not official
minutes' watermarks so AISI's ledger-generated minutes invariant is preserved.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any, Mapping

from .audio_utils import sha256_file
from .store import MeetingStore

SPEECH_KINDS = ("观点", "灵感闪念", "风险拍砖", "数据对账", "总结")


class AisiBridgeError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def discover_aisi_repo_root() -> Path:
    """Locate the AISI repo via AISI_BOARD_REPO, common locations, or bounded scan under ~/Documents."""
    env_repo = os.environ.get("AISI_BOARD_REPO")
    if env_repo:
        return Path(env_repo).expanduser()
    home = Path.home()
    docs = home / "Documents"
    for candidate in (home / "aisi-board", docs / "aisi-board"):
        if (candidate / "app" / "domain.py").is_file():
            return candidate
    frontier = [docs] if docs.is_dir() else []
    for _ in range(4):
        next_frontier: list[Path] = []
        for parent in frontier:
            try:
                children = sorted(parent.iterdir())
            except OSError:
                continue
            for child in children:
                if child.name.startswith(".") or child.is_symlink():
                    continue
                if child.name == "aisi-board" and (child / "app" / "domain.py").is_file():
                    return child
                if child.is_dir() and child.name not in ("node_modules", "Library"):
                    next_frontier.append(child)
        frontier = next_frontier
        if not frontier:
            break
    env_db = os.environ.get("AISI_BOARD_DB")
    if env_db:
        db_parent = Path(env_db).expanduser().resolve().parent
        guess = db_parent.parent if db_parent.name == "data" else db_parent
        if (guess / "app" / "domain.py").is_file():
            return guess
    return home / "aisi-board"


def default_aisi_db_path() -> Path:
    override = os.environ.get("AISI_BOARD_DB")
    if override:
        return Path(override).expanduser()
    return discover_aisi_repo_root() / "data" / "aisi_board.db"


class AisiReadOnlyBridge:
    def __init__(self, db_path: Path | str | None = None):
        p = Path(db_path).expanduser() if db_path else default_aisi_db_path()
        if not p.is_file():
            raise AisiBridgeError("ERR_AISI_DB_NOT_FOUND", str(p))
        self.db_path = p.resolve()

    def _connect(self) -> sqlite3.Connection:
        uri = f"{self.db_path.as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def list_seats(self, active_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT id, code, name, seat_type, role, status FROM seats"
        if active_only:
            sql += " WHERE status='active'"
        return self._all(sql + " ORDER BY id")

    def get_seat_by_code(self, code: str) -> dict[str, Any] | None:
        return self._one("SELECT id, code, name, seat_type, role, status FROM seats WHERE code=?", (code,))

    def get_seat(self, seat_id: int) -> dict[str, Any] | None:
        return self._one("SELECT id, code, name, seat_type, role, status FROM seats WHERE id=?", (seat_id,))

    def list_meetings(self, limit: int = 20) -> list[dict[str, Any]]:
        return self._all(
            "SELECT id, code, title, theme, status, chair_seat_id, scheduled_at FROM meetings ORDER BY id DESC LIMIT ?",
            (max(1, min(200, int(limit))),),
        )

    def get_meeting(self, meeting_id: int) -> dict[str, Any] | None:
        return self._one(
            "SELECT id, code, title, theme, status, chair_seat_id, scheduled_at FROM meetings WHERE id=?",
            (meeting_id,),
        )

    def read_decision_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        queries = {
            "meetings": """SELECT m.*, t.title AS topic_title, t.category AS topic_category
                FROM meetings m LEFT JOIN topics t ON t.id=m.topic_id
                ORDER BY m.scheduled_at DESC, m.id DESC""",
            "seats": "SELECT * FROM seats ORDER BY id",
            "speeches": "SELECT * FROM speeches ORDER BY meeting_id, id",
            "candidates": "SELECT * FROM candidates ORDER BY meeting_id, id",
            "votes": "SELECT * FROM votes ORDER BY meeting_id, id",
            "conclusions": "SELECT * FROM conclusions ORDER BY meeting_id, id",
            "actions": """SELECT a.*, s.code AS owner_code, s.name AS owner_name,
                s.seat_type AS owner_seat_type FROM action_items a
                LEFT JOIN seats s ON s.id=a.owner_seat_id ORDER BY a.meeting_id, a.id""",
            "minutes": "SELECT * FROM minutes ORDER BY meeting_id, id",
            "reviews": """SELECT r.*, s.code AS reviewer_code, s.name AS reviewer_name,
                s.seat_type AS reviewer_seat_type FROM reviews r
                LEFT JOIN seats s ON s.id=r.reviewed_by ORDER BY r.meeting_id, r.id""",
        }
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            return {
                key: [dict(row) for row in conn.execute(sql).fetchall()]
                for key, sql in queries.items()
            }
        finally:
            conn.rollback()
            conn.close()


def bind_speaker_to_seat_code(
    store: MeetingStore,
    meeting_id: str,
    speaker_label: str,
    seat_code: str,
    bridge: AisiReadOnlyBridge,
) -> dict[str, Any]:
    seat = bridge.get_seat_by_code(seat_code)
    if seat is None:
        raise AisiBridgeError("ERR_AISI_SEAT_NOT_FOUND", seat_code)
    return store.set_speaker_mapping(
        meeting_id,
        speaker_label,
        seat_id=int(seat["id"]),
        seat_code=str(seat["code"]),
        display_name=f"{seat['name']}（{seat['role']}）",
        confirmed=True,
    )


_DATA_NUM_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:%|％|万|亿|元|块|个百分点|单|件|人)|百分之")


def _speech_kind_for(text: str) -> str:
    if any(k in text for k in ("风险", "担心", "隐患", "拍砖", "不成立")):
        return "风险拍砖"
    if _DATA_NUM_RE.search(text):
        return "数据对账"
    if any(k in text for k in ("结论", "总结", "共识", "定为", "就选")):
        return "总结"
    if any(k in text for k in ("灵感", "闪念", "脑洞")):
        return "灵感闪念"
    return "观点"


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def export_aisi_archive_bundle(
    store: MeetingStore,
    meeting_id: str,
    out_dir: Path | str | None = None,
    bridge: AisiReadOnlyBridge | None = None,
) -> Path:
    bundle = store.get_meeting_bundle(meeting_id)
    if bundle is None:
        raise KeyError(meeting_id)
    m = bundle["meeting"]
    out = Path(out_dir) if out_dir else store.root_dir / "exports" / meeting_id
    out.mkdir(parents=True, exist_ok=True, mode=0o700)

    audio_path = Path(m["audio_path"])
    audio_ok = audio_path.is_file() and sha256_file(audio_path) == m["audio_sha256"]

    map_by_label = {mp["speaker_label"]: mp for mp in bundle["speaker_mappings"]}

    # Group consecutive same-speaker segments (up to 6 per candidate) for review.
    speech_candidates: list[dict[str, Any]] = []
    groups: list[list[dict[str, Any]]] = []
    for s in bundle["segments"]:
        if groups and groups[-1][0]["speaker_label"] == s["speaker_label"] and len(groups[-1]) < 6:
            groups[-1].append(s)
        else:
            groups.append([s])
    for g in groups:
        first = g[0]
        label = first["speaker_label"]
        mp = map_by_label.get(label, {})
        content = " ".join(s["text"] for s in g).strip()[:2000]
        speech_candidates.append({
            "speaker_label": label,
            "seat_id": mp.get("seat_id"),
            "seat_code": mp.get("seat_code") or "",
            "speaker_display": mp.get("display_name") or f"说话人 {label}",
            "kind": _speech_kind_for(content),
            "content": content,
            "segment_indices": [s["idx"] for s in g],
            "confirmed": False,
        })

    action_candidates: list[dict[str, Any]] = []
    for it in bundle["items"]:
        if it["kind"] != "action":
            continue
        owner = it.get("owner_seat_id")
        if owner is None and it["segment_indices"]:
            idx0 = it["segment_indices"][0]
            seg = next((s for s in bundle["segments"] if s["idx"] == idx0), None)
            if seg:
                mp = map_by_label.get(seg["speaker_label"], {})
                owner = mp.get("seat_id")
        due_hint = it.get("due_hint") or ""
        action_candidates.append({
            "title": it["text"][:120],
            "owner_seat_id": owner,
            "needs_owner": owner is None,
            "due_hint": due_hint,
            "needs_due_date": not bool(due_hint and len(due_hint) == 10 and due_hint[4] == "-"),
            "due_date_note": "AISI 正式行动项要求 YYYY-MM-DD 截止日；请人工确认后填写，本包不自动编造日期",
            "priority": "中",
            "status": "pending",
            "segment_indices": it["segment_indices"],
            "confirmed": False,
        })

    md_lines = [
        f"# {m['title']} · AISI 会议语音候选输入",
        "",
        "> 重要边界：本文件为语音转写候选稿（非 AISI 正式纪要）。AISI V1.0 的正式纪要须由系统从确认后的轮次、发言、结论与行动项台账生成。",
        f"> 原始录音 SHA-256 完整性核对：{'通过' if audio_ok else '未通过（请核查音频文件是否被改动）'} · 候选条目均需人工确认后才可进入 AISI 台账。",
        "",
        "## 摘要候选",
        "",
        m["summary_text"] or "（无）",
        "",
        "## 说话人席位映射（请核对）",
        "",
    ]
    for label in sorted({s["speaker_label"] for s in bundle["segments"]}):
        mp = map_by_label.get(label)
        if mp:
            md_lines.append(f"- `{label}` → **{mp['display_name']}**（席位编号 `{mp['seat_code'] or '-'}`，seat_id={mp['seat_id'] or '-'}，已确认={'是' if mp['confirmed'] else '否'}）")
        else:
            md_lines.append(f"- `{label}` → 尚未绑定席位（默认显示「说话人 {label}」，请人工指定对应席位或姓名）")

    md_lines += ["", "## 发言候选（按 AISI 五种类型归类）", ""]
    for c in speech_candidates:
        refs = "、".join(f"#{i}" for i in c["segment_indices"])
        md_lines.append(f"- 【{c['kind']}】{c['speaker_display']}（引用 {refs}）：{c['content']}")

    md_lines += ["", "## 行动项候选（均未确认，不自动入库）", ""]
    for a in action_candidates:
        refs = "、".join(f"#{i}" for i in a["segment_indices"])
        md_lines.append(f"- 候选：{a['title']}（期限线索：{a['due_hint'] or '未提及'}，引用 {refs}，需确认责任席与具体截止日）")

    json_payload = {
        "schema_version": 1,
        "meeting_id": meeting_id,
        "title": m["title"],
        "aisi_meeting_id": m["aisi_meeting_id"],
        "boundary_notice": "仅候选输入包；AISI 正式纪要必须由 AISI 系统从确认后的台账生成；写入正式台账前须人工逐项确认。",
        "summary_candidate": {
            "text": m["summary_text"],
            "model_label": m["summary_model"],
            "cloud_llm_used": bool(m["cloud_llm_used"]),
            "rejected_citations": m["rejected_citations"],
        },
        "speaker_mappings": bundle["speaker_mappings"],
        "speech_candidates": speech_candidates,
        "action_candidates": action_candidates,
        "conclusion_candidates": [
            {"content": it["text"], "segment_indices": it["segment_indices"], "confirmed": False}
            for it in bundle["items"] if it["kind"] == "conclusion"
        ],
        "audio_sha256": m["audio_sha256"],
        "audio_integrity_verified": audio_ok,
    }

    md_name = "minutes-candidate.md"
    json_name = "aisi-import-candidates.json"
    _atomic_write(out / md_name, "\n".join(md_lines) + "\n")
    _atomic_write(out / json_name, json.dumps(json_payload, ensure_ascii=False, indent=2) + "\n")

    files_digest = {
        name: hashlib.sha256((out / name).read_bytes()).hexdigest()
        for name in (md_name, json_name)
    }
    manifest = {
        "schema_version": 1,
        "meeting_id": meeting_id,
        "created_at": __import__("time").time(),
        "source_audio_sha256": m["audio_sha256"],
        "audio_integrity_verified": audio_ok,
        "files": files_digest,
    }
    _atomic_write(out / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return out
