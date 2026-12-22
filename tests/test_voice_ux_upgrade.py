"""Tests for spoken workflow IDs, domain vocabulary sync, and async voice daemon."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from workbench_action.voice.local_runner import VoiceCommandDaemon
from workbench_action.voice.workflow_router import (
    VoiceWorkflowService,
    WorkflowCatalog,
    match_workflow,
)


# ---------- 1. Spoken workflow id normalization ----------


@pytest.mark.parametrize("text,expected", [
    ("执行 V零二", "V02"),
    ("帮我跑一下 v2", "V02"),
    ("用 V二 生成视频", "V02"),
    ("执行 V〇三 配音", "V03"),
    ("V04号 口播成片", "V04"),
    ("跑 H零四 编译策略", "H04"),
    ("H7 轻量回测", "H07"),
    ("h零十 导出报告", "H10"),
])
def test_match_workflow_understands_spoken_digit_ids(text, expected):
    catalog = WorkflowCatalog()
    m = match_workflow(text, catalog)
    assert m.status == "matched", (text, m)
    assert m.workflow_id == expected


def test_spoken_id_boundaries_do_not_match_random_words():
    catalog = WorkflowCatalog()
    # Substrings inside ASCII words or unrelated numbers must not trigger IDs.
    m = match_workflow("v2026 年度报告和 av2x 文件", catalog)
    assert not (m.workflow_id == "V02")


# ---------- 2. Domain vocabulary & replacements sync ----------


def test_build_domain_vocabulary_prioritizes_existing_and_respects_cap(tmp_path):
    from workbench_action.voice.vocabulary_sync import (
        DEFAULT_DOMAIN_PACKS,
        build_domain_vocabulary,
    )

    hot = tmp_path / "hotwords.txt"
    hot.write_text("# 用户原有\nHermass\n自定义专名\n", encoding="utf-8")
    result = build_domain_vocabulary(
        packs=("vibe-coding", "video-gen"),
        existing_hotwords_path=hot,
        max_terms=200,
    )
    terms = result["terms"]
    assert terms[:3] == ["Hermass", "自定义专名"] or terms[:2] == ["Hermass", "自定义专名"]
    assert len(terms) <= 200
    lowered = [t.lower() for t in terms]
    assert len(lowered) == len(set(lowered))
    assert "LTX" in terms or "ltx" in lowered
    assert "GitHub" in terms or "github" in lowered
    assert any("口播" in t for t in terms)  # manifest aliases/titles auto-collected
    assert len(DEFAULT_DOMAIN_PACKS["vibe-coding"]) > 10

    capped = build_domain_vocabulary(
        packs=("vibe-coding", "video-gen"),
        existing_hotwords_path=hot,
        max_terms=25,
    )
    assert len(capped["terms"]) == 25
    assert capped["truncated"] is True


def test_sync_vocabulary_dry_run_touches_nothing(tmp_path):
    from workbench_action.voice.vocabulary_sync import sync_vocabulary

    hot = tmp_path / "hotwords.txt"
    rep = tmp_path / "replacements.txt"
    hot.write_text("Hermass\n", encoding="utf-8")
    out = sync_vocabulary(
        packs=("video-gen",),
        hotwords_path=hot,
        replacements_path=rep,
        add_replacements=["赫尔玛斯=>Hermass"],
        dry_run=True,
        install_hex=True,
    )
    assert out["dry_run"] is True and out["would_add_count"] > 0
    assert hot.read_text("utf-8") == "Hermass\n"
    assert not rep.exists()


def test_sync_vocabulary_writes_files_backs_up_and_syncs_fake_hex(tmp_path):
    from workbench_action.voice.vocabulary_sync import sync_vocabulary

    hot = tmp_path / "hotwords.txt"
    rep = tmp_path / "replacements.txt"
    hot.write_text("# 原注释\nHermass\n旧词\n", encoding="utf-8")
    rep.write_text("# 旧替换\n旧错词 => 旧正词\n", encoding="utf-8")

    # Fake hex CLI script recording vocabulary add calls (real subprocess chain).
    state_file = tmp_path / "hex-added.txt"
    fake_hex = tmp_path / "fake-hex"
    fake_hex.write_text(
        "#!/bin/bash\n"
        "if [ \"$1\" = \"vocabulary\" ] && [ \"$2\" = \"list\" ]; then\n"
        "  echo \"hermass\"\n"
        "  exit 0\n"
        "fi\n"
        "if [ \"$1\" = \"vocabulary\" ] && [ \"$2\" = \"add\" ]; then\n"
        f"  echo \"$3\" >> {str(state_file)!r}\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_hex.chmod(0o755)

    out = sync_vocabulary(
        packs=("video-gen",),
        hotwords_path=hot,
        replacements_path=rep,
        add_replacements=["赫尔玛斯=>Hermass", "赫尔玛斯=>Hermass", "坏\n词=>X"],
        max_terms=200,
        install_hex=True,
        hex_bin=str(fake_hex),
    )
    assert out["hex_returncode"] == 0, out
    assert (tmp_path / "hotwords.txt.bak").read_text("utf-8") == "# 原注释\nHermass\n旧词\n"
    lines = [l.strip() for l in hot.read_text("utf-8").splitlines() if l.strip()]
    assert lines[0] == "# 原注释" and lines[1] == "Hermass" and "旧词" in lines
    assert len(out["terms"]) <= 200

    rep_text = rep.read_text("utf-8")
    assert "旧错词 => 旧正词" in rep_text
    assert rep_text.count("赫尔玛斯 => Hermass") == 1
    assert "坏" not in rep_text  # invalid newline-containing wrong string skipped
    assert out["replacements_added"] == ["赫尔玛斯 => Hermass"]
    assert (tmp_path / "replacements.txt.bak").is_file()

    added_by_hex = state_file.read_text("utf-8").splitlines()
    assert "Hermass" not in added_by_hex  # already in hex vocabulary list
    assert out["hex_added"] > 0 and len(added_by_hex) == out["hex_added"]


# ---------- 3. Async serial execution daemon & artifact reveal ----------


class _FakeClientQueue:
    def __init__(self, drafts):
        self._drafts = list(drafts)

    def listen(self, timeout_s):
        if self._drafts:
            return self._drafts.pop(0)
        time.sleep(0.01)
        return None


def test_async_daemon_does_not_block_next_draft_and_executes_serially(tmp_path):
    gate = threading.Event()
    order = []
    overlaps = []
    active = [0]
    active_lock = threading.Lock()
    revealed = []
    notes = []

    def fake_exec(workflow, run_id, input_hash):
        with active_lock:
            active[0] += 1
            if active[0] > 1:
                overlaps.append(("overlap", workflow.workflow_id))
        order.append(f"start:{workflow.workflow_id}")
        if workflow.workflow_id == "V02":
            gate.wait(timeout=5)
        time.sleep(0.02)
        order.append(f"end:{workflow.workflow_id}")
        with active_lock:
            active[0] -= 1
        return {
            "detail": {"artifact_path": f"/tmp/fake-{workflow.workflow_id}-{run_id}.mp4"},
            "readback": {"verified": True, "independent": True},
        }

    service = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=fake_exec,
    )
    daemon = VoiceCommandDaemon(
        service=service,
        confirm_fn=lambda p: True,
        notify_fn=lambda t, m: notes.append((t, m)),
        reveal_fn=lambda p: revealed.append(p),
        async_execute=True,
    )

    t0 = time.monotonic()
    r1 = daemon.process_draft({"draft_id": "a", "text": "帮我生成一段3秒视频：纸船"})
    assert r1["status"] == "queued_for_execution"
    assert time.monotonic() - t0 < 0.5  # returned immediately while render blocked on gate

    # Next command (V01 read-only health) is accepted and can finish even while V02 blocked?
    # With serial worker V01 waits in queue for V02; main loop itself is NOT blocked.
    r2 = daemon.process_draft({"draft_id": "b", "text": "检查一下本地视频引擎状态"})
    assert r2["status"] == "queued_for_execution"

    # Drain with short timeout while gate still closed -> V02 still running.
    remaining = daemon.drain(timeout_s=0.1)
    assert remaining >= 1
    gate.set()
    remaining_after = daemon.drain(timeout_s=5.0)
    assert remaining_after == 0
    assert overlaps == []  # serial worker never overlaps renders
    assert order[0].startswith("start:V02")
    assert order.index("end:V02") < order.index("start:V01")
    assert len(revealed) == 2
    done_notes = [n for n in notes if "已完成" in n[0]]
    assert len(done_notes) == 2


def test_daemon_does_not_reveal_on_failure_and_close_waits_for_queued(tmp_path):
    revealed = []
    notes = []
    finished = threading.Event()

    def failing_exec(workflow, run_id, input_hash):
        time.sleep(0.15)
        finished.set()
        return {"detail": {}, "readback": {"verified": False, "reason": "bad"}}

    service = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=failing_exec,
    )
    daemon = VoiceCommandDaemon(
        service=service,
        confirm_fn=lambda p: True,
        notify_fn=lambda t, m: notes.append((t, m)),
        reveal_fn=lambda p: revealed.append(p),
        async_execute=True,
    )
    daemon.process_draft({"draft_id": "c", "text": "生成一段3秒视频：纸船"})
    daemon.close()  # must wait for queued job to finish before returning
    assert finished.is_set()
    assert revealed == []  # failed readback never revealed as success


def test_run_forever_drains_queued_jobs_on_max_drafts_exit(tmp_path):
    order = []

    def slow_exec(workflow, run_id, input_hash):
        time.sleep(0.1)
        order.append(workflow.workflow_id)
        return {"detail": {}, "readback": {"verified": True, "independent": True}}

    service = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl",
        pending_dir=tmp_path / "p",
        mismatch_path=tmp_path / "m.jsonl",
        executor=slow_exec,
    )
    client = _FakeClientQueue([{"draft_id": "q1", "text": "生成一段3秒视频：纸船"}])
    daemon = VoiceCommandDaemon(
        client=client,
        service=service,
        confirm_fn=lambda p: True,
        notify_fn=lambda t, m: None,
        reveal_fn=lambda p: None,
        async_execute=True,
    )
    count = daemon.run_forever(max_drafts=1, poll_timeout_s=0.05)
    assert count == 1
    assert order == ["V02"]  # run_forever shutdown waited for background render


def test_default_reveal_uses_open_dash_r_and_respects_env(monkeypatch):
    from workbench_action.voice import local_runner as lr

    calls = []
    monkeypatch.setattr(lr.subprocess, "run", lambda argv, **kw: calls.append(argv) or None)
    monkeypatch.setenv("WORKBENCH_VOICE_REVEAL_ARTIFACT", "1")
    lr.default_reveal_artifact("/tmp/a b.mp4")
    assert calls == [["open", "-R", "/tmp/a b.mp4"]]

    monkeypatch.setenv("WORKBENCH_VOICE_REVEAL_ARTIFACT", "0")
    lr.default_reveal_artifact("/tmp/should-not-open.mp4")
    assert len(calls) == 1


def test_cli_daemon_flags_passed_to_daemon(monkeypatch, capsys):
    from workbench_action.voice import cli as voice_cli

    captured = {}

    class FakeDaemon:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def run_forever(self, **kwargs):
            captured["run_kwargs"] = kwargs
            return 0

    monkeypatch.setattr("workbench_action.voice.local_runner.VoiceCommandDaemon", FakeDaemon)
    rc = voice_cli.main(["daemon", "foreground", "--once", "--sync", "--no-reveal"])
    assert rc == 0
    assert captured.get("async_execute") is False
    assert captured.get("reveal_disabled") is True or captured.get("reveal_fn") is not None

    rc2 = voice_cli.main(["daemon", "foreground"])
    assert rc2 == 0
    assert captured.get("async_execute") is True


def test_domain_packs_have_priority_over_manifest_aliases_within_200(tmp_path):
    from workbench_action.voice.vocabulary_sync import build_domain_vocabulary

    hot = tmp_path / "hotwords.txt"
    # Simulate a realistic user hotword list of ~133 words with no overlap with packs.
    hot.write_text("\n".join(f"既有专有名词{i:03d}" for i in range(133)) + "\n", encoding="utf-8")
    out = build_domain_vocabulary(
        packs=("vibe-coding", "video-gen", "quant"),
        existing_hotwords_path=hot,
        max_terms=200,
    )
    terms = set(out["terms"])
    # Core domain terms must survive the 200 cap before manifest alias phrases.
    for required in ("Seedance", "ComfyUI", "Phosphene", "TypeScript", "FastAPI", "DuckDB"):
        assert required in terms, f"{required} squeezed out by lower-priority aliases"
    assert out["truncated"] is True  # manifest aliases exceed remaining budget


def test_v02_bare_spoken_id_command_falls_back_to_default_prompt():
    from workbench_action.voice.param_extraction import extract_workflow_params

    catalog = WorkflowCatalog()
    wf = catalog.get("V02")
    out = extract_workflow_params(wf, "执行 V零二")
    assert out["input"]["prompt"] == wf.workflow_input["prompt"]
    assert any("默认提示词" in w for w in out["warnings"])
    prompt_item = next(p for p in out["parsed_params"] if p["field"] == "prompt")
    assert prompt_item["source"] == "manifest_default"
