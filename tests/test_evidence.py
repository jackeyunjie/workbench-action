import json

import pytest

from workbench_action import DuplicateRunError
from workbench_action.evidence import EvidenceWriter


def _read_rows(path):
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_evidence_redacts_secrets_and_rejects_duplicate_run(tmp_path):
    writer = EvidenceWriter(tmp_path / "evidence.jsonl")
    writer.append("run-1", "started", {"token": "secret", "latency_ms": 3})
    with pytest.raises(DuplicateRunError):
        writer.append("run-1", "started", {"latency_ms": 4})
    row = json.loads((tmp_path / "evidence.jsonl").read_text())
    assert row["payload"]["token"] == "[REDACTED]"
    assert "secret" not in (tmp_path / "evidence.jsonl").read_text()


def test_secret_fields_are_redacted_recursively(tmp_path):
    path = tmp_path / "evidence.jsonl"
    writer = EvidenceWriter(path)
    writer.append(
        "run-nested",
        "started",
        {
            "config": {"api_key": "AKIA123", "nested": {"invite": "inv-999"}, "ok": 1},
            "note": "nothing sensitive",
        },
    )
    text = path.read_text(encoding="utf-8")
    row = _read_rows(path)[0]
    assert row["payload"]["config"]["api_key"] == "[REDACTED]"
    assert row["payload"]["config"]["nested"]["invite"] == "[REDACTED]"
    assert row["payload"]["config"]["ok"] == 1
    assert row["payload"]["note"] == "nothing sensitive"
    assert "AKIA123" not in text
    assert "inv-999" not in text


def test_argv_style_secret_flags_redact_the_following_value(tmp_path):
    """argv lists like ['--token', 'abc123'] must not leak the value that
    follows a secret flag, recursively and without dropping safe items."""
    path = tmp_path / "evidence.jsonl"
    writer = EvidenceWriter(path)
    writer.append(
        "run-argv",
        "started",
        {
            "argv": ["--token", "abc123", "--count", "3", "--passwd", "hunter2"],
            "wrapper": {"nested_argv": ["--session-id", "s-42", "run.sh"]},
        },
    )
    text = path.read_text(encoding="utf-8")
    row = _read_rows(path)[0]
    assert row["payload"]["argv"] == [
        "--token",
        "[REDACTED]",
        "--count",
        "3",
        "--passwd",
        "[REDACTED]",
    ]
    assert row["payload"]["wrapper"]["nested_argv"] == [
        "--session-id",
        "[REDACTED]",
        "run.sh",
    ]
    for secret in ("abc123", "hunter2", "s-42"):
        assert secret not in text


def test_common_secret_keys_are_redacted(tmp_path):
    path = tmp_path / "evidence.jsonl"
    writer = EvidenceWriter(path)
    writer.append(
        "run-keys",
        "started",
        {
            "passwd": "pw-1",
            "cookie": "ck-2",
            "authorization": "Bearer xyz",
            "session": "sess-3",
            "password": "pw-4",
            "token": "tk-5",
            "secret": "sc-6",
            "credential": "cr-7",
            "api_key": "ak-8",
            "invite": "in-9",
            "ok": "visible",
        },
    )
    text = path.read_text(encoding="utf-8")
    row = _read_rows(path)[0]["payload"]
    for key in (
        "passwd",
        "cookie",
        "authorization",
        "session",
        "password",
        "token",
        "secret",
        "credential",
        "api_key",
        "invite",
    ):
        assert row[key] == "[REDACTED]"
    assert row["ok"] == "visible"
    for secret in ("pw-1", "ck-2", "xyz", "sess-3", "pw-4", "tk-5", "sc-6", "cr-7", "ak-8", "in-9"):
        assert secret not in text


def test_secret_flag_without_value_keeps_flag_and_redacts_nothing_else(tmp_path):
    path = tmp_path / "evidence.jsonl"
    writer = EvidenceWriter(path)
    writer.append("run-flag", "started", {"argv": ["--token"]})
    row = _read_rows(path)[0]
    assert row["payload"]["argv"] == ["--token"]


