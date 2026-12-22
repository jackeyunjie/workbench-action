"""AISI meeting M0 tests: audio, MOSS parsing/client, store, summary citations, AISI read-only bridge."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
from pathlib import Path

import httpx
import pytest

from workbench_action.meeting.aisi_bridge import (
    AisiBridgeError,
    AisiReadOnlyBridge,
    bind_speaker_to_seat_code,
    export_aisi_archive_bundle,
)
from workbench_action.meeting.audio_utils import (
    AudioProcessError,
    concat_audio_files,
    slice_wav,
    to_wav_16k_mono,
)
from workbench_action.meeting.moss import (
    MeetingTranscribeError,
    MossDiarizer,
    Segment,
    parse_moss_response,
    parse_moss_segments,
)
from workbench_action.meeting.store import MeetingStore
from workbench_action.meeting.summary import build_llm_summary

SPEECH_KINDS = ("观点", "灵感闪念", "风险拍砖", "数据对账", "总结")


def _make_sine(path: Path, seconds: float = 1.5, freq: int = 330) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         f"sine=frequency={freq}:duration={seconds}:sample_rate=44100",
         "-ac", "2", str(path)],
        check=True, capture_output=True, timeout=30,
    )
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sample_segments() -> list[dict]:
    return [
        {"idx": 0, "start_s": 0.0, "end_s": 4.0, "speaker_label": "S01", "text": "今天议题是线上课程渠道扩张，先看数据再拍板。"},
        {"idx": 1, "start_s": 4.5, "end_s": 9.0, "speaker_label": "S02", "text": "风险是渠道成本可能翻倍，我担心小模型投流会亏。"},
        {"idx": 2, "start_s": 9.5, "end_s": 14.0, "speaker_label": "S01", "text": "结论先定为小步测试，大家有没有共识？"},
        {"idx": 3, "start_s": 14.5, "end_s": 19.0, "speaker_label": "S01", "text": "下一步由运营组跟进落地，下周三前完成渠道测算。"},
    ]


# ---------- Audio & MOSS parsing/client ----------


def test_parse_moss_segments_primary_and_fallback():
    text = "[0.00][S01]大家好，今天讨论渠道扩张[4.20] [4.50][S02]我担心成本翻倍[8.10]"
    segs = parse_moss_segments(text, 10.0)
    assert len(segs) == 2
    assert isinstance(segs[0], Segment)
    assert (segs[0].speaker_label, segs[1].speaker_label) == ("S01", "S02")
    assert segs[0].start_s == 0.0 and segs[0].end_s == 4.2
    assert segs[1].text == "我担心成本翻倍"

    parsed = parse_moss_response({"text": text}, 10.0)
    assert parsed["labeled"] is True and len(parsed["segments"]) == 2

    fallback = parse_moss_response({"text": "一整段没有说话人标记的转写"}, 12.0)
    assert fallback["labeled"] is False
    assert len(fallback["segments"]) == 1
    assert fallback["segments"][0].speaker_label == "S01"
    assert fallback["segments"][0].end_s == 12.0

    struct = parse_moss_response(
        {"segments": [{"start": 0.1, "end": 1.5, "speaker": "S02", "text": "你好"}, {"start": 1.6, "end": 2.0, "speaker": "S01", "text": "在"}]},
        3.0,
    )
    assert len(struct["segments"]) == 2 and struct["segments"][0].speaker_label == "S02"


def test_audio_convert_slice_and_concat(tmp_path):
    src = _make_sine(tmp_path / "tone.mp3", seconds=2.0)
    wav = tmp_path / "tone16.wav"
    info = to_wav_16k_mono(src, wav)
    assert info["sample_rate"] == 16000 and info["channels"] == 1
    assert abs(info["duration_s"] - 2.0) < 0.05
    assert info["sha256"] == _sha256(wav)

    sliced = slice_wav(wav, tmp_path / "slice.wav", 0.5, 1.5)
    assert abs(sliced["duration_s"] - 1.0) < 0.02

    joined = concat_audio_files([wav, wav], tmp_path / "joined.wav", silence_s=0.5)
    assert abs(joined["duration_s"] - 4.5) < 0.05

    with pytest.raises(AudioProcessError) as excinfo:
        to_wav_16k_mono(tmp_path / "does-not-exist.mp3", tmp_path / "x.wav")
    assert excinfo.value.code == "ERR_AUDIO_MISSING"


def test_moss_client_parses_sse_done_and_validates_wav(tmp_path):
    wav = to_wav_16k_mono(_make_sine(tmp_path / "a.wav", 1.0), tmp_path / "a16.wav")
    wav_path = Path(wav["path"])
    captured = {}

    sse_body = (
        ": heartbeat\n\n"
        'data: {"type":"transcript.text.delta","text":"partial"}\n\n'
        'data: {"type":"transcript.text.done","text":"[0.00][S01]测试通过[1.00]",'
        '"segments":[{"start":0.0,"end":1.0,"speaker":"S01","text":"测试通过"}],'
        '"generation_metadata":{"generated_token_count":10,"finish_reason":"stop","language":"zh"}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["ctype"] = request.headers.get("content-type")
        captured["body"] = request.content
        return httpx.Response(200, content=sse_body, headers={"Content-Type": "text/event-stream"})

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:19555")
    d = MossDiarizer(base_url="http://127.0.0.1:19555", http_client=client)
    out = d.transcribe_wav(wav_path)
    assert out["labeled"] is True and out["segments"][0].speaker_label == "S01"
    assert out["segments"][0].text == "测试通过"
    assert out["finish_reason"] == "stop" and out["length"] is False
    assert "/v1/audio/transcriptions" in captured["url"]
    assert captured["ctype"].startswith("multipart/form-data")
    body_text = captured["body"].decode("utf-8", errors="ignore")
    assert 'name="file"' in body_text
    assert 'name="stream"' in body_text and "\r\n\r\ntrue" in body_text
    assert 'name="response_format"' in body_text and 'name="include_generation_metadata"' in body_text
    assert 'name="prompt"' not in body_text  # default prompt = server built-in diarization prompt

    # SSE error event -> transcription failure, never success
    err_sse = b'data: {"type":"error","error":{"type":"server_error","code":"transcription_failed","message":"Transcription failed."}}\n\ndata: [DONE]\n\n'
    err_client = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=err_sse, headers={"Content-Type": "text/event-stream"})),
        base_url="http://127.0.0.1:19555",
    )
    d_err = MossDiarizer(base_url="http://127.0.0.1:19555", http_client=err_client)
    with pytest.raises(MeetingTranscribeError) as ei_err:
        d_err.transcribe_wav(wav_path)
    assert ei_err.value.code == "ERR_MOSS_TRANSCRIBE_FAILED"

    # [DONE] without done event -> failure
    d_empty = MossDiarizer(
        base_url="http://127.0.0.1:19555",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"data: [DONE]\n\n")), base_url="http://127.0.0.1:19555"),
    )
    with pytest.raises(MeetingTranscribeError):
        d_empty.transcribe_wav(wav_path)

    bad_client = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(500, json={"error": "boom"})),
        base_url="http://127.0.0.1:19555",
    )
    d_bad = MossDiarizer(base_url="http://127.0.0.1:19555", http_client=bad_client)
    with pytest.raises(MeetingTranscribeError) as ei:
        d_bad.transcribe_wav(wav_path)
    assert ei.value.code == "ERR_MOSS_HTTP"

    non_wav = tmp_path / "fake.wav"
    non_wav.write_bytes(b"not wave")
    with pytest.raises(MeetingTranscribeError) as ei2:
        d.transcribe_wav(non_wav)
    assert ei2.value.code in ("ERR_AUDIO_NOT_16K_MONO", "ERR_AUDIO_INVALID")


# ---------- Store lifecycle, permissions, speaker mapping, retry ----------


def test_store_permissions_summary_mapping_and_search(tmp_path):
    root = tmp_path / "store"
    store = MeetingStore(root_dir=root)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "meetings.db").stat().st_mode) == 0o600

    src = _make_sine(tmp_path / "src.wav", 2.0)
    m = store.create_from_audio(src, "Q4 渠道私董会", aisi_meeting_id=None)
    mid = m["meeting_id"]
    assert m["status"] == "imported"
    assert Path(m["audio_path"]).is_file()
    assert Path(m["audio_path"]).is_relative_to(root)

    class FakeDiarizer:
        def transcribe_wav(self, wav_path):
            return {"segments": [Segment(**s) for s in _sample_segments()], "labeled": True, "engine": "fake-moss", "model": "moss-test"}

    bundle = store.transcribe_meeting(mid, FakeDiarizer())
    assert bundle["meeting"]["status"] == "ready"
    assert len(bundle["segments"]) == 4
    assert bundle["summary"]["model_label"] or bundle["meeting"]["summary_model"]
    for it in bundle["items"]:
        assert it["segment_indices"] and all(isinstance(i, int) for i in it["segment_indices"])
    assert any(it["kind"] == "action" for it in bundle["items"])
    assert any(it["kind"] == "risk" for it in bundle["items"])

    store.set_speaker_mapping(mid, "S01", seat_id=1, seat_code="H-CHAIR", display_name="张主席（主席）")
    bundle2 = store.get_meeting_bundle(mid)
    names = {m["speaker_label"]: m["display_name"] for m in bundle2["speaker_mappings"]}
    assert names["S01"] == "张主席（主席）"

    # Search across segment text and title.
    assert len(store.list_meetings(query="渠道成本")) == 1
    assert len(store.list_meetings(query="Q4")) == 1
    assert len(store.list_meetings(query="完全不存在的词xyz123")) == 0
    assert len(store.list_meetings(status="ready")) == 1
    assert len(store.list_meetings(status="failed")) == 0

    md_path = store.export_markdown(mid, tmp_path / "out")
    assert md_path.is_file()
    assert stat.S_IMODE(md_path.stat().st_mode) == 0o600
    md = md_path.read_text("utf-8")
    assert "张主席（主席）" in md and "说话人 S01" in md or "张主席（主席）" in md
    assert "#0" in md or "[#0]" in md

    jsonl_path = store.export_jsonl(mid, tmp_path / "out")
    rows = [json.loads(line) for line in jsonl_path.read_text("utf-8").splitlines() if line.strip()]
    assert len(rows) == 4 and rows[0]["speaker_label"] == "S01"
    assert stat.S_IMODE(jsonl_path.stat().st_mode) == 0o600


def test_failed_transcription_keeps_audio_and_retry_succeeds(tmp_path):
    store = MeetingStore(root_dir=tmp_path / "store")
    src = _make_sine(tmp_path / "src2.wav", 1.5)
    m = store.create_from_audio(src, "Retry 验证会")
    mid = m["meeting_id"]
    orig_sha = m["audio_sha256"]

    class BadDiarizer:
        def transcribe_wav(self, wav_path):
            raise MeetingTranscribeError("ERR_MOSS_UNAVAILABLE", "server offline")

    failed = store.transcribe_meeting(mid, BadDiarizer())
    assert failed["meeting"]["status"] == "failed"
    assert failed["meeting"]["last_error"] == "ERR_MOSS_UNAVAILABLE"
    audio_path = Path(failed["meeting"]["audio_path"])
    assert audio_path.is_file() and _sha256(audio_path) == orig_sha

    class GoodDiarizer:
        def transcribe_wav(self, wav_path):
            return {"segments": [Segment(0, 0.0, 1.5, "S01", "重试成功内容")], "labeled": True, "engine": "moss", "model": "m1"}

    ok = store.retry_transcription(mid, GoodDiarizer())
    assert ok["meeting"]["status"] == "ready"
    assert ok["meeting"]["retry_count"] == 1
    assert ok["meeting"]["last_error"] == ""
    assert _sha256(audio_path) == orig_sha
    kinds = [e["kind"] for e in store.list_events(mid)]
    assert "transcribe_failed" in kinds and "transcribe_succeeded" in kinds


def test_save_summary_filters_invalid_citations_in_store(tmp_path):
    store = MeetingStore(root_dir=tmp_path / "s")
    m = store.create_from_audio(_make_sine(tmp_path / "s.wav", 1.0), "引用校验会")
    mid = m["meeting_id"]

    class OneSeg:
        def transcribe_wav(self, wav_path):
            return {"segments": [Segment(0, 0.0, 1.0, "S01", "唯一的分段")], "labeled": True, "engine": "m", "model": "m"}

    store.transcribe_meeting(mid, OneSeg())
    saved = store.save_summary(
        mid, "摘要",
        [
            {"kind": "conclusion", "text": "有据结论", "segment_indices": [0, 88]},
            {"kind": "action", "text": "无据行动", "segment_indices": [99]},
        ],
        model_label="test", source="llm",
    )
    assert len(saved["items"]) == 1
    assert saved["items"][0]["segment_indices"] == [0]
    assert saved["rejected_citations"] == 2


# ---------- LLM summary citations & cloud visibility ----------


def test_llm_summary_validates_citations_and_marks_cloud(tmp_path):
    segs = _sample_segments()
    body = json.dumps({
        "summary": "小步测试渠道扩张，但需先验证成本风险。",
        "items": [
            {"kind": "action", "text": "下周三前完成测算", "segment_indices": [3, 77], "due_hint": "下周三"},
            {"kind": "conclusion", "text": "纯幻觉引用结论", "segment_indices": [99]},
            {"kind": "risk", "text": "成本风险", "segment_indices": [1]},
        ],
    }, ensure_ascii=False)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json={"choices": [{"message": {"content": f"```json\n{body}\n```"}}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    local = build_llm_summary(
        segs, base_url="http://127.0.0.1:11434/v1", model="local-qwen",
        http_client=client,
    )
    assert seen["path"] == "/v1/chat/completions"
    assert local["cloud_llm_used"] is False
    assert len(local["items"]) == 2
    action = next(i for i in local["items"] if i["kind"] == "action")
    assert action["segment_indices"] == [3]
    assert local["rejected_citations"] == 2

    cloud = build_llm_summary(
        segs, base_url="https://llm.example.com/v1", model="cloud-model",
        http_client=client, api_key="test-key-not-logged",
    )
    assert cloud["cloud_llm_used"] is True


# ---------- AISI read-only bridge & archive export ----------


def _make_fake_aisi_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE seats (
            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            seat_type TEXT NOT NULL, role TEXT NOT NULL, duty TEXT NOT NULL DEFAULT '',
            style TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
            weight REAL NOT NULL DEFAULT 1.0, joined_at TEXT NOT NULL, notes TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE meetings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
            theme TEXT NOT NULL, background TEXT NOT NULL DEFAULT '', expected_output TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'preparing', chair_seat_id INTEGER, topic_id INTEGER,
            scheduled_at TEXT NOT NULL, started_at TEXT, ended_at TEXT, current_round INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.execute("INSERT INTO seats(code, name, seat_type, role, joined_at) VALUES (?,?,?,?,?)",
                 ("AI-RISK", "风控官甲", "ai", "风控官", "2026-01-01"))
    conn.execute("INSERT INTO seats(code, name, seat_type, role, joined_at) VALUES (?,?,?,?,?)",
                 ("H-CHAIR", "王主席", "human", "主席", "2026-01-01"))
    conn.execute("INSERT INTO meetings(code, title, theme, status, scheduled_at, created_at) VALUES (?,?,?,?,?,?)",
                 ("M-1", "渠道扩张私董会", "渠道扩张", "ongoing", "2026-12-22 10:00", "2026-12-22 09:00"))
    conn.commit()
    conn.close()


def test_aisi_bridge_is_strictly_read_only_and_export_bundle(tmp_path):
    aisi_dir = tmp_path / "aisi_data"
    db = aisi_dir / "aisi_board.db"
    _make_fake_aisi_db(db)
    before_sha = _sha256(db)
    before_files = set(os.listdir(aisi_dir))

    bridge = AisiReadOnlyBridge(db)
    seats = bridge.list_seats()
    assert len(seats) == 2
    seat = bridge.get_seat_by_code("AI-RISK")
    assert seat["role"] == "风控官"
    assert bridge.list_meetings()[0]["title"] == "渠道扩张私董会"

    store = MeetingStore(root_dir=tmp_path / "store")

    class FakeDiarizer:
        def transcribe_wav(self, wav_path):
            return {"segments": [Segment(**s) for s in _sample_segments()], "labeled": True, "engine": "moss", "model": "m1"}

    m = store.create_from_audio(_make_sine(tmp_path / "mt.wav", 1.2), "渠道扩张私董会", aisi_meeting_id=1)
    bundle = store.transcribe_meeting(m["meeting_id"], FakeDiarizer())
    mid = bundle["meeting"]["meeting_id"]

    mapped = bind_speaker_to_seat_code(store, mid, "S01", "AI-RISK", bridge)
    assert mapped["seat_id"] == seat["id"] and mapped["seat_code"] == "AI-RISK"
    assert "风控官" in mapped["display_name"] or "风控官甲" in mapped["display_name"]
    store.set_speaker_mapping(mid, "S02", display_name="外部嘉宾林总")

    with pytest.raises(AisiBridgeError) as ei:
        bind_speaker_to_seat_code(store, mid, "S02", "NO-SUCH-SEAT", bridge)
    assert ei.value.code == "ERR_AISI_SEAT_NOT_FOUND"

    pkg_dir = export_aisi_archive_bundle(store, mid, out_dir=tmp_path / "exports")
    md = (pkg_dir / "minutes-candidate.md").read_text("utf-8")
    assert "非 AISI 正式纪要" in md
    assert "外部嘉宾林总" in md and "风控官甲" in md
    assert "#" in md

    payload = json.loads((pkg_dir / "aisi-import-candidates.json").read_text("utf-8"))
    assert payload["aisi_meeting_id"] == 1
    for s in payload["speech_candidates"]:
        assert s["kind"] in SPEECH_KINDS and s["confirmed"] is False and s["segment_indices"]
    for a in payload["action_candidates"]:
        assert a["status"] == "pending" and a["priority"] in ("高", "中", "低")
        assert a["confirmed"] is False and a["segment_indices"]

    manifest = json.loads((pkg_dir / "manifest.json").read_text("utf-8"))
    assert manifest["audio_integrity_verified"] is True
    for name, digest in manifest["files"].items():
        assert _sha256(pkg_dir / name) == digest

    # AISI source DB and directory untouched by any read/export operation.
    assert _sha256(db) == before_sha
    assert set(os.listdir(aisi_dir)) == before_files

    missing = tmp_path / "nope" / "missing.db"
    with pytest.raises(AisiBridgeError):
        AisiReadOnlyBridge(missing)
    assert not missing.exists()


def test_speech_kind_heuristic_avoids_loose_data_word_and_catches_conclusion():
    from workbench_action.meeting.aisi_bridge import _speech_kind_for

    assert _speech_kind_for("今天议题是渠道扩张，我们先看数据再讨论") == "观点"
    assert _speech_kind_for("结论先定为小步测试，大家有没有共识") == "总结"
    assert _speech_kind_for("成本可能翻倍，我担心会亏钱，这是主要风险") == "风险拍砖"
    assert _speech_kind_for("本月转化率只有 3.2%，比上月少了 5%") == "数据对账"
    assert all(k in SPEECH_KINDS for k in (
        _speech_kind_for("先看数据"), _speech_kind_for("结论先定"), _speech_kind_for("风险"), _speech_kind_for("3.2%")
    ))


def test_speech_kind_negative_phrase_pai_ban_not_summary():
    from workbench_action.meeting.aisi_bridge import _speech_kind_for
    assert _speech_kind_for("我们先看数据再讨论，不急着拍板") == "观点"
    assert _speech_kind_for("结论先定为小步测试，大家对小步测试有没有共识") == "总结"


def test_llm_summary_strips_think_reasoning_blocks():
    from workbench_action.meeting.summary import build_llm_summary

    segs = _sample_segments()
    body_text = '<think>先思考一下 {草稿: "不是最终JSON"}，别把思考里的括号当结果</think>\n\n{"summary":"真实LLM摘要：小步测试并控制成本风险。","items":[{"kind":"action","text":"下周三前完成测算","segment_indices":[3],"due_hint":"下周三"}]}'
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(
        200, json={"choices": [{"message": {"content": body_text}}]}
    )))
    out = build_llm_summary(segs, base_url="http://127.0.0.1:11434/v1", model="qwen3:8b", http_client=client)
    assert out["summary_text"] == "真实LLM摘要：小步测试并控制成本风险。"
    assert len(out["items"]) == 1 and out["items"][0]["segment_indices"] == [3]
