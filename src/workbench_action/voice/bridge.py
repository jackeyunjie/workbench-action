"""Authenticated-by-local-permissions Unix socket bridge for voice drafts."""

from __future__ import annotations

import asyncio
import collections
import errno
import json
import math
import os
import re
import socket
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

MAX_REQUEST_BYTES = 65_536
MAX_TRANSCRIPT_CHARS = 16_000
MAX_QUEUE = 8
MAX_LISTEN_TIMEOUT_S = 120.0
_DRAFT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class VoiceBridgeError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def default_runtime_dir() -> Path:
    # macOS sockaddr_un allows 104 bytes including the NUL terminator; the
    # per-user TMPDIR path alone can exceed that limit.
    return Path("/tmp") / f"wba-voice-{os.getuid()}"


def default_socket_path() -> Path:
    override = os.environ.get("WORKBENCH_VOICE_SOCKET")
    if override:
        return Path(override)
    return default_runtime_dir() / "voice.sock"


def ensure_private_dir(path: Path) -> None:
    if path.is_symlink():
        raise VoiceBridgeError("unsafe_runtime_dir")
    try:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = path.lstat()
    except OSError as exc:
        raise VoiceBridgeError("unsafe_runtime_dir", str(exc)) from exc
    if not stat.S_ISDIR(info.st_mode):
        raise VoiceBridgeError("unsafe_runtime_dir")
    if info.st_uid != os.getuid() or info.st_mode & stat.S_ISVTX:
        raise VoiceBridgeError("unsafe_runtime_dir")
    if stat.S_IMODE(info.st_mode) != 0o700:
        path.chmod(0o700)


def normalize_transcript(value: Any) -> str:
    if not isinstance(value, str) or isinstance(value, bool):
        raise VoiceBridgeError("invalid_transcript")
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    if any(ch not in "\n\t" and ord(ch) < 32 for ch in text):
        raise VoiceBridgeError("invalid_transcript")
    text = text.strip()
    if not text or len(text) > MAX_TRANSCRIPT_CHARS:
        raise VoiceBridgeError("invalid_transcript")
    return text


@dataclass(frozen=True)
class _Draft:
    draft_id: str
    text: str
    published_at: float
    bundle_id: str | None = None


class VoiceBroker:
    def __init__(
        self,
        socket_path: Path | None = None,
        *,
        max_age_s: float = 120.0,
        max_queue: int = MAX_QUEUE,
        max_request_bytes: int = MAX_REQUEST_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.socket_path = Path(socket_path or default_socket_path())
        self.max_age_s = float(max_age_s)
        self.max_queue = int(max_queue)
        self.max_request_bytes = int(max_request_bytes)
        self._clock = clock
        self._pending: collections.deque[_Draft] = collections.deque()
        self._seen_ids: collections.deque[str] = collections.deque(maxlen=256)
        self._seen_set: set[str] = set()
        self._condition: asyncio.Condition | None = None
        self._server: asyncio.AbstractServer | None = None
        self.closed = asyncio.Event()

    async def start(self) -> None:
        if self._server is not None:
            return
        if len(str(self.socket_path).encode("utf-8")) >= 100:
            raise VoiceBridgeError("socket_path_too_long")
        ensure_private_dir(self.socket_path.parent)
        await self._clear_stale_socket()
        self._condition = asyncio.Condition()
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
            limit=self.max_request_bytes + 2,
        )
        self.socket_path.chmod(0o600)

    async def _clear_stale_socket(self) -> None:
        path = self.socket_path
        if not path.exists() and not path.is_symlink():
            return
        try:
            info = path.lstat()
        except OSError:
            return
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise VoiceBridgeError("unsafe_socket_path")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.1)
        try:
            probe.connect(str(path))
        except OSError:
            path.unlink(missing_ok=True)
        else:
            raise VoiceBridgeError("bridge_already_running")
        finally:
            probe.close()

    async def wait_closed(self) -> None:
        await self.closed.wait()

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            await server.wait_closed()
        try:
            if self.socket_path.is_socket():
                self.socket_path.unlink(missing_ok=True)
            self.socket_path.parent.rmdir()
        except OSError:
            pass
        self.closed.set()

    def _purge_stale(self, now: float) -> None:
        cutoff = now - self.max_age_s
        while self._pending and self._pending[0].published_at <= cutoff:
            self._pending.popleft()

    def _remember_id(self, draft_id: str) -> None:
        if len(self._seen_ids) == self._seen_ids.maxlen:
            self._seen_set.discard(self._seen_ids[0])
        self._seen_ids.append(draft_id)
        self._seen_set.add(draft_id)

    async def _dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        if not isinstance(op, str):
            raise VoiceBridgeError("invalid_request")
        if op == "status":
            self._purge_stale(self._clock())
            return {
                "service": "workbench-voice",
                "version": 1,
                "pending": len(self._pending),
            }
        if op == "publish":
            raw_text = request.get("text")
            if not isinstance(raw_text, str) or isinstance(raw_text, bool):
                raise VoiceBridgeError("invalid_request")
            text = normalize_transcript(raw_text)
            draft_id = request.get("draft_id")
            if draft_id is not None:
                if not isinstance(draft_id, str) or not _DRAFT_ID.fullmatch(draft_id):
                    raise VoiceBridgeError("invalid_request")
            now = self._clock()
            self._purge_stale(now)
            bundle_id = request.get("bundle_id")
            if bundle_id is not None:
                if not isinstance(bundle_id, str) or not _BUNDLE_ID_RE.fullmatch(bundle_id):
                    raise VoiceBridgeError("invalid_request")
            if draft_id is not None and (draft_id in self._seen_set or any(d.draft_id == draft_id for d in self._pending)):
                raise VoiceBridgeError("duplicate_draft")
            if len(self._pending) >= self.max_queue:
                raise VoiceBridgeError("queue_full")
            chosen = draft_id or uuid.uuid4().hex
            if chosen in self._seen_set or any(d.draft_id == chosen for d in self._pending):
                chosen = uuid.uuid4().hex
            self._pending.append(_Draft(chosen, text, now, bundle_id))
            self._remember_id(chosen)
            if self._condition is not None:
                async with self._condition:
                    self._condition.notify_all()
            return {"draft_id": chosen}
        if op == "listen":
            timeout_s = request.get("timeout_s", 60.0)
            if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s):
                raise VoiceBridgeError("invalid_request")
            if timeout_s < 0 or timeout_s > MAX_LISTEN_TIMEOUT_S:
                raise VoiceBridgeError("invalid_request")
            assert self._condition is not None
            deadline = self._clock() + float(timeout_s)
            async with self._condition:
                while True:
                    now = self._clock()
                    self._purge_stale(now)
                    if self._pending:
                        draft = self._pending.popleft()
                        item: dict[str, Any] = {"draft_id": draft.draft_id, "text": draft.text}
                        if draft.bundle_id is not None:
                            item["bundle_id"] = draft.bundle_id
                        return {"draft": item}
                    remaining = deadline - now
                    if remaining <= 0:
                        return {"draft": None, "reason": "timeout"}
                    try:
                        await asyncio.wait_for(self._condition.wait(), timeout=remaining)
                    except TimeoutError:
                        return {"draft": None, "reason": "timeout"}
        raise VoiceBridgeError("unknown_operation")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                line = await reader.readline()
            except ValueError:
                await self._write(writer, self._error("request_too_large"))
                return
            if not line:
                return
            if len(line) > self.max_request_bytes:
                await self._write(writer, self._error("request_too_large"))
                return
            try:
                request = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                await self._write(writer, self._error("invalid_request"))
                return
            if not isinstance(request, dict):
                await self._write(writer, self._error("invalid_request"))
                return
            try:
                result = await self._dispatch(request)
                response = {"ok": True, **result}
            except VoiceBridgeError as exc:
                response = self._error(exc.code)
            except Exception:
                response = self._error("internal_error")
            await self._write(writer, response)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (BrokenPipeError, ConnectionResetError):
                pass

    @staticmethod
    def _error(code: str) -> dict[str, Any]:
        return {"ok": False, "error": {"code": code, "message": code}}

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, response: dict[str, Any]) -> None:
        writer.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
        await writer.drain()


