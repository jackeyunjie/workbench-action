"""TDD tests for multi-step voice plan orchestration (fail-stop, pre-bound grants, no R3)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from workbench_action.voice.mcp_server import VoiceMcpTools
from workbench_action.voice.plan import VoicePlanService, split_plan_clauses
from workbench_action.voice.workflow_router import VoiceWorkflowService

VIDEO_MANIFEST = Path(__file__).resolve().parents[1] / "workflows" / "video" / "v1" / "manifest.json"


def _make_service(tmp_path: Path, calls: list, fail_at_call: set[int] | None = None):
    fail_at_call = fail_at_call or set()

    def executor(workflow, run_id, input_hash):
        calls.append({"workflow_id": workflow.workflow_id, "run_id": run_id, "input": dict(workflow.workflow_input)})
        idx = len(calls)
        if idx in fail_at_call:
            return {"status": "failed", "detail": {}, "readback": {"verified": False}}
        return {
            "status": "completed",
            "detail": {"artifact_path": f"/tmp/fake-artifact-{workflow.workflow_id}-{idx}.bin", "n": idx},
            "readback": {"verified": True, "method": "fake"},
        }

    svc = VoiceWorkflowService(
        manifest_paths=[VIDEO_MANIFEST],
        ledger_path=tmp_path / "ledger.jsonl",
        pending_dir=tmp_path / "pending",
        mismatch_path=tmp_path / "mismatches.jsonl",
        executor=executor,
    )
    return svc


def test_split_plan_clauses_quote_and_paren_aware():
    clauses = split_plan_clauses("生成配音，文案是“你好，然后世界；不要怕”；然后把这个文案做成口播成片")
    assert len(clauses) == 2
    assert "你好，然后世界；不要怕" in clauses[0]
    assert clauses[1].startswith("把这个文案做成口播成片") or "口播成片" in clauses[1]

    assert split_plan_clauses("只生成一段配音") == ["只生成一段配音"]
    assert len(split_plan_clauses("第一（注：然后不算）；第二：生成配音；最后做口播成片")) == 3


def test_prepare_plan_inherits_text_and_never_logs_raw_transcript(tmp_path):
    calls: list = []
    svc = _make_service(tmp_path, calls)
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    text = "生成旁白配音，文案是“小步测试再放大”；然后用这段文案做成口播成片，竖屏"
    out = plans.prepare_plan(text, draft_id="draft-123")
    assert out["status"] == "needs_confirmation", out
    assert out["step_count"] == 2
    assert [s["workflow_id"] for s in out["steps"]] == ["V03", "V04"]
    assert out["grant_required"] is True and out["max_risk_code"] == "R2"
    s0_in = out["steps"][0]["proposed_action"]["input"]
    s1_in = out["steps"][1]["proposed_action"]["input"]
    assert s0_in["text"] == "小步测试再放大"
    assert s1_in["text"] == "小步测试再放大"
    assert out["steps"][1]["bindings"][0]["from_step"] == 0
    assert out["confirmation"]["title"]
    # plan_id 与 plan confirm_token 暴露给调用方；内部每步 confirm_token 不外泄
    assert isinstance(out["confirm_token"], str) and len(out["confirm_token"]) >= 20
    assert "confirm_token" not in out["steps"][0]

    ledger_text = (tmp_path / "ledger.jsonl").read_text("utf-8")
    assert "voice_plan_proposed" in ledger_text
    assert "小步测试再放大" not in ledger_text  # raw voice text / prompt never logged
    # plan file is 0600
    plan_file = next((tmp_path / "plans").glob("plan-*.json"))
    assert stat.S_IMODE(plan_file.stat().st_mode) == 0o600
    assert calls == []  # prepare never executes


def test_plan_requires_approve_then_executes_once_in_order(tmp_path):
    calls: list = []
    svc = _make_service(tmp_path, calls)
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans.prepare_plan("生成旁白配音，文案是“测试文案甲”；然后用这段文案做成口播成片，竖屏", draft_id=None)
    pid = prep["plan_id"]
    tok = prep["confirm_token"]

    # cannot execute before approval
    r0 = plans.execute_plan(pid, tok, confirmed=True)
    assert r0["status"] == "awaiting_grant" and r0["code"] == "ERR_PLAN_GRANT_REQUIRED"
    assert calls == []

    # bad token & unconfirmed gates
    assert plans.approve_plan(pid, "wrong-token", approved=True)["code"] == "ERR_PLAN_CONFIRMATION_TOKEN"
    assert plans.approve_plan(pid, tok, approved=False)["status"] == "awaiting_confirmation"
    assert plans.execute_plan(pid, "wrong", confirmed=True)["code"] == "ERR_PLAN_CONFIRMATION_TOKEN"

    ap = plans.approve_plan(pid, tok, approved=True, ttl_s=300)
    assert ap["status"] == "plan_approved", ap
    assert "grants" not in ap or ap.get("grants") is None  # grants stay internal

    ex = plans.execute_plan(pid, tok, confirmed=True)
    assert ex["status"] == "completed", ex
    assert ex["readback"]["verified"] is True and ex["completed_count"] == 2
    assert [c["workflow_id"] for c in calls] == ["V03", "V04"]
    assert calls[1]["input"]["text"] == "测试文案甲"

    # single-use plan: second execute refused, no duplicate side effects
    ex2 = plans.execute_plan(pid, tok, confirmed=True)
    assert ex2["status"] == "error" and ex2["code"] == "ERR_PLAN_CONSUMED"
    assert len(calls) == 2


def test_pure_r1_plan_also_requires_plan_approval(tmp_path):
    calls: list = []
    svc = _make_service(tmp_path, calls)
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans.prepare_plan("视频引擎体检；然后再检查一次本地视频引擎状态")
    assert prep["status"] == "needs_confirmation" and prep["grant_required"] is False
    assert plans.execute_plan(prep["plan_id"], prep["confirm_token"], confirmed=True)["status"] == "awaiting_grant"
    assert plans.approve_plan(prep["plan_id"], prep["confirm_token"], approved=True)["status"] == "plan_approved"
    done = plans.execute_plan(prep["plan_id"], prep["confirm_token"], confirmed=True)
    assert done["status"] == "completed" and len(calls) == 2


def test_plan_rejects_r3_and_cleans_orphan_pendings(tmp_path):
    calls: list = []
    svc = _make_service(tmp_path, calls)
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    out = plans.prepare_plan("生成一段3秒视频；然后发布视频到抖音")
    assert out["status"] == "manual_takeover"
    assert out["failed_step_index"] == 1
    assert out["executable"] is False
    assert list(svc.list_pending()) == []
    assert list((tmp_path / "pending").glob("*.json")) == []
    assert not list((tmp_path / "plans").glob("*.json"))

    out2 = plans.prepare_plan("；".join(["视频引擎体检"] * 7))
    assert out2["code"] == "ERR_PLAN_TOO_MANY_STEPS"

    out3 = plans.prepare_plan("视频引擎体检；然后给我说一段完全匹配不上的奇怪指令zzzqqq")
    assert out3["status"] in ("no_match", "ambiguous")
    assert out3["failed_step_index"] == 1
    assert list(svc.list_pending()) == []


def test_plan_fail_stop_aborts_remaining_steps_and_cancels_them(tmp_path):
    calls: list = []
    svc = _make_service(tmp_path, calls, fail_at_call={2})
    plans = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans.prepare_plan("视频引擎体检；生成旁白配音，文案是“第二段文案”；然后用这段文案做成口播成片")
    assert prep["status"] == "needs_confirmation" and prep["step_count"] == 3
    all_run_ids = [p["run_id"] for p in svc.list_pending()]
    assert len(all_run_ids) == 3

    assert plans.approve_plan(prep["plan_id"], prep["confirm_token"], approved=True)["status"] == "plan_approved"
    ex = plans.execute_plan(prep["plan_id"], prep["confirm_token"], confirmed=True)
    assert ex["status"] == "aborted"
    assert ex["aborted_at_step"] == 1
    assert ex["completed_count"] == 1
    assert [c["workflow_id"] for c in calls] == ["V01", "V03"]  # V04 never executed
    assert ex["skipped_steps"][0]["status"] == "skipped"
    # remaining third step proposal removed so it cannot be executed piecemeal
    remaining_ids = {p["run_id"] for p in svc.list_pending()}
    assert all(r not in remaining_ids for r in all_run_ids)
    assert "voice_plan_aborted" in (tmp_path / "ledger.jsonl").read_text("utf-8")


def test_plan_persists_across_instances_and_mcp_tools_surface(tmp_path):
    calls: list = []
    svc = _make_service(tmp_path, calls)
    plans1 = VoicePlanService(svc, plan_dir=tmp_path / "plans")
    prep = plans1.prepare_plan("视频引擎体检；然后再检查一次本地视频引擎状态")
    pid, tok = prep["plan_id"], prep["confirm_token"]

    # Fresh service instances over same paths (simulates MCP restart)
    calls2: list = []
    svc2 = _make_service(tmp_path, calls2)
    plans2 = VoicePlanService(svc2, plan_dir=tmp_path / "plans")
    assert plans2.approve_plan(pid, tok, approved=True)["status"] == "plan_approved"
    out = plans2.execute_plan(pid, tok, confirmed=True)
    assert out["status"] == "completed" and len(calls2) == 2

    # MCP surface exposes all three tools and enforces gates
    mcp_tools = VoiceMcpTools(workflow_service=svc2, plan_service=VoicePlanService(svc2, plan_dir=tmp_path / "plans_m"))
    p_m = mcp_tools.prepare_voice_plan("视频引擎体检；然后再检查一次本地视频引擎状态")
    assert p_m["status"] == "needs_confirmation"
    assert mcp_tools.execute_voice_plan(p_m["plan_id"], p_m["confirm_token"], confirmed=True)["status"] == "awaiting_grant"
    assert mcp_tools.approve_voice_plan(p_m["plan_id"], p_m["confirm_token"], approved=True)["status"] == "plan_approved"
    assert mcp_tools.execute_voice_plan(p_m["plan_id"], p_m["confirm_token"], confirmed=True)["status"] == "completed"


def test_cli_plan_subcommands(monkeypatch, tmp_path, capsys):
    from workbench_action.voice import cli

    monkeypatch.setenv("WORKBENCH_VOICE_EVIDENCE", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv("WORKBENCH_VOICE_PENDING_DIR", str(tmp_path / "pending"))
    monkeypatch.setenv("WORKBENCH_VOICE_MISMATCHES", str(tmp_path / "mismatches.jsonl"))

    rc = cli.main(["plan-prepare", "视频引擎体检；再检查一次本地视频引擎状态", "--json"])
    assert rc == 0
    prep = json.loads(capsys.readouterr().out)
    assert prep["status"] == "needs_confirmation"

    rc_no = cli.main(["plan-approve", "--plan-id", prep["plan_id"], "--confirm-token", prep["confirm_token"]])
    assert rc_no == 3
    capsys.readouterr()

    rc_ap = cli.main(["plan-approve", "--plan-id", prep["plan_id"], "--confirm-token", prep["confirm_token"], "--approved"])
    assert rc_ap == 0
    assert json.loads(capsys.readouterr().out)["status"] == "plan_approved"

    seen = {}
    from workbench_action.voice.plan import VoicePlanService

    def fake_exec(self, plan_id, confirm_token, confirmed=False):
        seen.update({"plan_id": plan_id, "token": confirm_token, "confirmed": confirmed})
        return {"status": "completed"}

    monkeypatch.setattr(VoicePlanService, "execute_plan", fake_exec)
    rc_ex = cli.main(["plan-execute", "--plan-id", prep["plan_id"], "--confirm-token", prep["confirm_token"], "--confirmed"])
    assert rc_ex == 0
    assert seen == {"plan_id": prep["plan_id"], "token": prep["confirm_token"], "confirmed": True}
