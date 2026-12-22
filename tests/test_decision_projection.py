from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from workbench_action.meeting.aisi_bridge import AisiReadOnlyBridge
from workbench_action.meeting.decision_projection import (
    build_decision_projection,
    project_from_aisi,
)


SCHEMA = """
CREATE TABLE seats (
 id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
 seat_type TEXT NOT NULL, role TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active'
);
CREATE TABLE topics (
 id INTEGER PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL,
 background TEXT NOT NULL DEFAULT '', expected_output TEXT NOT NULL DEFAULT '',
 priority TEXT NOT NULL DEFAULT 'P1', status TEXT NOT NULL DEFAULT 'pool',
 source TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE meetings (
 id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, title TEXT NOT NULL, theme TEXT NOT NULL,
 background TEXT NOT NULL DEFAULT '', expected_output TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
 chair_seat_id INTEGER, topic_id INTEGER, scheduled_at TEXT NOT NULL,
 started_at TEXT, ended_at TEXT, current_round INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE speeches (
 id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, round_id INTEGER, seat_id INTEGER NOT NULL,
 kind TEXT NOT NULL, content TEXT NOT NULL, likes INTEGER NOT NULL DEFAULT 0,
 is_golden INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE candidates (
 id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, title TEXT NOT NULL,
 rationale TEXT NOT NULL DEFAULT '', proposed_by INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE votes (
 id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, candidate_id INTEGER NOT NULL,
 seat_id INTEGER NOT NULL, score INTEGER NOT NULL, comment TEXT NOT NULL DEFAULT '', cast_at TEXT NOT NULL
);
CREATE TABLE conclusions (
 id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, candidate_id INTEGER,
 content TEXT NOT NULL, method TEXT NOT NULL, decided_at TEXT NOT NULL
);
CREATE TABLE action_items (
 id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, title TEXT NOT NULL,
 owner_seat_id INTEGER NOT NULL, due_date TEXT NOT NULL, status TEXT NOT NULL,
 priority TEXT NOT NULL, created_at TEXT NOT NULL, completed_at TEXT
);
CREATE TABLE minutes (
 id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, content TEXT NOT NULL, generated_at TEXT NOT NULL
);
CREATE TABLE reviews (
 id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, summary TEXT NOT NULL,
 lessons TEXT NOT NULL, improvements TEXT NOT NULL, reviewed_by INTEGER, created_at TEXT NOT NULL
);
"""


def make_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for row in [
        (1, "H-CHAIR", "王主席", "human", "主席"),
        (2, "AI-RISK", "刹车", "ai", "风控官"),
        (3, "AI-RES", "知微", "ai", "研究员"),
    ]:
        conn.execute("INSERT INTO seats(id,code,name,seat_type,role) VALUES (?,?,?,?,?)", row)
    conn.execute("INSERT INTO topics(id,title,category,created_at) VALUES (1,'渠道议题','增长获客','2026-12-01')")
    meetings = [
        (1, "M-1", "筹备会", "preparing"),
        (2, "M-2", "讨论会", "ongoing"),
        (3, "M-3", "待定会", "closed"),
        (4, "M-4", "行动会", "closed"),
        (5, "M-5", "复盘会", "reviewed"),
    ]
    for mid, code, title, status in meetings:
        conn.execute(
            "INSERT INTO meetings(id,code,title,theme,status,chair_seat_id,topic_id,scheduled_at,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (mid, code, title, "增长", status, 1, 1, f"2026-12-{10 + mid:02d} 10:00", "2026-12-01"),
        )
    conn.execute("INSERT INTO candidates(id,meeting_id,title,rationale,proposed_by,created_at) VALUES (1,3,'只是候选','未表决',2,'2026-12-13')")
    conn.execute("INSERT INTO candidates(id,meeting_id,title,rationale,proposed_by,created_at) VALUES (2,4,'小步验证','控制成本',2,'2026-12-14')")
    conn.execute("INSERT INTO candidates(id,meeting_id,title,rationale,proposed_by,created_at) VALUES (3,5,'主席方向','',1,'2026-12-15')")
    conn.execute("INSERT INTO conclusions(id,meeting_id,candidate_id,content,method,decided_at) VALUES (1,4,2,'先做一周小步验证','投票计分','2026-12-14 11:00')")
    conn.execute("INSERT INTO conclusions(id,meeting_id,candidate_id,content,method,decided_at) VALUES (2,5,3,'维持当前方向','主席裁定','2026-12-15 11:00')")
    conn.execute("INSERT INTO votes(id,meeting_id,candidate_id,seat_id,score,comment,cast_at) VALUES (1,4,2,2,5,'支持','2026-12-14 10:59')")
    conn.execute("INSERT INTO speeches(id,meeting_id,seat_id,kind,content,created_at) VALUES (1,4,2,'风险拍砖','成本可能翻倍','2026-12-14 10:00')")
    for row in [
        (1, 4, "逾期任务", 2, "2026-12-20", "pending"),
        (2, 4, "今日到期", 2, "2026-12-23", "doing"),
        (3, 4, "三天到期", 2, "2026-12-26", "pending"),
        (4, 4, "四天到期", 2, "2026-12-27", "pending"),
        (5, 4, "非法日期", 2, "2026-02-30", "pending"),
        (6, 4, "已完成", 2, "2026-12-01", "done"),
    ]:
        conn.execute(
            "INSERT INTO action_items(id,meeting_id,title,owner_seat_id,due_date,status,priority,created_at) VALUES (?,?,?,?,?,?, '中','2026-12-14')",
            row,
        )
    conn.execute("INSERT INTO minutes(id,meeting_id,content,generated_at) VALUES (1,4,'# 正式纪要','2026-12-14 12:00')")
    conn.execute("INSERT INTO minutes(id,meeting_id,content,generated_at) VALUES (2,5,'# 复盘纪要','2026-12-15 12:00')")
    conn.execute("INSERT INTO reviews(id,meeting_id,summary,lessons,improvements,reviewed_by,created_at) VALUES (1,5,'完成复盘','小步有效','继续对账',1,'2026-12-16 09:00')")
    conn.execute("INSERT INTO reviews(id,meeting_id,summary,lessons,improvements,reviewed_by,created_at) VALUES (2,4,'状态未推进','','',1,'2026-12-16 09:00')")
    conn.commit()
    return conn


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def by_title(projection: dict, title: str) -> dict:
    return next(case for case in projection["cases"] if case["title"] == title)


