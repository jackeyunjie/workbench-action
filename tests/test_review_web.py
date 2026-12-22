"""TDD tests for local browser-based AISI review & confirmed commit page."""

from __future__ import annotations

import json
import sqlite3
import stat
import time
from pathlib import Path

import httpx
import pytest

from workbench_action.meeting.aisi_bridge import (
    AisiReadOnlyBridge,
    bind_speaker_to_seat_code,
    default_aisi_db_path,
)
from workbench_action.meeting.aisi_commit import _default_aisi_repo_root, load_aisi_modules
from workbench_action.meeting.moss import Segment
from workbench_action.meeting.review_web import ReviewWebApp, ReviewWebServer
from workbench_action.meeting.store import MeetingStore

_CLIENT = httpx.Client(trust_env=False, timeout=15.0)
AISI_REPO = _default_aisi_repo_root()

needs_aisi_repo = pytest.mark.skipif(not (AISI_REPO / "app" / "domain.py").is_file(), reason="local AISI repo not present")


def _sample_segs() -> list[Segment]:
    return [
        Segment(0, 0.0, 4.0, "S01", "今天议题是渠道扩张，先看数据再拍板"),
        Segment(1, 4.5, 9.0, "S02", "风险是渠道成本翻倍，我担心投流亏钱"),
        Segment(2, 9.5, 14.0, "S01", "结论先定为小步测试，大家有没有共识"),
        Segment(3, 14.5, 19.0, "S01", "下一步由我负责跟进测算，下周三前完成"),
    ]


def _make_store(tmp_path: Path, name: str = "mstore") -> tuple[MeetingStore, str]:
    import subprocess

    wav = tmp_path / f"{name}.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=1.5",
         "-ar", "16000", "-ac", "1", str(wav)],
        check=True, capture_output=True, timeout=30,
    )
    store = MeetingStore(root_dir=tmp_path / name)
    m = store.create_from_audio(wav, "渠道扩张私董会")

    class FakeD:
        def transcribe_wav(self, wav_path):
            return {"segments": _sample_segs(), "labeled": True, "engine": "fake", "model": "moss"}

    store.transcribe_meeting(m["meeting_id"], FakeD())
    return store, m["meeting_id"]


def _make_fake_seats_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.executescript(
        """
        CREATE TABLE seats (
            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            seat_type TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
            joined_at TEXT NOT NULL
        );
        INSERT INTO seats(code,name,seat_type,role,joined_at) VALUES ('H-CHAIR','王主席','human','主席','2026-01-01');
        INSERT INTO seats(code,name,seat_type,role,joined_at) VALUES ('AI-RISK','刹车','ai','风控官','2026-01-01');
        """
    )
    c.commit()
    c.close()


def _make_real_aisi_db(tmp_path: Path) -> tuple[Path, dict[str, int]]:
    mods = load_aisi_modules(AISI_REPO)
    db_path = tmp_path / "aisi_real_schema.db"
    conn = mods.db.connect(str(db_path))
    mods.db.init_db(conn)
    for code, name, stype, role in (
        ("H-CHAIR", "主席甲", "human", "主席"),
        ("AI-RISK", "风控甲", "ai", "风控官"),
        ("AI-RES", "研究甲", "ai", "研究员"),
    ):
        conn.execute(
            "INSERT INTO seats(code, name, seat_type, role, joined_at) VALUES (?,?,?,?,?)",
            (code, name, stype, role, "2026-01-01"),
        )
    conn.commit()
    ids = {r["code"]: int(r["id"]) for r in conn.execute("SELECT id, code FROM seats").fetchall()}
    conn.close()
    return db_path, ids


def test_review_web_auth_host_and_render(tmp_path):
    store, mid = _make_store(tmp_path)
    fake_db = tmp_path / "fake_aisi.db"
    _make_fake_seats_db(fake_db)
    bridge = AisiReadOnlyBridge(fake_db)
    chair_id = int(bridge.get_seat_by_code("H-CHAIR")["id"])
    bind_speaker_to_seat_code(store, mid, "S01", "H-CHAIR", bridge)
    store.close()

    app = ReviewWebApp(store_root=store.root_dir, meeting_id=mid, aisi_db_path=fake_db)
    srv = ReviewWebServer(app, port=0, max_lifetime_s=0)
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.port}"
        r_no = _CLIENT.get(f"{base}/", timeout=5)
        assert r_no.status_code == 403
        r_bad = _CLIENT.get(f"{base}/?token=wrong", timeout=5)
        assert r_bad.status_code == 403
        r_host = _CLIENT.get(f"{base}/?token={app.session_token}", headers={"Host": "evil.example.com"}, timeout=5)
        assert r_host.status_code == 403

        r_ok = _CLIENT.get(srv.url, timeout=5)
        assert r_ok.status_code == 200
        html_text = r_ok.text
        assert "审核确认" in html_text
        assert "H-CHAIR" in html_text and "human_reviewed" in html_text and "confirm_target_db" in html_text
        assert str(fake_db) in html_text
        assert "尚未人工确认" in html_text or "confirmed" in html_text
        # default unchecked confirmed checkbox on speeches
        import re
        m = re.search(r"<input[^>]*name=['\"]sp_confirmed_0['\"][^>]*>", html_text)
        assert m and "checked" not in m.group(0)
    finally:
        srv.stop()


