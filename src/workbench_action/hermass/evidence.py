"""H08 independent evidence: retrieval plus durable atomic persistence.

The real evidence endpoint answers
``{"trace_id", "success", "evidence": {"summary": {...}, "entries": [...]}}``
where entries carry a ``kind`` of ``audit`` / ``backtest`` / ``trade`` /
``trade_event``. A response missing the audit side or any trade side — or
answering a foreign trace — is incomplete and never becomes an empty
success. ``write_json_atomic`` persists raw evidence byte-identically in
canonical JSON and returns the SHA-256 of the exact bytes on disk, so any
third party can independently recompute the hash from the durable file.
"""

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .client import HermassIncompleteResponseError

EVIDENCE_PATH = "/api/strategy-lab/runs/{trace_id}/evidence"


@dataclass(frozen=True)
class EvidenceResult:
    """Audit timeline and trade events replayed for one run trace."""

    trace_id: str
    audit_record_count: int
    trade_count: int
    entry_kinds: tuple[str, ...]
    summary: Mapping[str, Any]
    entries: tuple[Mapping[str, Any], ...]
    raw: Mapping[str, Any]


class HermassEvidence:
    """Evidence retrieval mixed into ``HermassConnector``."""

    def read_evidence(self, trace_id: str) -> EvidenceResult:
        payload = self._json_request(
            "GET", EVIDENCE_PATH.format(trace_id=trace_id))
        if str(payload.get("trace_id") or "") != str(trace_id):
            raise HermassIncompleteResponseError("trace_mismatch")
        evidence = payload.get("evidence")
        if not isinstance(evidence, dict):
            raise HermassIncompleteResponseError("missing_evidence")
        summary = evidence.get("summary")
        if not isinstance(summary, dict):
            raise HermassIncompleteResponseError("missing_summary")
        entries = evidence.get("entries")
        if not isinstance(entries, list):
            raise HermassIncompleteResponseError("missing_entries")
        kinds = tuple(
            str(entry.get("kind")) for entry in entries
            if isinstance(entry, dict) and entry.get("kind")
        )
        audit_count = summary.get("audit_record_count")
        trade_count = summary.get("trade_count")
        if not isinstance(audit_count, int) or audit_count < 1:
            raise HermassIncompleteResponseError("missing_audit")
        if not isinstance(trade_count, int) or trade_count < 1:
            raise HermassIncompleteResponseError("missing_trade_events")
        if "audit" not in kinds or "trade" not in kinds:
            raise HermassIncompleteResponseError("missing_trade_events")
        return EvidenceResult(
            trace_id=str(trace_id),
            audit_record_count=audit_count,
            trade_count=trade_count,
            entry_kinds=tuple(sorted(set(kinds))),
            summary=summary,
            entries=tuple(entry for entry in entries
                          if isinstance(entry, dict)),
            raw=payload,
        )


def write_json_atomic(path: Path, value: Mapping) -> str:
    """Persist ``value`` as canonical JSON via atomic replace.

    Returns the SHA-256 of the exact bytes written. ``ValueError`` is
    raised for non-finite numbers and ``TypeError`` for non-mapping
    values before anything touches the filesystem, so a rejected write
    never leaves a partial file behind.
    """

    if not isinstance(value, Mapping):
        raise TypeError("evidence value must be a mapping")
    data = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".",
                                    suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        os.unlink(tmp_name)
        raise
    return digest
