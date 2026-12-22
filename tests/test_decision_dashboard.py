from __future__ import annotations

from workbench_action.meeting.decision_dashboard import render_decision_dashboard


def sample_projection() -> dict:
    return {
        "schema_version": "aisi.chief-of-staff/v1",
        "generated_at": "2026-12-23T00:00:00+00:00",
        "source": {"system": "aisi-board", "read_only": True},
        "as_of_date": "2026-12-23",
        "cases": [
            {
                "case_id": "aisi-meeting:1", "title": "待裁定会议", "theme": "增长",
                "status": "awaiting_decision", "meeting_status": "closed", "scheduled_at": "2026-12-20",
                "chair": None, "decision": None, "actions": [], "approvals": [], "artifacts": [],
                "evidence": [], "review": None, "data_warnings": [],
            },
            {
                "case_id": "aisi-meeting:2", "title": "行动会议", "theme": "产品",
                "status": "follow_up", "meeting_status": "closed", "scheduled_at": "2026-12-21",
                "chair": {"seat_id": 1, "code": "H-CHAIR", "name": "主席", "seat_type": "human"},
                "decision": {"content": "先做小步验证", "method": "投票计分", "candidate_id": 1,
                             "candidate_title": "候选A", "decided_at": "2026-12-21 10:00", "official": True},
                "actions": [
                    {"action_id": "aisi-action:3", "case_id": "aisi-meeting:2", "title": "异常日期",
                     "owner": None, "due_date": "2026-02-30", "status": "pending", "priority": "中",
                     "created_at": "", "completed_at": None, "follow_up": "date_invalid", "days_left": None},
                    {"action_id": "aisi-action:2", "case_id": "aisi-meeting:2", "title": "近日行动",
                     "owner": {"name": "刹车"}, "due_date": "2026-12-25", "status": "doing", "priority": "高",
                     "created_at": "", "completed_at": None, "follow_up": "due_soon", "days_left": 2},
                    {"action_id": "aisi-action:1", "case_id": "aisi-meeting:2", "title": "逾期行动",
                     "owner": {"name": "知微"}, "due_date": "2026-12-20", "status": "pending", "priority": "高",
                     "created_at": "", "completed_at": None, "follow_up": "overdue", "days_left": -3},
                    {"action_id": "aisi-action:4", "case_id": "aisi-meeting:2", "title": "已完成无需对账",
                     "owner": {"name": "知微"}, "due_date": "2026-12-20", "status": "done", "priority": "低",
                     "created_at": "", "completed_at": "2026-12-20", "follow_up": "done", "days_left": None},
                ],
                "approvals": [],
                "artifacts": [{"artifact_id": "aisi-minutes:2", "kind": "official_minutes",
                               "title": "AISI 正式纪要", "content": "# 正式纪要", "generated_at": "2026-12-21", "official": True}],
                "evidence": [], "review": None, "data_warnings": ["非法日期需人工修正"],
                "audio_path": "/private/raw-audio.wav",
            },
            {
                "case_id": "aisi-meeting:3", "title": "已复盘会议", "theme": "团队",
                "status": "reviewed", "meeting_status": "reviewed", "scheduled_at": "2026-12-22",
                "chair": None,
                "decision": {"content": "继续当前方向", "method": "主席裁定", "candidate_id": None,
                             "candidate_title": None, "decided_at": "2026-12-22 10:00", "official": True},
                "actions": [], "approvals": [], "artifacts": [], "evidence": [],
                "review": {"summary": "完成", "lessons": "", "improvements": "", "reviewed_by": None, "created_at": ""},
                "data_warnings": [],
            },
        ],
    }


def test_dashboard_has_four_sections_official_content_and_action_order():
    page = render_decision_dashboard(sample_projection())
    for heading in ["今日待裁定", "行动对账", "下一场必须复盘", "最近正式决议"]:
        assert heading in page
    assert "只读投影" in page and "2026-12-23" in page
    assert "投票计分" in page and "主席裁定" in page
    assert "<details>" in page and "<summary>查看 AISI 正式纪要</summary>" in page
    assert page.index('<th scope="row">逾期行动') < page.index('<th scope="row">近日行动') < page.index('<th scope="row">异常日期')
    assert "日期异常" in page
    assert "待裁定会议" in page
    review_section = page.split("下一场必须复盘", 1)[1].split("最近正式决议", 1)[0]
    assert "逾期行动" in review_section and "近日行动" in review_section
    assert "已完成无需对账" not in review_section
    assert "未完成 3 条 / 共 4 条" in review_section


def test_dashboard_escapes_untrusted_content_and_has_no_active_resources():
    projection = sample_projection()
    projection["cases"][0]["title"] = '<script>alert("xss")</script> & 议题'
    projection["cases"][1]["artifacts"][0]["content"] = '</details><script>alert("minutes")</script>'
    projection["cases"][1]["data_warnings"].append('javascript:alert("link")')
    page = render_decision_dashboard(sample_projection() | {"cases": projection["cases"]})

    assert "<script" not in page.lower()
    assert "&lt;script&gt;" in page
    assert "src=" not in page.lower()
    assert "href=" not in page.lower()
    assert "/private/raw-audio.wav" not in page
    assert "javascript:alert" in page
    assert '<html lang="zh-CN">' in page
    assert '<meta name="viewport" content="width=device-width, initial-scale=1.0">' in page


def test_dashboard_renders_empty_states_without_fake_decisions():
    page = render_decision_dashboard({"as_of_date": "2026-12-23", "generated_at": "now", "cases": []})
    assert page.count("暂无") >= 4
    assert "official=true" not in page
