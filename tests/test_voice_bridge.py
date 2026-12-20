"""Local voice broker: security boundaries, expiry and one-time delivery."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from workbench_action.voice.bridge import (
    MAX_TRANSCRIPT_CHARS,
    VoiceBridgeError,
    VoiceBroker,
    VoiceClient,
)


class BrokerThread:
    def __init__(self, socket_path, **kwargs):
        self.socket_path = socket_path
        self.kwargs = kwargs
        self.loop = None
        self.broker = None
        self.ready = threading.Event()
        self.error = None
        self.thread = None

    def __enter__(self):
        def target():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            try:
                self.broker = VoiceBroker(self.socket_path, **self.kwargs)
                self.loop.run_until_complete(self.broker.start())
                self.ready.set()
                self.loop.run_until_complete(self.broker.wait_closed())
                self.loop.run_until_complete(self.broker.close())
            except BaseException as exc:  # pragma: no cover - surfaced below
                self.error = exc
                self.ready.set()
            finally:
                self.loop.close()

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()
        assert self.ready.wait(5), "broker did not start"
        if self.error:
            raise self.error
        return self

    def __exit__(self, *_):
        if self.loop and self.broker:
            self.loop.call_soon_threadsafe(self.broker.closed.set)
        if self.thread:
            self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "broker thread did not stop"


@pytest.fixture
def socket_path():
    root = Path("/tmp") / f"wba-voice-test-{uuid.uuid4().hex[:12]}"
    try:
        yield root / "voice.sock"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_broker_uses_private_directory_and_socket_permissions(socket_path):
    socket_path = socket_path.parent / "private" / "voice.sock"
    with BrokerThread(socket_path):
        assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        payload = VoiceClient(socket_path).status()
        assert payload["service"] == "workbench-voice"
        assert payload["pending"] == 0


def test_publish_is_delivered_once_and_status_does_not_expose_text(socket_path):
    client = VoiceClient(socket_path)
    with BrokerThread(socket_path):
        published = client.publish("  买入条件是什么？  ")
        assert published["draft_id"]
        status = client.status()
        assert status["pending"] == 1
        assert "买入条件是什么" not in str(status)

        received = client.listen(timeout_s=1)
        assert received["text"] == "买入条件是什么？"
        assert received["draft_id"] == published["draft_id"]

        second = client.listen(timeout_s=0.05)
        assert second is None
        assert client.status()["pending"] == 0


def test_listen_waits_for_transcript_published_by_another_client(socket_path):
    publisher = VoiceClient(socket_path)
    listener = VoiceClient(socket_path)
    with BrokerThread(socket_path), ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(listener.listen, 2.0)
        time.sleep(0.1)
        publisher.publish("先校验缺口再说")
        draft = future.result(timeout=3)
        assert draft["text"] == "先校验缺口再说"


def test_empty_control_and_oversized_transcripts_are_rejected(socket_path):
    client = VoiceClient(socket_path)
    with BrokerThread(socket_path):
        for bad in ("", "   ", "x\x00y", "x" * (MAX_TRANSCRIPT_CHARS + 1)):
            with pytest.raises(VoiceBridgeError) as caught:
                client.publish(bad)
            assert caught.value.code == "invalid_transcript"

    with BrokerThread(socket_path):
        draft = client.publish("你好\n世界")
        assert "text" not in draft
        assert client.listen(timeout_s=1)["text"] == "你好\n世界"


def test_stale_draft_expires_instead_of_later_triggering_work(socket_path):
    client = VoiceClient(socket_path)
    with BrokerThread(socket_path, max_age_s=0.08):
        client.publish("旧指令")
        time.sleep(0.12)
        assert client.listen(timeout_s=0.05) is None
        assert client.status()["pending"] == 0


def test_quota_and_duplicate_ids_fail_closed(socket_path):
    client = VoiceClient(socket_path)
    with BrokerThread(socket_path, max_queue=1):
        client.publish("第一条", draft_id="voice-1")
        with pytest.raises(VoiceBridgeError) as duplicate:
            client.publish("重复", draft_id="voice-1")
        assert duplicate.value.code == "duplicate_draft"
        with pytest.raises(VoiceBridgeError) as full:
            client.publish("第二条", draft_id="voice-2")
        assert full.value.code == "queue_full"
        assert client.status()["pending"] == 1


def test_malformed_request_and_non_json_line_return_stable_errors(socket_path):
    client = VoiceClient(socket_path)
    with BrokerThread(socket_path):
        with pytest.raises(VoiceBridgeError) as malformed:
            client.call_raw("not json\n")
        assert malformed.value.code == "invalid_request"
        with pytest.raises(VoiceBridgeError) as missing_op:
            client.call_raw('{"text":"abc"}\n')
        assert missing_op.value.code == "invalid_request"
        client.publish("仍然可用")
        assert client.listen(timeout_s=1)["text"] == "仍然可用"


def test_oversized_socket_line_is_bounded(socket_path):
    import socket

    with BrokerThread(socket_path, max_request_bytes=256):
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.settimeout(2)
        raw.connect(str(socket_path))
        try:
            raw.sendall(b"{" + b"x" * 300 + b"}\n")
            data = raw.recv(1024)
        finally:
            raw.close()
        assert b'"code":"request_too_large"' in data


def test_invalid_timeouts_and_unknown_operations_are_rejected(socket_path):
    client = VoiceClient(socket_path)
    with BrokerThread(socket_path):
        for request in (
            {"op": "unknown"},
            {"op": "listen", "timeout_s": -1},
            {"op": "listen", "timeout_s": True},
            {"op": "publish", "text": 3},
        ):
            with pytest.raises(VoiceBridgeError) as caught:
                client.call_raw(__import__("json").dumps(request) + "\n")
            assert caught.value.code in {"invalid_request", "unknown_operation"}


def test_missing_broker_is_a_stable_error(tmp_path):
    with pytest.raises(VoiceBridgeError) as caught:
        VoiceClient(tmp_path / "absent.sock").status()
    assert caught.value.code == "bridge_unavailable"
