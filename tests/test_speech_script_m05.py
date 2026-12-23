"""TDD tests for pure speech-script generator, M05 workflow and preview binding."""

from __future__ import annotations

import hashlib
import json
import stat
import subprocess
from pathlib import Path

import pytest

from workbench_action.meeting.moss import Segment
from workbench_action.meeting.speech_script import build_speech_script
from workbench_action.meeting.store import MeetingStore
from workbench_action.meeting.voice_executor import MeetingWorkflowExecutor
from workbench_action.voice.param_extraction import extract_workflow_params
from workbench_action.voice.plan import VoicePlanService
from workbench_action.voice.workflow_router import WorkflowCatalog, VoiceWorkflowService, default_manifest_paths, match_workflow

MEETING_MANIFEST = Path(__file__).resolve().parents[1] / "workflows" / "meeting" / "v1" / "manifest.json"

SAMPLE_SEGS = [
    Segment(0, 0.0, 2.4, "S01", "大家好，我是本场主席"),
    Segment(1, 3.0, 9.6, "S01", "今天议题是线上课程渠道扩张，我们先看数据再讨论，不急着拍板"),
    Segment(2, 10.5, 20.5, "S02", "我是风控席，我拍砖的风险是，渠道成本可能翻倍，小预算投流一旦失控，会亏钱"),
    Segment(3, 21.4, 27.0, "S01", "结论先定为小步测试，不盲目放大预算，大家对小步测试有没有共识"),
    Segment(4, 27.9, 36.0, "S02", "下一步由我负责跟进风控数据，下周三前，完成渠道成本测算，并同步给大家"),
]


def test_speech_script_natural_fluent_deterministic():
    names = {"S01": "主持人", "S02": "风控官"}
    a = build_speech_script(SAMPLE_SEGS, speaker_names=names)
    b = build_speech_script(SAMPLE_SEGS, speaker_names=names)
    text = a["script_text"]
    assert a == b  # pure deterministic
    assert a["text_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()

    # Must sound like spoken script, NOT statistics report
    assert "发言概览" not in text
    assert "约 69 字" not in text and "约 70 字" not in text
    assert "有没有共识" not in text
    assert "我是本场主席" not in text  # pure greeting/self-intro dropped

    # Must contain core topic, conclusion, risk, action + due hint
    assert "线上课程渠道扩张" in text
    assert "小步测试" in text
    assert "渠道成本" in text
    assert "测算" in text and "下周三" in text
    assert len(text) <= 260


def test_speech_script_max_chars_budget_respected():
    for budget in (160, 200):
        out = build_speech_script(SAMPLE_SEGS, max_chars=budget)
        assert 20 <= len(out["script_text"]) <= budget
        assert out["text_sha256"] == hashlib.sha256(out["script_text"].encode("utf-8")).hexdigest()


def test_m05_manifest_routing_and_param_extraction():
    paths = default_manifest_paths()
    cat = WorkflowCatalog(manifest_paths=paths)
    assert len(cat.workflows) == 20

    m = match_workflow("生成会议口播稿", cat)
    assert m.status == "matched" and m.workflow_id == "M05", m
    # V04 and M03 keep their own lanes
    assert match_workflow("生成会议摘要", cat).workflow_id == "M03"
    assert match_workflow("把口播文案做成口播成片", cat).workflow_id == "V04"

    ex = extract_workflow_params(cat.get("M05"), "给 mtg-aabbccddeeff 生成会议口播稿，控制在150字")
    assert ex["input"]["meeting_id"] == "mtg-aabbccddeeff"
    assert ex["input"]["max_chars"] == 150


def _make_ready_store(tmp_path: Path) -> tuple[Path, str, str]:
    wav = tmp_path / "s.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=1.0",
         "-ar", "16000", "-ac", "1", str(wav)],
        check=True, capture_output=True, timeout=30,
    )
    root = tmp_path / "mstore"
    mid = "mtg-123456abcdef"
    store = MeetingStore(root_dir=root)
    store.create_from_audio(wav, "渠道扩张会", meeting_id=mid)

    class D:
        def transcribe_wav(self, p):
            return {"segments": SAMPLE_SEGS, "labeled": True, "engine": "fake", "model": "t"}

    store.transcribe_meeting(mid, D())
    store.close()
    return root, mid, str(wav)


def _service_for(tmp_path: Path, store_root: Path, video_calls: list) -> VoiceWorkflowService:
    mexec = MeetingWorkflowExecutor(store_root=store_root)

    def run(workflow, run_id, input_hash):
        if workflow.workflow_key == "meeting-v1":
            return mexec(workflow, run_id, input_hash)
        video_calls.append({"workflow_id": workflow.workflow_id, "run_id": run_id, "input": dict(workflow.workflow_input)})
        return {
            "detail": {
                "artifact_path": f"/tmp/{run_id}{'.wav' if workflow.workflow_id == 'V03' else '.mp4'}",
                "narration_wav_path": f"/tmp/{workflow.workflow_input.get('speech_run_id') or run_id}.wav",
                "text_sha256": hashlib.sha256(str(workflow.workflow_input.get("text") or "").encode("utf-8")).hexdigest(),
            },
            "readback": {"verified": True},
        }

    return VoiceWorkflowService(
        manifest_paths=[MEETING_MANIFEST, Path(MEETING_MANIFEST).parents[2] / "video" / "v1" / "manifest.json"],
        ledger_path=tmp_path / "ev.jsonl", pending_dir=tmp_path / "pending", mismatch_path=tmp_path / "mis.jsonl",
        executor=run,
    )


