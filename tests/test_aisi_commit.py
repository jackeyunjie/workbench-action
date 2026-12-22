"""TDD tests for reviewed commit bridge from meeting candidates into AISI domain ledger."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from workbench_action.meeting.aisi_bridge import (
    default_aisi_db_path,
    discover_aisi_repo_root,
)
from workbench_action.meeting.aisi_commit import (
    AisiCommitError,
    build_review_sheet,
    commit_review_to_aisi,
    infer_due_date,
    load_aisi_modules,
    write_review_sheet,
)
from workbench_action.meeting.moss import Segment
from workbench_action.meeting.store import MeetingStore

AISI_REPO = discover_aisi_repo_root()


def test_discover_aisi_repo_root_env_and_nested(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.delenv("AISI_BOARD_REPO", raising=False)
    monkeypatch.delenv("AISI_BOARD_DB", raising=False)
    assert discover_aisi_repo_root() == tmp_path / "aisi-board"

    nested = tmp_path / "Documents" / "acme" / "lab" / "dev" / "aisi-board"
    (nested / "app").mkdir(parents=True)
    (nested / "app" / "domain.py").write_text("# domain\n", encoding="utf-8")
    assert discover_aisi_repo_root() == nested
    assert default_aisi_db_path() == nested / "data" / "aisi_board.db"

    custom_db = tmp_path / "elsewhere" / "custom.db"
    monkeypatch.setenv("AISI_BOARD_DB", str(custom_db))
    assert default_aisi_db_path() == custom_db

    env_repo = tmp_path / "custom-repo"
    monkeypatch.setenv("AISI_BOARD_REPO", str(env_repo))
    assert discover_aisi_repo_root() == env_repo
needs_aisi_repo = pytest.mark.skipif(not (AISI_REPO / "app" / "domain.py").is_file(), reason="local AISI repo not present")


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _sample_segs() -> list[Segment]:
    return [
        Segment(0, 0.0, 4.0, "S01", "今天议题是渠道扩张，先看数据再拍板"),
        Segment(1, 4.5, 9.0, "S02", "风险是渠道成本翻倍，我担心投流亏钱"),
        Segment(2, 9.5, 14.0, "S01", "结论先定为小步测试，大家有没有共识"),
        Segment(3, 14.5, 19.0, "S01", "下一步由我负责跟进测算，下周三前完成"),
    ]


def _make_aisi_test_db(tmp_path: Path, name: str = "aisi_test.db") -> tuple[Path, dict]:
    mods = load_aisi_modules(AISI_REPO)
    db_file = tmp_path / name
    conn = mods.db.connect(str(db_file))
    mods.db.init_db(conn)
    conn.execute("INSERT INTO seats(code, name, seat_type, role, joined_at) VALUES (?,?,?,?,?)",
                 ("H-CHAIR", "主席演示", "human", "主席", "2026-01-01"))
    conn.execute("INSERT INTO seats(code, name, seat_type, role, joined_at) VALUES (?,?,?,?,?)",
                 ("AI-RISK", "刹车", "ai", "风控官", "2026-01-01"))
    conn.execute("INSERT INTO seats(code, name, seat_type, role, joined_at) VALUES (?,?,?,?,?)",
                 ("AI-RES", "知微", "ai", "研究员", "2026-01-01"))
    conn.commit()
    rows = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM seats").fetchall()}
    conn.close()
    return db_file, {"seats": rows, "mods": mods}


def _make_store_meeting(tmp_path: Path, aisi_meeting_id=None) -> tuple[MeetingStore, str]:
    import subprocess

    src = tmp_path / "meeting-tone.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=1.5",
         "-ar", "16000", "-ac", "1", str(src)],
        check=True, capture_output=True, timeout=30,
    )
    store = MeetingStore(root_dir=tmp_path / "mstore")
    m = store.create_from_audio(src, "渠道扩张私董会", aisi_meeting_id=aisi_meeting_id)

    class FakeD:
        def transcribe_wav(self, wav_path):
            return {"segments": _sample_segs(), "labeled": True, "engine": "fake", "model": "moss"}

    bundle = store.transcribe_meeting(m["meeting_id"], FakeD())
    assert bundle["meeting"]["status"] == "ready"
    return store, m["meeting_id"]


def _fill_review_confirmed(review: dict, seat_map: dict) -> dict:
    chair_id = seat_map["seats"]["H-CHAIR"]["id"]
    risk_id = seat_map["seats"]["AI-RISK"]["id"]
    for mp in review["speaker_mappings"]:
        mp["confirmed"] = True
        if mp["speaker_label"] == "S01":
            mp["seat_id"] = chair_id
            mp["seat_code"] = "H-CHAIR"
        elif mp["speaker_label"] == "S02":
            mp["seat_id"] = risk_id
            mp["seat_code"] = "AI-RISK"
    for s in review["speeches"]:
        s["confirmed"] = True
        s["seat_id"] = chair_id if s["speaker_label"] == "S01" else risk_id
    for a in review["actions"]:
        a["confirmed"] = True
        a["owner_seat_id"] = risk_id
        a["due_date"] = "2026-12-25"
        a["priority"] = "中"
    for c in review["candidates"]:
        c["confirmed"] = True
        c["proposed_by"] = chair_id
    review["human_reviewed"] = True
    return review


def test_infer_due_date_cases():
    ref = date(2026, 12, 22)  # Tuesday 2026-12-22 (weekday check below via date arithmetic)
    assert infer_due_date("2026-12-25", ref) == "2026-12-25"
    assert infer_due_date("明天", ref) == "2026-12-23"
    assert infer_due_date("月底前", ref) == "2026-12-31"
    d = infer_due_date("下周三前完成", ref)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)
    assert date.fromisoformat(d).weekday() == 2 and date.fromisoformat(d) > ref
    assert infer_due_date("看情况再说", ref) == ""


def test_review_sheet_defaults_unconfirmed_and_due_prefill(tmp_path):
    store, mid = _make_store_meeting(tmp_path)
    review = build_review_sheet(store, mid, bridge=None)
    assert review["meeting_id"] == mid
    assert review["human_reviewed"] is False
    assert review["target"]["mode"] == "new_meeting"
    assert all(s["confirmed"] is False for s in review["speeches"])
    assert all(a["confirmed"] is False for a in review["actions"])
    if review["actions"]:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", review["actions"][0]["due_date"])
        assert review["actions"][0]["confirmed"] is False

    p = write_review_sheet(store, mid, tmp_path / "review.json", bridge=None)
    assert p.is_file()
    loaded = json.loads(p.read_text("utf-8"))
    assert loaded["meeting_id"] == mid


@needs_aisi_repo
def test_commit_guards_reject_without_touching_aisi_db(tmp_path):
    aisi_db, info = _make_aisi_test_db(tmp_path)
    store, mid = _make_store_meeting(tmp_path)
    review = _fill_review_confirmed(build_review_sheet(store, mid), info)
    before_sha = _sha(aisi_db)

    with pytest.raises(AisiCommitError) as e1:
        commit_review_to_aisi(store, mid, review, aisi_db_path=aisi_db, confirm=False)
    assert e1.value.code == "ERR_COMMIT_CONFIRM_REQUIRED"

    r2 = dict(review, human_reviewed=False)
    with pytest.raises(AisiCommitError) as e2:
        commit_review_to_aisi(store, mid, r2, aisi_db_path=aisi_db, confirm=True)
    assert e2.value.code == "ERR_REVIEW_NOT_CONFIRMED"

    r3 = json.loads(json.dumps(review, ensure_ascii=False))
    r3["actions"][0]["due_date"] = "下周三"
    with pytest.raises(AisiCommitError) as e3:
        commit_review_to_aisi(store, mid, r3, aisi_db_path=aisi_db, confirm=True)
    assert e3.value.code in ("ERR_REVIEW_DUE_DATE_INVALID", "ERR_REVIEW_ITEM_INVALID")

    r4 = json.loads(json.dumps(review, ensure_ascii=False))
    r4["speeches"][0]["seat_id"] = None
    r4["speeches"][0]["speaker_label"] = "S99_UNMAPPED"
    with pytest.raises(AisiCommitError) as e4:
        commit_review_to_aisi(store, mid, r4, aisi_db_path=aisi_db, confirm=True)
    assert e4.value.code in ("ERR_REVIEW_SPEAKER_UNMAPPED", "ERR_REVIEW_ITEM_INVALID")

    assert _sha(aisi_db) == before_sha, "guards must never modify AISI DB"


@needs_aisi_repo
def test_commit_new_aisi_meeting_official_domain_minutes_and_idempotency(tmp_path):
    aisi_db, info = _make_aisi_test_db(tmp_path)
    mods = info["mods"]
    store, mid = _make_store_meeting(tmp_path)
    review = _fill_review_confirmed(build_review_sheet(store, mid), info)
    review["target"]["close_meeting"] = True
    review["target"]["generate_minutes"] = True

    # Confirm only first 2 speeches (leave later speech unconfirmed to prove filtering).
    review["speeches"][-1]["confirmed"] = False
    expected_speech_rows = sum(1 for s in review["speeches"] if s["confirmed"])
    confirmed_action_count = sum(1 for a in review["actions"] if a["confirmed"])
    confirmed_cand_count = sum(1 for c in review["candidates"] if c["confirmed"])

    res = commit_review_to_aisi(
        store, mid, review, aisi_db_path=aisi_db, confirm=True
    )
    assert res["status"] == "completed", res
    assert res["created_aisi_meeting"] is True
    assert res["readback"]["verified"] is True and res["readback"]["independent"] is True
    aisi_mid = res["aisi_meeting_id"]
    assert isinstance(aisi_mid, int)

    # Independent direct inspection via AISI repos on fresh connection.
    conn = mods.db.connect(str(aisi_db))
    speeches = mods.repos.list_speeches(conn, aisi_mid)
    actions = mods.repos.list_actions(conn, aisi_mid)
    cands = mods.repos.list_candidates(conn, aisi_mid)
    concl = mods.repos.get_conclusion(conn, aisi_mid)
    minutes = mods.repos.get_minutes(conn, aisi_mid)
    mrow = mods.repos.get_meeting(conn, aisi_mid)
    rounds = mods.repos.list_rounds(conn, aisi_mid)
    att = mods.repos.list_attendance(conn, aisi_mid)

    assert len(speeches) == expected_speech_rows
    assert all(s["round_id"] is not None for s in speeches)
    assert all(s["seat_id"] in (info["seats"]["H-CHAIR"]["id"], info["seats"]["AI-RISK"]["id"]) for s in speeches)
    assert len(actions) == confirmed_action_count
    assert len(cands) == confirmed_cand_count
    assert concl is None, "never fabricate voting conclusions; candidates go to vote pool"
    assert mrow["status"] == "closed"
    assert len(rounds) >= 1
    assert len(att) >= 2
    assert minutes is not None and "会议纪要" in minutes["content"] and "自动生成" in minutes["content"]
    assert any(a["title"][:10] in minutes["content"] for a in actions)
    conn.close()

    # Idempotent second commit with identical review: zero extra rows, verified readback.
    res2 = commit_review_to_aisi(store, mid, review, aisi_db_path=aisi_db, confirm=True)
    assert res2["status"] == "already_committed" and res2["duplicate"] is True
    assert res2["readback"]["verified"] is True
    conn = mods.db.connect(str(aisi_db))
    assert len(mods.repos.list_speeches(conn, aisi_mid)) == expected_speech_rows
    assert len(mods.repos.list_actions(conn, aisi_mid)) == confirmed_action_count
    assert len(mods.repos.list_candidates(conn, aisi_mid)) == confirmed_cand_count
    conn.close()

    # Changed review on already-committed meeting is refused without supplement flag.
    changed = json.loads(json.dumps(review, ensure_ascii=False))
    changed["actions"][0]["title"] = "改过的行动标题XYZ"
    with pytest.raises(AisiCommitError) as ec:
        commit_review_to_aisi(store, mid, changed, aisi_db_path=aisi_db, confirm=True)
    assert ec.value.code == "ERR_COMMIT_CONFLICT"
    conn = mods.db.connect(str(aisi_db))
    assert len(mods.repos.list_actions(conn, aisi_mid)) == confirmed_action_count
    conn.close()


@needs_aisi_repo
def test_commit_existing_meeting_auto_start_and_no_close(tmp_path):
    aisi_db, info = _make_aisi_test_db(tmp_path)
    mods = info["mods"]
    # Create an existing AISI meeting in preparing state via domain.
    conn = mods.db.connect(str(aisi_db))
    pre_id = mods.domain.create_meeting(
        conn, "既有议题", "渠道扩张", "", "", info["seats"]["H-CHAIR"]["id"], None, "2026-12-22 19:00"
    )
    conn.commit()
    conn.close()

    store, mid = _make_store_meeting(tmp_path, aisi_meeting_id=pre_id)
    review = _fill_review_confirmed(build_review_sheet(store, mid), info)
    assert review["target"]["mode"] == "existing_meeting"
    assert review["target"]["aisi_meeting_id"] == pre_id
    review["target"]["close_meeting"] = False
    review["target"]["generate_minutes"] = True

    res = commit_review_to_aisi(store, mid, review, aisi_db_path=aisi_db, confirm=True)
    assert res["status"] == "completed"
    assert res["created_aisi_meeting"] is False
    assert res["started_aisi_meeting"] is True
    assert res["closed_aisi_meeting"] is False
    conn = mods.db.connect(str(aisi_db))
    mrow = mods.repos.get_meeting(conn, pre_id)
    minutes = mods.repos.get_minutes(conn, pre_id)
    conn.close()
    assert mrow["status"] == "ongoing"
    assert minutes is not None and "既有议题" in minutes["content"]
    assert "今天议题是渠道扩张" in minutes["content"]


@needs_aisi_repo
def test_atomic_rollback_mid_transaction_leaves_zero_trace(tmp_path):
    aisi_db, info = _make_aisi_test_db(tmp_path)
    mods = info["mods"]
    store, mid = _make_store_meeting(tmp_path)
    review = _fill_review_confirmed(build_review_sheet(store, mid), info)

    # Keep only 2 confirmed speeches; first normal round 1, second round_no=99 to fail inside loop AFTER earlier writes.
    for i, s in enumerate(review["speeches"]):
        s["confirmed"] = i in (0, 1)
    review["speeches"][0]["round_no"] = 1
    review["speeches"][1]["round_no"] = 99
    # Avoid pre-transaction duplicate check issues; disable candidate/action confirmations for clarity
    for a in review["actions"]:
        a["confirmed"] = False

    # Build an isolated pre-existing preparing meeting so rollback can be verified on it too.
    conn = mods.db.connect(str(aisi_db))
    pre_id = mods.domain.create_meeting(
        conn, "回滚目标会", "验证回滚", "", "", None, None, "2026-12-22 20:00"
    )
    conn.commit()
    conn.close()
    review["target"] = {
        "mode": "existing_meeting", "aisi_meeting_id": pre_id,
        "close_meeting": False, "generate_minutes": False,
        "start_meeting": True, "allow_start_meeting": True,
    }

    def dump_hash() -> str:
        c = sqlite3.connect(str(aisi_db))
        try:
            return hashlib.sha256("\n".join(c.iterdump()).encode("utf-8")).hexdigest()
        finally:
            c.close()

    before_dump = dump_hash()
    with pytest.raises(AisiCommitError) as er:
        commit_review_to_aisi(store, mid, review, aisi_db_path=aisi_db, confirm=True)
    assert er.value.code in ("ERR_AISI_DOMAIN_REJECTED", "ERR_REVIEW_ROUND_INVALID")

    assert dump_hash() == before_dump, "entire transaction including start_meeting/rounds/speeches must roll back logically"
    conn = mods.db.connect(str(aisi_db))
    assert mods.repos.get_meeting(conn, pre_id)["status"] == "preparing"
    assert mods.repos.list_rounds(conn, pre_id) == []
    assert mods.repos.list_speeches(conn, pre_id) == []
    assert len(mods.repos.list_actions(conn, pre_id)) == 0
    conn.close()


@needs_aisi_repo
def test_loader_isolates_sys_modules_between_calls(tmp_path):
    import sys

    m1 = load_aisi_modules(AISI_REPO)
    m2 = load_aisi_modules(AISI_REPO)
    assert "app" not in sys.modules and not any(k.startswith("app.") for k in sys.modules)
    assert hasattr(m1.domain, "add_speech") and hasattr(m2.repos, "list_seats")
