"""Independent private SQLite store for meeting audio assets and cited transcripts.

Never writes to AISI's production database. Root directory is mode 0700 and the
SQLite file is mode 0600. Failed transcriptions keep the converted WAV on disk
and record error codes in `events` for retry.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Mapping, Sequence

from .audio_utils import sha256_file, to_wav_16k_mono, wav_info
from .summary import build_deterministic_summary

_LABEL_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    meeting_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    aisi_meeting_id INTEGER,
    source_kind TEXT NOT NULL DEFAULT 'import',
    status TEXT NOT NULL DEFAULT 'imported',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    duration_s REAL NOT NULL DEFAULT 0,
    audio_path TEXT NOT NULL DEFAULT '',
    audio_sha256 TEXT NOT NULL DEFAULT '',
    asr_engine TEXT NOT NULL DEFAULT '',
    diar_model TEXT NOT NULL DEFAULT '',
    summary_text TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL DEFAULT '{}',
    summary_model TEXT NOT NULL DEFAULT '',
    cloud_llm_used INTEGER NOT NULL DEFAULT 0,
    rejected_citations INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    aisi_commit_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS segments (
    meeting_id TEXT NOT NULL REFERENCES meetings(meeting_id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    start_s REAL NOT NULL,
    end_s REAL NOT NULL,
    speaker_label TEXT NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (meeting_id, idx)
);
CREATE TABLE IF NOT EXISTS speaker_map (
    meeting_id TEXT NOT NULL REFERENCES meetings(meeting_id) ON DELETE CASCADE,
    speaker_label TEXT NOT NULL,
    seat_id INTEGER,
    seat_code TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    PRIMARY KEY (meeting_id, speaker_label)
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id TEXT NOT NULL REFERENCES meetings(meeting_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    owner_seat_id INTEGER,
    due_hint TEXT NOT NULL DEFAULT '',
    segment_indices TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'deterministic'
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id TEXT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_meeting_segments ON segments(meeting_id);
CREATE INDEX IF NOT EXISTS idx_meeting_items ON items(meeting_id);
"""


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        os.chmod(path, mode)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    return f"{total // 60:02d}:{total % 60:02d}"


