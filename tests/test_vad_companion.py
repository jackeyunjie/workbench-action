"""Real compiled Swift companion VAD tests (state machine sim + real Hex -> isolated bridge E2E).

None of these tests touch the user's clipboard, paste into apps, or require Accessibility
trust: all VAD/Hex runs are non-GUI CLI modes on WAV files and an isolated Unix socket.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import wave

import pytest

from workbench_action.voice.bridge import VoiceClient

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def swift_bin(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("swiftc not available")
    app = tmp_path_factory.mktemp("wbv-vad-build") / "Workbench Voice.app"
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/build-voice-companion.sh"), str(app)],
        env={k: v for k, v in os.environ.items() if k != "WORKBENCH_VOICE_SIGN_IDENTITY"},
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert proc.returncode == 0, f"swift build failed:\n{proc.stdout}\n{proc.stderr}"
    binary = app / "Contents" / "MacOS" / "WorkbenchVoice"
    assert binary.is_file() and os.access(binary, os.X_OK)
    return binary


def _run_json(binary: Path, args: list[str], *, stdin_obj=None, timeout_s: float = 30.0, env_extra: dict | None = None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [str(binary), *args],
        input=(json.dumps(stdin_obj) if stdin_obj is not None else None),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
        env=env,
    )
    return proc


def _make_frames(segments: list[tuple[float, float]], fps: float = 20.0) -> list[list[float]]:
    frames: list[list[float]] = []
    t = 0.0
    step = 1.0 / fps
    for dur, db in segments:
        n = int(round(dur * fps))
        for _ in range(n):
            frames.append([round(t, 4), db])
            t += step
    return frames


def test_vad_and_modes_source_contracts_and_scripts():
    swift = (REPO_ROOT / "native/macos/VoiceCompanion.swift").read_text("utf-8")
    assert "VoiceActivityDetector" in swift and "pcmRMSDb" in swift
    assert "workbenchVoiceVADEnabled" in swift and "toggleVADEnabled" in swift
    assert "当前输入：" in swift and "打开声音输入设置" in swift
    assert "kVK_Escape" in swift and "registerEscHotKey()" in swift and "unregisterEscHotKey()" in swift
    assert "cancelRecordingFromEscape" in swift
    # both Hex and Apple recording taps feed VAD (two call sites in taps)
    assert swift.count("feedVAD(buffer: buffer, sampleRate: buffer.format.sampleRate)") == 2
    assert "VoiceBridge.publish(text: normalized, bundleID: bundleId)" in swift
    assert "HexTranscriber.transcribe(url: url, model: model)" in swift
    restore = REPO_ROOT / "scripts" / "restore-voice-permissions.sh"
    assert restore.is_file() and os.access(restore, os.X_OK)
    assert "/Users/" not in swift and "/Users/" not in restore.read_text("utf-8")


def test_swift_selftest_and_permissions_json(swift_bin):
    st = subprocess.run([str(swift_bin), "--self-test"], capture_output=True, text=True, timeout=30, check=False)
    assert st.returncode == 0, st.stderr
    assert "self-test: OK" in st.stdout

    cp = _run_json(swift_bin, ["--check-permissions"])
    assert cp.returncode == 0, cp.stderr
    data = json.loads(cp.stdout)
    assert isinstance(data["accessibility_trusted"], bool)
    assert data["microphone_status"] in ("authorized", "denied", "notDetermined", "restricted")
    assert isinstance(data["default_input_device_name"], str) and data["default_input_device_name"]
    assert isinstance(data["input_is_virtual"], bool)


def test_vad_simulate_breathing_gap_does_not_cut_and_silence_auto_stops(swift_bin):
    # 0.5s leading silence + 0.6s speech + 0.4s breath pause + 0.6s speech + 2.0s trailing silence
    frames = _make_frames([(0.5, -60.0), (0.6, -20.0), (0.4, -58.0), (0.6, -22.0), (2.0, -60.0)])
    proc = _run_json(swift_bin, ["--vad-simulate"], stdin_obj={
        "config": {"silenceS": 1.2, "leadingSilenceS": 20.0, "minSpeechS": 0.25, "thresholdDb": -45.0},
        "frames": frames,
    })
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    types = [e["type"] for e in out["events"]]
    assert types.count("speech_started") == 1
    stops = [e for e in out["events"] if e["type"] == "auto_stop"]
    assert len(stops) == 1 and stops[0]["reason"] == "silence_timeout"
    # speech ends at t = 0.5+0.6+0.4+0.6 = 2.1s; 1.2s silence -> stop near 3.3s, NOT at the 0.4s breath gap (1.1..1.5s)
    assert 3.2 <= stops[0]["t"] <= 3.5, stops


def test_vad_simulate_leading_timeout_and_cough_safety(swift_bin):
    # 6s of low background noise (-55 dB +/- slight ripple): must never detect speech, only leading_timeout at ~3s
    frames = []
    for i in range(120):
        db = -56.0 if i % 2 == 0 else -54.0
        frames.append([round(i * 0.05, 4), db])
    proc = _run_json(swift_bin, ["--vad-simulate"], stdin_obj={
        "config": {"silenceS": 1.2, "leadingSilenceS": 3.0, "minSpeechS": 0.25, "thresholdDb": -45.0},
        "frames": frames,
    })
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["speech_detected"] is False
    assert [e["type"] for e in out["events"]] == ["leading_timeout"]
    assert 2.9 <= out["events"][0]["t"] <= 3.15

    # brief 0.05s click/cough must not count as valid speech
    cough_frames = _make_frames([(0.5, -60.0), (0.05, -18.0), (5.5, -60.0)])
    proc2 = _run_json(swift_bin, ["--vad-simulate"], stdin_obj={
        "config": {"silenceS": 1.2, "leadingSilenceS": 3.0, "minSpeechS": 0.25, "thresholdDb": -45.0},
        "frames": cough_frames,
    })
    out2 = json.loads(proc2.stdout)
    assert out2["speech_detected"] is False
    assert [e["type"] for e in out2["events"]] == ["leading_timeout"]


def test_vad_simulate_max_duration_cap(swift_bin):
    frames = _make_frames([(10.0, -20.0)])
    proc = _run_json(swift_bin, ["--vad-simulate"], stdin_obj={
        "config": {"silenceS": 1.2, "leadingSilenceS": 20.0, "maxDurationS": 4.0, "minSpeechS": 0.25, "thresholdDb": -45.0},
        "frames": frames,
    })
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    stops = [e for e in out["events"] if e["type"] == "auto_stop"]
    assert len(stops) == 1 and stops[0]["reason"] == "max_duration"
    assert 3.95 <= stops[0]["t"] <= 4.15


def _read_wav_pcm(path: Path) -> tuple[int, bytes]:
    with wave.open(str(path), "rb") as wf:
        assert wf.getnchannels() == 1 and wf.getsampwidth() == 2
        rate = wf.getframerate()
        return rate, wf.readframes(wf.getnframes())


def _write_wav_pcm(path: Path, rate: int, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)


def test_vad_e2e_wav_real_hex_to_isolated_bridge_no_clipboard_pollution(swift_bin, tmp_path):
    import importlib.util

    if not Path("/Applications/Hex.app/Contents/MacOS/hex").is_file() and shutil.which("hex") is None:
        pytest.skip("Hex binary not installed")
    if not shutil.which("ffmpeg") or not shutil.which("say"):
        pytest.skip("ffmpeg or say not available")

    def say_pcm(text: str, tag: str) -> tuple[int, bytes]:
        aiff = tmp_path / f"{tag}.aiff"
        wav = tmp_path / f"{tag}.wav"
        subprocess.run(["say", "-v", "Tingting", "-o", str(aiff), text], check=True, timeout=30)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(aiff), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)], check=True, timeout=30)
        return _read_wav_pcm(wav)

    rate, pcm1 = say_pcm("把方案再核对一遍", "part1")
    rate2, pcm2 = say_pcm("然后检查止损比例", "part2")
    assert rate == rate2 == 16000
    silence = lambda s: b"\x00\x00" * int(rate * s)
    pcm_all = silence(0.4) + pcm1 + silence(0.35) + pcm2 + silence(2.5)
    wav_path = tmp_path / "combined.wav"
    _write_wav_pcm(wav_path, rate, pcm_all)
    input_dur = len(pcm_all) / 2.0 / rate

    spec = importlib.util.spec_from_file_location("vbh_vad_e2e", Path(__file__).parent / "test_voice_bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sock = Path("/tmp") / f"wba-vade2e-{int(time.time()*1000)}" / "v.sock"

    def pasteboard() -> str | None:
        if not shutil.which("pbpaste"):
            return None
        p = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5, check=False)
        return p.stdout

    clip_before = pasteboard()
    with mod.BrokerThread(sock):
        proc = _run_json(
            swift_bin,
            ["--vad-e2e-wav", str(wav_path), "--socket", str(sock), "--bundle-id", "com.example.kimi", "--vad-silence-s", "1.2"],
            timeout_s=90.0,
            env_extra={
                "WORKBENCH_VOICE_SOCKET": str(sock),
                "WORKBENCH_VOICE_AUTOPASTE": "0",
                "WORKBENCH_VOICE_CLEAR_CLIPBOARD": "0",
            },
        )
        assert proc.returncode == 0, f"vad e2e failed:\n{proc.stdout}\n{proc.stderr}"
        info = json.loads(proc.stdout)
        assert info["vad_action"] == "auto_stop" and info["reason"] == "silence_timeout", info
        assert info["hex_status"] == 0 and len(info["text"].strip()) >= 6, info
        assert info["published"] is True, info

        # Must not stop at the 0.35s mid-breath gap; stops ~1.2s after part2 ends (and trims unused tail silence)
        part2_end_est = input_dur - 2.5
        assert info["vad_stop_t"] >= part2_end_est + 1.2 - 0.2, (info, part2_end_est)
        assert info["vad_stop_t"] < input_dur - 0.5
        assert info["trimmed_duration_s"] < input_dur - 0.5

        draft = VoiceClient(sock).listen(timeout_s=2.0)
        assert draft is not None and draft.get("bundle_id") == "com.example.kimi"
        text = draft["text"]
        assert text == info["text"]
        assert ("方案" in text or "核对" in text or "止损" in text), text

    clip_after = pasteboard()
    assert clip_before == clip_after, "clipboard must remain untouched by VAD/Hex test pipeline"
