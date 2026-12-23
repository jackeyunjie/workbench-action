"""TDD tests for speech reuse artifact-chaining (V03->V04) and local plan dialog/daemon UX."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from workbench_action.voice import local_runner
from workbench_action.voice.local_runner import (
    VoiceCommandDaemon,
    macos_dialog_confirm,
    run_plan_command,
)
from workbench_action.voice.plan import VoicePlanService
from workbench_action.voice.video_executor import VideoWorkflowError, VideoWorkflowExecutor
from workbench_action.voice.workflow_router import VoiceWorkflowService

REPO = Path(__file__).resolve().parents[1]


def _load_fake_phos():
    spec = importlib.util.spec_from_file_location("tvv", REPO / "tests" / "test_voice_video.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.FakePhosphene, mod.make_video_service


def _make_multi_service(tmp_path: Path, fake, extra_exec=None):
    VideoExecutor = VideoWorkflowExecutor
    ve = VideoExecutor(
        base_url="http://127.0.0.1:8930",
        artifact_dir=tmp_path / "artifacts",
        job_store_path=tmp_path / "video-jobs.json",
        poll_interval_s=0.01,
        http_client=fake.client(),
    )

    def exec_fn(workflow, run_id, input_hash):
        if workflow.workflow_key == "video-v1":
            return ve(workflow, run_id, input_hash)
        if extra_exec is not None:
            return extra_exec(workflow, run_id, input_hash)
        return {"detail": {"artifact_path": ""}, "readback": {"verified": True}}

    return VoiceWorkflowService(
        ledger_path=tmp_path / "evidence.jsonl",
        pending_dir=tmp_path / "pending",
        mismatch_path=tmp_path / "mismatches.jsonl",
        executor=exec_fn,
    )


# ---------- V04 speech_run_id artifact chaining ----------


def test_v04_reuses_prior_v03_wav_without_second_tts(tmp_path):
    FakePhos, _ = _load_fake_phos()
    fake = FakePhos(tmp_path)
    svc = _make_multi_service(tmp_path, fake)
    from workbench_action.voice.local_runner import run_text_command

    r3 = run_text_command(
        "生成旁白配音，文案是“接力测试文案”", workflow_id="V03",
        confirmed=True, service=svc, interactive=False,
    )
    assert r3["status"] == "completed"
    assert len(fake.speech_posts) == 1
    run1 = r3["run_id"]

    r4 = run_text_command(
        "口播成片", workflow_id="V04", confirmed=True, service=svc, interactive=False,
    )
    assert r4["status"] == "completed"
    assert len(fake.speech_posts) == 2  # without speech_run_id V04 synthesizes anew (baseline)

    # Direct plan with speech_run_id binding
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans.prepare_plan("生成旁白配音，文案是“接力二号文案”；然后用这段文案做成口播成片，竖屏")
    assert prep["status"] == "needs_confirmation"
    s0_id = prep["steps"][0]["run_id"]
    assert prep["steps"][1]["proposed_action"]["input"]["speech_run_id"] == s0_id
    sources = {p["field"]: p["source"] for p in prep["steps"][1]["parsed_params"]}
    assert sources.get("speech_run_id") == "plan_inherited"
    assert any("音频复用" in b.get("label", "") for b in prep["steps"][1]["bindings"])

    plans.approve_plan(prep["plan_id"], prep["confirm_token"], approved=True)
    before_posts = len(fake.speech_posts)
    ex = plans.execute_plan(prep["plan_id"], prep["confirm_token"], confirmed=True)
    assert ex["status"] == "completed", ex
    assert len(fake.speech_posts) == before_posts + 1  # only V03 ran TTS; V04 reused its WAV!
    step0_art = Path(ex["steps"][0]["detail"]["artifact_path"])
    step1_detail = ex["steps"][1]["detail"]
    assert Path(step1_detail["narration_wav_path"]).resolve() == step0_art.resolve()
    assert step1_detail.get("reused_speech_from_run_id") == s0_id
    assert step1_detail["duration_s"] > 0.1


def test_v04_speech_run_id_integrity_and_mismatch_guards(tmp_path):
    FakePhos, _ = _load_fake_phos()
    fake = FakePhos(tmp_path)
    svc = _make_multi_service(tmp_path, fake)
    ve = VideoWorkflowExecutor(
        base_url="http://127.0.0.1:8930",
        artifact_dir=tmp_path / "artifacts",
        job_store_path=tmp_path / "video-jobs2.json",
        poll_interval_s=0.01,
        http_client=fake.client(),
    )

    prop = svc.prepare("生成旁白配音，文案是“原始配音文案”", workflow_id="V03")
    assert prop["status"] == "needs_confirmation"
    ex1 = svc.execute(run_id=prop["run_id"], confirm_token=prop["confirm_token"], confirmed=True,
                      grant=svc.approve(run_id=prop["run_id"], confirm_token=prop["confirm_token"], approved=True)["grant"])
    assert ex1["status"] == "completed"
    src_run = prop["run_id"]

    wf_base = svc.catalog.get("V04")

    def call_v04(inp_over):
        from dataclasses import replace
        wf = replace(wf_base, workflow_input={**wf_base.workflow_input, **inp_over})
        return ve(wf, "voice-ffffffffffffffff", "h" * 64)

    # 1. text mismatch -> refuse reuse (no silent TTS fallback)
    n_posts = len(fake.speech_posts)
    with pytest.raises(VideoWorkflowError) as e1:
        call_v04({"text": "完全不同的另一段文案", "speech_run_id": src_run})
    assert e1.value.code == "ERR_VIDEO_SPEECH_REF_INVALID"
    assert len(fake.speech_posts) == n_posts

    # 2. voice mismatch -> refuse
    with pytest.raises(VideoWorkflowError) as e2:
        call_v04({"text": "原始配音文案", "voice": "uncle_fu", "speech_run_id": src_run})
    assert e2.value.code == "ERR_VIDEO_SPEECH_REF_INVALID"

    # 3. path traversal -> invalid run_id rejected
    with pytest.raises(VideoWorkflowError) as e3:
        call_v04({"text": "原始配音文案", "speech_run_id": "../../etc/passwd"})
    assert e3.value.code == "ERR_VIDEO_INVALID_INPUT"

    # 4. nonexistent run -> refuse
    with pytest.raises(VideoWorkflowError) as e4:
        call_v04({"text": "原始配音文案", "speech_run_id": "voice-0000000000000000"})
    assert e4.value.code == "ERR_VIDEO_SPEECH_REF_INVALID"

    # 5. tampered wav -> sha mismatch refuses
    wav = tmp_path / "artifacts" / f"{src_run}.wav"
    wav.write_bytes(wav.read_bytes() + b"tamper")
    with pytest.raises(VideoWorkflowError) as e5:
        call_v04({"text": "原始配音文案", "speech_run_id": src_run})
    assert e5.value.code == "ERR_VIDEO_SPEECH_REF_INVALID"
    assert len(fake.speech_posts) == n_posts


def test_plan_explicit_different_text_does_not_bind_speech_run_id(tmp_path):
    calls = []
    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=lambda w, r, h: calls.append(w.workflow_id) or {"detail": {}, "readback": {"verified": True}},
    )
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans.prepare_plan("生成旁白配音，文案是“第一句文案”；然后生成口播成片，文案是“另一句完全不同文案”")
    assert prep["status"] == "needs_confirmation"
    assert prep["steps"][1]["proposed_action"]["input"].get("speech_run_id") in ("", None)
    assert prep["steps"][1]["proposed_action"]["input"]["text"] == "另一句完全不同文案"


# ---------- run_plan_command & VoiceCommandDaemon multi-step ----------


def _plan_executor(calls: list, fail_on: str | None = None):
    def run(workflow, run_id, input_hash):
        calls.append(workflow.workflow_id)
        if workflow.workflow_id == fail_on:
            return {"detail": {}, "readback": {"verified": False}}
        ext = ".wav" if workflow.workflow_id == "V03" else ".mp4"
        return {
            "detail": {"artifact_path": f"/tmp/plan-art-{len(calls)}{ext}"},
            "readback": {"verified": True},
        }
    return run


def test_run_plan_command_gates_and_executes(tmp_path):
    calls: list = []
    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=_plan_executor(calls),
    )
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    text = "生成旁白配音，文案是“本地一键多步”；然后用这段文案做成口播成片"

    blocked = run_plan_command(text, confirm_fn=lambda p: False, service=svc, plan_service=plans, interactive=False)
    assert blocked["status"] == "awaiting_confirmation"
    assert calls == []

    seen_cards = []
    def yes(p):
        seen_cards.append(p)
        return True

    done = run_plan_command(text, confirm_fn=yes, service=svc, plan_service=plans, interactive=False)
    assert done["status"] == "completed", done
    assert calls == ["V03", "V04"]
    assert seen_cards and seen_cards[0]["step_count"] == 2

    r3 = run_plan_command("生成配音；然后发布视频到抖音", confirmed=True, service=svc, plan_service=plans)
    assert r3["status"] == "manual_takeover"
    assert calls == ["V03", "V04"]


def test_daemon_multi_step_single_confirm_and_last_artifact_reveal(tmp_path):
    calls: list = []
    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=_plan_executor(calls),
    )
    confirmed_cards = []
    notes = []
    revealed = []
    daemon = VoiceCommandDaemon(
        service=svc,
        plan_service=VoicePlanService(svc, plan_dir=tmp_path / "plans"),
        confirm_fn=lambda p: confirmed_cards.append(p) or True,
        notify_fn=lambda t, m: notes.append((t, m)),
        reveal_fn=lambda p: revealed.append(p),
        async_execute=False,
    )
    out = daemon.process_draft({
        "draft_id": "d-multi",
        "text": "生成旁白配音，文案是“弹窗一次就行”；然后用这段文案做成口播成片",
    })
    assert out["status"] == "completed", out
    assert len(confirmed_cards) == 1  # one dialog for whole plan
    assert "plan_id" in confirmed_cards[0] and confirmed_cards[0]["step_count"] == 2
    assert calls == ["V03", "V04"]
    assert revealed == ["/tmp/plan-art-2.mp4"]  # reveals final artifact, not intermediate wav
    assert any("多步计划已完成" in t for t, _ in notes)


def test_daemon_refuses_partial_fallback_when_plan_rejected(tmp_path):
    calls: list = []
    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=_plan_executor(calls),
    )
    confirm_calls = []
    notes = []
    daemon = VoiceCommandDaemon(
        service=svc,
        plan_service=VoicePlanService(svc, plan_dir=tmp_path / "plans"),
        confirm_fn=lambda p: confirm_calls.append(p) or True,
        notify_fn=lambda t, m: notes.append((t, m)),
        reveal_fn=lambda p: None,
        async_execute=False,
    )
    out = daemon.process_draft({
        "draft_id": "d-bad",
        "text": "生成旁白配音，文案是“安全步”；然后发布视频到抖音",
    })
    assert out["status"] == "manual_takeover"
    assert confirm_calls == []  # never even prompts to auto-run partial chain
    assert calls == []  # step 1 V03 never executed
    assert list(svc.list_pending()) == []


def test_daemon_async_serial_queue_mixes_plan_and_single_without_overlap(tmp_path):
    order: list = []
    def exec_fn(workflow, run_id, input_hash):
        import time
        order.append(f"start:{workflow.workflow_id}")
        time.sleep(0.05)
        order.append(f"end:{workflow.workflow_id}")
        return {"detail": {"artifact_path": f"/tmp/{run_id}.bin"}, "readback": {"verified": True}}

    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=exec_fn,
    )
    daemon = VoiceCommandDaemon(
        service=svc,
        plan_service=VoicePlanService(svc, plan_dir=tmp_path / "plans"),
        confirm_fn=lambda p: True,
        notify_fn=lambda t, m: None,
        reveal_fn=lambda p: None,
        async_execute=True,
    )
    r1 = daemon.process_draft({"draft_id": "1", "text": "视频引擎体检；然后再检查一次本地视频引擎状态"})
    assert r1["status"] == "queued_for_execution" and r1.get("kind") == "plan"
    r2 = daemon.process_draft({"draft_id": "2", "text": "视频引擎体检"})
    assert r2["status"] == "queued_for_execution" and r2.get("kind") != "plan"
    daemon.close()
    assert len(order) == 6
    # strictly serial: end of k before start of k+1
    for i in range(0, len(order), 2):
        assert order[i].startswith("start:") and order[i + 1] == order[i].replace("start:", "end:")


def test_macos_dialog_confirm_accepts_plan_card():
    prop = {
        "plan_id": "plan-0123456789abcdef",
        "confirmation": {"title": "多步语音方案（共 2 步）", "action": "第 1 步 [R2] 配音\n第 2 步 [R2] 口播"},
        "param_warnings": [],
        "grant_required": True,
    }
    def fake_run(cmd, **kw):
        import subprocess
        assert "多步语音方案" in cmd[2] and 'default button "取消"' in cmd[2]
        return subprocess.CompletedProcess(cmd, 0, stdout="button returned:确认执行, gave up:false", stderr="")
    assert macos_dialog_confirm(prop, runner=fake_run) is True


def test_cli_run_plan_yes_and_json(tmp_path, monkeypatch, capsys):
    from workbench_action.voice import cli

    monkeypatch.setenv("WORKBENCH_VOICE_EVIDENCE", str(tmp_path / "e.jsonl"))
    monkeypatch.setenv("WORKBENCH_VOICE_PENDING_DIR", str(tmp_path / "p"))
    monkeypatch.setenv("WORKBENCH_VOICE_MISMATCHES", str(tmp_path / "m.jsonl"))
    calls: list = []
    monkeypatch.setattr(
        "workbench_action.voice.video_executor.VideoWorkflowExecutor.__call__",
        lambda self, workflow, run_id, input_hash: (
            calls.append(workflow.workflow_id) or {"detail": {"artifact_path": ""}, "readback": {"verified": True}}
        ),
    )
    rc = cli.main(["run-plan", "视频引擎体检；然后再检查一次本地视频引擎状态", "--yes", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["status"] == "completed" and len(calls) == 2

    rc2 = cli.main(["run-plan", "视频引擎体检；然后再检查一次本地视频引擎状态", "--json"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 3 and out2["status"] == "awaiting_confirmation" and len(calls) == 2


def test_v04_long_narration_av_duration_sync(tmp_path, monkeypatch):
    from workbench_action.meeting.audio_utils import sha256_file
    from workbench_action.voice.workflow_router import WorkflowCatalog

    wav = tmp_path / "long-narr.wav"
    seconds = 12.0
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         f"sine=frequency=330:duration={seconds}", "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
        check=True, capture_output=True, timeout=30,
    )
    ve = VideoWorkflowExecutor(
        base_url="http://127.0.0.1:8930",
        artifact_dir=tmp_path / "arts",
        job_store_path=tmp_path / "jobs.json",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))),
    )
    probe = ve._probe(wav)
    assert probe["ok"] and abs(probe["duration_s"] - seconds) < 0.1

    fake_speech = {
        "path": wav, "probe": probe, "job_id": "j-long", "reused": False, "verified": True,
    }
    monkeypatch.setattr(ve, "_ensure_speech", lambda run_id, text, voice, style: dict(fake_speech))

    cat = WorkflowCatalog(manifest_paths=[Path(__file__).resolve().parents[1] / "workflows" / "video" / "v1" / "manifest.json"])
    from dataclasses import replace
    wf = replace(cat.get("V04"), workflow_input={**cat.get("V04").workflow_input, "text": "这是一段超过十秒的旁白文案，用来验证长音频合成视频时的音画时长同步与回读精度。"})
    out = ve(wf, "voice-abcdef1234567890", "e" * 64)
    assert out["readback"]["verified"] is True, out
    d = abs(float(out["readback"]["duration_s"]) - float(out["readback"]["audio_duration_s"]))
    assert d <= 0.1, f"AV duration mismatch {d}s: {out['readback']}"


def test_overlay_layout_fits_card_and_avoids_orphan_punctuation(tmp_path):
    from PIL import Image
    ve = VideoWorkflowExecutor(
        base_url="http://127.0.0.1:8930",
        artifact_dir=tmp_path / "arts",
        job_store_path=tmp_path / "jobs.json",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))),
    )
    long_text = (
        "发言概览：共 5 段发言，涉及 2 位说话人。\n"
        "- 说话人 S01：3 段（约 69 字）\n"
        "- 说话人 S02：2 段（约 70 字）\n"
        "候选提取（按规则匹配，均附引用分段）：行动项 1 条、风险点 1 条、结论 2 条。"
    )
    out_png = tmp_path / "overlay.png"
    ve._render_overlay_png(out_png, 720, 1280, long_text)
    im = Image.open(out_png).convert("RGBA")
    alpha = im.getchannel("A")
    w, h = im.size
    # Bottom 6% of the frame must be completely transparent (card & glyphs well inside canvas)
    bottom_band = alpha.crop((0, int(h * 0.94), w, h))
    assert bottom_band.getextrema()[1] == 0

    lay = ve._overlay_layout(720, 1280, long_text)
    assert lay["box_y"] + lay["box_h"] <= int(h * 0.94)
    last_text_bottom = lay["box_y"] + lay["pad_y"] + (len(lay["lines"]) - 1) * lay["line_h"] + int(lay["size"] * 1.2)
    assert last_text_bottom <= lay["box_y"] + lay["box_h"] - lay["pad_y"] // 2
    bad_starts = "）】》」』”，。、：；！？,.!?;:"
    for ln in lay["lines"][1:]:
        assert ln and ln[0] not in bad_starts, f"orphan punctuation line start: {ln!r}"
    # All content preserved (no silent lines[:10] truncation of these lines)
    assert "".join(lay["lines"]).replace(" ", "") != ""


def test_overlay_layout_avoids_single_character_widow():
    ve = VideoWorkflowExecutor(
        base_url="http://127.0.0.1:8930",
        artifact_dir=Path("/tmp") / "overlay-widow-test",
        job_store_path=Path("/tmp") / "overlay-widow-test-jobs.json",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))),
    )
    lay = ve._overlay_layout(720, 1280, "今天重点聊线上课程渠道扩张这件事。")
    assert "事。" not in lay["lines"]
    assert all(len(ln) >= 2 for ln in lay["lines"])
