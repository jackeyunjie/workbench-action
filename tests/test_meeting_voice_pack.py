"""TDD tests for meeting-v1 voice workflow pack (M01-M04) and cross-step meeting_id chaining."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from workbench_action.meeting.moss import Segment
from workbench_action.meeting.store import MeetingStore
from workbench_action.voice.mcp_server import VoiceMcpTools
from workbench_action.voice.param_extraction import extract_workflow_params
from workbench_action.voice.plan import VoicePlanService
from workbench_action.voice.video_executor import MultiPackExecutor
from workbench_action.voice.workflow_router import VoiceWorkflowService, WorkflowCatalog, default_manifest_paths

MEETING_MANIFEST = Path(__file__).resolve().parents[1] / "workflows" / "meeting" / "v1" / "manifest.json"


def _make_wav(tmp_path: Path, name: str = "meeting-src.wav") -> Path:
    p = tmp_path / name
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=2.0",
         "-ar", "16000", "-ac", "1", str(p)],
        check=True, capture_output=True, timeout=30,
    )
    return p


def _segs() -> list[Segment]:
    return [
        Segment(0, 0.0, 0.6, "S01", "今天讨论渠道扩张议题"),
        Segment(1, 0.7, 1.3, "S02", "渠道成本可能翻倍有风险"),
        Segment(2, 1.4, 1.9, "S01", "结论先小步测试下周三前完成测算"),
    ]


class _FakeDiarizer:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.closed = False

    def close(self):
        self.closed = True

    def transcribe_wav(self, wav_path):
        if self.fail:
            raise RuntimeError("simulated MOSS connection lost")
        return {"segments": _segs(), "labeled": True, "engine": "fake-moss", "model": "test"}


def _fake_aisi_seats_db(tmp_path: Path) -> Path:
    db = tmp_path / "fake_aisi_seats.db"
    c = sqlite3.connect(db)
    c.executescript(
        """
        CREATE TABLE seats (
            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
            seat_type TEXT NOT NULL, role TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active'
        );
        INSERT INTO seats(code,name,seat_type,role) VALUES ('H-CHAIR','主席示例','human','主席');
        INSERT INTO seats(code,name,seat_type,role) VALUES ('AI-RISK','风控示例','ai','风控官');
        """
    )
    c.commit()
    c.close()
    return db


def _make_pack_executor(tmp_path: Path, fake_aisi_db: Path | None = None, fail_asr: bool = False, opened: list | None = None):
    from workbench_action.meeting.voice_executor import MeetingWorkflowExecutor

    store_root = tmp_path / "meeting-store"
    opened_list = opened if opened is not None else []
    mexec = MeetingWorkflowExecutor(
        store_root=store_root,
        diarizer_factory=lambda: _FakeDiarizer(fail=fail_asr),
        open_browser_fn=lambda url: opened_list.append(url) or True,
        default_aisi_db=fake_aisi_db,
    )
    return mexec, store_root, opened_list


# ---------- Catalog, routing and parameter extraction ----------


def test_default_catalog_includes_meeting_pack_and_matches_ids():
    paths = default_manifest_paths()
    assert any(p.name == "manifest.json" and p.parent.parent.name == "meeting" for p in paths)
    cat = WorkflowCatalog(manifest_paths=paths)
    assert len(cat.workflows) == 20  # H01-H10 + V01-V05 + M01-M05
    for wid in ("M01", "M02", "M03", "M04", "M05"):
        assert wid in cat.workflows
        wf = cat.workflows[wid]
        assert wf.workflow_key == "meeting-v1"
    # Spoken id forms route deterministically
    svc_cat = cat
    from workbench_action.voice.workflow_router import match_workflow
    for text, expected in (
        ("M01", "M01"), ("M零一", "M01"), ("M二", "M02"), ("m零四", "M04"),
        ("查一下渠道成本相关的会议", "M01"),
        ("把会议录音转写出来并分离说话人", "M02"),
        ("生成会议摘要", "M03"),
        ("打开会议审核确认网页", "M04"),
    ):
        m = match_workflow(text, svc_cat)
        assert m.status == "matched" and m.workflow_id == expected, (text, m)


def test_meeting_param_extraction_queries_paths_and_ids(tmp_path):
    cat = WorkflowCatalog(manifest_paths=[MEETING_MANIFEST])
    m01 = extract_workflow_params(cat.get("M01"), "查一下渠道成本相关的会议")
    assert "渠道成本" in m01["input"]["query"]
    q_meta = next(p for p in m01["parsed_params"] if p["field"] == "query")
    assert q_meta["source"] == "voice"

    m01_all = extract_workflow_params(cat.get("M01"), "列出最近的会议")
    assert m01_all["input"]["query"] == ""

    qdir = tmp_path / "q.wav"
    qdir.write_bytes(b"x")
    m02 = extract_workflow_params(cat.get("M02"), f"导入会议录音，路径是“{qdir}”")
    assert m02["input"]["audio_path"] == str(qdir)

    m02_desk = extract_workflow_params(cat.get("M02"), "把桌面上的私董会录音.m4a 转写一下")
    assert m02_desk["input"]["audio_path"].endswith("/Desktop/私董会录音.m4a")
    assert m02_desk["warnings"]  # expanded path warning shown for confirmation

    m03 = extract_workflow_params(cat.get("M03"), "给 mtg-0123456789ab 生成会议摘要")
    assert m03["input"]["meeting_id"] == "mtg-0123456789ab"


# ---------- Executor behaviors & independent readback ----------


def test_m01_search_with_independent_readback(tmp_path):
    mexec, root, _ = _make_pack_executor(tmp_path)
    store = MeetingStore(root_dir=root)
    wav = _make_wav(tmp_path)
    store.create_from_audio(wav, "渠道扩张私董会")
    bundle = store.transcribe_meeting(store.list_meetings()[0]["meeting_id"], _FakeDiarizer())
    assert bundle["meeting"]["status"] == "ready"
    store.close()

    cat = WorkflowCatalog(manifest_paths=[MEETING_MANIFEST])
    wf = cat.get("M01")
    from dataclasses import replace
    wf_hit = replace(wf, workflow_input={**wf.workflow_input, "query": "渠道扩张"})
    out = mexec(wf_hit, "voice-1111111111111111", "h" * 64)
    assert out["readback"]["verified"] is True and out["readback"]["independent"] is True
    assert out["detail"]["count"] >= 1

    wf_miss = replace(wf, workflow_input={**wf.workflow_input, "query": "不存在的词zzz"})
    out2 = mexec(wf_miss, "voice-2222222222222222", "h" * 64)
    assert out2["detail"]["count"] == 0 and out2["readback"]["verified"] is True


def test_m02_m03_pipeline_with_explicit_meeting_id_and_readback(tmp_path):
    mexec, root, _ = _make_pack_executor(tmp_path)
    wav = _make_wav(tmp_path, "src2.wav")
    cat = WorkflowCatalog(manifest_paths=[MEETING_MANIFEST])
    from dataclasses import replace

    mid = "mtg-abc123def456"
    wf2 = replace(cat.get("M02"), workflow_input={
        "audio_path": str(wav), "title": "渠道扩张私董会", "meeting_id": mid,
    })
    out2 = mexec(wf2, "voice-3333333333333333", "a" * 64)
    assert out2["readback"]["verified"] is True
    assert out2["detail"]["meeting_id"] == mid and out2["detail"]["segment_count"] == 3

    # Invalid explicit meeting_id rejected at create_from_audio
    store = MeetingStore(root_dir=root)
    with pytest.raises(ValueError):
        store.create_from_audio(wav, "x", meeting_id="../evil")
    store.close()

    wf3 = replace(cat.get("M03"), workflow_input={"meeting_id": mid, "llm_url": "", "llm_model": ""})
    out3 = mexec(wf3, "voice-4444444444444444", "b" * 64)
    assert out3["readback"]["verified"] is True
    assert out3["detail"]["summary_text_sha256"] and out3["detail"]["summary_text_sha256"] != "x"
    assert Path(out3["detail"]["summary_file"]).is_file() and Path(out3["detail"]["summary_file"]).read_text("utf-8")
    assert "summary_text" not in out3["detail"]  # raw summary kept in 0600 file, not ledger detail
    assert out3["detail"]["cloud_llm_used"] is False

    # Non-loopback LLM refused (never sends meeting transcript to cloud via voice)
    wf3_bad = replace(cat.get("M03"), workflow_input={
        "meeting_id": mid, "llm_url": "https://api.example.com/v1", "llm_model": "gpt",
    })
    with pytest.raises(Exception) as eb:
        mexec(wf3_bad, "voice-5555555555555555", "c" * 64)
    assert getattr(eb.value, "code", "") == "ERR_MEETING_NON_LOOPBACK_LLM"


def test_m02_asr_failure_keeps_audio_and_fails_readback(tmp_path):
    mexec, root, _ = _make_pack_executor(tmp_path, fail_asr=True)
    wav = _make_wav(tmp_path, "src3.wav")
    cat = WorkflowCatalog(manifest_paths=[MEETING_MANIFEST])
    from dataclasses import replace
    wf2 = replace(cat.get("M02"), workflow_input={"audio_path": str(wav), "title": "失败测试", "meeting_id": ""})
    # store.transcribe_meeting catches diarizer exceptions internally and marks status failed -> readback not ok
    out = mexec(wf2, "voice-6666666666666666", "d" * 64)
    assert out["readback"]["verified"] is False
    mid = out["detail"]["meeting_id"]
    assert (root / "audio" / f"{mid}.wav").is_file()


def test_m04_launches_detached_review_web_reuses_and_never_logs_token(tmp_path):
    fake_db = _fake_aisi_seats_db(tmp_path)
    mexec, root, opened = _make_pack_executor(tmp_path, fake_aisi_db=fake_db, opened=[])
    store = MeetingStore(root_dir=root)
    wav = _make_wav(tmp_path, "src4.wav")
    m = store.create_from_audio(wav, "审核测试会")
    store.transcribe_meeting(m["meeting_id"], _FakeDiarizer())
    store.close()
    mid = m["meeting_id"]

    cat = WorkflowCatalog(manifest_paths=[MEETING_MANIFEST])
    from dataclasses import replace
    wf4 = replace(cat.get("M04"), workflow_input={
        "meeting_id": mid, "aisi_db": str(fake_db), "open_browser": True, "timeout_s": 120,
    })

    # Run via full service with real MultiPackExecutor routing meeting-v1
    mpack = MultiPackExecutor(
        meeting_executor=mexec,
        video_executor=lambda *a: {"detail": {}, "readback": {"verified": True}},
        hermass_executor=lambda *a: {"detail": {}, "readback": {"verified": True}},
    )
    ledger = tmp_path / "evidence.jsonl"
    svc = VoiceWorkflowService(
        manifest_paths=[MEETING_MANIFEST], ledger_path=ledger,
        pending_dir=tmp_path / "pending", mismatch_path=tmp_path / "mismatches.jsonl",
        executor=mpack,
    )
    prop = svc.prepare("打开会议审核确认网页", workflow_id="M04")
    assert prop["status"] == "needs_confirmation" and prop["grant_required"] is True
    # inject exact meeting_id via fresh prepare with param_overrides
    svc._drop_pending(prop["run_id"])
    prop = svc.prepare("打开会议审核确认网页", workflow_id="M04", param_overrides={"meeting_id": mid})
    g = svc.approve(run_id=prop["run_id"], confirm_token=prop["confirm_token"], approved=True)
    res1 = svc.execute(run_id=prop["run_id"], confirm_token=prop["confirm_token"], confirmed=True, grant=g["grant"])
    assert res1["status"] == "completed", res1
    assert res1["readback"]["verified"] is True
    assert len(opened) == 1 and opened[0].startswith("http://127.0.0.1:")

    # Token never written to evidence ledger
    raw_ledger = ledger.read_text("utf-8")
    assert "token=" not in raw_ledger
    token_in_url = opened[0].split("token=", 1)[1]
    assert token_in_url not in raw_ledger
    # Session record file has full URL and 0600 mode
    rec_path = root / "review_sessions" / f"{mid}.json"
    assert rec_path.is_file()
    assert stat.S_IMODE(rec_path.stat().st_mode) == 0o600
    rec = json.loads(rec_path.read_text("utf-8"))
    assert rec["url"] == opened[0]
    pid = rec["pid"]

    try:
        # Second call reuses running server (same pid), no duplicate server process
        prop2 = svc.prepare("打开会议审核确认网页", workflow_id="M04", param_overrides={"meeting_id": mid})
        g2 = svc.approve(run_id=prop2["run_id"], confirm_token=prop2["confirm_token"], approved=True)
        res2 = svc.execute(run_id=prop2["run_id"], confirm_token=prop2["confirm_token"], confirmed=True, grant=g2["grant"])
        assert res2["status"] == "completed"
        assert res2["detail"]["reused_existing_session"] is True
        assert res2["detail"]["pid"] == pid
        assert len(opened) == 2  # opened browser again, same URL
    finally:
        # Clean shutdown via review-web shutdown endpoint
        r = httpx.post(f"{rec['url'].split('/?')[0]}/shutdown", data={"token": token_in_url}, timeout=5, trust_env=False)
        assert r.status_code == 200
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)


# ---------- Plan chaining M02 -> M03 -> M04 with frozen meeting_id ----------


def test_plan_chains_meeting_id_frozen_and_fail_stops_on_m02_failure(tmp_path):
    wav = _make_wav(tmp_path, "plan-src.wav")
    calls: list = []

    def failing_m02(workflow, run_id, input_hash):
        calls.append(workflow.workflow_id)
        return {"detail": {"meeting_id": "mtg-000000000000"}, "readback": {"verified": False}}

    svc = VoiceWorkflowService(
        manifest_paths=[MEETING_MANIFEST],
        ledger_path=tmp_path / "ledger.jsonl",
        pending_dir=tmp_path / "pending",
        mismatch_path=tmp_path / "mismatches.jsonl",
        executor=failing_m02,
    )
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    text = "导入会议录音；然后生成会议摘要；最后打开会议审核确认网页"
    prep = plans.prepare_plan(text, workflow_ids=["M02", "M03", "M04"], step_param_overrides=[
        {"audio_path": str(wav), "title": "失败链测试"},
        {},
        {"open_browser": False},
    ])
    assert prep["status"] == "needs_confirmation", prep
    mid0 = prep["steps"][0]["proposed_action"]["input"]["meeting_id"]
    assert re.fullmatch(r"mtg-[0-9a-f]{12}", mid0)
    assert prep["steps"][1]["proposed_action"]["input"]["meeting_id"] == mid0
    assert prep["steps"][2]["proposed_action"]["input"]["meeting_id"] == mid0
    assert any("会议继承" in b["label"] for b in prep["steps"][1]["bindings"])

    assert plans.approve_plan(prep["plan_id"], prep["confirm_token"], approved=True)["status"] == "plan_approved"
    ex = plans.execute_plan(prep["plan_id"], prep["confirm_token"], confirmed=True)
    assert ex["status"] == "aborted" and ex["aborted_at_step"] == 0
    assert calls == ["M02"]  # M03 and M04 never ran after M02 failed


def test_plan_full_m02_m03_m04_executes_end_to_end_without_touching_aisi(tmp_path):
    fake_db = _fake_aisi_seats_db(tmp_path)
    before_db = fake_db.read_bytes()
    wav = _make_wav(tmp_path, "chain-src.wav")
    mexec, root, opened = _make_pack_executor(tmp_path, fake_aisi_db=fake_db, opened=[])
    mpack = MultiPackExecutor(
        meeting_executor=mexec,
        video_executor=lambda *a: {"detail": {}, "readback": {"verified": True}},
        hermass_executor=lambda *a: {"detail": {}, "readback": {"verified": True}},
    )
    svc = VoiceWorkflowService(
        manifest_paths=[MEETING_MANIFEST],
        ledger_path=tmp_path / "ledger2.jsonl",
        pending_dir=tmp_path / "pending2",
        mismatch_path=tmp_path / "mismatches2.jsonl",
        executor=mpack,
    )
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans2")
    text = "导入会议录音；然后生成会议摘要；最后打开会议审核确认网页"
    prep2 = plans.prepare_plan(text, workflow_ids=["M02", "M03", "M04"], step_param_overrides=[
        {"audio_path": str(wav), "title": "三步链真实会"},
        {},
        {"open_browser": False, "timeout_s": 120},
    ])
    assert prep2["status"] == "needs_confirmation"
    mid2 = prep2["steps"][0]["proposed_action"]["input"]["meeting_id"]
    assert re.fullmatch(r"mtg-[0-9a-f]{12}", mid2)
    assert prep2["steps"][1]["proposed_action"]["input"]["meeting_id"] == mid2
    assert prep2["steps"][2]["proposed_action"]["input"]["meeting_id"] == mid2

    assert plans.approve_plan(prep2["plan_id"], prep2["confirm_token"], approved=True)["status"] == "plan_approved"
    ex = plans.execute_plan(prep2["plan_id"], prep2["confirm_token"], confirmed=True)
    assert ex["status"] == "completed", ex
    assert [s["workflow_id"] for s in ex["steps"]] == ["M02", "M03", "M04"]
    assert opened == []
    assert fake_db.read_bytes() == before_db  # AISI DB never written

    rec = json.loads((root / "review_sessions" / f"{mid2}.json").read_text("utf-8"))
    base = rec["url"].split("/?")[0]
    tok = rec["url"].split("token=", 1)[1]
    r = httpx.post(f"{base}/shutdown", data={"token": tok}, timeout=5, trust_env=False)
    assert r.status_code == 200


def test_plan_step_param_overrides_validates_shape(tmp_path):
    svc = VoiceWorkflowService(
        manifest_paths=[MEETING_MANIFEST],
        ledger_path=tmp_path / "l.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=lambda *a: {"detail": {}, "readback": {"verified": True}},
    )
    plans = VoicePlanService(svc, plan_dir=tmp_path / "pl")
    bad = plans.prepare_plan("查一下会议；然后生成会议摘要", workflow_ids=["M01", "M03"],
                             step_param_overrides=[{"query": "成本"}])
    assert bad["code"] == "ERR_PLAN_WORKFLOW_IDS_MISMATCH" and bad["status"] == "error"
