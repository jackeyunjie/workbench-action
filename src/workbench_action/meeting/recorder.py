"""Local audio recording via ffmpeg avfoundation (mic or loopback device like BlackHole).

Records raw device audio to a private temp file, converts to 16kHz mono WAV (0600),
and cleans up intermediates. Never changes system default audio output settings.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from .audio_utils import AudioProcessError, to_wav_16k_mono

_DEV_LINE_RE = re.compile(r"\[(\d+)\]\s+(.+?)\s*$")


class RecordError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def _ffmpeg_path(ffmpeg_bin: str | None = None) -> str:
    return ffmpeg_bin or os.environ.get("WORKBENCH_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"


def list_input_devices(
    ffmpeg_bin: str | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, list[dict[str, Any]]]:
    ff = _ffmpeg_path(ffmpeg_bin)
    try:
        proc = runner(
            [ff, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RecordError("ERR_RECORD_DEVICE_LIST_FAILED", type(exc).__name__) from exc
    audio: list[dict[str, Any]] = []
    video: list[dict[str, Any]] = []
    section: str | None = None
    for line in (proc.stderr or "").splitlines():
        if "AVFoundation audio devices:" in line:
            section = "audio"
            continue
        if "AVFoundation video devices:" in line:
            section = "video"
            continue
        m = _DEV_LINE_RE.search(line)
        if m and section in ("audio", "video"):
            entry = {"index": int(m.group(1)), "name": m.group(2)}
            if section == "audio":
                audio.append(entry)
            else:
                video.append(entry)
    return {"audio": audio, "video": video}


def record_audio_clip(
    seconds: float,
    device: str = "0",
    out_wav: Path | str = "",
    ffmpeg_bin: str | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    try:
        s = float(seconds)
    except (TypeError, ValueError) as exc:
        raise RecordError("ERR_RECORD_PARAM_INVALID", f"seconds={seconds!r}") from exc
    if not (1.0 <= s <= 7200.0):
        raise RecordError("ERR_RECORD_PARAM_INVALID", "seconds 必须在 1 到 7200 之间")
    dev = str(device or "").strip()
    if dev.startswith(":"):
        dev = dev[1:].strip()
    if not dev:
        raise RecordError("ERR_RECORD_PARAM_INVALID", "device 不能为空")

    out_p = Path(out_wav).expanduser()
    out_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_raw = out_p.with_name(f".{out_p.stem}.{os.getpid()}.tmp-raw.wav")
    tmp_raw.unlink(missing_ok=True)
    ff = _ffmpeg_path(ffmpeg_bin)
    cmd = [
        ff, "-y", "-v", "error", "-f", "avfoundation", "-i", f":{dev}",
        "-t", str(s), "-vn", "-c:a", "pcm_s16le", str(tmp_raw),
    ]
    timeout_s = max(30.0, s * 3.0 + 20.0)
    try:
        try:
            proc = runner(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RecordError("ERR_RECORD_TIMEOUT", f"录音超过 {timeout_s:.0f}s 未完成") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise RecordError("ERR_RECORD_FAILED", f"无法启动 ffmpeg：{type(exc).__name__}") from exc
        if proc.returncode != 0 or not tmp_raw.is_file() or tmp_raw.stat().st_size == 0:
            tail = (proc.stderr or "")[-300:].strip()
            raise RecordError(
                "ERR_RECORD_FAILED",
                f"ffmpeg 录音失败：{tail}。"
                "请检查 系统设置→隐私与安全性→麦克风 是否已授权当前终端；"
                "若录系统声音，请用 --device-list 查看 BlackHole 编号并用 --device 指定（软件不会自动切换系统默认输出）。",
            )
        try:
            conv = to_wav_16k_mono(tmp_raw, out_p, ffmpeg_bin=ff)
        except AudioProcessError as exc:
            raise RecordError("ERR_RECORD_FAILED", f"音频转码失败：{exc}") from exc
        os.chmod(out_p, 0o600)
        return {
            "wav_path": str(out_p.resolve()),
            "duration_requested_s": s,
            "duration_s": conv.get("duration_s"),
            "device": dev,
            "size_bytes": out_p.stat().st_size,
        }
    finally:
        tmp_raw.unlink(missing_ok=True)