class VoiceClient:
    def __init__(self, socket_path: Path | None = None):
        self.socket_path = Path(socket_path or default_socket_path())

    def _call(self, request: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        raw = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        return self.call_raw_line(raw, timeout_s=timeout_s)

    def call_raw(self, text: str) -> dict[str, Any]:
        return self.call_raw_line(text.encode("utf-8"), timeout_s=5.0)

    def call_raw_line(self, raw: bytes, *, timeout_s: float = 5.0) -> dict[str, Any]:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout_s)
        try:
            try:
                sock.connect(str(self.socket_path))
            except OSError as exc:
                raise VoiceBridgeError("bridge_unavailable") from exc
            try:
                sock.sendall(raw)
                data = bytearray()
                while b"\n" not in data and len(data) <= MAX_REQUEST_BYTES * 2:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    data.extend(chunk)
            except (TimeoutError, socket.timeout) as exc:
                raise VoiceBridgeError("bridge_timeout") from exc
            except OSError as exc:
                raise VoiceBridgeError("bridge_unavailable") from exc
            if b"\n" not in data:
                raise VoiceBridgeError("invalid_response")
            line, _, _ = data.partition(b"\n")
            try:
                response = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise VoiceBridgeError("invalid_response") from exc
            if not response.get("ok"):
                error = response.get("error") or {}
                raise VoiceBridgeError(str(error.get("code") or "bridge_error"))
            return {key: value for key, value in response.items() if key != "ok"}
        finally:
            sock.close()

    def status(self) -> dict[str, Any]:
        return self._call({"op": "status"}, timeout_s=2.0)

    def publish(self, text: str, *, draft_id: str | None = None, bundle_id: str | None = None) -> dict[str, Any]:
        request: dict[str, Any] = {"op": "publish", "text": text}
        if draft_id is not None:
            request["draft_id"] = draft_id
        if bundle_id is not None:
            request["bundle_id"] = bundle_id
        try:
            return self._call(request, timeout_s=5.0)
        except VoiceBridgeError as exc:
            if exc.code == "bridge_timeout":
                raise VoiceBridgeError("bridge_timeout") from exc
            raise

    def listen(self, timeout_s: float = 60.0) -> dict[str, Any] | None:
        data = self._call({"op": "listen", "timeout_s": timeout_s}, timeout_s=timeout_s + 5.0)
        return data.get("draft")
