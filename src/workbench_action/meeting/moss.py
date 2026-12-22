"""Local MOSS-Transcribe-Diarize server client and lifecycle management.

Uses Voxt's bundled native MLX server binary by default (configurable via env or
args). Only binds loopback 127.0.0.1; only terminates server processes started by
this instance. Audio is pre-validated as 16 kHz mono WAV before sending.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import tempfile
import time
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

import httpx

DEFAULT_MOSS_BIN = "/Applications/Voxt.app/Contents/Resources/omni/bin/moss_transcribe_diarize_server"
SEGMENT_RE = re.compile(
    r"\[(\d+(?:[.,]\d+)?)\]\s*\[(S\d+)\]\s*([\s\S]*?)\s*\[(\d+(?:[.,]\d+)?)\]"
)


class MeetingTranscribeError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class Segment:
    idx: int
    start_s: float
    end_s: float
    speaker_label: str
    text: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_moss_segments(text: str, duration_s: float) -> list[Segment]:
    out: list[Segment] = []
    for m in SEGMENT_RE.finditer(text or ""):
        start = float(m.group(1).replace(",", "."))
        end = float(m.group(4).replace(",", "."))
        body = m.group(3).strip()
        if end < start or not body:
            continue
        out.append(Segment(len(out), round(start, 4), round(end, 4), m.group(2), body))
    return out


def parse_moss_response(payload: Mapping[str, Any], duration_s: float) -> dict[str, Any]:
    raw_list = payload.get("segments")
    if isinstance(raw_list, list) and raw_list:
        segs: list[Segment] = []
        for item in raw_list:
            if not isinstance(item, Mapping):
                continue
            try:
                start = float(item.get("start", item.get("start_s", 0.0)))
                end = float(item.get("end", item.get("end_s", start)))
            except (TypeError, ValueError):
                continue
            body = str(item.get("text") or "").strip()
            if end < start or not body:
                continue
            speaker = str(item.get("speaker") or item.get("speaker_label") or "S01").strip() or "S01"
            segs.append(Segment(len(segs), round(start, 4), round(end, 4), speaker, body))
        if segs:
            cleaned = [
                Segment(
                    s.idx, s.start_s, s.end_s, s.speaker_label,
                    re.sub(r"\[(?:\d+(?:[.,]\d+)?|S\d+)\]", "", s.text).strip(),
                )
                for s in segs
            ]
            cleaned = [s for s in cleaned if s.text]
            cleaned = [Segment(i, s.start_s, s.end_s, s.speaker_label, s.text) for i, s in enumerate(cleaned)]
            raw_text = str(payload.get("text") or " ".join(s.text for s in cleaned))
            return {"segments": cleaned, "labeled": True, "raw_text": raw_text}

    text = str(payload.get("text") or "")
    segs = parse_moss_segments(text, duration_s)
    if segs:
        return {"segments": segs, "labeled": True, "raw_text": text}
    stripped = text.strip()
    if stripped:
        return {
            "segments": [Segment(0, 0.0, round(float(duration_s), 4), "S01", stripped)],
            "labeled": False,
            "raw_text": text,
        }
    return {"segments": [], "labeled": False, "raw_text": text}


def _is_loopback(url: str) -> bool:
    host = urlparse(url).hostname
    return host in {"127.0.0.1", "localhost", "::1"}


class MossDiarizer:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        server_bin: str | None = None,
        model_dir: Path | str | None = None,
        model_name: str = "moss-transcribe-diarize",
        startup_timeout_s: float = 180.0,
        http_client: httpx.Client | None = None,
    ):
        self.server_bin = server_bin or os.environ.get("AISI_MOSS_SERVER_BIN") or DEFAULT_MOSS_BIN
        self.model_dir = Path(
            model_dir
            or os.environ.get("AISI_MOSS_MODEL_DIR")
            or (Path.home() / ".local/share/aisi-meetings/models/moss-native-pinned")
        ).expanduser()
        self.model_name = model_name
        self.startup_timeout_s = float(startup_timeout_s)
        self._proc: subprocess.Popen | None = None
        self._external = base_url is not None
        self.base_url = base_url.rstrip("/") if base_url else None
        self._http = http_client
        self._own_http: httpx.Client | None = None

    def _client(self) -> httpx.Client:
        if self._http is not None:
            return self._http
        if self._own_http is None:
            self._own_http = httpx.Client(timeout=30.0)
        return self._own_http

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def ensure_started(self) -> None:
        if self.base_url is not None:
            if not _is_loopback(self.base_url):
                raise MeetingTranscribeError("ERR_MOSS_NON_LOOPBACK", self.base_url)
            return
        if self._proc is not None and self._proc.poll() is None:
            return
        if not Path(self.server_bin).is_file():
            raise MeetingTranscribeError("ERR_MOSS_BIN_MISSING", self.server_bin)
        if not (self.model_dir / "model.safetensors").is_file() and not list(self.model_dir.glob("*.safetensors")):
            raise MeetingTranscribeError("ERR_MOSS_MODEL_MISSING", str(self.model_dir))

        port = self._free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        log_dir = self.model_dir.parent.parent / "logs"
        log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, log_path = tempfile.mkstemp(dir=log_dir, prefix="moss-server-", suffix=".log")
        os.fchmod(fd, 0o600)
        log_handle = os.fdopen(fd, "w")
        cmd = [
            self.server_bin,
            "--model-path", str(self.model_dir),
            "--model-kind", "moss_transcribe_diarize",
            "--model-name", self.model_name,
            "--host", "127.0.0.1",
            "--port", str(port),
            "--startup-timeout-s", str(int(self.startup_timeout_s)),
        ]
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=log_handle, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True,
            )
        except OSError as exc:
            log_handle.close()
            raise MeetingTranscribeError("ERR_MOSS_START_FAILED", str(exc)) from exc
        finally:
            try:
                log_handle.close()
            except OSError:
                pass

        deadline = time.monotonic() + self.startup_timeout_s
        last_err = ""
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise MeetingTranscribeError("ERR_MOSS_START_FAILED", f"exit code {self._proc.returncode}; log {log_path}")
            try:
                r = self._client().get(f"{self.base_url}/health", timeout=3.0)
                if r.status_code == 200:
                    return
                last_err = f"health HTTP {r.status_code}"
            except httpx.HTTPError as exc:
                last_err = type(exc).__name__
            time.sleep(0.5)
        self.close()
        raise MeetingTranscribeError("ERR_MOSS_START_TIMEOUT", last_err)

    def transcribe_wav(
        self,
        wav_path: Path | str,
        *,
        timeout_s: float = 600.0,
        prompt: str | None = None,
        max_new_tokens: int | None = None,
    ) -> dict[str, Any]:
        p = Path(wav_path)
        if not p.is_file():
            raise MeetingTranscribeError("ERR_AUDIO_MISSING", str(p))
        try:
            with wave.open(str(p), "rb") as w:
                rate, channels, width, frames = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        except (wave.Error, EOFError, OSError) as exc:
            raise MeetingTranscribeError("ERR_AUDIO_INVALID", str(exc)) from exc
        if rate != 16000 or channels != 1 or width not in (2, 4):
            raise MeetingTranscribeError("ERR_AUDIO_NOT_16K_MONO")
        duration_s = frames / rate if rate else 0.0

        self.ensure_started()
        url = f"{self.base_url}/v1/audio/transcriptions"
        fields = {
            "model": self.model_name,
            "stream": "true",
            "response_format": "json",
            "stop_at_end_of_text": "true",
            "stop_on_token_loop": "true",
            "include_generation_metadata": "true",
        }
        if isinstance(max_new_tokens, int) and max_new_tokens > 0:
            fields["max_new_tokens"] = str(max_new_tokens)
        if isinstance(prompt, str) and prompt.strip():
            fields["prompt"] = prompt.strip()

        started = time.monotonic()
        client = self._client()
        try:
            req = client.build_request(
                "POST",
                url,
                data=fields,
                files={"file": ("audio.wav", p.read_bytes(), "audio/wav")},
            )
            req.extensions["timeout"] = {
                "connect": 10.0, "pool": 30.0, "write": 120.0, "read": float(timeout_s)
            }
            response = client.send(req, stream=True)
        except httpx.HTTPError as exc:
            raise MeetingTranscribeError("ERR_MOSS_UNAVAILABLE", type(exc).__name__) from exc

        if response.status_code != 200:
            response.read()
            status_code = response.status_code
            response.close()
            raise MeetingTranscribeError("ERR_MOSS_HTTP", f"HTTP {status_code}")

        done_ev: dict[str, Any] | None = None
        try:
            for line in response.iter_lines():
                line_s = line.strip()
                if not line_s or line_s.startswith(":"):
                    continue
                if not line_s.startswith("data:"):
                    continue
                payload_str = line_s[len("data:"):].strip()
                if payload_str == "[DONE]":
                    break
                try:
                    ev = json.loads(payload_str)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_type = ev.get("type")
                if ev_type == "error":
                    code = ""
                    if isinstance(ev.get("error"), Mapping):
                        code = str(ev["error"].get("code") or "")
                    raise MeetingTranscribeError("ERR_MOSS_TRANSCRIBE_FAILED", code or "error")
                if ev_type == "transcript.text.done":
                    done_ev = ev
        except httpx.HTTPError as exc:
            raise MeetingTranscribeError("ERR_MOSS_UNAVAILABLE", type(exc).__name__) from exc
        finally:
            response.close()

        if done_ev is None:
            raise MeetingTranscribeError("ERR_MOSS_INCOMPLETE", "no transcript.text.done event")

        metadata = done_ev.get("generation_metadata")
        if not isinstance(metadata, Mapping):
            metadata = {}
        finish = str(metadata.get("finish_reason") or "")
        parsed = parse_moss_response(
            {"text": done_ev.get("text"), "segments": done_ev.get("segments")}, duration_s
        )
        return {
            **parsed,
            "engine": "moss-transcribe-diarize",
            "model": self.model_name,
            "finish_reason": finish,
            "length": finish == "length",
            "language": metadata.get("language"),
            "duration_s": round(duration_s, 4),
            "elapsed_s": round(time.monotonic() - started, 3),
        }

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except OSError:
                    pass
        if self._own_http is not None:
            self._own_http.close()
            self._own_http = None