class MeetingStore:
    def __init__(self, root_dir: Path | str | None = None, db_path: Path | str | None = None):
        self.root_dir = Path(
            root_dir or os.environ.get("AISI_MEETINGS_HOME") or (Path.home() / ".local/share/aisi-meetings")
        ).expanduser()
        self.root_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root_dir, 0o700)
        (self.root_dir / "audio").mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path = Path(db_path).expanduser() if db_path else self.root_dir / "meetings.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)
        self._ensure_column("meetings", "aisi_commit_json", "TEXT NOT NULL DEFAULT '[]'")
        self._conn.commit()
        os.chmod(self.db_path, 0o600)
        self._lock = threading.RLock()

    def _ensure_column(self, table: str, column: str, ddl: str) -> None:
        cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def record_aisi_commit(self, meeting_id: str, record: Mapping[str, Any]) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT aisi_commit_json FROM meetings WHERE meeting_id=?", (meeting_id,)
            ).fetchone()
            if row is None:
                raise KeyError(meeting_id)
            try:
                items = json.loads(row["aisi_commit_json"] or "[]")
            except ValueError:
                items = []
            if not isinstance(items, list):
                items = []
            items.append(dict(record))
            self._conn.execute(
                "UPDATE meetings SET aisi_commit_json=?, updated_at=? WHERE meeting_id=?",
                (json.dumps(items, ensure_ascii=False, sort_keys=True), time.time(), meeting_id),
            )
            self._conn.commit()
        self.record_event(meeting_id, "committed_to_aisi", {
            "aisi_meeting_id": record.get("aisi_meeting_id"),
            "written_counts": record.get("written_counts"),
            "commit_hash": record.get("commit_hash"),
            "readback_verified": record.get("readback_verified", True),
        })

    def list_aisi_commits(self, meeting_id: str) -> list[dict[str, Any]]:
        row = self.get_meeting(meeting_id)
        if row is None:
            return []
        try:
            items = json.loads(row.get("aisi_commit_json") or "[]")
        except ValueError:
            items = []
        return items if isinstance(items, list) else []

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def record_event(self, meeting_id: str | None, kind: str, detail: Mapping[str, Any]) -> None:
        safe = json.dumps(dict(detail), ensure_ascii=False, sort_keys=True)
        with self._lock:
            self._conn.execute(
                "INSERT INTO events(meeting_id, ts, kind, detail_json) VALUES (?,?,?,?)",
                (meeting_id, time.time(), kind, safe),
            )
            self._conn.commit()

    def list_events(self, meeting_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE meeting_id=? ORDER BY id", (meeting_id,)
            ).fetchall()
        return [
            {"id": r["id"], "meeting_id": r["meeting_id"], "ts": r["ts"], "kind": r["kind"], "detail": json.loads(r["detail_json"])}
            for r in rows
        ]

    def get_meeting(self, meeting_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM meetings WHERE meeting_id=?", (meeting_id,)).fetchone()
        return dict(row) if row else None

    def create_from_audio(
        self,
        audio_path: Path | str,
        title: str,
        *,
        aisi_meeting_id: int | None = None,
        source_kind: str = "import",
        ffmpeg_bin: str | None = None,
        meeting_id: str | None = None,
    ) -> dict[str, Any]:
        title_s = (title or "").strip() or "未命名会议"
        mid = meeting_id.strip() if isinstance(meeting_id, str) and meeting_id.strip() else f"mtg-{secrets.token_hex(6)}"
        if not re.fullmatch(r"mtg-[0-9a-f]{12}", mid):
            raise ValueError("invalid meeting_id format (expected mtg-<12 hex>)")
        if self.get_meeting(mid) is not None:
            raise ValueError("meeting_id already exists")
        wav_path = self.root_dir / "audio" / f"{mid}.wav"
        info = to_wav_16k_mono(audio_path, wav_path, ffmpeg_bin=ffmpeg_bin)
        now = time.time()
        with self._lock:
            self._conn.execute(
                """INSERT INTO meetings(
                    meeting_id, title, aisi_meeting_id, source_kind, status,
                    created_at, updated_at, duration_s, audio_path, audio_sha256
                ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    mid, title_s[:200], aisi_meeting_id, source_kind, "imported",
                    now, now, info["duration_s"], str(wav_path), info["sha256"],
                ),
            )
            self._conn.commit()
        self.record_event(mid, "audio_imported", {
            "duration_s": info["duration_s"], "audio_sha256": info["sha256"], "source_kind": source_kind,
        })
        m = self.get_meeting(mid)
        assert m is not None
        return m

    def _replace_segments_tx(self, meeting_id: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        norm = [
            {
                "idx": i,
                "start_s": float(r["start_s"]),
                "end_s": float(r["end_s"]),
                "speaker_label": str(r["speaker_label"]),
                "text": str(r["text"]).strip(),
            }
            for i, r in enumerate(rows)
            if str(r.get("text") or "").strip()
        ]
        self._conn.execute("DELETE FROM segments WHERE meeting_id=?", (meeting_id,))
        for r in norm:
            self._conn.execute(
                "INSERT INTO segments(meeting_id, idx, start_s, end_s, speaker_label, text) VALUES (?,?,?,?,?,?)",
                (meeting_id, r["idx"], r["start_s"], r["end_s"], r["speaker_label"], r["text"]),
            )
        return norm

    def transcribe_meeting(
        self, meeting_id: str, diarizer: Any, *, is_retry: bool = False
    ) -> dict[str, Any]:
        m = self.get_meeting(meeting_id)
        if m is None:
            raise KeyError(meeting_id)
        with self._lock:
            self._conn.execute(
                "UPDATE meetings SET status='transcribing', last_error='', updated_at=?, retry_count=retry_count+? WHERE meeting_id=?",
                (time.time(), 1 if is_retry else 0, meeting_id),
            )
            self._conn.commit()
        try:
            out = diarizer.transcribe_wav(m["audio_path"])
            raw_segs = out.get("segments") or []
            seg_dicts = [s.to_dict() if hasattr(s, "to_dict") else dict(s) for s in raw_segs]
            with self._lock:
                norm = self._replace_segments_tx(meeting_id, seg_dicts)
                names = self.get_speaker_names(meeting_id)
                summ = build_deterministic_summary(norm, names)
                audio_dur = wav_info(m["audio_path"])["duration_s"]
                self._apply_summary_tx(
                    meeting_id, summ["summary_text"], summ["items"],
                    model_label=summ["model_label"], source=summ["source"],
                    cloud_llm_used=False, rejected_citations=0,
                )
                self._conn.execute(
                    """UPDATE meetings SET status='ready', duration_s=?, asr_engine=?, diar_model=?,
                       last_error='', updated_at=? WHERE meeting_id=?""",
                    (audio_dur, out.get("engine") or "moss-transcribe-diarize", out.get("model") or "", time.time(), meeting_id),
                )
                self._conn.commit()
            self.record_event(meeting_id, "transcribe_succeeded", {
                "segment_count": len(norm),
                "speakers": sorted({s["speaker_label"] for s in norm}),
                "labeled": bool(out.get("labeled", True)),
                "length": bool(out.get("length", False)),
                "finish_reason": str(out.get("finish_reason") or ""),
                "is_retry": is_retry,
            })
        except Exception as exc:  # noqa: BLE001 - fail closed, keep audio, record error code
            code = str(getattr(exc, "code", type(exc).__name__))
            with self._lock:
                self._conn.execute(
                    "UPDATE meetings SET status='failed', last_error=?, updated_at=? WHERE meeting_id=?",
                    (code, time.time(), meeting_id),
                )
                self._conn.commit()
            self.record_event(meeting_id, "transcribe_failed", {
                "error": code,
                "audio_preserved": Path(m["audio_path"]).is_file(),
                "is_retry": is_retry,
            })
        return self.get_meeting_bundle(meeting_id)  # type: ignore[return-value]

    def retry_transcription(self, meeting_id: str, diarizer: Any) -> dict[str, Any]:
        return self.transcribe_meeting(meeting_id, diarizer, is_retry=True)

    def get_speaker_names(self, meeting_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT speaker_label, display_name FROM speaker_map WHERE meeting_id=?", (meeting_id,)
            ).fetchall()
        return {r["speaker_label"]: r["display_name"] for r in rows}

    def set_speaker_mapping(
        self,
        meeting_id: str,
        speaker_label: str,
        *,
        seat_id: int | None = None,
        seat_code: str = "",
        display_name: str,
        confirmed: bool = True,
    ) -> dict[str, Any]:
        label = (speaker_label or "").strip()
        name = (display_name or "").strip()[:80]
        if not _LABEL_RE.fullmatch(label) or not name:
            raise ValueError("invalid speaker_label or display_name")
        if seat_id is not None and (isinstance(seat_id, bool) or not isinstance(seat_id, int)):
            raise ValueError("seat_id must be int or None")
        with self._lock:
            self._conn.execute(
                """INSERT INTO speaker_map(meeting_id, speaker_label, seat_id, seat_code, display_name, confirmed, updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(meeting_id, speaker_label) DO UPDATE SET
                     seat_id=excluded.seat_id, seat_code=excluded.seat_code,
                     display_name=excluded.display_name, confirmed=excluded.confirmed,
                     updated_at=excluded.updated_at""",
                (meeting_id, label, seat_id, seat_code, name, 1 if confirmed else 0, time.time()),
            )
            # Refresh deterministic overview names without touching stored items.
            row = self._conn.execute("SELECT summary_model FROM meetings WHERE meeting_id=?", (meeting_id,)).fetchone()
            if row and str(row["summary_model"]).startswith("deterministic"):
                segs = [dict(r) for r in self._conn.execute(
                    "SELECT idx, start_s, end_s, speaker_label, text FROM segments WHERE meeting_id=? ORDER BY idx",
                    (meeting_id,),
                ).fetchall()]
                if segs:
                    names = self.get_speaker_names(meeting_id)
                    summ = build_deterministic_summary(segs, names)
                    self._conn.execute(
                        "UPDATE meetings SET summary_text=? WHERE meeting_id=?", (summ["summary_text"], meeting_id)
                    )
            self._conn.commit()
        self.record_event(meeting_id, "speaker_mapped", {
            "speaker_label": label, "seat_id": seat_id, "seat_code": seat_code, "confirmed": bool(confirmed),
        })
        return {
            "meeting_id": meeting_id, "speaker_label": label, "seat_id": seat_id,
            "seat_code": seat_code, "display_name": name, "confirmed": bool(confirmed),
        }

    def _apply_summary_tx(
        self,
        meeting_id: str,
        summary_text: str,
        items: Sequence[Mapping[str, Any]],
        *,
        model_label: str,
        source: str,
        cloud_llm_used: bool,
        rejected_citations: int,
    ) -> tuple[list[dict[str, Any]], int]:
        from .summary import _validate_citation_items

        valid_set = {
            int(r["idx"]) for r in self._conn.execute(
                "SELECT idx FROM segments WHERE meeting_id=?", (meeting_id,)
            ).fetchall()
        }
        clean, new_rejected = _validate_citation_items(items, valid_set, source)
        total_rejected = int(rejected_citations) + new_rejected
        self._conn.execute("DELETE FROM items WHERE meeting_id=?", (meeting_id,))
        for it in clean:
            self._conn.execute(
                "INSERT INTO items(meeting_id, kind, text, owner_seat_id, due_hint, segment_indices, source) VALUES (?,?,?,?,?,?,?)",
                (
                    meeting_id, it["kind"], it["text"], it["owner_seat_id"],
                    it["due_hint"], json.dumps(it["segment_indices"]), it["source"],
                ),
            )
        self._conn.execute(
            """UPDATE meetings SET summary_text=?, summary_model=?, summary_json=?,
               cloud_llm_used=?, rejected_citations=?, updated_at=? WHERE meeting_id=?""",
            (
                summary_text, model_label, json.dumps({"source": source}, ensure_ascii=False),
                1 if cloud_llm_used else 0, total_rejected, time.time(), meeting_id,
            ),
        )
        return clean, total_rejected

    def save_summary(
        self,
        meeting_id: str,
        summary_text: str,
        items: Sequence[Mapping[str, Any]],
        *,
        model_label: str,
        source: str,
        cloud_llm_used: bool = False,
        rejected_citations: int = 0,
    ) -> dict[str, Any]:
        if self.get_meeting(meeting_id) is None:
            raise KeyError(meeting_id)
        with self._lock:
            clean, total_rejected = self._apply_summary_tx(
                meeting_id, summary_text, items, model_label=model_label, source=source,
                cloud_llm_used=cloud_llm_used, rejected_citations=rejected_citations,
            )
            self._conn.commit()
        self.record_event(meeting_id, "summary_generated", {
            "model_label": model_label, "source": source, "items_count": len(clean),
            "cloud_llm_used": bool(cloud_llm_used), "rejected_citations": total_rejected,
        })
        return {"items": clean, "rejected_citations": total_rejected}

    def get_meeting_bundle(self, meeting_id: str) -> dict[str, Any] | None:
        m = self.get_meeting(meeting_id)
        if m is None:
            return None
        with self._lock:
            segs = [dict(r) for r in self._conn.execute(
                "SELECT idx, start_s, end_s, speaker_label, text FROM segments WHERE meeting_id=? ORDER BY idx",
                (meeting_id,),
            ).fetchall()]
            mappings = [
                dict(r) for r in self._conn.execute(
                    "SELECT * FROM speaker_map WHERE meeting_id=? ORDER BY speaker_label", (meeting_id,)
                ).fetchall()
            ]
            raw_items = [dict(r) for r in self._conn.execute(
                "SELECT * FROM items WHERE meeting_id=? ORDER BY id", (meeting_id,)
            ).fetchall()]
        for it in raw_items:
            it["segment_indices"] = json.loads(it["segment_indices"])
        for mp in mappings:
            mp["confirmed"] = bool(mp["confirmed"])
        try:
            sj = json.loads(m.get("summary_json") or "{}")
        except ValueError:
            sj = {}
        names = {mp["speaker_label"]: mp["display_name"] for mp in mappings}
        return {
            "meeting": m,
            "segments": segs,
            "speaker_mappings": mappings,
            "speaker_names": names,
            "items": raw_items,
            "summary": {
                "summary_text": m["summary_text"],
                "model_label": m["summary_model"],
                "source": sj.get("source", ""),
                "rejected_citations": m["rejected_citations"],
                "cloud_llm_used": bool(m["cloud_llm_used"]),
            },
        }

    def list_meetings(
        self, query: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        join = ""
        if query and query.strip():
            join = " LEFT JOIN segments s ON m.meeting_id = s.meeting_id"
            like = f"%{query.strip()}%"
            clauses.append("(m.title LIKE ? OR m.summary_text LIKE ? OR s.text LIKE ?)")
            params.extend([like, like, like])
        if status:
            clauses.append("m.status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        lim = max(1, min(500, int(limit)))
        sql = f"SELECT DISTINCT m.* FROM meetings m{join}{where} ORDER BY m.created_at DESC LIMIT ?"
        params.append(lim)
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def export_markdown(self, meeting_id: str, out_dir: Path | str) -> Path:
        bundle = self.get_meeting_bundle(meeting_id)
        if bundle is None:
            raise KeyError(meeting_id)
        m = bundle["meeting"]
        names = bundle["speaker_names"]
        lines = [
            f"# {m['title']} · 会议语音候选纪要",
            "",
            "> 状态：语音转写候选稿（非 AISI 正式纪要）。正式纪要须由 AISI 系统从确认后的台账生成。",
            f"> 会议 ID：`{meeting_id}` · 时长：{m['duration_s']}s · 转写引擎：{m['asr_engine']} · 说话人分离标签：{'有' if bundle['segments'] else '无分段'}",
            "",
            "## 摘要与候选提取（带引用分段编号）",
            "",
            m["summary_text"] or "（尚未生成摘要）",
            "",
            f"引用剔除计数：{m['rejected_citations']} · 使用云端 LLM：{'是（用户显式指定外部模型）' if m['cloud_llm_used'] else '否（本地处理）'}",
            "",
            "## 说话人映射",
            "",
            "| 标签 | 显示名称 | AISI 席位编号 | 已确认 |",
            "|---|---|---|---|",
        ]
        map_by_label = {mp["speaker_label"]: mp for mp in bundle["speaker_mappings"]}
        labels = []
        for s in bundle["segments"]:
            if s["speaker_label"] not in labels:
                labels.append(s["speaker_label"])
        for label in labels:
            mp = map_by_label.get(label, {})
            lines.append(
                f"| {label} | {mp.get('display_name') or names.get(label) or ('说话人 ' + label)} | "
                f"{mp.get('seat_code') or '-'} | {'是' if mp.get('confirmed') else '否'} |"
            )
        lines += ["", "## 候选行动项 / 结论 / 风险（附引用）", ""]
        kind_labels = {"action": "行动项候选", "conclusion": "结论候选", "risk": "风险候选", "topic": "议题点候选"}
        for it in bundle["items"]:
            refs = "、".join(f"[#{i}]" for i in it["segment_indices"])
            due = f"（期限线索：{it['due_hint']}）" if it.get("due_hint") else ""
            lines.append(f"- **{kind_labels.get(it['kind'], it['kind'])}**{due}：{it['text']}（引用 {refs}）")
        lines += ["", "## 逐段转写原文", ""]
        for s in bundle["segments"]:
            label = s["speaker_label"]
            name = names.get(label, f"说话人 {label}")
            lines.append(
                f"- `[{_mmss(s['start_s'])}–{_mmss(s['end_s'])}]` **[{label}] {name}** "
                f"（段落 [#{s['idx']}]）：{s['text']}"
            )
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        dest = out / f"{meeting_id}-minutes-candidate.md"
        _atomic_write_bytes(dest, ("\n".join(lines) + "\n").encode("utf-8"))
        return dest

    def export_jsonl(self, meeting_id: str, out_dir: Path | str) -> Path:
        bundle = self.get_meeting_bundle(meeting_id)
        if bundle is None:
            raise KeyError(meeting_id)
        names = bundle["speaker_names"]
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        rows = []
        for s in bundle["segments"]:
            label = s["speaker_label"]
            rows.append({
                "meeting_id": meeting_id,
                "title": bundle["meeting"]["title"],
                "idx": s["idx"],
                "start_s": s["start_s"],
                "end_s": s["end_s"],
                "speaker_label": label,
                "speaker_name": names.get(label, f"说话人 {label}"),
                "text": s["text"],
            })
        content = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        dest = out / f"{meeting_id}-segments.jsonl"
        _atomic_write_bytes(dest, content.encode("utf-8"))
        return dest
