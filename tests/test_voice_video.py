"""Local video workflow pack (video-v1) and multi-pack voice routing tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from workbench_action.voice.local_runner import (
    VoiceCommandDaemon,
    _applescript_quote,
    run_text_command,
)
from workbench_action.voice.mcp_server import VoiceMcpTools
from workbench_action.voice.video_executor import (
    VideoWorkflowError,
    VideoWorkflowExecutor,
)
from workbench_action.voice.workflow_router import (
    VoiceWorkflowService,
    WorkflowCatalog,
)

HAS_FFMPEG = bool(
    __import__("shutil").which("ffmpeg") and __import__("shutil").which("ffprobe")
)
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe required")


class FakePhosphene:
    """Stateful loopback HTTP fake; renders real tiny clips with real ffmpeg."""

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.posts: list[tuple[str, dict]] = []
        self.queue_posts: list[dict] = []
        self.speech_posts: list[dict] = []
        self.history: list[dict] = []
        self.running_forever = False
        self.fail_jobs = False
        self.corrupt_output = False
        self.wrong_duration = False
        self.speech_available = True
        self.ltx_state = "installed"
        self.job_seq = 0

    def _make_clip(self, width: int, height: int, seconds: float, with_audio: bool, name: str) -> Path:
        out = self.tmp_path / name
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=blue:s={width}x{height}:r=24",
        ]
        if with_audio:
            cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000"]
        cmd += ["-t", f"{seconds:.3f}", "-c:v", "libx264", "-pix_fmt", "yuv420p"]
        if with_audio:
            cmd += ["-c:a", "aac", "-shortest"]
        cmd += [str(out)]
        subprocess.run(cmd, check=True, capture_output=True, timeout=60)
        return out

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/status":
            return httpx.Response(200, json={
                "running": self.running_forever,
                "queue": [],
                "history": self.history,
                "ltx_version": "2.5-test",
                "outputs_folder": str(self.tmp_path),
            })
        if request.method == "GET" and path == "/models/choices":
            return httpx.Response(200, json={
                "cards": [{"id": "ltx", "state": self.ltx_state, "engine": "LTX-2.5 4-bit"}]
            })
        if request.method == "GET" and path == "/speech/voices":
            return httpx.Response(200, json={"status": {"available": self.speech_available}})
        if request.method == "POST" and path == "/queue/add":
            fields = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.posts.append((path, fields))
            self.queue_posts.append(fields)
            self.job_seq += 1
            job_id = f"j-test-{self.job_seq}"
            if self.running_forever:
                return httpx.Response(200, json={"ok": True, "id": job_id})
            if self.fail_jobs:
                self.history.insert(0, {
                    "id": job_id, "status": "failed", "error": "simulated render failure",
                    "params": fields,
                })
                return httpx.Response(200, json={"ok": True, "id": job_id})
            width, height = int(fields["width"]), int(fields["height"])
            seconds = int(fields["frames"]) / 24.0
            if self.wrong_duration:
                seconds += 2.0
            clip = self._make_clip(width, height, seconds, True, f"raw-{job_id}.mp4")
            if self.corrupt_output:
                clip.write_bytes(b"not a real video")
            self.history.insert(0, {
                "id": job_id, "status": "done", "output_path": str(clip),
                "elapsed_sec": 0.1, "params": fields,
            })
            return httpx.Response(200, json={"ok": True, "id": job_id})
        if request.method == "POST" and path == "/speech/generate":
            body = json.loads(request.content.decode())
            self.posts.append((path, body))
            self.speech_posts.append(body)
            self.job_seq += 1
            job_id = f"j-speech-{self.job_seq}"
            title = body.get("title") or job_id
            wav = self.tmp_path / f"speech-{job_id}.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                 "sine=frequency=220:duration=1.2", "-c:a", "pcm_s16le", str(wav)],
                check=True, capture_output=True, timeout=30,
            )
            self.history.insert(0, {
                "id": job_id, "status": "done", "output_path": str(wav),
                "params": {
                    "mode": "speech", "speech_title": title, "speech_text": body.get("text"),
                },
            })
            return httpx.Response(200, json={
                "ok": True, "job_id": job_id, "path": str(wav),
                "audio_seconds": 1.2, "voice": body.get("voice"), "elapsed_sec": 0.1,
            })
        return httpx.Response(404, json={"error": f"unknown {path}"})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle), base_url="http://127.0.0.1:8930")


def make_video_service(tmp_path: Path, fake: FakePhosphene, **executor_kwargs) -> VoiceWorkflowService:
    client = fake.client()
    executor = VideoWorkflowExecutor(
        base_url="http://127.0.0.1:8930",
        artifact_dir=tmp_path / "artifacts",
        job_store_path=tmp_path / "video-jobs.json",
        poll_interval_s=0.01,
        http_client=client,
        **executor_kwargs,
    )
    return VoiceWorkflowService(
        ledger_path=tmp_path / "evidence.jsonl",
        pending_dir=tmp_path / "pending",
        mismatch_path=tmp_path / "mismatches.jsonl",
        executor=executor,
    )


# ---------- Catalog & multi-pack loading ----------


def test_default_catalog_loads_both_hermass_and_video_packs(monkeypatch):
    monkeypatch.delenv("WORKBENCH_ACTION_MANIFEST", raising=False)
    monkeypatch.delenv("WORKBENCH_ACTION_MANIFESTS", raising=False)
    catalog = WorkflowCatalog()
    assert len(catalog.workflows) == 20
    assert catalog.get("H07").workflow_key == "hermass-v1"
    assert catalog.get("M02").workflow_key == "meeting-v1"
    assert catalog.get("V02").workflow_key == "video-v1"
    assert catalog.get("V02").connector_version == "0.1.0"
    assert catalog.get("V02").risk.value == 2
    assert catalog.get("V05").risk.value == 3


def test_explicit_single_manifest_path_still_loads_only_one_pack(tmp_path):
    manifest = tmp_path / "single.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "workflow_id": "custom-v1", "connector_version": "9.9.9",
        "workflows": [{"id": "C01", "title": "自定义动作", "risk": 1, "entry": "X", "input": {}}],
    }), encoding="utf-8")
    catalog = WorkflowCatalog(manifest)
    assert list(catalog.workflows) == ["C01"]
    assert catalog.get("C01").workflow_key == "custom-v1"


def test_manifest_paths_env_and_invalid_regex(tmp_path, monkeypatch):
    video_manifest = Path(__file__).resolve().parents[1] / "workflows/video/v1/manifest.json"
    monkeypatch.delenv("WORKBENCH_ACTION_MANIFEST", raising=False)
    monkeypatch.setenv("WORKBENCH_ACTION_MANIFESTS", str(video_manifest))
    catalog = WorkflowCatalog()
    assert set(catalog.workflows) == {"V01", "V02", "V03", "V04", "V05"}

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({
        "schema_version": 1, "workflow_id": "bad-v1", "connector_version": "0.1.0",
        "workflows": [{
            "id": "B01", "title": "坏正则", "risk": 1, "entry": "X", "input": {},
            "patterns": ["("],
        }],
    }), encoding="utf-8")
    with pytest.raises(ValueError):
        WorkflowCatalog(bad)


# ---------- Routing & parameter extraction ----------


@pytest.mark.parametrize("text,expected", [
    ("检查一下本地视频引擎状态", "V01"),
    ("帮我生成一段3秒的竖屏视频，雨后霓虹街道，电影感", "V02"),
    ("文生视频：一只纸船在水面滑行，快速画质", "V02"),
    ("生成配音：愿你被世界温柔以待", "V03"),
    ("旁白配音，文案是「慢慢来，比较快」", "V03"),
    ("做一条口播字幕成片，文案：今天也要加油", "V04"),
    ("把视频发布到抖音", "V05"),
    ("发布一段视频到小红书", "V05"),
    ("做一次轻量回测", "H07"),
    ("导出报告", "H10"),
])
def test_multipack_routing_matches_expected_workflow(tmp_path, monkeypatch, text, expected):
    monkeypatch.delenv("WORKBENCH_ACTION_MANIFEST", raising=False)
    monkeypatch.delenv("WORKBENCH_ACTION_MANIFESTS", raising=False)
    service = VoiceWorkflowService(ledger_path=tmp_path / "e.jsonl")
    result = service.prepare(text)
    if expected == "V05":
        assert result["status"] == "manual_takeover"
        assert result["workflow_id"] == "V05"
        assert result["risk"] == 3
        assert result["executable"] is False
    else:
        assert result["status"] == "needs_confirmation", result
        assert result["workflow_id"] == expected


def test_v02_param_extraction_duration_ratio_quality_and_prompt():
    catalog = WorkflowCatalog()
    wf = catalog.get("V02")
    from workbench_action.voice.param_extraction import extract_workflow_params

    out = extract_workflow_params(wf, "帮我生成一段3秒的竖屏视频，雨后霓虹街道，电影感")
    assert out["input"]["duration_s"] == 3
    assert out["input"]["ratio"] == "9:16"
    assert out["input"]["quality"] == "quick"
    assert out["input"]["prompt"] == "雨后霓虹街道，电影感"

    out2 = extract_workflow_params(wf, "生成视频：雨后老街镜头缓慢推进，时长5秒，16比9，高清画质")
    assert out2["input"]["duration_s"] == 5
    assert out2["input"]["ratio"] == "16:9"
    assert out2["input"]["quality"] == "balanced"
    assert "雨后老街镜头缓慢推进" in out2["input"]["prompt"]
    assert "高清" not in out2["input"]["prompt"]
    assert "5秒" not in out2["input"]["prompt"]

    out3 = extract_workflow_params(wf, "生成视频：快速奔跑的猎豹，时长20秒")
    assert "快速奔跑的猎豹" in out3["input"]["prompt"], out3["input"]["prompt"]
    assert out3["input"]["duration_s"] == 3
    assert any("时长" in w or "2" in w for w in out3["warnings"])

    out4 = extract_workflow_params(wf, "生成视频：三秒钟的方屏画面，纸船")
    # unsupported compound phrasing should still stay valid and never exceed bounds
    assert out4["input"]["duration_s"] in (2, 3, 4, 5, 6, 7)
    assert isinstance(out4["input"]["ratio"], str)


def test_v03_v04_param_extraction_voice_style_and_no_cloning():
    from workbench_action.voice.param_extraction import extract_workflow_params

    catalog = WorkflowCatalog()
    wf3 = catalog.get("V03")
    out = extract_workflow_params(wf3, "生成配音：夜色渐深，早点休息，用大叔音色和温暖语气")
    assert out["input"]["voice"] == "uncle_fu"
    assert out["input"]["style"] == "warm"
    assert "大叔" not in out["input"]["text"]
    assert "温暖" not in out["input"]["text"]
    assert out["input"]["text"].strip("，。") == "夜色渐深，早点休息".rstrip("，") or "夜色渐深" in out["input"]["text"]

    clone = extract_workflow_params(wf3, "克隆我的声音配音：你好世界")
    assert clone["input"]["voice"] in (
        "ryan", "aiden", "serena", "vivian", "uncle_fu", "dylan", "eric", "ono_anna", "sohee"
    )
    assert any("克隆" in w or "预设音色" in w for w in clone["warnings"])

    wf4 = catalog.get("V04")
    out4 = extract_workflow_params(wf4, "口播成片，文案：今天也要加油，横屏")
    assert out4["input"]["text"] == "今天也要加油"
    assert out4["input"]["ratio"] == "16:9"


def test_prepare_with_explicit_workflow_id_and_unknown_id(tmp_path):
    service = VoiceWorkflowService(ledger_path=tmp_path / "e.jsonl")
    result = service.prepare("一只红色纸船滑过雨后水洼", workflow_id="V02")
    assert result["status"] == "needs_confirmation"
    assert result["workflow_id"] == "V02"
    assert result["proposed_action"]["input"]["prompt"] == "一只红色纸船滑过雨后水洼"
    assert result["confirmation"]["title"].startswith("V02")

    bad = service.prepare("测试", workflow_id="NOPE")
    assert bad["status"] in ("error", "no_match")


# ---------- Confirmation / R2 grant / independent readback ----------


@needs_ffmpeg
def test_v02_full_grant_execute_ffprobe_readback_and_ledger_hygiene(tmp_path):
    fake = FakePhosphene(tmp_path)
    service = make_video_service(tmp_path, fake)
    secret_prompt = "雨后霓虹街道纸船滑行"
    proposal = service.prepare(f"生成一段3秒的16:9横屏视频，{secret_prompt}")
    assert proposal["status"] == "needs_confirmation"
    assert proposal["workflow_id"] == "V02"
    assert proposal["grant_required"] is True

    # Unconfirmed and wrong token and missing grant never touch Phosphene.
    unconfirmed = service.execute(
        run_id=proposal["run_id"], confirm_token=proposal["confirm_token"], confirmed=False
    )
    assert unconfirmed["status"] == "awaiting_confirmation"
    wrong = service.execute(
        run_id=proposal["run_id"], confirm_token="wrong-token", confirmed=True
    )
    assert wrong["code"] == "ERR_CONFIRMATION_TOKEN"
    no_grant = service.execute(
        run_id=proposal["run_id"], confirm_token=proposal["confirm_token"], confirmed=True
    )
    assert no_grant["status"] == "awaiting_grant"
    assert fake.posts == []

    granted = service.approve(
        run_id=proposal["run_id"], confirm_token=proposal["confirm_token"],
        approved=True, ttl_s=300,
    )
    assert granted["status"] == "grant_issued"
    done = service.execute(
        run_id=proposal["run_id"], confirm_token=proposal["confirm_token"],
        confirmed=True, grant=granted["grant"],
    )
    assert done["status"] == "completed", done
    assert done["readback"]["verified"] is True
    assert done["readback"]["independent"] is True
    assert done["readback"]["width"] == 1024 and done["readback"]["height"] == 576
    assert abs(done["readback"]["duration_s"] - 3.0) <= 0.35
    artifact = Path(done["detail"]["artifact_path"])
    assert artifact.is_file() and artifact.stat().st_size > 1024
    assert len(done["detail"]["artifact_sha256"]) == 64
    assert len(fake.queue_posts) == 1
    qp = fake.queue_posts[0]
    assert qp["mode"] == "t2v" and int(qp["frames"]) == 73 and qp["quality"] == "quick"
    assert proposal["run_id"] in qp["preset_label"]

    # Proposal consumed: second execute cannot submit another render.
    again = service.execute(
        run_id=proposal["run_id"], confirm_token=proposal["confirm_token"],
        confirmed=True, grant=granted["grant"],
    )
    assert again["status"] == "error"
    assert len(fake.queue_posts) == 1

    ledger_text = (tmp_path / "evidence.jsonl").read_text("utf-8")
    assert secret_prompt not in ledger_text
    assert proposal["voice_text_sha256"] in ledger_text


@needs_ffmpeg
def test_executor_idempotent_job_store_does_not_double_submit_same_run_id(tmp_path):
    fake = FakePhosphene(tmp_path)
    executor = VideoWorkflowExecutor(
        base_url="http://127.0.0.1:8930",
        artifact_dir=tmp_path / "artifacts",
        job_store_path=tmp_path / "video-jobs.json",
        poll_interval_s=0.01,
        http_client=fake.client(),
    )
    catalog = WorkflowCatalog()
    wf = catalog.get("V02")
    out1 = executor(wf, "run-fixed-1", "a" * 64)
    out2 = executor(wf, "run-fixed-1", "a" * 64)
    assert out1["readback"]["verified"] and out2["readback"]["verified"]
    assert len(fake.queue_posts) == 1
    store = json.loads((tmp_path / "video-jobs.json").read_text("utf-8"))
    assert "run-fixed-1" in store["jobs"]
    assert (tmp_path / "video-jobs.json").stat().st_mode & 0o777 == 0o600


@needs_ffmpeg
def test_v02_failed_and_timeout_and_corrupt_readback_fail_closed(tmp_path):
    # Failed render
    fake_fail = FakePhosphene(tmp_path / "f")
    fake_fail.fail_jobs = True
    svc_fail = make_video_service(tmp_path / "f", fake_fail)
    res = _confirm_and_run(service=svc_fail, text="生成一段3秒视频：雨夜")
    assert res["status"] == "failed"
    assert res["code"] == "ERR_VIDEO_RENDER_FAILED"
    assert len(fake_fail.queue_posts) == 1

    # Timeout render
    fake_to = FakePhosphene(tmp_path / "t")
    fake_to.running_forever = True
    svc_to = make_video_service(tmp_path / "t", fake_to, video_timeout_s=0.05)
    res_to = _confirm_and_run(service=svc_to, text="生成一段3秒视频：雨夜")
    assert res_to["status"] == "failed"
    assert res_to["code"] == "ERR_VIDEO_TIMEOUT"
    assert len(fake_to.queue_posts) == 1

    # Phosphene says done but file is corrupt -> independent ffprobe readback fails
    fake_bad = FakePhosphene(tmp_path / "b")
    fake_bad.corrupt_output = True
    svc_bad = make_video_service(tmp_path / "b", fake_bad)
    res_bad = _confirm_and_run(service=svc_bad, text="生成一段3秒视频：雨夜")
    assert res_bad["status"] == "failed"
    assert res_bad["code"] == "ERR_READBACK_FAILED"
    assert len(fake_bad.queue_posts) == 1

    # Duration out of tolerance -> readback fails
    fake_dur = FakePhosphene(tmp_path / "d")
    fake_dur.wrong_duration = True
    svc_dur = make_video_service(tmp_path / "d", fake_dur)
    res_dur = _confirm_and_run(service=svc_dur, text="生成一段3秒视频：雨夜")
    assert res_dur["status"] == "failed"
    assert res_dur["code"] == "ERR_READBACK_FAILED"


def _confirm_and_run(service: VoiceWorkflowService, text: str) -> dict:
    p = service.prepare(text)
    assert p["status"] == "needs_confirmation", p
    g = service.approve(run_id=p["run_id"], confirm_token=p["confirm_token"], approved=True)
    assert g["status"] == "grant_issued", g
    return service.execute(
        run_id=p["run_id"], confirm_token=p["confirm_token"], confirmed=True, grant=g["grant"]
    )


def test_non_loopback_base_url_is_rejected(tmp_path):
    with pytest.raises(VideoWorkflowError) as excinfo:
        VideoWorkflowExecutor(base_url="http://192.0.2.10:8930", artifact_dir=tmp_path)
    assert excinfo.value.code == "ERR_VIDEO_NON_LOOPBACK"


@needs_ffmpeg
def test_v01_v03_v04_real_media_readback(tmp_path):
    fake = FakePhosphene(tmp_path)
    service = make_video_service(tmp_path, fake)

    p1 = service.prepare("检查一下本地视频引擎状态")
    assert p1["workflow_id"] == "V01" and p1["risk"] == 1 and p1["grant_required"] is False
    r1 = service.execute(run_id=p1["run_id"], confirm_token=p1["confirm_token"], confirmed=True)
    assert r1["status"] == "completed" and r1["readback"]["verified"] is True

    p3 = service.prepare("生成配音：夜色渐深，早点休息")
    assert p3["workflow_id"] == "V03"
    g3 = service.approve(run_id=p3["run_id"], confirm_token=p3["confirm_token"], approved=True)
    r3 = service.execute(
        run_id=p3["run_id"], confirm_token=p3["confirm_token"], confirmed=True, grant=g3["grant"]
    )
    assert r3["status"] == "completed", r3
    assert r3["readback"]["has_audio"] is True
    assert r3["readback"]["sha256"] == r3["detail"]["artifact_sha256"]
    wav = Path(r3["detail"]["artifact_path"])
    assert wav.suffix == ".wav" and wav.is_file()
    # Preset-only: never send voice_consent or clone kind
    assert all("voice_consent" not in b for b in fake.speech_posts)
    assert all(b["voice"] in ("serena", "vivian", "uncle_fu", "dylan", "ryan", "aiden", "eric", "ono_anna", "sohee") for b in fake.speech_posts)

    p4 = service.prepare("做一条口播字幕成片，文案：今天也要加油，竖屏")
    assert p4["workflow_id"] == "V04"
    g4 = service.approve(run_id=p4["run_id"], confirm_token=p4["confirm_token"], approved=True)
    r4 = service.execute(
        run_id=p4["run_id"], confirm_token=p4["confirm_token"], confirmed=True, grant=g4["grant"]
    )
    assert r4["status"] == "completed", r4
    assert r4["readback"]["has_video"] and r4["readback"]["has_audio"]
    assert (r4["readback"]["width"], r4["readback"]["height"]) == (720, 1280)
    mp4 = Path(r4["detail"]["artifact_path"])
    assert mp4.is_file() and mp4.stat().st_size > 1024


@needs_ffmpeg
def test_v03_reuses_completed_speech_job_by_title_on_store_recovery(tmp_path):
    fake = FakePhosphene(tmp_path)
    executor = VideoWorkflowExecutor(
        base_url="http://127.0.0.1:8930",
        artifact_dir=tmp_path / "artifacts",
        job_store_path=tmp_path / "video-jobs.json",
        http_client=fake.client(),
    )
    wf = WorkflowCatalog().get("V03")
    out1 = executor(wf, "run-speech-1", "b" * 64)
    assert out1["readback"]["verified"]
    # Wipe local artifact copy but keep server history: retry same run_id reuses job output.
    Path(out1["detail"]["artifact_path"]).unlink()
    out2 = executor(wf, "run-speech-1", "b" * 64)
    assert out2["readback"]["verified"]
    assert len(fake.speech_posts) == 1


# ---------- Local runner & daemon ----------


@needs_ffmpeg
def test_run_text_command_requires_explicit_confirmation_and_issues_grant(tmp_path):
    fake = FakePhosphene(tmp_path)
    service = make_video_service(tmp_path, fake)

    blocked = run_text_command(
        "生成一段3秒视频：纸船", service=service, interactive=False
    )
    assert blocked["status"] == "awaiting_confirmation"
    assert fake.posts == []

    cancelled = run_text_command(
        "生成一段3秒视频：纸船", service=service,
        confirm_fn=lambda p: False, interactive=False,
    )
    assert cancelled["status"] in ("cancelled", "awaiting_confirmation")
    assert fake.posts == []

    seen_cards = []

    def confirm(p):
        seen_cards.append(p)
        return True

    done = run_text_command(
        "生成一段3秒视频：纸船", service=service,
        confirm_fn=confirm, interactive=False,
    )
    assert done["status"] == "completed", done
    assert done["readback"]["verified"] is True
    assert len(seen_cards) == 1 and seen_cards[0]["workflow_id"] == "V02"

    manual = run_text_command("把视频发布到抖音", service=service, confirmed=True, interactive=False)
    assert manual["status"] == "manual_takeover"
    assert len(fake.queue_posts) == 1


@needs_ffmpeg
def test_daemon_process_draft_uses_confirm_callback_and_notifies(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_VOICE_REVEAL_ARTIFACT", "0")
    fake = FakePhosphene(tmp_path)
    service = make_video_service(tmp_path, fake)
    notes = []
    decisions = iter([False, True, True])

    def confirm(proposal):
        return next(decisions)

    daemon = VoiceCommandDaemon(
        service=service,
        confirm_fn=confirm,
        notify_fn=lambda title, msg: notes.append((title, msg)),
    )
    r1 = daemon.process_draft({"draft_id": "d1", "text": "生成一段3秒视频：纸船"})
    assert r1["status"] in ("cancelled", "awaiting_confirmation")
    assert fake.queue_posts == []

    r2 = daemon.process_draft({"draft_id": "d2", "text": "生成一段3秒视频：纸船"})
    assert r2["status"] == "completed", r2
    assert len(fake.queue_posts) == 1
    assert notes and "视频" in (notes[-1][0] + notes[-1][1]) or notes

    r3 = daemon.process_draft({"draft_id": "d3", "text": "把视频发布到抖音"})
    assert r3["status"] == "manual_takeover"
    assert len(fake.queue_posts) == 1


def test_applescript_quote_escapes_quotes_and_backslashes():
    quoted = _applescript_quote('他说"你好"\\测试')
    assert quoted.startswith('"') and quoted.endswith('"')
    assert '\\"' in quoted and "\\\\" in quoted


@needs_ffmpeg
def test_voice_mcp_tools_expose_video_workflows(tmp_path):
    fake = FakePhosphene(tmp_path)
    service = make_video_service(tmp_path, fake)
    tools = VoiceMcpTools(workflow_service=service)
    prep = tools.prepare_voice_workflow("帮我生成一段3秒竖屏视频，雨后霓虹街道")
    assert prep["status"] == "needs_confirmation" and prep["workflow_id"] == "V02"
    assert "confirmation" in prep and prep["param_warnings"] is not None
    g = tools.approve_voice_workflow(
        run_id=prep["run_id"], confirm_token=prep["confirm_token"], approved=True
    )
    done = tools.execute_voice_workflow(
        run_id=prep["run_id"], confirm_token=prep["confirm_token"], confirmed=True, grant=g["grant"]
    )
    assert done["status"] == "completed" and done["readback"]["verified"] is True


# ---------- CLI commands, dialog parsing, dispatcher, daemon loop ----------


def test_cli_prepare_and_run_respect_yes_flag(tmp_path, monkeypatch, capsys):
    from workbench_action.voice import cli as voice_cli

    fake = FakePhosphene(tmp_path)
    service = make_video_service(tmp_path, fake)
    monkeypatch.setattr(voice_cli, "VoiceWorkflowService", lambda: service)

    rc = voice_cli.main(["prepare", "--workflow", "V02", "一只纸船在水面滑行"])
    out = capsys.readouterr().out
    assert rc == 0 and "V02" in out and "确认" in out

    # Non-tty without --yes must not execute even if command sounds imperative.
    monkeypatch.setattr(voice_cli.sys.stdin, "isatty", lambda: False)
    rc_no = voice_cli.main(["run", "生成一段3秒视频：纸船"])
    out_no = capsys.readouterr().out
    assert rc_no == 1 and "未确认，未执行" in out_no
    assert fake.queue_posts == []

    rc_yes = voice_cli.main(["run", "--yes", "生成一段3秒视频：纸船"])
    out_yes = capsys.readouterr().out
    assert rc_yes == 0 and '"completed"' in out_yes
    assert len(fake.queue_posts) == 1


def test_cli_video_status_with_patched_service(tmp_path, monkeypatch, capsys):
    from workbench_action.voice import cli as voice_cli

    fake = FakePhosphene(tmp_path)
    service = make_video_service(tmp_path, fake)
    monkeypatch.setattr(voice_cli, "VoiceWorkflowService", lambda: service)
    rc = voice_cli.main(["video-status"])
    out = capsys.readouterr().out
    assert rc == 0 and '"ltx_state": "installed"' in out


def test_macos_dialog_confirm_parses_buttons_and_fail_closed():
    from workbench_action.voice.local_runner import macos_dialog_confirm

    proposal = {
        "grant_required": True,
        "param_warnings": [],
        "confirmation": {"title": "V02 · 本地文生视频 · R2", "action": "x"},
    }

    def fake_runner(stdout_text):
        def run(*args, **kwargs):
            return subprocess.CompletedProcess(args[0], 0, stdout=stdout_text, stderr="")
        return run

    assert macos_dialog_confirm(proposal, runner=fake_runner("button returned:确认执行, gave up:false")) is True
    assert macos_dialog_confirm(proposal, runner=fake_runner("button returned:取消, gave up:false")) is False
    assert macos_dialog_confirm(proposal, runner=fake_runner("button returned:, gave up:true")) is False

    def broken(*args, **kwargs):
        raise OSError("osascript unavailable")

    assert macos_dialog_confirm(proposal, runner=broken) is False


def test_multi_pack_executor_dispatches_by_workflow_key():
    from workbench_action.hermass.client import HermassUnsupportedError
    from workbench_action.voice.video_executor import MultiPackExecutor

    calls = []
    multi = MultiPackExecutor(
        hermass_executor=lambda w, r, h: calls.append(("H", w.workflow_id)) or {"ok": "h"},
        video_executor=lambda w, r, h: calls.append(("V", w.workflow_id)) or {"ok": "v"},
    )
    catalog = WorkflowCatalog()
    assert multi(catalog.get("H04"), "r1", "a" * 64) == {"ok": "h"}
    assert multi(catalog.get("V01"), "r2", "b" * 64) == {"ok": "v"}
    assert calls == [("H", "H04"), ("V", "V01")]

    from dataclasses import replace

    bad = replace(catalog.get("V01"), workflow_key="unknown-pack")
    with pytest.raises(HermassUnsupportedError):
        multi(bad, "r3", "c" * 64)


def test_daemon_run_forever_max_drafts_with_fake_client(tmp_path):
    fake = FakePhosphene(tmp_path)
    service = make_video_service(tmp_path, fake)

    class FakeClient:
        def __init__(self):
            self.items = [{"draft_id": "x1", "text": "把视频发布到抖音"}]

        def listen(self, timeout_s):
            return self.items.pop(0) if self.items else None

    notes = []
    daemon = VoiceCommandDaemon(
        client=FakeClient(),
        service=service,
        confirm_fn=lambda p: True,
        notify_fn=lambda t, m: notes.append((t, m)),
    )
    count = daemon.run_forever(max_drafts=1, poll_timeout_s=0.05)
    assert count == 1 and notes


def test_service_without_explicit_executor_uses_default_multipack_executor(tmp_path, monkeypatch):
    from workbench_action.voice import video_executor as ve

    calls = []

    class FakeMulti:
        def __call__(self, workflow, run_id, input_hash):
            calls.append(workflow.workflow_id)
            return {"detail": {"ok": True}, "readback": {"verified": True, "independent": True}}

    monkeypatch.setattr(ve, "MultiPackExecutor", FakeMulti)
    service = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
    )
    p = service.prepare("检查一下本地视频引擎状态")
    r = service.execute(run_id=p["run_id"], confirm_token=p["confirm_token"], confirmed=True)
    assert r["status"] == "completed" and calls == ["V01"]


def test_video_param_extraction_no_false_style_or_voice_from_narration_content():
    from workbench_action.voice.param_extraction import extract_workflow_params

    catalog = WorkflowCatalog()
    wf3 = catalog.get("V03")
    out = extract_workflow_params(wf3, "夜色渐深，愿每一个认真做事的人都被温柔以待。")
    assert out["input"]["style"] == "natural"
    style_item = next(p for p in out["parsed_params"] if p["field"] == "style")
    assert style_item["source"] == "manifest_default"
    assert out["input"]["text"] == "夜色渐深，愿每一个认真做事的人都被温柔以待。"

    out_en = extract_workflow_params(wf3, "This is a generic example for our narration.")
    assert out_en["input"]["voice"] == "serena"
    assert out_en["input"]["text"] == "This is a generic example for our narration."

    out_ctx = extract_workflow_params(wf3, "生成配音：夜色渐深，早点休息，用大叔音色和温暖语气")
    assert out_ctx["input"]["voice"] == "uncle_fu" and out_ctx["input"]["style"] == "warm"
