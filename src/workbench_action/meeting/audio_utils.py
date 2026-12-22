"""Audio helpers for meeting ingestion: 16 kHz mono WAV conversion, slicing, concat."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Sequence


class AudioProcessError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def wav_info(path: Path | str) -> dict:
    p = Path(path)
    try:
        with wave.open(str(p), "rb") as w:
            channels = w.getnchannels()
            rate = w.getframerate()
            width = w.getsampwidth()
            frames = w.getnframes()
    except (wave.Error, EOFError, OSError) as exc:
        raise AudioProcessError("ERR_AUDIO_INVALID", str(exc)) from exc
    return {
        "sample_rate": rate,
        "channels": channels,
        "sample_width": width,
        "frames": frames,
        "duration_s": round(frames / rate, 4) if rate else 0.0,
    }


def to_wav_16k_mono(
    src: Path | str,
    dst: Path | str,
    ffmpeg_bin: str | None = None,
    timeout_s: float = 300.0,
) -> dict:
    src_p = Path(src).expanduser()
    if not src_p.is_file():
        raise AudioProcessError("ERR_AUDIO_MISSING", str(src_p))
    ff = ffmpeg_bin or os.environ.get("WORKBENCH_FFMPEG") or shutil.which("ffmpeg")
    if not ff:
        raise AudioProcessError("ERR_FFMPEG_MISSING")

    dst_p = Path(dst)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_p.with_name(f".{dst_p.stem}.{os.getpid()}.tmp.wav")
    tmp.unlink(missing_ok=True)
    cmd = [
        ff, "-y", "-v", "error",
        "-i", str(src_p),
        "-vn", "-map", "0:a:0",
        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        "-f", "wav", str(tmp),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        tmp.unlink(missing_ok=True)
        raise AudioProcessError("ERR_AUDIO_CONVERT", str(exc)) from exc
    if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise AudioProcessError("ERR_AUDIO_CONVERT", "ffmpeg failed or produced no audio stream")
    try:
        info = wav_info(tmp)
    except AudioProcessError:
        tmp.unlink(missing_ok=True)
        raise
    if info["sample_rate"] != 16000 or info["channels"] != 1 or info["frames"] <= 0:
        tmp.unlink(missing_ok=True)
        raise AudioProcessError("ERR_AUDIO_NOT_16K_MONO")
    os.replace(tmp, dst_p)
    return {
        "path": dst_p,
        "duration_s": info["duration_s"],
        "sample_rate": 16000,
        "channels": 1,
        "sha256": sha256_file(dst_p),
    }


def slice_wav(src: Path | str, dst: Path | str, start_s: float, end_s: float) -> dict:
    src_p = Path(src)
    dst_p = Path(dst)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    try:
        with wave.open(str(src_p), "rb") as r:
            params = r.getparams()
            rate = r.getframerate()
            total = r.getnframes()
            s = max(0, min(total, int(round(float(start_s) * rate))))
            e = max(0, min(total, int(round(float(end_s) * rate))))
            if e <= s:
                raise AudioProcessError("ERR_AUDIO_SLICE_RANGE", f"{start_s}..{end_s}")
            r.setpos(s)
            frames = r.readframes(e - s)
    except wave.Error as exc:
        raise AudioProcessError("ERR_AUDIO_INVALID", str(exc)) from exc
    with wave.open(str(dst_p), "wb") as w:
        w.setnchannels(params.nchannels)
        w.setsampwidth(params.sampwidth)
        w.setframerate(rate)
        w.writeframes(frames)
    return {"path": dst_p, "duration_s": round((e - s) / rate, 4)}


def concat_audio_files(
    inputs: Sequence[Path | str],
    dst: Path | str,
    silence_s: float = 0.4,
    ffmpeg_bin: str | None = None,
) -> dict:
    if not inputs:
        raise AudioProcessError("ERR_AUDIO_MISSING", "empty inputs")
    dst_p = Path(dst)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    chunks: list[bytes] = []
    rate = 16000
    with tempfile.TemporaryDirectory(dir=dst_p.parent, prefix="concat-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        for idx, src in enumerate(inputs):
            conv = to_wav_16k_mono(src, tmp_path / f"part-{idx}.wav", ffmpeg_bin=ffmpeg_bin)
            rate = conv["sample_rate"]
            with wave.open(str(tmp_path / f"part-{idx}.wav"), "rb") as w:
                chunks.append(w.readframes(w.getnframes()))
            if idx < len(inputs) - 1 and silence_s > 0:
                silence_frames = int(round(rate * silence_s))
                chunks.append(b"\x00\x00" * silence_frames)
        total_bytes = sum(len(c) for c in chunks)
        tmp_out = dst_p.with_name(f".{dst_p.stem}.{os.getpid()}.tmp.wav")
        with wave.open(str(tmp_out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            for c in chunks:
                w.writeframes(c)
        os.replace(tmp_out, dst_p)
    return {
        "path": dst_p,
        "duration_s": round(total_bytes / 2.0 / rate, 4),
        "sample_rate": rate,
        "sha256": sha256_file(dst_p),
    }