def test_projection_maps_five_states_and_official_boundaries(tmp_path):
    db = tmp_path / "aisi.db"
    make_db(db).close()

    result = project_from_aisi(db, "2026-12-23", generated_at="2026-12-23T00:00:00+00:00")

    assert result["schema_version"] == "aisi.chief-of-staff/v1"
    assert result["source"] == {"system": "aisi-board", "read_only": True}
    assert [by_title(result, title)["status"] for title in ["筹备会", "讨论会", "待定会", "行动会", "复盘会"]] == [
        "preparing", "deliberating", "awaiting_decision", "follow_up", "reviewed",
    ]
    assert by_title(result, "待定会")["decision"] is None
    decision = by_title(result, "行动会")["decision"]
    assert decision == {
        "content": "先做一周小步验证", "method": "投票计分", "candidate_id": 2,
        "candidate_title": "小步验证", "decided_at": "2026-12-14 11:00", "official": True,
    }
    assert by_title(result, "行动会")["artifacts"][0]["official"] is True
    assert by_title(result, "行动会")["case_id"] == "aisi-meeting:4"
    assert by_title(result, "行动会")["topic"]["title"] == "渠道议题"


def test_actions_approvals_and_warnings(tmp_path):
    db = tmp_path / "aisi.db"
    make_db(db).close()
    result = project_from_aisi(db, "2026-12-23", generated_at="2026-12-23T00:00:00+00:00")
    case = by_title(result, "行动会")
    actions = {action["title"]: action for action in case["actions"]}

    assert actions["逾期任务"]["follow_up"] == "overdue"
    assert actions["今日到期"]["follow_up"] == "due_soon" and actions["今日到期"]["days_left"] == 0
    assert actions["三天到期"]["follow_up"] == "due_soon" and actions["三天到期"]["days_left"] == 3
    assert actions["四天到期"]["follow_up"] == "not_due"
    assert actions["非法日期"]["follow_up"] == "date_invalid" and actions["非法日期"]["days_left"] is None
    assert actions["已完成"]["follow_up"] == "done"
    assert actions["已完成"]["owner"]["code"] == "AI-RISK"
    assert any("completed_at" in warning for warning in case["data_warnings"])
    assert any("2026-02-30" in warning for warning in case["data_warnings"])
    assert any("复盘" in warning for warning in case["data_warnings"])

    vote = next(approval for approval in case["approvals"] if approval["kind"] == "vote")
    assert vote["actor"]["code"] == "AI-RISK" and vote["score"] == 5
    chair = by_title(result, "复盘会")["approvals"][0]
    assert chair == {
        "kind": "chair_decision", "candidate_id": 3, "actor": None,
        "score": None, "comment": None, "recorded_at": "2026-12-15 11:00",
    }


def test_reviewed_without_review_is_conservative(tmp_path):
    db = tmp_path / "aisi.db"
    conn = make_db(db)
    conn.execute("INSERT INTO meetings(id,code,title,theme,status,scheduled_at,created_at) VALUES (6,'M-6','缺复盘','增长','reviewed','2026-12-16','2026-12-01')")
    conn.commit()
    conn.close()
    result = project_from_aisi(db, "2026-12-23", generated_at="2026-12-23T00:00:00+00:00")
    case = by_title(result, "缺复盘")
    assert case["status"] == "awaiting_decision"
    assert case["data_warnings"]