def test_frames_and_bodies_are_not_serialized_by_default(tmp_path):
    path = tmp_path / "evidence.jsonl"
    writer = EvidenceWriter(path)
    writer.append(
        "run-img",
        "observed",
        {
            "jpeg": b"\xff\xd8frame-bytes",
            "image": b"\x89PNG",
            "screen_text": "余额 10000",
            "form": {"password": "hunter2"},
            "seq": 9,
        },
    )
    row = _read_rows(path)[0]
    payload = row["payload"]
    assert "jpeg" not in payload
    assert "image" not in payload
    assert "screen_text" not in payload
    assert "form" not in payload
    text = path.read_text(encoding="utf-8")
    assert "frame-bytes" not in text
    assert "余额" not in text
    assert "hunter2" not in text
    assert payload["seq"] == 9


def test_debug_image_requires_explicit_opt_in_and_safe_name(tmp_path):
    jpeg = b"\xff\xd8debug"
    plain = EvidenceWriter(tmp_path / "a.jsonl")
    plain.append("run-password-token", "observed", {"jpeg": jpeg})
    assert list(tmp_path.glob("*.jpeg")) == []

    path = tmp_path / "b.jsonl"
    writer = EvidenceWriter(path, include_debug_image=True)
    writer.append("run-password-token", "observed", {"jpeg": jpeg, "token": "topsecret"})
    images = list(tmp_path.glob("*.jpeg"))
    assert len(images) == 1
    name = images[0].name
    for sensitive in ("run-password-token", "topsecret", "token", "observed"):
        assert sensitive not in name
    assert images[0].read_bytes() == jpeg
    row = _read_rows(path)[0]
    assert row["debug_image"] == name
    assert "jpeg" not in row["payload"]
    assert "topsecret" not in path.read_text(encoding="utf-8")


def test_terminal_event_is_unique_per_run(tmp_path):
    path = tmp_path / "evidence.jsonl"
    writer = EvidenceWriter(path)
    writer.append("run-t", "started", {})
    writer.append("run-t", "finished", {})
    with pytest.raises(DuplicateRunError):
        writer.append("run-t", "finished", {})
    with pytest.raises(DuplicateRunError):
        writer.append("run-t", "failed", {})
    writer.append("run-t2", "finished", {})
    assert len(_read_rows(path)) == 3


def test_uniqueness_survives_reopen(tmp_path):
    path = tmp_path / "evidence.jsonl"
    EvidenceWriter(path).append("run-r", "started", {})
    writer = EvidenceWriter(path)
    with pytest.raises(DuplicateRunError):
        writer.append("run-r", "started", {})
    assert len(_read_rows(path)) == 1


def test_reopen_append_preserves_prior_rows(tmp_path):
    path = tmp_path / "evidence.jsonl"
    writer = EvidenceWriter(path)
    writer.append("run-a", "started", {"latency_ms": 1})
    writer.append("run-a", "finished", {})
    writer = EvidenceWriter(path)
    writer.append("run-b", "started", {"latency_ms": 2})
    rows = _read_rows(path)
    assert len(rows) == 3
    assert [(row["run_id"], row["event"]) for row in rows] == [
        ("run-a", "started"),
        ("run-a", "finished"),
        ("run-b", "started"),
    ]
    assert rows[0]["payload"]["latency_ms"] == 1
    assert rows[2]["payload"]["latency_ms"] == 2


def test_reopen_debug_image_does_not_overwrite_earlier_image(tmp_path):
    first = b"\xff\xd8first"
    second = b"\xff\xd8second"
    path = tmp_path / "evidence.jsonl"
    writer = EvidenceWriter(path, include_debug_image=True)
    writer.append("run-img", "observed", {"jpeg": first})
    writer.append("run-img", "finished", {})
    writer = EvidenceWriter(path, include_debug_image=True)
    writer.append("run-img2", "observed", {"jpeg": second})
    rows = _read_rows(path)
    assert len(rows) == 3
    assert rows[0]["debug_image"] != rows[2]["debug_image"]
    assert (tmp_path / rows[0]["debug_image"]).read_bytes() == first
    assert (tmp_path / rows[2]["debug_image"]).read_bytes() == second
    images = list(tmp_path.glob("*.jpeg"))
    assert len(images) == 2


def test_two_writers_do_not_clobber_each_other_and_mode_is_private(tmp_path):
    path = tmp_path / "evidence.jsonl"
    first = EvidenceWriter(path)
    second = EvidenceWriter(path)
    first.append("run-a", "started", {})
    second.append("run-b", "started", {})
    first.append("run-a", "finished", {})
    rows = _read_rows(path)
    assert [(row["run_id"], row["event"]) for row in rows] == [
        ("run-a", "started"),
        ("run-b", "started"),
        ("run-a", "finished"),
    ]
    assert (path.stat().st_mode & 0o777) == 0o600
