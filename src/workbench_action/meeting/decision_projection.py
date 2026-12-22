"""Deterministic read-only projection from AISI official ledgers to chief-of-staff contracts."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .aisi_bridge import AisiReadOnlyBridge


SNAPSHOT_KEYS = (
    "meetings", "seats", "speeches", "candidates", "votes", "conclusions",
    "actions", "minutes", "reviews",
)


def _group(rows: Iterable[Mapping[str, Any]], key: str = "meeting_id") -> dict[int, list[Mapping[str, Any]]]:
    grouped: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[int(row[key])].append(row)
    return grouped


def _seat_summary(seat: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if seat is None:
        return None
    return {
        "seat_id": int(seat["id"]), "code": seat["code"], "name": seat["name"],
        "seat_type": seat["seat_type"],
    }


def _valid_as_of(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"as_of_date must be a real YYYY-MM-DD date: {value!r}") from exc


def _action_projection(row: Mapping[str, Any], case_id: str, as_of: date, seats: dict[int, Mapping[str, Any]], warnings: list[str]) -> dict[str, Any]:
    action_id = int(row["id"])
    owner = seats.get(int(row["owner_seat_id"]))
    if owner is None:
        warnings.append(f"行动项 {action_id} 的责任席位 {row['owner_seat_id']} 不存在")
    status = str(row["status"])
    days_left: int | None = None
    if status == "done":
        follow_up = "done"
        if not row.get("completed_at"):
            warnings.append(f"行动项 {action_id} 已完成但缺 completed_at")
    else:
        try:
            days_left = (date.fromisoformat(str(row["due_date"])) - as_of).days
            if days_left < 0:
                follow_up = "overdue"
            elif days_left <= 3:
                follow_up = "due_soon"
            else:
                follow_up = "not_due"
        except ValueError:
            follow_up = "date_invalid"
            warnings.append(f"行动项 {action_id} 的截止日不是真实日历日期: {row['due_date']}")
    return {
        "action_id": f"aisi-action:{action_id}", "case_id": case_id,
        "title": row["title"], "owner": _seat_summary(owner), "owner_seat_id": row["owner_seat_id"], "due_date": row["due_date"],
        "status": status, "priority": row["priority"], "created_at": row["created_at"],
        "completed_at": row.get("completed_at"), "follow_up": follow_up, "days_left": days_left,
    }


def build_decision_projection(
    snapshot: dict[str, list[dict[str, Any]]],
    as_of_date: str,
    generated_at: str | None = None,
) -> dict[str, Any]:
    as_of = _valid_as_of(as_of_date)
    generated = generated_at or datetime.now(timezone.utc).isoformat()
    seats = {int(row["id"]): row for row in snapshot["seats"]}
    candidates = {int(row["id"]): row for row in snapshot["candidates"]}
    speeches = _group(snapshot["speeches"])
    votes = _group(snapshot["votes"])
    conclusions = _group(snapshot["conclusions"])
    actions = _group(snapshot["actions"])
    minutes = _group(snapshot["minutes"])
    reviews = _group(snapshot["reviews"])

    cases: list[dict[str, Any]] = []
    ordered_meetings = sorted(
        snapshot["meetings"], key=lambda row: (row["scheduled_at"], int(row["id"])), reverse=True,
    )
    for meeting in ordered_meetings:
        meeting_id = int(meeting["id"])
        case_id = f"aisi-meeting:{meeting_id}"
        warnings: list[str] = []
        review_row = reviews.get(meeting_id, [None])[0]
        conclusion = conclusions.get(meeting_id, [None])[0]
        meeting_status = str(meeting["status"])

        if meeting_status == "preparing":
            status = "preparing"
        elif meeting_status == "ongoing":
            status = "deliberating"
        elif meeting_status == "reviewed" and review_row is not None:
            status = "reviewed"
        elif conclusion is not None:
            status = "follow_up"
        else:
            status = "awaiting_decision"
        if meeting_status == "reviewed" and review_row is None:
            warnings.append("会议状态为 reviewed 但缺复盘记录")
        if meeting_status == "closed" and review_row is not None:
            warnings.append("会议仍为 closed 但已有复盘记录")

        chair = seats.get(int(meeting["chair_seat_id"])) if meeting.get("chair_seat_id") is not None else None
        if meeting.get("chair_seat_id") is not None and chair is None:
            warnings.append(f"主席席位 {meeting['chair_seat_id']} 不存在")
        decision = None
        approvals: list[dict[str, Any]] = []
        evidence: list[dict[str, Any]] = []
        if conclusion is not None:
            candidate_id = conclusion.get("candidate_id")
            candidate = candidates.get(int(candidate_id)) if candidate_id is not None else None
            if candidate_id is not None and candidate is None:
                warnings.append(f"正式结论指向不存在的候选项 {candidate_id}")
            decision = {
                "content": conclusion["content"], "method": conclusion["method"],
                "candidate_id": candidate_id, "candidate_title": candidate["title"] if candidate else None,
                "decided_at": conclusion["decided_at"], "official": True,
            }
            evidence.append({
                "evidence_id": f"aisi-conclusion:{conclusion['id']}", "case_id": case_id,
                "kind": "decision", "source_table": "conclusions", "source_id": conclusion["id"],
                "label": conclusion["method"], "excerpt": conclusion["content"],
                "created_at": conclusion["decided_at"], "official": True,
            })
            if conclusion["method"] == "主席裁定":
                approvals.append({
                    "kind": "chair_decision", "candidate_id": candidate_id, "actor": None,
                    "score": None, "comment": None, "recorded_at": conclusion["decided_at"],
                })

        for vote in votes.get(meeting_id, []):
            actor = seats.get(int(vote["seat_id"]))
            if actor is None:
                warnings.append(f"投票席位 {vote['seat_id']} 不存在")
            approvals.append({
                "kind": "vote", "candidate_id": vote["candidate_id"], "actor": _seat_summary(actor),
                "score": int(vote["score"]), "comment": vote["comment"], "recorded_at": vote["cast_at"],
            })
        for speech in speeches.get(meeting_id, []):
            seat = seats.get(int(speech["seat_id"]))
            evidence.append({
                "evidence_id": f"aisi-speech:{speech['id']}", "case_id": case_id, "kind": "speech",
                "source_table": "speeches", "source_id": speech["id"],
                "label": f"{seat['name'] if seat else speech['seat_id']} · {speech['kind']}",
                "excerpt": speech["content"], "created_at": speech["created_at"], "official": True,
            })

        artifacts: list[dict[str, Any]] = []
        for minute in minutes.get(meeting_id, []):
            artifacts.append({
                "artifact_id": f"aisi-minutes:{meeting_id}", "kind": "official_minutes",
                "title": "AISI 正式纪要", "content": minute["content"],
                "generated_at": minute["generated_at"], "official": True,
            })
            evidence.append({
                "evidence_id": f"aisi-minutes:{meeting_id}", "case_id": case_id, "kind": "minutes",
                "source_table": "minutes", "source_id": minute["id"], "label": "AISI 正式纪要",
                "excerpt": minute["content"], "created_at": minute["generated_at"], "official": True,
            })

        review = None
        if review_row is not None:
            reviewer = seats.get(int(review_row["reviewed_by"])) if review_row.get("reviewed_by") is not None else None
            if review_row.get("reviewed_by") is not None and reviewer is None:
                warnings.append(f"复盘人席位 {review_row['reviewed_by']} 不存在")
            review = {
                "summary": review_row["summary"], "lessons": review_row["lessons"],
                "improvements": review_row["improvements"], "reviewed_by": _seat_summary(reviewer),
                "reviewed_by_id": review_row.get("reviewed_by"), "created_at": review_row["created_at"],
            }
        topic = None
        if meeting.get("topic_id") is not None:
            topic = {
                "id": meeting["topic_id"], "title": meeting.get("topic_title"),
                "category": meeting.get("topic_category"),
            }
        case_actions = [
            _action_projection(row, case_id, as_of, seats, warnings)
            for row in actions.get(meeting_id, [])
        ]
        cases.append({
            "case_id": case_id, "title": meeting["title"], "theme": meeting["theme"],
            "background": meeting["background"], "expected_output": meeting["expected_output"],
            "topic": topic, "status": status, "meeting_status": meeting_status,
            "scheduled_at": meeting["scheduled_at"], "chair": _seat_summary(chair),
            "chair_seat_id": meeting.get("chair_seat_id"), "decision": decision, "actions": case_actions,
            "evidence": sorted(evidence, key=lambda item: (item["created_at"], item["evidence_id"])),
            "approvals": sorted(approvals, key=lambda item: (item["recorded_at"], item["kind"])),
            "artifacts": artifacts, "review": review, "data_warnings": warnings,
        })

    return {
        "schema_version": "aisi.chief-of-staff/v1", "generated_at": generated,
        "source": {"system": "aisi-board", "read_only": True},
        "as_of_date": as_of_date, "cases": cases,
    }


def project_from_aisi(
    db_path: Path | str | None,
    as_of_date: str,
    generated_at: str | None = None,
) -> dict[str, Any]:
    bridge = AisiReadOnlyBridge(db_path)
    return build_decision_projection(bridge.read_decision_snapshot(), as_of_date, generated_at)