def test_review_web_requires_target_db_checkbox_before_any_write(tmp_path):
    store, mid = _make_store(tmp_path, "m2")
    fake_db = tmp_path / "fake_aisi2.db"
    _make_fake_seats_db(fake_db)
    store.close()
    before = fake_db.read_bytes()

    app = ReviewWebApp(store_root=store.root_dir, meeting_id=mid, aisi_db_path=fake_db)
    srv = ReviewWebServer(app, port=0, max_lifetime_s=0)
    srv.start()
    try:
        r = _CLIENT.post(f"{srv.base_url}/submit", data={
            "token": app.session_token,
            "action": "commit_aisi",
            "human_reviewed": "1",
            # missing confirm_target_db
        }, timeout=5)
        assert r.status_code == 200
        assert "ERR_TARGET_DB_NOT_CONFIRMED" in r.text
        assert fake_db.read_bytes() == before
    finally:
        srv.stop()


@needs_aisi_repo
def test_review_web_real_commit_and_error_form_retention(tmp_path):
    store, mid = _make_store(tmp_path, "m3")
    aisi_db, ids = _make_real_aisi_db(tmp_path)
    chair_id, risk_id = ids["H-CHAIR"], ids["AI-RISK"]
    store.close()

    app = ReviewWebApp(store_root=store.root_dir, meeting_id=mid, aisi_db_path=aisi_db)
    srv = ReviewWebServer(app, port=0, max_lifetime_s=0)
    srv.start()
    try:
        # save draft + download
        rd = _CLIENT.post(f"{srv.base_url}/submit", data={
            "token": app.session_token, "action": "save_draft", "human_reviewed": "1",
        }, timeout=5)
        assert rd.status_code == 200 and "草稿" in rd.text
        dl = _CLIENT.get(f"{srv.base_url}/download?token={app.session_token}", timeout=5)
        assert dl.status_code == 200 and dl.json()["meeting_id"] == mid

        # real commit via browser form fields
        form = {
            "token": app.session_token,
            "action": "commit_aisi",
            "human_reviewed": "1",
            "confirm_target_db": "1",
            "target_title": "网页确认的私董会",
            "target_theme": "渠道扩张",
            "target_close_meeting": "1",
            "target_generate_minutes": "1",
            "write_attendance": "1",
            "mp_confirmed_0": "1", "mp_seat_0": str(chair_id),
            "mp_confirmed_1": "1", "mp_seat_1": str(risk_id),
            "sp_confirmed_0": "1", "sp_seat_0": str(chair_id), "sp_kind_0": "观点",
            "sp_content_0": "用户网页改过的发言内容", "sp_round_0": "",
            # leave speech index 1 unconfirmed
            "act_confirmed_0": "1", "act_title_0": "网页确认的行动项",
            "act_owner_0": str(risk_id), "act_due_0": "2026-12-28", "act_priority_0": "高",
            "cand_confirmed_0": "1", "cand_title_0": "网页确认的候选结论",
            "cand_rationale_0": "网页核对后提交投票池", "cand_proposed_0": str(chair_id),
        }
        # append two more confirmed speeches with invalid round on last to test rollback first? Do direct commit first:
        r = _CLIENT.post(f"{srv.base_url}/submit", data=form, timeout=15)
        assert r.status_code == 200
        assert 'data-result="completed"' in r.text, r.text[:1500]

        c = sqlite3.connect(f"file:{aisi_db}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        sp = c.execute("SELECT * FROM speeches WHERE content=?", ("用户网页改过的发言内容",)).fetchall()
        assert len(sp) == 1 and int(sp[0]["seat_id"]) == chair_id and sp[0]["kind"] == "观点"
        acts = c.execute("SELECT * FROM action_items WHERE title=?", ("网页确认的行动项",)).fetchall()
        assert len(acts) == 1 and acts[0]["due_date"] == "2026-12-28" and acts[0]["priority"] == "高" and acts[0]["status"] == "pending"
        mins = c.execute("SELECT content FROM minutes WHERE meeting_id=?", (int(sp[0]["meeting_id"]),)).fetchall()
        assert mins and "自动生成" in mins[0]["content"]
        assert c.execute("SELECT COUNT(*) FROM conclusions WHERE meeting_id=?", (int(sp[0]["meeting_id"]),)).fetchone()[0] == 0
        c.close()

        # error path preserves user-edited form text & rolls back everything
        store2, mid2 = _make_store(tmp_path, "m4")
        store2.close()
        app2 = ReviewWebApp(store_root=store2.root_dir, meeting_id=mid2, aisi_db_path=aisi_db)
        srv2 = ReviewWebServer(app2, port=0, max_lifetime_s=0)
        srv2.start()
        try:
            form2 = dict(form)
            form2.pop("token")
            form2["token"] = app2.session_token
            form2["sp_content_0"] = "第二次输入保留测试文案"
            form2["sp_round_0"] = "99"
            before_dump = "\n".join(sqlite3.connect(f"file:{aisi_db}?mode=ro", uri=True).iterdump())
            r2 = _CLIENT.post(f"{srv2.base_url}/submit", data=form2, timeout=15)
            assert r2.status_code == 200
            assert "ERR_REVIEW_ROUND_INVALID" in r2.text
            assert "第二次输入保留测试文案" in r2.text
            after_dump = "\n".join(sqlite3.connect(f"file:{aisi_db}?mode=ro", uri=True).iterdump())
            assert before_dump == after_dump
        finally:
            srv2.stop()

        # shutdown endpoint stops server cleanly
        rs = _CLIENT.post(f"{srv.base_url}/shutdown", data={"token": app.session_token}, timeout=5)
        assert rs.status_code == 200
        deadline = time.time() + 3
        while time.time() < deadline and srv.thread.is_alive():
            time.sleep(0.05)
        assert not srv.thread.is_alive()
    finally:
        srv.stop()