def test_snapshot_unlimited_deterministic_and_strictly_read_only(tmp_path):
    db = tmp_path / "aisi.db"
    conn = make_db(db)
    for mid in range(6, 206):
        conn.execute("INSERT INTO meetings(id,code,title,theme,status,scheduled_at,created_at) VALUES (?,?,?,?,?,?,?)",
                     (mid, f"M-{mid}", f"会议{mid}", "增长", "preparing", "2026-12-20", "2026-12-01"))
    conn.commit()
    conn.close()
    before_hash = digest(db)
    before_files = list(tmp_path.iterdir())

    bridge = AisiReadOnlyBridge(db)
    snapshot = bridge.read_decision_snapshot()
    assert len(snapshot["meetings"]) == 205
    assert [row["id"] for row in snapshot["meetings"]] == sorted((row["id"] for row in snapshot["meetings"]), reverse=True)
    first = build_decision_projection(snapshot, "2026-12-23", generated_at="2026-12-23T00:00:00+00:00")
    second = build_decision_projection(snapshot, "2026-12-23", generated_at="2026-12-23T00:00:00+00:00")
    assert json.dumps(first, ensure_ascii=False, sort_keys=True) == json.dumps(second, ensure_ascii=False, sort_keys=True)
    assert digest(db) == before_hash
    assert list(tmp_path.iterdir()) == before_files


def test_dangling_references_generate_warnings(tmp_path):
    db = tmp_path / "aisi.db"
    conn = make_db(db)
    conn.execute("INSERT INTO meetings(id,code,title,theme,status,chair_seat_id,scheduled_at,created_at) VALUES (6,'M-6','脏数据','增长','closed',999,'2026-12-16','2026-12-01')")
    conn.execute("INSERT INTO conclusions(id,meeting_id,candidate_id,content,method,decided_at) VALUES (3,6,999,'悬空候选','投票计分','2026-12-16')")
    conn.execute("INSERT INTO action_items(id,meeting_id,title,owner_seat_id,due_date,status,priority,created_at) VALUES (7,6,'悬空责任人',999,'2026-12-30','pending','中','2026-12-16')")
    conn.commit()
    conn.close()
    result = project_from_aisi(db, "2026-12-23", generated_at="2026-12-23T00:00:00+00:00")
    case = by_title(result, "脏数据")
    assert case["chair"] is None and case["actions"][0]["owner"] is None
    assert case["chair_seat_id"] == 999 and case["actions"][0]["owner_seat_id"] == 999
    assert len(case["data_warnings"]) >= 3


def test_invalid_as_of_date_fails_clearly():
    with pytest.raises(ValueError, match="as_of_date"):
        build_decision_projection({key: [] for key in ["meetings", "seats", "speeches", "candidates", "votes", "conclusions", "actions", "minutes", "reviews"]}, "2026-02-30")


@pytest.mark.parametrize("filename", ["q?x.db", "h#x.db", "p%x.db"])
def test_read_only_uri_preserves_special_filename_characters(tmp_path, filename):
    db = tmp_path / filename
    make_db(db).close()
    before = digest(db)
    before_names = sorted(path.name for path in tmp_path.iterdir())
    snapshot = AisiReadOnlyBridge(db).read_decision_snapshot()
    assert len(snapshot["meetings"]) == 5
    assert digest(db) == before
    assert sorted(path.name for path in tmp_path.iterdir()) == before_names


def test_missing_review_reviewer_is_warned_and_raw_ids_are_preserved(tmp_path):
    db = tmp_path / "aisi.db"
    conn = make_db(db)
    conn.execute("INSERT INTO meetings(id,code,title,theme,status,scheduled_at,created_at) VALUES (6,'M-6','悬空复盘人','增长','closed','2026-12-16','2026-12-01')")
    conn.execute("INSERT INTO reviews(id,meeting_id,summary,lessons,improvements,reviewed_by,created_at) VALUES (3,6,'s','l','i',999,'2026-12-16')")
    conn.execute("INSERT INTO meetings(id,code,title,theme,status,scheduled_at,created_at) VALUES (7,'M-7','合法空复盘人','增长','closed','2026-12-17','2026-12-01')")
    conn.execute("INSERT INTO reviews(id,meeting_id,summary,lessons,improvements,reviewed_by,created_at) VALUES (4,7,'s','l','i',NULL,'2026-12-17')")
    conn.commit()
    conn.close()
    result = project_from_aisi(db, "2026-12-23", generated_at="2026-12-23T00:00:00+00:00")
    missing = by_title(result, "悬空复盘人")
    assert missing["review"]["reviewed_by"] is None
    assert missing["review"]["reviewed_by_id"] == 999
    assert any("999" in warning for warning in missing["data_warnings"])
    valid = by_title(result, "合法空复盘人")
    assert valid["review"]["reviewed_by_id"] is None
    assert not any("复盘人席位" in warning for warning in valid["data_warnings"])
    dangling = by_title(project_from_aisi(db, "2026-12-23", generated_at="2026-12-23T00:00:00+00:00"), "悬空复盘人")
    assert dangling["case_id"] == "aisi-meeting:6"
