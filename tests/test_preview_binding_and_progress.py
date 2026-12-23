"""TDD tests for deterministic preview binding, drift guard, and live plan progress."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from workbench_action.meeting.moss import Segment
from workbench_action.meeting.store import MeetingStore
from workbench_action.meeting.voice_executor import MeetingWorkflowExecutor
from workbench_action.voice.local_runner import run_plan_command
from workbench_action.voice.plan import VoicePlanService
from workbench_action.voice.video_executor import MultiPackExecutor
from workbench_action.voice.workflow_router import VoiceWorkflowService


def _setup_ready_meeting(tmp_path: Path, monkeypatch, mid: str = "mtg-aabbccddeeff") -> Path:
    store_root = tmp_path / "mstore"
    monkeypatch.setenv("AISI_MEETINGS_HOME", str(store_root))
    import subprocess
    wav = tmp_path / "src.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
         "-ar", "16000", "-ac", "1", str(wav)],
        check=True, capture_output=True, timeout=30,
    )
    store = MeetingStore(root_dir=store_root)
    store.create_from_audio(wav, "渠道扩张会议", meeting_id=mid)

    class FakeD:
        def transcribe_wav(self, wav_path):
            return {
                "segments": [
                    Segment(0, 0.0, 0.6, "S01", "今天讨论渠道扩张，我们先看数据"),
                    Segment(1, 0.7, 1.2, "S02", "风险是成本翻倍，担心投流亏钱"),
                    Segment(2, 1.3, 1.8, "S01", "结论小步测试，下周三前完成测算"),
                ],
                "labeled": True, "engine": "fake", "model": "test",
            }

    store.transcribe_meeting(mid, FakeD())
    store.close()
    return store_root


def _build_service(tmp_path: Path, store_root: Path, video_calls: list):
    mexec = MeetingWorkflowExecutor(store_root=store_root, diarizer_factory=lambda: None)

    def exec_fn(workflow, run_id, input_hash):
        if workflow.workflow_key == "meeting-v1":
            return mexec(workflow, run_id, input_hash)
        if workflow.workflow_key == "video-v1":
            video_calls.append({"workflow_id": workflow.workflow_id, "run_id": run_id, "input": dict(workflow.workflow_input)})
            ext = ".wav" if workflow.workflow_id == "V03" else ".mp4"
            return {
                "detail": {
                    "artifact_path": f"/tmp/{run_id}{ext}",
                    "narration_wav_path": f"/tmp/{workflow.workflow_input.get('speech_run_id') or run_id}.wav",
                },
                "readback": {"verified": True},
            }
        return {"detail": {}, "readback": {"verified": True}}

    svc = VoiceWorkflowService(
        manifest_paths=[
            Path(__file__).resolve().parents[1] / "workflows" / "meeting" / "v1" / "manifest.json",
            Path(__file__).resolve().parents[1] / "workflows" / "video" / "v1" / "manifest.json",
        ],
        ledger_path=tmp_path / "ledger.jsonl",
        pending_dir=tmp_path / "pending",
        mismatch_path=tmp_path / "mismatches.jsonl",
        executor=exec_fn,
    )
    return svc


def test_preview_binding_m03_v03_v04_freezes_text_and_reuse(tmp_path, monkeypatch):
    mid = "mtg-aabbccddeeff"
    store_root = _setup_ready_meeting(tmp_path, monkeypatch, mid)
    vcalls: list = []
    svc = _build_service(tmp_path, store_root, vcalls)
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")

    text = "生成会议摘要；然后用这段摘要配音；最后用刚才的配音做成口播成片，竖屏"
    prep = plans.prepare_plan(
        text, workflow_ids=["M03", "V03", "V04"],
        step_param_overrides=[{"meeting_id": mid}, {}, {}],
    )
    assert prep["status"] == "needs_confirmation", prep
    s0, s1, s2 = prep["steps"]
    assert s0["preview"]["kind"] == "meeting_offline_summary"
    preview_text = s0["preview"]["summary_text"]
    assert "发言概览" in preview_text
    assert s1["proposed_action"]["input"]["text"] == preview_text
    assert s2["proposed_action"]["input"]["text"] == preview_text
    assert s2["proposed_action"]["input"]["speech_run_id"] == s1["run_id"]

    s1_sources = {p["field"]: p["source"] for p in s1["parsed_params"]}
    assert s1_sources["text"] == "plan_preview"
    assert any("摘要预览" in b["label"] for b in s1["bindings"])

    assert plans.approve_plan(prep["plan_id"], prep["confirm_token"], approved=True)["status"] == "plan_approved"
    ex = plans.execute_plan(prep["plan_id"], prep["confirm_token"], confirmed=True)
    assert ex["status"] == "completed", ex
    assert [c["workflow_id"] for c in vcalls] == ["V03", "V04"]
    assert vcalls[0]["input"]["text"] == preview_text
    assert vcalls[1]["input"]["text"] == preview_text
    assert vcalls[1]["input"]["speech_run_id"] == vcalls[0]["run_id"]
    # Ledger must not contain the preview summary body text
    ledger_text = (tmp_path / "ledger.jsonl").read_text("utf-8")
    assert "发言概览" not in ledger_text


def test_preview_unavailable_refuses_anaphoric_downstream_and_cleans_pendings(tmp_path, monkeypatch):
    mid = "mtg-aabbccddeeff"
    store_root = _setup_ready_meeting(tmp_path, monkeypatch, mid)
    svc = _build_service(tmp_path, store_root, [])
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")

    # 1. LLM-based summary cannot be deterministically previewed -> refuse if downstream asks for it
    p1 = plans.prepare_plan(
        "用模型生成摘要；然后用这段摘要配音",
        workflow_ids=["M03", "V03"],
        step_param_overrides=[{"meeting_id": mid, "llm_url": "http://127.0.0.1:11434/v1", "llm_model": "qwen3:8b"}, {}],
    )
    assert p1["status"] == "error" and p1["code"] == "ERR_PLAN_PREVIEW_UNAVAILABLE"
    assert p1["failed_step_index"] == 1
    assert list(svc.list_pending()) == []

    # 2. Non-ready meeting cannot be previewed -> refuse
    p2 = plans.prepare_plan(
        "生成摘要；然后用这段摘要配音",
        workflow_ids=["M03", "V03"],
        step_param_overrides=[{"meeting_id": "mtg-999999999999"}, {}],
    )
    assert p2["status"] == "error" and p2["code"] == "ERR_PLAN_PREVIEW_UNAVAILABLE"
    assert list(svc.list_pending()) == []

    # 3. Summary present but downstream supplies its OWN explicit text (no summary anaphora) -> plan OK, no preview override
    p3 = plans.prepare_plan(
        "生成会议摘要；然后生成旁白配音，文案是“我自己指定的文案”",
        workflow_ids=["M03", "V03"],
        step_param_overrides=[{"meeting_id": mid}, {}],
    )
    assert p3["status"] == "needs_confirmation"
    assert p3["steps"][1]["proposed_action"]["input"]["text"] == "我自己指定的文案"


def test_preview_drift_after_confirmation_aborts_before_video(tmp_path, monkeypatch):
    mid = "mtg-aabbccddeeff"
    store_root = _setup_ready_meeting(tmp_path, monkeypatch, mid)
    vcalls: list = []
    svc = _build_service(tmp_path, store_root, vcalls)
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")

    prep = plans.prepare_plan(
        "生成会议摘要；然后用这段摘要配音",
        workflow_ids=["M03", "V03"],
        step_param_overrides=[{"meeting_id": mid}, {}],
    )
    assert prep["status"] == "needs_confirmation"
    orig_text = prep["steps"][1]["proposed_action"]["input"]["text"]
    assert plans.approve_plan(prep["plan_id"], prep["confirm_token"], approved=True)["status"] == "plan_approved"

    # Simulate meeting transcript modified AFTER user confirmed the plan
    store = MeetingStore(root_dir=store_root)
    store._conn.execute(
        "UPDATE segments SET text=? WHERE meeting_id=? AND idx=0",
        ("这段内容在确认之后被人改长了，字数统计一定发生变化，主题也变成了完全不同的供应链风险评估", mid),
    )
    store._conn.commit()
    store.close()

    ex = plans.execute_plan(prep["plan_id"], prep["confirm_token"], confirmed=True)
    assert ex["status"] == "aborted", ex
    assert ex["aborted_at_step"] == 0
    assert ex["failed_step"]["code"] == "ERR_PLAN_PREVIEW_DRIFT"
    assert ex["completed_count"] == 0
    assert vcalls == []  # V03 never ran with unconfirmed changed text!
    remaining_ids = {p["run_id"] for p in svc.list_pending()}
    assert prep["steps"][1]["run_id"] not in remaining_ids
    assert "ERR_PLAN_PREVIEW_DRIFT" in (tmp_path / "ledger.jsonl").read_text("utf-8")


def test_live_progress_persistence_and_status_never_leaks_tokens(tmp_path):
    started_evt = threading.Event()
    release_evt = threading.Event()
    order: list = []

    def slow_exec(workflow, run_id, input_hash):
        order.append(f"start:{workflow.workflow_id}")
        if workflow.workflow_id == "V01":
            started_evt.set()
            release_evt.wait(timeout=5.0)
        order.append(f"end:{workflow.workflow_id}")
        return {"detail": {"artifact_path": ""}, "readback": {"verified": True}}

    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=slow_exec,
    )
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans.prepare_plan("视频引擎体检；然后再检查一次本地视频引擎状态")
    pid, tok = prep["plan_id"], prep["confirm_token"]
    assert plans.approve_plan(pid, tok, approved=True)["status"] == "plan_approved"

    # Gather all tokens that must never leak in status
    tokens = [tok] + [s["confirm_token"] for s in plans._load_plan(pid)["steps"]]

    results = []
    t = threading.Thread(target=lambda: results.append(plans.execute_plan(pid, tok, confirmed=True)))
    t.start()
    assert started_evt.wait(timeout=3.0)
    try:
        st = plans.get_plan_status(pid)
        assert st["status"] == "executing"
        assert st["current_step_index"] == 0
        assert st["progress"][0]["state"] == "running"
        assert st["progress"][1]["state"] == "pending"
        blob = json.dumps(st, ensure_ascii=False)
        for secret in tokens:
            assert secret not in blob
    finally:
        release_evt.set()
        t.join(timeout=10.0)
    assert results and results[0]["status"] == "completed"

    st2 = plans.get_plan_status(pid)
    assert st2["status"] == "completed" and st2["completed_count"] == 2
    assert all(p["state"] == "completed" and p["duration_s"] is not None for p in st2["progress"])

    lst = plans.get_plan_status()
    assert lst["status"] == "ok" and any(item["plan_id"] == pid for item in lst["plans"])
    bad = plans.get_plan_status("bad-id")
    assert bad["status"] == "error"


def test_cli_plan_status_json_and_plain(tmp_path, monkeypatch, capsys):
    from workbench_action.voice import cli

    monkeypatch.setenv("WORKBENCH_VOICE_EVIDENCE", str(tmp_path / "e.jsonl"))
    monkeypatch.setenv("WORKBENCH_VOICE_PENDING_DIR", str(tmp_path / "p"))
    monkeypatch.setenv("WORKBENCH_VOICE_MISMATCHES", str(tmp_path / "m.jsonl"))
    rc_p = cli.main(["plan-prepare", "视频引擎体检；再检查一次本地视频引擎状态", "--json"])
    assert rc_p == 0
    prep = json.loads(capsys.readouterr().out)
    pid = prep["plan_id"]
    tok = prep["confirm_token"]

    rc = cli.main(["plan-status", "--plan-id", pid, "--json"])
    assert rc == 0
    st = json.loads(capsys.readouterr().out)
    assert st["status"] == "pending" and tok not in json.dumps(st, ensure_ascii=False)

    rc_list = cli.main(["plan-status", "--json"])
    assert rc_list == 0
    lst = json.loads(capsys.readouterr().out)
    assert lst["status"] == "ok" and tok not in json.dumps(lst, ensure_ascii=False)

    rc_plain = cli.main(["plan-status", "--plan-id", pid])
    assert rc_plain == 0
    out_plain = capsys.readouterr().out
    assert pid in out_plain and tok not in out_plain
