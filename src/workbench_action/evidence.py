"""Redacted, idempotent JSONL evidence ledger.

Secrets are redacted recursively, debug frames and screen/form body
payloads are never serialized by default, and every (run_id, event) pair
is written at most once with a single terminal event per run.
"""

import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Mapping

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

from .errors import DuplicateRunError

_SECRET_KEY = re.compile(
    r"token|password|passwd|secret|credential|api_key|invite|cookie|authorization|session",
    re.IGNORECASE,
)
_REDACTED = "[REDACTED]"

# Debug frames and any screen/form body payloads never reach the ledger.
_DROP_KEYS = frozenset(
    {
        "jpeg",
        "image",
        "png",
        "screenshot",
        "frame",
        "text",
        "body",
        "content",
        "html",
        "page_text",
        "screen_text",
        "form",
        "form_body",
    }
)

_TERMINAL_EVENTS = frozenset({"finished", "failed"})


def _safe_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return f"<bytes:{len(value)}>"
    return str(value)


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        out = {}
        for key, item in value.items():
            name = str(key)
            if _SECRET_KEY.search(name):
                out[name] = _REDACTED
            elif name.lower() in _DROP_KEYS:
                continue
            else:
                out[name] = _redact(item)
        return out
    if isinstance(value, (list, tuple)):
        # argv-style sequences: the value following a secret flag (`--token
        # abc123`) is as sensitive as a secret-keyed field.
        out = []
        redact_next = False
        for item in value:
            if redact_next:
                out.append(_REDACTED)
                redact_next = False
                continue
            if isinstance(item, str) and item.startswith("-") and _SECRET_KEY.search(item):
                out.append(item)
                redact_next = True
                continue
            out.append(_redact(item))
        return out
    return _safe_scalar(value)


def _extract_jpeg(payload: Any) -> bytes | None:
    if not isinstance(payload, Mapping):
        return None
    for key in ("jpeg", "image"):
        item = payload.get(key)
        if isinstance(item, (bytes, bytearray)):
            return bytes(item)
    return None


class EvidenceWriter:
    """Append-only evidence ledger with redaction and run-level idempotency."""

    def __init__(self, path: str | Path, include_debug_image: bool = False):
        self._path = Path(path)
        self._include_debug_image = include_debug_image
        self._rows: list[dict[str, Any]] = []
        self._seen: set[tuple[str, str]] = set()
        self._terminal: set[str] = set()
        self._signature: tuple[int, int] | None = None
        self._lock = threading.RLock()
        self._reload()

    def _reload(self) -> None:
        if not self._path.exists():
            self._rows = []
            self._seen = set()
            self._terminal = set()
            self._signature = None
            return
        stat = self._path.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
        if signature == self._signature:
            return
        rows: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        terminal: set[str] = set()
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                rows.append(row)
                run_id, event = str(row["run_id"]), str(row["event"])
                seen.add((run_id, event))
                if event in _TERMINAL_EVENTS:
                    terminal.add(run_id)
        self._rows = rows
        self._seen = seen
        self._terminal = terminal
        self._signature = signature

    def append(self, run_id: str, event: str, payload: Mapping[str, Any]) -> None:
        run_id = str(run_id)
        event = str(event)
        with self._lock:
            lock_fd = None
            try:
                if fcntl is not None:
                    lock_fd = os.open(
                        str(self._path) + ".lock",
                        os.O_CREAT | os.O_RDWR,
                        0o600,
                    )
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                self._reload()
                if (run_id, event) in self._seen or (
                    event in _TERMINAL_EVENTS and run_id in self._terminal
                ):
                    raise DuplicateRunError(f"{run_id}/{event}")
                row: dict[str, Any] = {
                    "run_id": run_id,
                    "event": event,
                    "payload": _redact(payload or {}),
                }
                jpeg = _extract_jpeg(payload) if self._include_debug_image else None
                self._rows.append(row)
                try:
                    if jpeg is not None:
                        name = f"debug-image-{len(self._rows) - 1:06d}.jpeg"
                        self._write_bytes(name, jpeg)
                        row["debug_image"] = name
                    self._write_rows()
                except BaseException:
                    self._rows.pop()
                    raise
                self._index(row)
            finally:
                if lock_fd is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    finally:
                        os.close(lock_fd)

    def _index(self, row: Mapping[str, Any]) -> None:
        run_id, event = str(row["run_id"]), str(row["event"])
        self._seen.add((run_id, event))
        if event in _TERMINAL_EVENTS:
            self._terminal.add(run_id)

    def _write_rows(self) -> None:
        text = "".join(
            json.dumps(row, ensure_ascii=False) + "\n" for row in self._rows
        )
        fd, tmp = tempfile.mkstemp(
            dir=self._path.parent, prefix=self._path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(tmp, self._path)
            os.chmod(self._path, 0o600)
            stat = self._path.stat()
            self._signature = (stat.st_mtime_ns, stat.st_size)
        except BaseException:
            self._unlink(tmp)
            raise

    def _write_bytes(self, name: str, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(
            dir=self._path.parent, prefix=name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, self._path.parent / name)
        except BaseException:
            self._unlink(tmp)
            raise

    @staticmethod
    def _unlink(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass
