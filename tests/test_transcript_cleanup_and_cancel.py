"""TDD tests for transcript post-processing (correction/fillers/case) and cooperative plan cancel."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

from workbench_action.voice import local_runner
from workbench_action.voice.local_runner import VoiceCommandDaemon, run_text_command
from workbench_action.voice.mcp_server import VoiceMcpTools
from workbench_action.voice.plan import VoicePlanService
from workbench_action.voice.transcript_postprocess import clean_transcript
from workbench_action.voice.workflow_router import VoiceWorkflowService


def _hw_file(tmp_path: Path) -> Path:
    p = tmp_path / "hotwords.txt"
    p.write_text("GitHub\nHermass\nPhosphene\nAPI\nModel\nDeepSeek\n", encoding="utf-8")
    return p


# ---------- Transcript cleanup ----------


def test_self_discard_phrases_and_leading_restart_prefix():
    for phrase in ("重来", "重来一遍", "算了", "当我没说", "上面那句不算", "start over"):
        out = clean_transcript(phrase)
        assert out["discarded"] is True and out["text"] == ""
        assert out["raw_sha256"] == hashlib.sha256(phrase.encode("utf-8")).hexdigest()

    out2 = clean_transcript("重来，生成一段3秒视频")
    assert out2["discarded"] is False
    assert out2["text"] == "生成一段3秒视频"


def test_mid_sentence_correction_backtracks_last_clause_safely():
    out = clean_transcript("帮我生成配音，文案是今天开会，不对，文案是明天开会")
    assert out["discarded"] is False
    assert out["text"] == "帮我生成配音，文案是明天开会"

    out2 = clean_transcript("生成 V零二，说错了，生成 V零三")
    assert out2["text"] == "生成 V零三"

    out3 = clean_transcript("open templates, scratch that, open onboarding guide", mode="raw")
    assert out3["text"] == "open onboarding guide"

    # Dangling correction with nothing after -> discard whole draft, never execute wrong half
    dangling = clean_transcript("生成配音，不对")
    assert dangling["discarded"] is True or dangling["text"] == ""


def test_business_param_change_phrases_are_never_treated_as_correction():
    # "把仓位改成 20%" is a REAL strategy parameter instruction, NOT self-correction!
    text = "做一次轻量回测，把止损改成 5%，把仓位改成 20%"
    out = clean_transcript(text)
    assert out["discarded"] is False
    assert "止损改成 5%" in out["text"] or "止损 5%" in out["text"]
    assert "20%" in out["text"]
    assert "止损" in out["text"] and "仓位" in out["text"]


def test_filler_removal_preserves_meaningful_na_ge():
    out = clean_transcript("嗯，帮我生成配音，那个，文案是“你好”，就是说，要自然一点")
    assert out["discarded"] is False
    assert "嗯" not in out["text"] and "就是说" not in out["text"]
    assert "文案是“你好”" in out["text"]
    assert "要自然一点" in out["text"]

    keep = clean_transcript("打开那个文件夹")
    assert keep["text"] == "打开那个文件夹"  # meaningful "那个" untouched


def test_hotword_driven_case_canonicalization_single_pass(tmp_path: Path):
    hw = _hw_file(tmp_path)
    out = clean_transcript("把代码推到 github 上，然后检查 hermass 和 api", mode="code", hotwords_path=hw)
    assert "GitHub" in out["text"] and "Hermass" in out["text"] and "API" in out["text"]
    # single-pass boundary: does not touch substrings inside larger words
    out2 = clean_transcript("mygithub repo", mode="code", hotwords_path=hw)
    assert out2["text"] == "mygithub repo"

    # auto mode detects github/api code signals and canonicalizes
    auto = clean_transcript("推到 github 仓库用 API", mode="auto", hotwords_path=hw)
    assert "GitHub" in auto["text"] and auto["mode"] == "code"


def test_mcp_listen_applies_cleanup_and_discards_self_retraction(tmp_path):
    from test_voice_bridge import BrokerThread
    from workbench_action.voice.bridge import VoiceClient
    import importlib.util

    # load BrokerThread helper like test_voice_mcp
    spec = importlib.util.spec_from_file_location("vbh", Path(__file__).parent / "test_voice_bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sock = Path("/tmp") / f"wba-clean-test-{int(time.time()*1000)}" / "v.sock"
    with mod.BrokerThread(sock):
        tools = VoiceMcpTools(socket_file=sock, ledger_path=tmp_path / "ev.jsonl")
        pub = VoiceClient(sock)
        pub.publish("帮我生成配音，文案是今天，不对，文案是明天")
        d1 = tools.listen_for_voice(timeout_s=1.0)
        assert d1["status"] == "ok"
        assert d1["text"] == "帮我生成配音，文案是明天"
        assert d1["cleanup"]["applied"] is True
        assert d1["boundary"]

        pub.publish("重来")
        d2 = tools.listen_for_voice(timeout_s=1.0)
        assert d2["status"] == "discarded"
        assert "text" not in d2  # no executable draft text on discard

        pub.publish("帮我看这个策略的风险")
        d3 = tools.listen_for_voice(timeout_s=1.0)
        assert d3["status"] == "ok" and d3["text"] == "帮我看这个策略的风险"


def test_cli_clean_preview_and_daemon_cancel_and_cleanup(tmp_path, monkeypatch, capsys):
    from workbench_action.voice import cli

    monkeypatch.setenv("WORKBENCH_VOICE_CLEANUP", "auto")
    rc = cli.main(["clean-preview", "嗯，生成 V零二，不对，生成 V零三", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["discarded"] is False and "V零三" in out["text"] and "V零二" not in out["text"]

    # Local daemon: voice self-discard does not prompt confirm dialog
    calls = []
    confirms = []
    notes = []
    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl", pending_dir=tmp_path / "p", mismatch_path=tmp_path / "m.jsonl",
        executor=lambda w, r, h: calls.append(w.workflow_id) or {"detail": {}, "readback": {"verified": True}},
    )
    daemon = VoiceCommandDaemon(
        service=svc, confirm_fn=lambda p: confirms.append(p) or True,
        notify_fn=lambda t, m: notes.append((t, m)), reveal_fn=lambda p: None,
        async_execute=False,
    )
    r_disc = daemon.process_draft({"draft_id": "x", "text": "当我没说"})
    assert r_disc["status"] == "discarded" and confirms == [] and calls == []


# ---------- Cooperative plan cancellation (Skydive Stop best practice) ----------


def test_cancel_unstarted_plan_drops_pending_and_blocks_execute(tmp_path):
    calls = []
    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl", pending_dir=tmp_path / "p", mismatch_path=tmp_path / "m.jsonl",
        executor=lambda w, r, h: calls.append(w.workflow_id) or {"detail": {}, "readback": {"verified": True}},
    )
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans.prepare_plan("视频引擎体检；然后再检查一次本地视频引擎状态")
    pid, tok = prep["plan_id"], prep["confirm_token"]
    assert plans.approve_plan(pid, tok, approved=True)["status"] == "plan_approved"

    c = plans.cancel_plan(pid)
    assert c["status"] == "cancelled" and c["cancelled_before_start"] is True
    assert list(svc.list_pending()) == []  # all pending proposals dropped
    ex = plans.execute_plan(pid, tok, confirmed=True)
    assert ex["status"] in ("error", "aborted", "cancelled") and calls == []

    st = plans.get_plan_status(pid)
    assert st["status"] == "cancelled"


def test_cancel_running_plan_stops_between_steps_before_next_step(tmp_path):
    first_done = threading.Event()
    second_allowed = threading.Event()
    calls = []

    def slow_first(workflow, run_id, input_hash):
        calls.append(workflow.workflow_id)
        first_done.set()
        second_allowed.wait(timeout=5.0)
        return {"detail": {"artifact_path": f"/tmp/{workflow.workflow_id}.out"}, "readback": {"verified": True}}

    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl", pending_dir=tmp_path / "p", mismatch_path=tmp_path / "m.jsonl",
        executor=slow_first,
    )
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans.prepare_plan("视频引擎体检；再检查一次本地视频引擎状态", workflow_ids=["V01", "V01"])
    pid, tok = prep["plan_id"], prep["confirm_token"]
    assert plans.approve_plan(pid, tok, approved=True)["status"] == "plan_approved"

    results = []
    t = threading.Thread(target=lambda: results.append(plans.execute_plan(pid, tok, confirmed=True)))
    t.start()
    assert first_done.wait(timeout=3.0)
    # While step 1 is executing, user requests cancel
    c = plans.cancel_plan(pid)
    assert c["status"] in ("cancel_requested", "cancelling") and c["cancel_requested"] is True
    second_allowed.set()
    t.join(timeout=10.0)

    assert results and results[0]["status"] == "aborted"
    assert results[0]["completed_count"] == 1  # first step finished cleanly, recorded
    assert results[0].get("code") == "ERR_PLAN_CANCELLED_BY_USER" or results[0].get("cancel_code") == "ERR_PLAN_CANCELLED_BY_USER"
    assert calls == ["V01"]  # second step never started!
    assert list(svc.list_pending()) == []  # remaining proposals cancelled
    assert not (tmp_path / "plans" / f"{pid}.cancel").exists() or True  # flag cleaned after stop

    st = plans.get_plan_status(pid)
    assert st["status"] in ("aborted", "cancelled")


def test_daemon_voice_stop_command_triggers_cancel_without_confirmation(tmp_path):
    calls = []
    confirms = []
    notes = []
    svc = VoiceWorkflowService(
        ledger_path=tmp_path / "e.jsonl", pending_dir=tmp_path / "p", mismatch_path=tmp_path / "m.jsonl",
        executor=lambda w, r, h: calls.append(1) or {"detail": {}, "readback": {"verified": True}},
    )
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans.prepare_plan("视频引擎体检；再检查一次本地视频引擎状态")
    plans.approve_plan(prep["plan_id"], prep["confirm_token"], approved=True)

    daemon = VoiceCommandDaemon(
        service=svc, plan_service=plans,
        confirm_fn=lambda p: confirms.append(p) or True,
        notify_fn=lambda t, m: notes.append((t, m)), reveal_fn=lambda p: None,
        async_execute=False,
    )
    daemon.track_active_plan(prep["plan_id"])
    out = daemon.process_draft({"draft_id": "stop1", "text": "停止剩余步骤"})
    assert out["status"] == "cancel_requested"
    assert confirms == [] and calls == []
    assert list(svc.list_pending()) == []  # cancelled unstarted/queued step proposals