def test_m05_executor_script_file_and_readback_no_ledger_text(tmp_path):
    root, mid, _ = _make_ready_store(tmp_path)
    vcalls: list = []
    svc = _service_for(tmp_path, root, vcalls)
    p = svc.prepare("生成会议口播稿", workflow_id="M05", param_overrides={"meeting_id": mid})
    assert p["status"] == "needs_confirmation" and p["risk"] == 2
    g = svc.approve(run_id=p["run_id"], confirm_token=p["confirm_token"], approved=True)["grant"]
    ex = svc.execute(run_id=p["run_id"], confirm_token=p["confirm_token"], confirmed=True, grant=g)
    assert ex["status"] == "completed" and ex["readback"]["verified"] is True
    d = ex["detail"]
    script_file = Path(d["script_file"])
    assert script_file.is_file() and stat.S_IMODE(script_file.stat().st_mode) == 0o600
    content = script_file.read_text("utf-8")
    assert hashlib.sha256(content.encode("utf-8")).hexdigest() == d["text_sha256"]
    assert content not in (tmp_path / "ev.jsonl").read_text("utf-8")


def test_m05_preview_to_v03_v04_chain_and_drift_guard(tmp_path):
    root, mid, _ = _make_ready_store(tmp_path)
    vcalls: list = []
    svc = _service_for(tmp_path, root, vcalls)
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans", meeting_store_root=root)

    prep = plans.prepare_plan(
        "生成会议口播稿；然后用这段口播稿配音；最后用刚才的配音做成口播成片，竖屏",
        workflow_ids=["M05", "V03", "V04"],
        step_param_overrides=[{"meeting_id": mid}, {}, {}],
    )
    assert prep["status"] == "needs_confirmation", prep
    script_text = prep["steps"][0]["preview"]["text"]
    assert prep["steps"][0]["preview"]["kind"] == "meeting_speech_script"
    assert prep["steps"][1]["proposed_action"]["input"]["text"] == script_text
    assert prep["steps"][2]["proposed_action"]["input"]["text"] == script_text
    assert prep["steps"][2]["proposed_action"]["input"]["speech_run_id"] == prep["steps"][1]["run_id"]
    sources = {p["field"]: p["source"] for p in prep["steps"][1]["parsed_params"]}
    assert sources["text"] == "plan_preview"

    assert plans.approve_plan(prep["plan_id"], prep["confirm_token"], approved=True)["status"] == "plan_approved"
    ex = plans.execute_plan(prep["plan_id"], prep["confirm_token"], confirmed=True)
    assert ex["status"] == "completed", ex
    assert len(vcalls) == 2 and vcalls[0]["input"]["text"] == script_text

    # Also "用这段文案" after M05 binds M05 preview text
    prep2 = plans.prepare_plan(
        "生成会议口播稿；然后用这段文案配音",
        workflow_ids=["M05", "V03"],
        step_param_overrides=[{"meeting_id": mid}, {}],
    )
    assert prep2["status"] == "needs_confirmation"
    assert prep2["steps"][1]["proposed_action"]["input"]["text"] == script_text
    svc._drop_pending(prep2["steps"][0]["run_id"])
    svc._drop_pending(prep2["steps"][1]["run_id"])

    # Drift on M05 speech script also triggers ERR_PLAN_PREVIEW_DRIFT before V03
    prep3 = plans.prepare_plan(
        "生成会议口播稿；然后用这段口播稿配音",
        workflow_ids=["M05", "V03"],
        step_param_overrides=[{"meeting_id": mid}, {}],
    )
    assert plans.approve_plan(prep3["plan_id"], prep3["confirm_token"], approved=True)["status"] == "plan_approved"
    store = MeetingStore(root_dir=root)
    store._conn.execute("UPDATE segments SET text=? WHERE meeting_id=? AND idx=1",
                        ("今天议题临时改成完全不同的海外市场收缩和裁撤渠道团队", mid))
    store._conn.commit()
    store.close()

    before_vcalls = len(vcalls)
    ex3 = plans.execute_plan(prep3["plan_id"], prep3["confirm_token"], confirmed=True)
    assert ex3["status"] == "aborted" and ex3["failed_step"]["code"] == "ERR_PLAN_PREVIEW_DRIFT"
    assert len(vcalls) == before_vcalls  # V03 never ran after M05 script drifted


def test_speech_script_does_not_treat_negated_paiban_topic_as_conclusion():
    out = build_speech_script(SAMPLE_SEGS, speaker_names={"S01": "主持人", "S02": "风控官"})
    text = out["script_text"]
    assert text.count("结论很明确") == 1
    conclusion_lines = [ln for ln in text.splitlines() if ln.startswith("结论")]
    assert len(conclusion_lines) == 1
    assert "议题是" not in conclusion_lines[0]
    assert "拍板" not in conclusion_lines[0]
    assert "小步测试" in conclusion_lines[0]
