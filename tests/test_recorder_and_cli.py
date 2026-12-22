"""TDD tests for audio recording entry and review/commit-aisi CLI wiring."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

import pytest

from workbench_action.meeting import cli
from workbench_action.meeting.aisi_commit import AisiCommitError, _default_aisi_repo_root
from workbench_action.meeting.moss import Segment
from workbench_action.meeting import recorder
from workbench_action.meeting.recorder import RecordError, list_input_devices, record_audio_clip

AISI_REPO = _default_aisi_repo_root()
needs_aisi_repo = pytest.mark.skipif(not (AISI_REPO / "app" / "domain.py").is_file(), reason="local AISI repo not present")


def test_list_input_devices_parses_avfoundation_sections():
    stderr = (
        "[AVFoundation indev @ 0x123] AVFoundation video devices:\n"
        "[AVFoundation indev @ 0x123] [0] FaceTime HD Camera\n"
        "[AVFoundation indev @ 0x123] [1] iPhone Camera\n"
        "[AVFoundation indev @ 0x123] AVFoundation audio devices:\n"
        "[AVFoundation indev @ 0x123] [0] BlackHole 2ch\n"
        "[AVFoundation indev @ 0x123] [1] iFlyrecAudioDevice\n"
    )

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr=stderr)

    out = list_input_devices(runner=fake_run)
    assert out["audio"] == [
        {"index": 0, "name": "BlackHole 2ch"},
        {"index": 1, "name": "iFlyrecAudioDevice"},
    ]
    assert out["video"] == [
        {"index": 0, "name": "FaceTime HD Camera"},
        {"index": 1, "name": "iPhone Camera"},
    ]


def test_record_audio_clip_param_validation_and_ffmpeg_command(tmp_path, monkeypatch):
    with pytest.raises(RecordError) as e0:
        record_audio_clip(0, "0", tmp_path / "a.wav")
    assert e0.value.code == "ERR_RECORD_PARAM_INVALID"
    with pytest.raises(RecordError) as e1:
        record_audio_clip(10000, "0", tmp_path / "a.wav")
    assert e1.value.code == "ERR_RECORD_PARAM_INVALID"

    seen_cmds = []

    def fake_run(cmd, **kwargs):
        seen_cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"RIFFfake")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    def fake_convert(src, dst, ffmpeg_bin=None, timeout_s=300.0):
        Path(dst).write_bytes(b"RIFFconverted")
        return {"duration_s": 2.0, "sha256": "abc"}

    monkeypatch.setattr(recorder, "to_wav_16k_mono", fake_convert)
    out_wav = tmp_path / "sub" / "clip.wav"
    info = record_audio_clip(2.0, ":0", out_wav, runner=fake_run)
    assert info["wav_path"] == str(out_wav.resolve())
    assert stat.S_IMODE(out_wav.stat().st_mode) == 0o600
    rec_cmd = seen_cmds[0]
    assert "-f" in rec_cmd and "avfoundation" in rec_cmd
    assert rec_cmd[rec_cmd.index("-i") + 1] == ":0"
    # raw intermediate cleaned up; only final wav remains
    leftovers = [p.name for p in out_wav.parent.iterdir()]
    assert leftovers == ["clip.wav"]


def test_record_audio_clip_failure_reports_permission_hint(tmp_path):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="Input/output error")

    with pytest.raises(RecordError) as exc:
        record_audio_clip(2, "0", tmp_path / "fail.wav", runner=fake_run)
    assert exc.value.code == "ERR_RECORD_FAILED"
    assert "麦克风" in str(exc.value)
    assert not (tmp_path / "fail.wav").exists()
    assert list(tmp_path.iterdir()) == []


def _make_wav(tmp_path: Path) -> Path:
    p = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=1.0",
         "-ar", "16000", "-ac", "1", str(p)],
        check=True, capture_output=True, timeout=30,
    )
    return p


class _FakeDiarizer:
    def __init__(self, *a, **kw):
        pass

    def close(self):
        pass

    def transcribe_wav(self, wav_path):
        return {
            "segments": [Segment(0, 0.0, 0.8, "S01", "今天讨论渠道扩张")],
            "labeled": True, "engine": "fake", "model": "moss",
        }


@needs_aisi_repo
def test_cli_review_exports_readonly_and_commit_aisi_wires_confirm(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "MossDiarizer", _FakeDiarizer)
    wav = _make_wav(tmp_path)
    store_home = str(tmp_path / "mstore")
    rc = cli.main(["--store-home", store_home, "ingest", str(wav), "--title", "审核单CLI测试"])
    assert rc == 0
    ing_out = json.loads(capsys.readouterr().out)
    mid = ing_out["meeting_id"]

    review_path = tmp_path / "review.json"
    rc2 = cli.main(["--store-home", store_home, "review", "--meeting", mid, "--out", str(review_path)])
    assert rc2 == 0
    rev_out = json.loads(capsys.readouterr().out)
    assert rev_out["review_path"] == str(review_path)
    assert rev_out["human_reviewed"] is False
    saved = json.loads(review_path.read_text("utf-8"))
    assert saved["human_reviewed"] is False
    assert stat.S_IMODE(review_path.stat().st_mode) == 0o600

    called = {}

    def fake_commit(store, meeting_id, review, *, aisi_db_path=None, aisi_repo_path=None, confirm=False):
        called.update({"meeting_id": meeting_id, "confirm": confirm, "db": str(aisi_db_path)})
        return {"status": "completed", "meeting_id": meeting_id, "readback": {"verified": True}}

    monkeypatch.setattr(cli, "commit_review_to_aisi", fake_commit)
    rc3 = cli.main([
        "--store-home", store_home, "commit-aisi",
        "--meeting", mid, "--review-file", str(review_path), "--confirm",
    ])
    assert rc3 == 0
    assert called["confirm"] is True and called["meeting_id"] == mid
    out3 = json.loads(capsys.readouterr().out)
    assert out3["status"] == "completed"

    def raise_commit(*a, **kw):
        raise AisiCommitError("ERR_COMMIT_CONFIRM_REQUIRED", "need confirm")

    monkeypatch.setattr(cli, "commit_review_to_aisi", raise_commit)
    rc4 = cli.main([
        "--store-home", store_home, "commit-aisi",
        "--meeting", mid, "--review-file", str(review_path),
    ])
    assert rc4 == 1
    out4 = json.loads(capsys.readouterr().out)
    assert out4["status"] == "error" and out4["code"] == "ERR_COMMIT_CONFIRM_REQUIRED"


def test_cli_record_device_list_and_record_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "list_input_devices",
        lambda ffmpeg_bin=None: {"audio": [{"index": 0, "name": "BlackHole 2ch"}], "video": []},
    )
    rc = cli.main(["record", "--device-list"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["audio"][0]["name"] == "BlackHole 2ch"

    fake_wav = tmp_path / "rec.wav"

    def fake_record(seconds, device, out_wav, ffmpeg_bin=None):
        Path(out_wav).parent.mkdir(parents=True, exist_ok=True)
        Path(out_wav).write_bytes(b"RIFF")
        return {"wav_path": str(out_wav), "duration_requested_s": float(seconds), "device": str(device)}

    monkeypatch.setattr(cli, "record_audio_clip", fake_record)
    rc2 = cli.main([
        "record", "--seconds", "2", "--device", "0", "--out-dir", str(tmp_path / "recs"),
        "--no-transcribe",
    ])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["status"] == "recorded" and out2["wav_path"].endswith(".wav")
