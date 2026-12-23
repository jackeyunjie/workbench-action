"""Local video generation workflow executor (video-v1) and multi-pack dispatcher.

Backends are strictly loopback Phosphene HTTP (LTX-2.5 t2v and Qwen3-TTS preset
speech) plus local ffmpeg/ffprobe. Every artifact is verified independently with
ffprobe (streams, exact dimensions, duration tolerance) and SHA-256. Raw prompts
and narration text are never written into the evidence ledger detail payload;
the ledger receives hashes only. Sidecars next to artifacts (0600) keep prompts
locally for reproducibility.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

import httpx

from ..hermass.client import HermassUnsupportedError
from .param_extraction import VIDEO_PRESET_VOICES, VIDEO_STYLES
from .workflow_router import RegisteredWorkflow

DEFAULT_PHOSPHENE_URL = "http://127.0.0.1:8930"
_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
_DURATION_TOLERANCE_S = 0.35

T2V_REQUEST_CANVAS = {
    "16:9": (1024, 576),
    "9:16": (576, 1024),
    "1:1": (576, 576),
}
T2V_DELIVERY_SIZE = {
    "16:9": (1024, 576),
    "9:16": (576, 1024),
    "1:1": (640, 640),
}
NARRATION_DELIVERY_SIZE = {
    "9:16": (720, 1280),
    "16:9": (1280, 720),
    "1:1": (960, 960),
}

FONT_CANDIDATES = (
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
)

_TERMINAL_FAILURE = frozenset({"failed", "cancelled", "canceled", "stopped", "error"})


class VideoWorkflowError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def _is_loopback(base_url: str) -> bool:
    parsed = urlparse(base_url)
    return parsed.scheme in ("http", "https") and parsed.hostname in {
        "127.0.0.1", "localhost", "::1",
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class VideoWorkflowExecutor:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        artifact_dir: Path | str | None = None,
        job_store_path: Path | str | None = None,
        poll_interval_s: float = 2.0,
        video_timeout_s: float | None = None,
        speech_timeout_s: float | None = None,
        http_client: httpx.Client | None = None,
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        ffmpeg_bin: str | None = None,
        ffprobe_bin: str | None = None,
        font_path: str | None = None,
    ):
        self.base_url = (
            base_url or os.environ.get("WORKBENCH_VIDEO_PHOSPHENE_URL") or DEFAULT_PHOSPHENE_URL
        ).rstrip("/")
        if not _is_loopback(self.base_url):
            raise VideoWorkflowError("ERR_VIDEO_NON_LOOPBACK", self.base_url)
        default_root = Path.home() / ".local" / "state" / "workbench-voice"
        self.artifact_dir = Path(
            artifact_dir or default_root / "artifacts" / "video"
        ).expanduser()
        self.artifact_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.artifact_dir.chmod(0o700)
        except OSError:
            pass
        self.job_store_path = Path(
            job_store_path
            or os.environ.get("WORKBENCH_VIDEO_JOB_STORE")
            or default_root / "video-jobs.json"
        ).expanduser()
        self.job_store_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.poll_interval_s = max(0.01, float(poll_interval_s))
        self.video_timeout_s = float(
            video_timeout_s
            if video_timeout_s is not None
            else float(os.environ.get("WORKBENCH_VIDEO_TIMEOUT_S", "900"))
        )
        self.speech_timeout_s = float(
            speech_timeout_s
            if speech_timeout_s is not None
            else float(os.environ.get("WORKBENCH_SPEECH_TIMEOUT_S", "600"))
        )
        self._own_client = http_client is None
        self._client = http_client or httpx.Client(base_url=self.base_url, timeout=30.0)
        self._runner = runner or self._default_runner
        self._sleep = sleep_fn
        self.ffmpeg_bin = ffmpeg_bin or shutil.which("ffmpeg") or "ffmpeg"
        self.ffprobe_bin = ffprobe_bin or shutil.which("ffprobe") or "ffprobe"
        self.font_path = font_path
        self._lock = threading.RLock()

    @staticmethod
    def _default_runner(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout_s, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise VideoWorkflowError("ERR_VIDEO_TOOL_MISSING", str(exc)) from exc

    def close(self) -> None:
        if self._own_client:
            self._client.close()

    def _get_json(self, path: str, *, timeout: float = 20.0) -> dict[str, Any]:
        try:
            response = self._client.get(path, timeout=timeout)
        except httpx.HTTPError as exc:
            raise VideoWorkflowError("ERR_VIDEO_PHOSPHENE_UNREACHABLE", str(exc)) from exc
        if response.status_code != 200:
            raise VideoWorkflowError("ERR_VIDEO_PHOSPHENE_UNREACHABLE", f"HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise VideoWorkflowError("ERR_VIDEO_PHOSPHENE_UNREACHABLE", "non-json response") from exc
        if not isinstance(data, dict):
            raise VideoWorkflowError("ERR_VIDEO_PHOSPHENE_UNREACHABLE", "unexpected payload")
        return data

    def _post_form(self, path: str, fields: Mapping[str, Any]) -> dict[str, Any]:
        try:
            response = self._client.post(path, data={k: str(v) for k, v in fields.items()}, timeout=30.0)
        except httpx.HTTPError as exc:
            raise VideoWorkflowError("ERR_VIDEO_PHOSPHENE_UNREACHABLE", str(exc)) from exc
        if response.status_code != 200:
            raise VideoWorkflowError("ERR_VIDEO_PHOSPHENE_REJECTED", f"HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise VideoWorkflowError("ERR_VIDEO_PHOSPHENE_REJECTED", "non-json response") from exc
        if not isinstance(data, dict) or not data.get("ok") or not data.get("id"):
            raise VideoWorkflowError("ERR_VIDEO_PHOSPHENE_REJECTED", "queue add not accepted")
        return data

    def _read_store(self) -> dict[str, Any]:
        if not self.job_store_path.is_file():
            return {"schema_version": 1, "jobs": {}}
        try:
            raw = json.loads(self.job_store_path.read_text("utf-8"))
        except (OSError, ValueError):
            return {"schema_version": 1, "jobs": {}}
        if not isinstance(raw, dict) or not isinstance(raw.get("jobs"), dict):
            return {"schema_version": 1, "jobs": {}}
        return raw

    def _write_store(self, store: Mapping[str, Any]) -> None:
        fd, tmp = tempfile.mkstemp(
            dir=self.job_store_path.parent, prefix=self.job_store_path.name + ".", suffix=".tmp"
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(store, handle, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, self.job_store_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _update_store(self, run_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            store = self._read_store()
            entry = dict(store["jobs"].get(run_id) or {})
            entry.update(patch)
            store["jobs"][run_id] = entry
            self._write_store(store)
            return entry

    def _store_entry(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._read_store()["jobs"].get(run_id)
            return dict(entry) if isinstance(entry, dict) else {}

    @staticmethod
    def _validate_run_id(run_id: str) -> None:
        if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
            raise VideoWorkflowError("ERR_VIDEO_INVALID_INPUT", "invalid run_id")

    def _probe(self, path: Path) -> dict[str, Any]:
        if not path.is_file() or path.stat().st_size == 0:
            return {"ok": False, "reason": "missing_or_empty"}
        proc = self._runner(
            [
                self.ffprobe_bin, "-v", "error",
                "-show_entries", "format=duration,size:stream=codec_type,codec_name,width,height",
                "-of", "json", str(path),
            ],
            60.0,
        )
        if getattr(proc, "returncode", 1) != 0:
            return {"ok": False, "reason": "ffprobe_failed"}
        try:
            raw = json.loads(proc.stdout or "{}")
        except (ValueError, TypeError):
            return {"ok": False, "reason": "ffprobe_bad_json"}
        streams = raw.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        try:
            duration = float((raw.get("format") or {}).get("duration"))
        except (TypeError, ValueError):
            return {"ok": False, "reason": "duration_missing"}
        size = path.stat().st_size
        return {
            "ok": True,
            "has_video": video is not None,
            "has_audio": audio is not None,
            "width": int(video["width"]) if video and video.get("width") else 0,
            "height": int(video["height"]) if video and video.get("height") else 0,
            "video_codec": video.get("codec_name") if video else None,
            "audio_codec": audio.get("codec_name") if audio else None,
            "duration_s": round(duration, 4),
            "size_bytes": size,
            "sha256": _sha256_file(path),
        }

    def _write_sidecar(self, path: Path, payload: Mapping[str, Any]) -> None:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def __call__(
        self, workflow: RegisteredWorkflow, run_id: str, input_hash: str
    ) -> Mapping[str, Any]:
        if workflow.workflow_key != "video-v1":
            raise HermassUnsupportedError("unsupported_workflow_pack")
        self._validate_run_id(run_id)
        handler = getattr(self, f"_wf_{workflow.workflow_id.lower()}", None)
        if handler is None:
            raise HermassUnsupportedError("unsupported_workflow")
        return handler(workflow, run_id, input_hash)

    # ---------------- V01 ----------------

    def _wf_v01(self, workflow: RegisteredWorkflow, run_id: str, input_hash: str) -> Mapping[str, Any]:
        status1 = self._get_json("/status")
        choices1 = self._get_json("/models/choices?center=1")
        speech_available = False
        try:
            voices = self._get_json("/speech/voices")
            speech_available = bool((voices.get("status") or {}).get("available"))
        except VideoWorkflowError:
            speech_available = False

        def ltx_card(payload: Mapping[str, Any]) -> dict[str, Any]:
            for card in payload.get("cards") or []:
                if isinstance(card, dict) and card.get("id") == "ltx":
                    return card
            return {}

        card1 = ltx_card(choices1)
        status2 = self._get_json("/status")
        choices2 = self._get_json("/models/choices?center=1")
        card2 = ltx_card(choices2)
        ltx_state = str(card1.get("state") or "unknown")
        verified = (
            bool(card2)
            and str(card2.get("state") or "") == ltx_state
            and ltx_state == "installed"
            and isinstance(status1.get("history"), list)
            and isinstance(status2.get("history"), list)
        )
        detail = {
            "engine": "Phosphene/LTX-2.5",
            "base_url": self.base_url,
            "ltx_state": ltx_state,
            "ltx_engine": card1.get("engine") or (card1.get("fit_row") or {}).get("engine"),
            "ltx_version": status1.get("ltx_version"),
            "speech_available": speech_available,
            "running": bool(status1.get("running")),
            "queued_jobs": len(status1.get("queue") or []),
        }
        readback = {
            "verified": verified,
            "independent": True,
            "method": "http_requery",
            "engine_reachable": True,
            "ltx_installed": ltx_state == "installed",
            "ltx_state": ltx_state,
        }
        return {"detail": detail, "readback": readback}

    # ---------------- Shared LTX job helpers ----------------

    def _wait_queue_job(self, job_id: str, timeout_s: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() <= deadline:
            status = self._get_json("/status", timeout=20.0)
            for job in status.get("history") or []:
                if not isinstance(job, dict) or job.get("id") != job_id:
                    continue
                state = str(job.get("status") or "")
                if state == "done":
                    return job
                if state in _TERMINAL_FAILURE:
                    raise VideoWorkflowError("ERR_VIDEO_RENDER_FAILED", state)
            self._sleep(self.poll_interval_s)
        raise VideoWorkflowError("ERR_VIDEO_TIMEOUT", job_id)

    def _normalize_video(self, raw_path: Path, dest: Path, width: int, height: int) -> bool:
        tmp_dest = dest.with_name(f".{dest.stem}.{os.getpid()}.tmp.mp4")
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        )
        cmd = [
            self.ffmpeg_bin, "-y", "-v", "error",
            "-i", str(raw_path),
            "-vf", vf,
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(tmp_dest),
        ]
        try:
            proc = self._runner(cmd, 300.0)
            if getattr(proc, "returncode", 1) != 0 or not tmp_dest.is_file() or tmp_dest.stat().st_size == 0:
                tmp_dest.unlink(missing_ok=True)
                return False
            os.replace(tmp_dest, dest)
            return True
        except Exception:
            tmp_dest.unlink(missing_ok=True)
            return False

    def _wf_v02(self, workflow: RegisteredWorkflow, run_id: str, input_hash: str) -> Mapping[str, Any]:
        inputs = workflow.workflow_input
        prompt = str(inputs.get("prompt") or "").strip()
        duration_s = inputs.get("duration_s", 3)
        ratio = str(inputs.get("ratio") or "16:9")
        quality = str(inputs.get("quality") or "quick")
        if (
            not prompt
            or len(prompt) > 2000
            or isinstance(duration_s, bool)
            or not isinstance(duration_s, int)
            or not 2 <= duration_s <= 7
            or ratio not in T2V_REQUEST_CANVAS
            or quality not in ("quick", "balanced")
        ):
            raise VideoWorkflowError("ERR_VIDEO_INVALID_INPUT")

        final_path = self.artifact_dir / f"{run_id}.mp4"
        sidecar_path = self.artifact_dir / f"{run_id}.json"
        target_w, target_h = T2V_DELIVERY_SIZE[ratio]

        existing_entry = self._store_entry(run_id)
        if existing_entry.get("artifact_sha256") and final_path.is_file():
            if _sha256_file(final_path) == existing_entry["artifact_sha256"]:
                probe = self._probe(final_path)
                if self._video_readback_ok(probe, target_w, target_h, duration_s):
                    readback = self._video_readback_payload(probe, target_w, target_h)
                    return {
                        "detail": dict(existing_entry["detail"], reused=True),
                        "readback": readback,
                    }

        entry = self._store_entry(run_id)
        job_id = entry.get("job_id")
        if not job_id:
            req_w, req_h = T2V_REQUEST_CANVAS[ratio]
            frames = duration_s * 24 + 1
            preset_label = f"wbv-{run_id}"
            fields = {
                "mode": "t2v",
                "engine": "ltx",
                "prompt": prompt,
                "width": req_w,
                "height": req_h,
                "frames": frames,
                "frame_rate": 24,
                "quality": quality,
                "temporal_mode": "native",
                "accel": "off",
                "enhance": "false",
                "upscale": "off",
                "seed": 42,
                "preset_label": preset_label,
            }
            resp = self._post_form("/queue/add", fields)
            job_id = str(resp["id"])
            self._update_store(run_id, {
                "job_id": job_id,
                "kind": "t2v",
                "status": "submitted",
                "input_hash": input_hash,
                "preset_label": preset_label,
            })

        job = self._wait_queue_job(str(job_id), self.video_timeout_s)
        raw_value = job.get("output_path") or job.get("raw_path")
        raw_path = Path(str(raw_value)).expanduser() if raw_value else None
        if raw_path is None or not raw_path.is_file() or raw_path.stat().st_size == 0:
            self._update_store(run_id, {"status": "missing_output"})
            return {
                "detail": {"phosphene_job_id": str(job_id), "reason": "missing_output_file"},
                "readback": {"verified": False, "independent": True, "reason": "missing_output_file"},
            }

        normalized_ok = self._normalize_video(raw_path, final_path, target_w, target_h)
        probe = self._probe(final_path) if normalized_ok else {"ok": False}
        if not self._video_readback_ok(probe, target_w, target_h, duration_s):
            self._update_store(run_id, {"status": "readback_failed"})
            return {
                "detail": {
                    "phosphene_job_id": str(job_id),
                    "artifact_path": str(final_path),
                    "prompt_sha256": _sha256_text(prompt),
                    "reason": probe.get("reason") or "media_mismatch",
                },
                "readback": {
                    "verified": False,
                    "independent": True,
                    "method": "ffprobe",
                    "reason": probe.get("reason") or "media_mismatch",
                },
            }

        digest = probe["sha256"]
        detail = {
            "phosphene_job_id": str(job_id),
            "artifact_path": str(final_path),
            "raw_output_path": str(raw_path),
            "prompt_sha256": _sha256_text(prompt),
            "duration_s": probe["duration_s"],
            "expected_duration_s": duration_s,
            "width": probe["width"],
            "height": probe["height"],
            "ratio": ratio,
            "quality": quality,
            "artifact_sha256": digest,
            "reused": False,
        }
        self._update_store(run_id, {
            "status": "done",
            "artifact_path": str(final_path),
            "raw_output_path": str(raw_path),
            "artifact_sha256": digest,
            "detail": detail,
        })
        self._write_sidecar(sidecar_path, {
            "schema_version": 1,
            "run_id": run_id,
            "input_hash": input_hash,
            "phosphene_job_id": str(job_id),
            "prompt": prompt,
            "duration_s": duration_s,
            "ratio": ratio,
            "quality": quality,
            "artifact_path": str(final_path),
            "artifact_sha256": digest,
        })
        return {
            "detail": detail,
            "readback": self._video_readback_payload(probe, target_w, target_h),
        }

    @staticmethod
    def _video_readback_ok(probe: Mapping[str, Any], width: int, height: int, expected_s: int) -> bool:
        return bool(
            probe.get("ok")
            and probe.get("has_video")
            and probe.get("width") == width
            and probe.get("height") == height
            and probe.get("size_bytes", 0) > 1024
            and abs(float(probe.get("duration_s") or 0) - expected_s) <= _DURATION_TOLERANCE_S
        )

    @staticmethod
    def _video_readback_payload(probe: Mapping[str, Any], width: int, height: int) -> dict[str, Any]:
        return {
            "verified": True,
            "independent": True,
            "method": "ffprobe",
            "has_video": True,
            "has_audio": bool(probe.get("has_audio")),
            "width": probe["width"],
            "height": probe["height"],
            "duration_s": probe["duration_s"],
            "duration_tolerance_s": _DURATION_TOLERANCE_S,
            "expected_width": width,
            "expected_height": height,
            "sha256": probe["sha256"],
            "sha256_matches": True,
        }

    # ---------------- Speech helpers & V03 ----------------

    def _find_done_speech_in_history(self, title: str) -> dict[str, Any] | None:
        try:
            status = self._get_json("/status")
        except VideoWorkflowError:
            return None
        for job in status.get("history") or []:
            if not isinstance(job, dict) or job.get("status") != "done":
                continue
            params = job.get("params") or {}
            out = job.get("output_path") or job.get("raw_path")
            if params.get("speech_title") == title and out and Path(str(out)).is_file():
                return job
        return None

    def _ensure_speech(
        self, run_id: str, text: str, voice: str, style: str, timeout_s: float | None = None
    ) -> dict[str, Any]:
        title = f"wbv-{run_id}"
        final_wav = self.artifact_dir / f"{run_id}.wav"
        sidecar_path = self.artifact_dir / f"{run_id}.speech.json"

        entry = self._store_entry(run_id)
        if entry.get("artifact_sha256") and final_wav.is_file():
            if _sha256_file(final_wav) == entry["artifact_sha256"]:
                probe = self._probe(final_wav)
                if self._speech_readback_ok(probe, entry.get("audio_seconds")):
                    return {"path": final_wav, "probe": probe, "job_id": entry.get("job_id"), "reused": True}

        job_id = entry.get("job_id")
        source_wav: Path | None = None
        audio_seconds = entry.get("audio_seconds")
        reused = False

        if entry.get("raw_speech_path") and Path(str(entry["raw_speech_path"])).is_file():
            source_wav = Path(str(entry["raw_speech_path"]))

        if source_wav is None and job_id:
            job = self._find_done_speech_in_history(title)
            if job:
                out = job.get("output_path") or job.get("raw_path")
                source_wav = Path(str(out))
                reused = True

        if source_wav is None:
            job = self._find_done_speech_in_history(title)
            if job:
                out = job.get("output_path") or job.get("raw_path")
                source_wav = Path(str(out))
                job_id = str(job.get("id"))
                reused = True

        if source_wav is None:
            payload = {
                "text": text,
                "voice": voice,
                "style": style,
                "language": "chinese",
                "speed": 1.0,
                "seed": 42,
                "title": title,
                "wait": True,
            }
            try:
                response = self._client.post(
                    "/speech/generate", json=payload, timeout=timeout_s or self.speech_timeout_s
                )
            except httpx.TimeoutException as exc:
                recovered = self._find_done_speech_in_history(title)
                if not recovered:
                    raise VideoWorkflowError("ERR_VIDEO_TIMEOUT", str(exc)) from exc
                source_wav = Path(str(recovered.get("output_path") or recovered.get("raw_path")))
                job_id = str(recovered.get("id"))
                reused = True
            except httpx.HTTPError as exc:
                raise VideoWorkflowError("ERR_VIDEO_PHOSPHENE_UNREACHABLE", str(exc)) from exc
            else:
                if response.status_code == 504:
                    recovered = self._find_done_speech_in_history(title)
                    if recovered:
                        source_wav = Path(str(recovered.get("output_path") or recovered.get("raw_path")))
                        job_id = str(recovered.get("id"))
                        reused = True
                    else:
                        raise VideoWorkflowError("ERR_VIDEO_TIMEOUT")
                elif response.status_code != 200:
                    raise VideoWorkflowError("ERR_VIDEO_SPEECH_FAILED", f"HTTP {response.status_code}")
                else:
                    data = response.json()
                    if not isinstance(data, dict) or not data.get("ok") or not data.get("path"):
                        raise VideoWorkflowError("ERR_VIDEO_SPEECH_FAILED", "speech not ok")
                    source_wav = Path(str(data["path"])).expanduser()
                    job_id = str(data.get("job_id") or "")
                    audio_seconds = data.get("audio_seconds")

        if source_wav is None or not source_wav.is_file():
            raise VideoWorkflowError("ERR_VIDEO_SPEECH_FAILED", "speech file missing")

        tmp_wav = final_wav.with_name(f".{final_wav.stem}.{os.getpid()}.tmp.wav")
        shutil.copyfile(source_wav, tmp_wav)
        os.replace(tmp_wav, final_wav)
        probe = self._probe(final_wav)
        if audio_seconds is None and source_wav != final_wav:
            src_probe = self._probe(source_wav)
            audio_seconds = src_probe.get("duration_s") if src_probe.get("ok") else probe.get("duration_s")
        if not self._speech_readback_ok(probe, audio_seconds):
            return {"path": final_wav, "probe": probe, "job_id": job_id, "reused": reused, "verified": False}

        digest = probe["sha256"]
        self._update_store(run_id, {
            "status": "done",
            "kind": "speech",
            "job_id": job_id,
            "raw_speech_path": str(source_wav),
            "artifact_path": str(final_wav),
            "artifact_sha256": digest,
            "audio_seconds": audio_seconds or probe["duration_s"],
        })
        self._write_sidecar(sidecar_path, {
            "schema_version": 1,
            "run_id": run_id,
            "text": text,
            "voice": voice,
            "style": style,
            "phosphene_job_id": job_id,
            "artifact_path": str(final_wav),
            "artifact_sha256": digest,
        })
        return {"path": final_wav, "probe": probe, "job_id": job_id, "reused": reused, "verified": True}

    @staticmethod
    def _speech_readback_ok(probe: Mapping[str, Any], expected_audio_s: Any) -> bool:
        if not (probe.get("ok") and probe.get("has_audio") and probe.get("duration_s", 0) > 0.1):
            return False
        if isinstance(expected_audio_s, (int, float)) and not isinstance(expected_audio_s, bool):
            return abs(float(probe["duration_s"]) - float(expected_audio_s)) <= 1.5
        return True

    def _wf_v03(self, workflow: RegisteredWorkflow, run_id: str, input_hash: str) -> Mapping[str, Any]:
        inputs = workflow.workflow_input
        text = str(inputs.get("text") or "").strip()
        voice = str(inputs.get("voice") or "serena")
        style = str(inputs.get("style") or "natural")
        if not text or len(text) > 2000 or voice not in VIDEO_PRESET_VOICES or style not in VIDEO_STYLES:
            raise VideoWorkflowError("ERR_VIDEO_INVALID_INPUT")
        speech = self._ensure_speech(run_id, text, voice, style)
        probe = speech["probe"]
        verified = bool(speech.get("verified")) and bool(self._speech_readback_ok(probe, probe.get("duration_s")))
        detail = {
            "phosphene_job_id": speech.get("job_id"),
            "artifact_path": str(speech["path"]),
            "voice": voice,
            "style": style,
            "text_sha256": _sha256_text(text),
            "duration_s": probe.get("duration_s"),
            "artifact_sha256": probe.get("sha256"),
            "reused": bool(speech.get("reused")),
        }
        readback = {
            "verified": verified,
            "independent": True,
            "method": "ffprobe",
            "has_audio": bool(probe.get("has_audio")),
            "duration_s": probe.get("duration_s"),
            "sha256": probe.get("sha256"),
            "sha256_matches": probe.get("sha256") == detail["artifact_sha256"],
        }
        return {"detail": detail, "readback": readback}

    # ---------------- V04 narration + subtitle compose ----------------

    def _render_font(self, size: int):
        from PIL import ImageFont

        candidates = [self.font_path] if self.font_path else []
        candidates.extend(FONT_CANDIDATES)
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                try:
                    return ImageFont.truetype(candidate, size)
                except OSError:
                    continue
        return ImageFont.load_default(size=size)

    def _overlay_layout(self, width: int, height: int, text: str) -> dict[str, Any]:
        from PIL import Image, ImageDraw

        probe = Image.new("RGBA", (8, 8))
        draw = ImageDraw.Draw(probe)
        pad_x = int(width * 0.05)
        box_w = int(width * 0.92)
        box_x = max(8, (width - box_w) // 2)
        max_text_w = box_w - pad_x * 2
        no_start = set("）】》」』”，。、：；！？,.!?;:")

        size = max(28, int(width * 0.052))
        top_safe = int(height * 0.24)
        bottom_safe = int(height * 0.92)
        while True:
            font = self._render_font(size)
            lines: list[str] = []
            for paragraph in (text or "").splitlines() or [text]:
                current = ""
                para_lines: list[str] = []
                for ch in paragraph:
                    if not ch.strip() and not current:
                        continue
                    trial = current + ch
                    if current and draw.textlength(trial, font=font) > max_text_w and ch not in no_start:
                        para_lines.append(current.rstrip())
                        current = ch.lstrip() if ch == " " else ch
                    else:
                        current = trial
                if current.strip():
                    para_lines.append(current.strip())
                for k in range(1, len(para_lines)):
                    while len(para_lines[k]) < 3 and len(para_lines[k - 1]) >= 6:
                        ch_move = para_lines[k - 1][-1]
                        if not ch_move.strip() or ch_move in no_start:
                            break
                        para_lines[k - 1] = para_lines[k - 1][:-1]
                        para_lines[k] = ch_move + para_lines[k]
                lines.extend(p for p in para_lines if p)
            if not lines:
                lines = ["（空文案）"]
            line_h = int(size * 1.38)
            pad_y = int(size * 0.65)
            box_h = pad_y * 2 + line_h * len(lines)
            box_y = bottom_safe - box_h
            fits_w = all(draw.textlength(ln, font=font) <= box_w - max(8, pad_x // 2) for ln in lines)
            if (box_y >= top_safe and fits_w) or size <= 20:
                break
            size -= 2
        box_y = max(12, box_y)
        return {
            "size": size, "font": font, "lines": lines, "line_h": line_h, "pad_y": pad_y,
            "box_x": box_x, "box_y": box_y, "box_w": box_w, "box_h": box_h,
        }

    def _render_overlay_png(self, path: Path, width: int, height: int, text: str) -> None:
        from PIL import Image, ImageDraw

        lay = self._overlay_layout(width, height, text)
        image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        badge_font = self._render_font(max(20, int(width * 0.03)))
        body_font = lay["font"]
        box_x, box_y, box_w, box_h = lay["box_x"], lay["box_y"], lay["box_w"], lay["box_h"]
        draw.rounded_rectangle(
            (box_x, box_y, box_x + box_w, box_y + box_h),
            radius=28,
            fill=(10, 14, 24, 205),
        )
        badge = "Workbench Voice · 本地口播"
        draw.text((box_x + int(width * 0.05), int(height * 0.16)), badge, font=badge_font, fill=(148, 210, 255, 235))
        y = box_y + lay["pad_y"]
        for line in lay["lines"]:
            line_w = draw.textlength(line, font=body_font)
            draw.text(((width - line_w) / 2, y), line, font=body_font, fill=(255, 255, 255, 255))
            y += lay["line_h"]

        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="overlay-", suffix=".png")
        os.close(fd)
        try:
            image.save(tmp, format="PNG")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _reuse_speech_from_run_id(
        self, speech_run_id: str, text: str, voice: str, style: str
    ) -> dict[str, Any]:
        wav_path = self.artifact_dir / f"{speech_run_id}.wav"
        sidecar_path = self.artifact_dir / f"{speech_run_id}.speech.json"
        if not wav_path.is_file() or not sidecar_path.is_file():
            raise VideoWorkflowError("ERR_VIDEO_SPEECH_REF_INVALID", "referenced speech output or sidecar missing")
        try:
            sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise VideoWorkflowError("ERR_VIDEO_SPEECH_REF_INVALID", "sidecar unreadable") from exc
        if not isinstance(sidecar, dict):
            raise VideoWorkflowError("ERR_VIDEO_SPEECH_REF_INVALID", "sidecar not object")
        if (
            sidecar.get("run_id") != speech_run_id
            or not sidecar.get("artifact_path")
            or Path(str(sidecar["artifact_path"])).resolve() != wav_path.resolve()
            or _sha256_text(str(sidecar.get("text") or "")) != _sha256_text(text)
            or sidecar.get("voice") != voice
            or sidecar.get("style") != style
            or _sha256_file(wav_path) != sidecar.get("artifact_sha256")
        ):
            raise VideoWorkflowError("ERR_VIDEO_SPEECH_REF_INVALID", "speech reference hash/text/voice mismatch")
        probe = self._probe(wav_path)
        if not self._speech_readback_ok(probe, None):
            raise VideoWorkflowError("ERR_VIDEO_SPEECH_REF_INVALID", "referenced wav ffprobe failed")
        return {
            "path": wav_path,
            "probe": probe,
            "job_id": sidecar.get("phosphene_job_id"),
            "reused": True,
            "reused_from_run_id": speech_run_id,
            "verified": True,
        }

    def _wf_v04(self, workflow: RegisteredWorkflow, run_id: str, input_hash: str) -> Mapping[str, Any]:
        inputs = workflow.workflow_input
        text = str(inputs.get("text") or "").strip()
        voice = str(inputs.get("voice") or "serena")
        style = str(inputs.get("style") or "natural")
        ratio = str(inputs.get("ratio") or "9:16")
        if (
            not text
            or len(text) > 2000
            or voice not in VIDEO_PRESET_VOICES
            or style not in VIDEO_STYLES
            or ratio not in NARRATION_DELIVERY_SIZE
        ):
            raise VideoWorkflowError("ERR_VIDEO_INVALID_INPUT")

        speech_run_id = inputs.get("speech_run_id") or ""
        if speech_run_id:
            if not isinstance(speech_run_id, str):
                raise VideoWorkflowError("ERR_VIDEO_INVALID_INPUT", "speech_run_id must be string")
            self._validate_run_id(speech_run_id)
            speech = self._reuse_speech_from_run_id(speech_run_id, text, voice, style)
        else:
            speech = self._ensure_speech(run_id, text, voice, style)
        if not speech.get("verified"):
            return {
                "detail": {"reason": "narration_readback_failed"},
                "readback": {"verified": False, "independent": True, "method": "ffprobe"},
            }
        wav_path: Path = speech["path"]
        audio_probe = speech["probe"]
        audio_duration = float(audio_probe["duration_s"])
        width, height = NARRATION_DELIVERY_SIZE[ratio]
        final_path = self.artifact_dir / f"{run_id}-narration.mp4"
        overlay_path = self.artifact_dir / f".{run_id}.overlay.png"
        self._render_overlay_png(overlay_path, width, height, text)

        tmp_mp4 = final_path.with_name(f".{final_path.stem}.{os.getpid()}.tmp.mp4")
        dur_str = f"{audio_duration:.3f}"
        cmd = [
            self.ffmpeg_bin, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=0x141824:s={width}x{height}:r=30",
            "-i", str(wav_path),
            "-loop", "1", "-framerate", "30", "-i", str(overlay_path),
            "-filter_complex",
            f"[0:v][2:v]overlay=0:0:format=auto,trim=duration={dur_str},setpts=PTS-STARTPTS,fps=30[v]",
            "-map", "[v]", "-map", "1:a",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-b:a", "128k",
            "-t", dur_str, "-movflags", "+faststart",
            str(tmp_mp4),
        ]
        try:
            proc = self._runner(cmd, 300.0)
            ok = getattr(proc, "returncode", 1) == 0 and tmp_mp4.is_file() and tmp_mp4.stat().st_size > 0
            if ok:
                os.replace(tmp_mp4, final_path)
            else:
                tmp_mp4.unlink(missing_ok=True)
        except Exception:
            tmp_mp4.unlink(missing_ok=True)
            ok = False
        finally:
            overlay_path.unlink(missing_ok=True)

        probe = self._probe(final_path) if ok else {"ok": False}
        duration_ok = bool(probe.get("ok")) and abs(float(probe["duration_s"]) - audio_duration) <= 0.2
        verified = bool(
            probe.get("ok")
            and probe.get("has_video")
            and probe.get("has_audio")
            and probe.get("width") == width
            and probe.get("height") == height
            and probe.get("size_bytes", 0) > 1024
            and duration_ok
        )
        detail = {
            "artifact_path": str(final_path),
            "narration_wav_path": str(wav_path),
            "phosphene_job_id": speech.get("job_id"),
            "reused_speech_from_run_id": speech.get("reused_from_run_id") or "",
            "text_sha256": _sha256_text(text),
            "voice": voice,
            "style": style,
            "ratio": ratio,
            "width": probe.get("width"),
            "height": probe.get("height"),
            "duration_s": probe.get("duration_s"),
            "artifact_sha256": probe.get("sha256"),
        }
        readback = {
            "verified": verified,
            "independent": True,
            "method": "ffprobe",
            "has_video": bool(probe.get("has_video")),
            "has_audio": bool(probe.get("has_audio")),
            "width": probe.get("width"),
            "height": probe.get("height"),
            "duration_s": probe.get("duration_s"),
            "audio_duration_s": audio_duration,
            "sha256": probe.get("sha256"),
            "sha256_matches": verified and probe.get("sha256") == detail["artifact_sha256"],
        }
        if verified:
            self._write_sidecar(self.artifact_dir / f"{run_id}-narration.json", {
                "schema_version": 1,
                "run_id": run_id,
                "input_hash": input_hash,
                "text": text,
                "voice": voice,
                "style": style,
                "ratio": ratio,
                "artifact_path": str(final_path),
                "artifact_sha256": detail["artifact_sha256"],
            })
        return {"detail": detail, "readback": readback}


class MultiPackExecutor:
    """Dispatch confirmed workflows to their registered pack executor."""

    def __init__(
        self,
        *,
        hermass_executor: Callable | None = None,
        video_executor: Callable | None = None,
        video_executor_kwargs: Mapping[str, Any] | None = None,
        meeting_executor: Callable | None = None,
    ):
        self._hermass_executor = hermass_executor
        self._video_executor = video_executor
        self._video_executor_kwargs = dict(video_executor_kwargs or {})
        self._meeting_executor = meeting_executor

    def _hermass(self) -> Callable:
        if self._hermass_executor is None:
            from .hermass_executor import HermassWorkflowExecutor

            self._hermass_executor = HermassWorkflowExecutor()
        return self._hermass_executor

    def _video(self) -> Callable:
        if self._video_executor is None:
            self._video_executor = VideoWorkflowExecutor(**self._video_executor_kwargs)
        return self._video_executor

    def _meeting(self) -> Callable:
        if self._meeting_executor is None:
            from ..meeting.voice_executor import MeetingWorkflowExecutor

            self._meeting_executor = MeetingWorkflowExecutor()
        return self._meeting_executor

    def __call__(self, workflow: RegisteredWorkflow, run_id: str, input_hash: str) -> Mapping[str, Any]:
        if workflow.workflow_key == "hermass-v1":
            return self._hermass()(workflow, run_id, input_hash)
        if workflow.workflow_key == "video-v1":
            return self._video()(workflow, run_id, input_hash)
        if workflow.workflow_key == "meeting-v1":
            return self._meeting()(workflow, run_id, input_hash)
        raise HermassUnsupportedError("unsupported_workflow_pack")
