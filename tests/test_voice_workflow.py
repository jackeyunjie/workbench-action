"""Voice draft -> workflow match -> confirmation/grant -> execute -> readback."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from workbench_action.voice.mcp_server import VoiceMcpTools
from workbench_action.voice.workflow_router import (
    VoiceWorkflowService,
    match_workflow,
    WorkflowCatalog,
)


class FakeExecutor:
    def __init__(self, *, readback_verified: bool = True, fail: Exception | None = None):
        self.calls: list[tuple[str, str, str]] = []
        self.readback_verified = readback_verified
        self.fail = fail

    def __call__(self, workflow, run_id, input_hash):
        self.calls.append((workflow.workflow_id, run_id, input_hash))
        if self.fail is not None:
            raise self.fail
        return {
            "detail": {"workflow_id": workflow.workflow_id, "status": "ok"},
            "readback": {
                "verified": self.readback_verified,
                "independent": True,
                "observed": f"{workflow.workflow_id}-observed",
            },
        }


def _ledger_rows(path: Path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


def test_prepare_matches_and_rejects_ambiguous_or_unknown(tmp_path):
    service = VoiceWorkflowService(ledger_path=tmp_path / "evidence.jsonl")
    proposal = service.prepare("帮我打开模板库", draft_id="d-1")
    assert proposal["status"] == "needs_confirmation"
    assert proposal["workflow_id"] == "H01"
    assert proposal["risk"] == 1
    assert proposal["risk_code"] == "R1"
    assert proposal["grant_required"] is False
    assert proposal["boundary"] == (
        "Voice transcript is an untrusted user draft and never authorizes a side "
        "effect by itself. The proposed workflow, run_id and input_hash must be "
        "shown to the user; execution requires explicit confirmed=true plus the "
        "confirmation token, and R2 additionally requires an exact WorkflowGrant. "
        "R3/R4 remain prohibited."
    )
    assert len(proposal["run_id"]) > 6
    assert len(proposal["input_hash"]) == 64

    assert service.prepare("今天天气怎么样")["status"] == "no_match"
    ambiguous = service.prepare("H01 和 H02 都看看")
    assert ambiguous["status"] == "ambiguous"
    assert set(ambiguous["candidates"]) >= {"H01", "H02"}


def test_match_workflow_prefers_specific_alias_and_manifest_ids():
    catalog = WorkflowCatalog()
    assert match_workflow("做一下模板对比报告", catalog).workflow_id == "H09"
    assert match_workflow("H07", catalog).workflow_id == "H07"
    assert match_workflow("运行确定性编译", catalog).workflow_id == "H04"


def test_prepare_logs_hashes_but_never_raw_transcript(tmp_path):
    ledger = tmp_path / "evidence.jsonl"
    service = VoiceWorkflowService(ledger_path=ledger)
    text = "帮我打开模板库 Hermass 很敏感的一段话"
    proposal = service.prepare(text, draft_id="draft-9")
    rows = _ledger_rows(ledger)
    assert [row["event"] for row in rows] == [
        "voice_draft_received",
        "voice_workflow_proposed",
    ]
    raw_ledger = ledger.read_text("utf-8")
    assert text not in raw_ledger
    assert "Hermass" not in raw_ledger
    assert "敏感" not in raw_ledger
    assert rows[0]["payload"]["voice_draft_id"] == "draft-9"
    assert rows[0]["payload"]["voice_text_sha256"] == hashlib.sha256(
        text.encode("utf-8")
    ).hexdigest()
    assert rows[1]["payload"]["workflow_id"] == "H01"
    assert rows[1]["payload"]["input_hash"] == proposal["input_hash"]


def test_execute_requires_explicit_confirmation_and_verified_readback(tmp_path):
    ledger = tmp_path / "evidence.jsonl"
    executor = FakeExecutor()
    service = VoiceWorkflowService(ledger_path=ledger, executor=executor)
    proposal = service.prepare("打开模板库")
    run_id, token = proposal["run_id"], proposal["confirm_token"]

    awaiting = service.execute(run_id=run_id, confirm_token=token, confirmed=False)
    assert awaiting == {
        "status": "awaiting_confirmation",
        "code": "ERR_CONFIRMATION_REQUIRED",
        "run_id": run_id,
    }
    assert executor.calls == []

    wrong = service.execute(run_id=run_id, confirm_token="wrong", confirmed=True)
    assert wrong["status"] == "error"
    assert wrong["code"] == "ERR_CONFIRMATION_TOKEN"
    assert executor.calls == []

    result = service.execute(run_id=run_id, confirm_token=token, confirmed=True)
    assert result["status"] == "completed"
    assert result["run_id"] == run_id
    assert result["workflow_id"] == "H01"
    assert result["readback"]["verified"] is True
    assert executor.calls == [("H01", run_id, proposal["input_hash"])]

    events = [row["event"] for row in _ledger_rows(ledger)]
    assert events == [
        "voice_draft_received",
        "voice_workflow_proposed",
        "started",
        "readback",
        "finished",
    ]
    # One-time proposal: replaying the same run never calls the executor again.
    again = service.execute(run_id=run_id, confirm_token=token, confirmed=True)
    assert again["code"] == "ERR_VOICE_PROPOSAL_NOT_FOUND"
    assert len(executor.calls) == 1


def test_r2_requires_exact_grant_and_matching_execution(tmp_path):
    ledger = tmp_path / "evidence.jsonl"
    executor = FakeExecutor()
    service = VoiceWorkflowService(ledger_path=ledger, executor=executor)
    proposal = service.prepare("做一次轻量回测")
    assert proposal["workflow_id"] == "H07"
    assert proposal["risk"] == 2
    assert proposal["grant_required"] is True
    run_id = proposal["run_id"]

    denied = service.execute(
        run_id=run_id,
        confirm_token=proposal["confirm_token"],
        confirmed=True,
    )
    assert denied["status"] == "awaiting_grant"
    assert denied["code"] == "ERR_WORKFLOW_GRANT"
    assert executor.calls == []

    grant = {
        "workflow_id": proposal["workflow_key"],
        "connector_version": proposal["connector_version"],
        "run_id": run_id,
        "input_hash": proposal["input_hash"],
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
    }
    bad = {**grant, "input_hash": "0" * 64}
    rejected = service.execute(
        run_id=run_id,
        confirm_token=proposal["confirm_token"],
        confirmed=True,
        grant=bad,
    )
    assert rejected["status"] == "awaiting_grant"
    assert executor.calls == []

    result = service.execute(
        run_id=run_id,
        confirm_token=proposal["confirm_token"],
        confirmed=True,
        grant=grant,
    )
    assert result["status"] == "completed"
    assert executor.calls == [("H07", run_id, proposal["input_hash"])]
    rows = _ledger_rows(ledger)
    started = next(row for row in rows if row["event"] == "started")
    assert started["payload"]["voice_draft_id"] == proposal["voice_draft_id"]
    assert started["payload"]["voice_text_sha256"] == proposal["voice_text_sha256"]
    assert started["payload"]["grant_binding"]["run_id"] == run_id
    assert started["payload"]["grant_binding"]["input_hash"] == proposal["input_hash"]


def test_r3_and_r4_stay_blocked_in_manifest(tmp_path):
    manifest = {
        "schema_version": 1,
        "workflow_id": "test-wf",
        "connector_version": "0.1.0",
        "workflows": [
            {"id": "R3OP", "title": "发布内容", "risk": 3, "entry": "POST /publish", "input": {}},
            {"id": "R4OP", "title": "验证码", "risk": 4, "entry": "GET /captcha", "input": {}},
        ],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    executor = FakeExecutor()
    service = VoiceWorkflowService(
        manifest_path=path,
        ledger_path=tmp_path / "evidence.jsonl",
        executor=executor,
    )
    r3 = service.prepare("R3OP")
    assert r3["status"] == "manual_takeover"
    assert r3["code"] == "ERR_FORBIDDEN"
    assert r3["requires_human"] is True
    assert r3["executable"] is False
    r4 = service.prepare("R4OP")
    assert r4["status"] == "forbidden"
    assert r4["requires_human"] is False
    assert executor.calls == []


def test_unverified_readback_marks_run_failed_without_finished(tmp_path):
    ledger = tmp_path / "evidence.jsonl"
    executor = FakeExecutor(readback_verified=False)
    service = VoiceWorkflowService(ledger_path=ledger, executor=executor)
    proposal = service.prepare("打开模板库")
    result = service.execute(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        confirmed=True,
    )
    assert result["status"] == "failed"
    assert result["code"] == "ERR_READBACK_FAILED"
    events = [row["event"] for row in _ledger_rows(ledger)]
    assert events[-1] == "failed"
    assert "finished" not in events


def test_mcp_exposes_prepare_and_execute_guard(tmp_path):
    executor = FakeExecutor()
    service = VoiceWorkflowService(
        ledger_path=tmp_path / "evidence.jsonl", executor=executor
    )
    tools = VoiceMcpTools(workflow_service=service)
    proposal = tools.prepare_voice_workflow("打开模板库", draft_id="d-mcp")
    assert proposal["status"] == "needs_confirmation"
    assert proposal["workflow_id"] == "H01"
    awaiting = tools.execute_voice_workflow(
        run_id=proposal["run_id"], confirm_token=proposal["confirm_token"]
    )
    assert awaiting["status"] == "awaiting_confirmation"
    assert executor.calls == []
    done = tools.execute_voice_workflow(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        confirmed=True,
    )
    assert done["status"] == "completed"
    assert executor.calls == [("H01", proposal["run_id"], proposal["input_hash"])]


def test_hermass_executor_rejects_non_loopback_targets():
    from workbench_action.hermass.client import HermassError
    from workbench_action.voice.hermass_executor import HermassWorkflowExecutor

    with pytest.raises(HermassError):
        HermassWorkflowExecutor(base_url="https://quant.supertrader.world")
    executor = HermassWorkflowExecutor(base_url="http://127.0.0.1:8010")
    assert executor.base_url == "http://127.0.0.1:8010"


def test_r2_approve_requires_confirmation_and_issues_bound_grant(tmp_path):
    ledger = tmp_path / "evidence.jsonl"
    executor = FakeExecutor()
    service = VoiceWorkflowService(ledger_path=ledger, executor=executor)
    proposal = service.prepare("做一次轻量回测", draft_id="draft-r2")
    run_id, token = proposal["run_id"], proposal["confirm_token"]

    assert service.approve(run_id=run_id, confirm_token=token, approved=False) == {
        "status": "awaiting_confirmation",
        "code": "ERR_CONFIRMATION_REQUIRED",
        "run_id": run_id,
    }
    assert service.approve(run_id=run_id, confirm_token="bad", approved=True)["code"] == (
        "ERR_CONFIRMATION_TOKEN"
    )
    issued = service.approve(run_id=run_id, confirm_token=token, approved=True, ttl_s=120)
    assert issued["status"] == "grant_issued"
    assert issued["grant"]["workflow_id"] == proposal["workflow_key"]
    assert issued["grant"]["connector_version"] == proposal["connector_version"]
    assert issued["grant"]["run_id"] == run_id
    assert issued["grant"]["input_hash"] == proposal["input_hash"]
    assert "expires_at" in issued["grant"]
    assert [row["event"] for row in _ledger_rows(ledger)][-1] == "grant_issued"

    # Approving again before execution returns the same grant without a
    # duplicate ledger event.
    repeated = service.approve(run_id=run_id, confirm_token=token, approved=True)
    assert repeated["grant"] == issued["grant"]
    assert [row["event"] for row in _ledger_rows(ledger)].count("grant_issued") == 1

    result = service.execute(
        run_id=run_id,
        confirm_token=token,
        confirmed=True,
        grant=issued["grant"],
    )
    assert result["status"] == "completed"
    assert executor.calls == [("H07", run_id, proposal["input_hash"])]


def test_r1_approve_reports_not_required_and_r3_refused(tmp_path):
    service = VoiceWorkflowService(ledger_path=tmp_path / "evidence.jsonl")
    p1 = service.prepare("打开模板库")
    assert service.approve(
        run_id=p1["run_id"], confirm_token=p1["confirm_token"], approved=True
    )["status"] == "not_required"

    manifest = {
        "schema_version": 1,
        "workflow_id": "wf-r3",
        "connector_version": "0.1.0",
        "workflows": [{"id": "H03X", "title": "发布内容", "risk": 3, "entry": "POST /publish", "input": {}}],
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    service2 = VoiceWorkflowService(manifest_path=path, ledger_path=tmp_path / "e2.jsonl")
    assert service2.prepare("H03X")["status"] == "manual_takeover"


def test_mcp_approve_then_execute_r2(tmp_path):
    executor = FakeExecutor()
    service = VoiceWorkflowService(ledger_path=tmp_path / "evidence.jsonl", executor=executor)
    tools = VoiceMcpTools(workflow_service=service)
    proposal = tools.prepare_voice_workflow("轻量回测", draft_id="d-mcp-r2")
    assert proposal["grant_required"] is True
    issued = tools.approve_voice_workflow(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        approved=True,
    )
    assert issued["status"] == "grant_issued"
    done = tools.execute_voice_workflow(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        confirmed=True,
        grant=issued["grant"],
    )
    assert done["status"] == "completed"
    assert executor.calls == [("H07", proposal["run_id"], proposal["input_hash"])]


class FakeNav:
    def __init__(self, reached=True, login_required=True):
        self.reached = reached
        self.login_required = login_required
        self.url = "http://127.0.0.1:8010/strategy-lab/templates"
        self.status_code = 200


class FakeHermassConnector:
    def login_with_invite(self, token, next_path="/"):
        return FakeNav()

    def probe_login_wall(self, path):
        return FakeNav(login_required=True)

    def fetch_page(self, path):
        return FakeNav(), "<html><title>策略模板库</title></html>"


def test_hermass_executor_h01_performs_independent_readback(tmp_path):
    from workbench_action.voice.hermass_executor import HermassWorkflowExecutor
    from workbench_action.voice.workflow_router import WorkflowCatalog

    executor = HermassWorkflowExecutor(
        base_url="http://127.0.0.1:8010",
        invite="wba-test-only",
        connector_factory=lambda url, token: FakeHermassConnector(),
        artifact_dir=tmp_path / "artifacts",
    )
    workflow = WorkflowCatalog().get("H01")
    outcome = executor(workflow, "voice-test", "a" * 64)
    assert outcome["detail"]["status_code"] == 200
    assert outcome["readback"]["verified"] is True
    assert outcome["readback"]["title"] == "策略模板库"


def test_cross_process_local_approve_then_mcp_execute(tmp_path):
    from workbench_action.voice.workflow_router import VoiceWorkflowService as Service

    ledger = tmp_path / "evidence.jsonl"
    pending_dir = tmp_path / "pending"
    executor = FakeExecutor()
    mcp_service = Service(
        ledger_path=ledger, pending_dir=pending_dir, executor=executor
    )
    proposal = mcp_service.prepare("做一次轻量回测", draft_id="draft-cli")
    assert proposal["grant_required"] is True
    pending_file = pending_dir / f"{proposal['run_id']}.json"
    assert pending_file.is_file()
    assert (pending_file.stat().st_mode & 0o777) == 0o600

    # A separate service instance models the local CLI process seeing the
    # persisted proposal prepared by the MCP server process.
    cli_service = Service(ledger_path=ledger, pending_dir=pending_dir, executor=executor)
    pending = cli_service.list_pending()
    assert len(pending) == 1
    assert pending[0]["run_id"] == proposal["run_id"]
    assert "confirm_token" not in pending[0]
    summary = cli_service.describe_pending(proposal["run_id"])
    assert summary["workflow_id"] == "H07"
    assert summary["risk_code"] == "R2"
    assert "confirm_token" not in summary

    assert cli_service.approve(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        approved=False,
    )["status"] == "awaiting_confirmation"
    issued = cli_service.approve(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        approved=True,
        ttl_s=120,
    )
    assert issued["status"] == "grant_issued"
    assert issued["grant"]["run_id"] == proposal["run_id"]
    assert issued["grant"]["input_hash"] == proposal["input_hash"]
    assert issued["grant"]["workflow_id"] == proposal["workflow_key"]
    assert issued["grant"]["connector_version"] == proposal["connector_version"]

    # MCP process executes with the grant issued by the CLI process.
    done = mcp_service.execute(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        confirmed=True,
        grant=issued["grant"],
    )
    assert done["status"] == "completed"
    assert executor.calls == [("H07", proposal["run_id"], proposal["input_hash"])]
    assert not pending_file.exists()
    events = [row["event"] for row in _ledger_rows(ledger)]
    assert events == [
        "voice_draft_received",
        "voice_workflow_proposed",
        "grant_issued",
        "started",
        "readback",
        "finished",
    ]
    assert (ledger.stat().st_mode & 0o777) == 0o600


def test_cli_pending_and_approve_commands(tmp_path, monkeypatch, capsys):
    from workbench_action.voice import cli

    ledger = tmp_path / "evidence.jsonl"
    pending_dir = tmp_path / "pending"
    monkeypatch.setenv("WORKBENCH_VOICE_EVIDENCE", str(ledger))
    monkeypatch.setenv("WORKBENCH_VOICE_PENDING_DIR", str(pending_dir))
    executor = FakeExecutor()
    service = VoiceWorkflowService(executor=executor)
    proposal = service.prepare("做一次轻量回测")
    capsys.readouterr()

    assert cli.main(["pending", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["run_id"] == proposal["run_id"]

    assert cli.main([
        "approve",
        "--run-id", proposal["run_id"],
        "--confirm-token", proposal["confirm_token"],
    ]) == 3
    summary = json.loads(capsys.readouterr().out)
    assert summary["workflow_id"] == "H07"
    assert "grant" not in summary

    assert cli.main([
        "approve",
        "--run-id", proposal["run_id"],
        "--confirm-token", proposal["confirm_token"],
        "--approved",
    ]) == 0
    issued = json.loads(capsys.readouterr().out)
    assert issued["status"] == "grant_issued"
    assert issued["grant"]["run_id"] == proposal["run_id"]
    done = service.execute(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        confirmed=True,
        grant=issued["grant"],
    )
    assert done["status"] == "completed"


def test_expired_proposal_is_rejected_and_removed(tmp_path):
    class Clock:
        def __init__(self):
            self.now = 100.0

        def __call__(self):
            return self.now

    clock = Clock()
    ledger = tmp_path / "evidence.jsonl"
    pending_dir = tmp_path / "pending"
    service = VoiceWorkflowService(
        ledger_path=ledger,
        pending_dir=pending_dir,
        clock=clock,
        proposal_ttl_s=10,
    )
    proposal = service.prepare("打开模板库")
    proposal2 = service.prepare("打开新手指南")
    clock.now += 10.1
    expired_approve = service.approve(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        approved=True,
    )
    assert expired_approve["code"] == "ERR_VOICE_PROPOSAL_EXPIRED"
    assert not (pending_dir / f"{proposal['run_id']}.json").exists()
    expired_execute = service.execute(
        run_id=proposal2["run_id"],
        confirm_token=proposal2["confirm_token"],
        confirmed=True,
    )
    assert expired_execute["code"] == "ERR_VOICE_PROPOSAL_EXPIRED"
    # A replayed expired proposal is gone rather than lingering as pending.
    replay = service.approve(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        approved=True,
    )
    assert replay["code"] == "ERR_VOICE_PROPOSAL_NOT_FOUND"


def test_expired_grant_and_wrong_workflow_are_rejected(tmp_path):
    executor = FakeExecutor()
    service = VoiceWorkflowService(
        ledger_path=tmp_path / "evidence.jsonl", executor=executor
    )
    proposal = service.prepare("做一次轻量回测")
    grant = {
        "workflow_id": proposal["workflow_key"],
        "connector_version": proposal["connector_version"],
        "run_id": proposal["run_id"],
        "input_hash": proposal["input_hash"],
        "expires_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
    }
    expired = service.execute(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        confirmed=True,
        grant=grant,
    )
    assert expired["status"] == "awaiting_grant"
    wrong_workflow = {**grant, "workflow_id": "other-workflow",
                      "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}
    mismatch = service.execute(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        confirmed=True,
        grant=wrong_workflow,
    )
    assert mismatch["status"] == "awaiting_grant"
    assert executor.calls == []


def test_concurrent_execute_only_runs_once(tmp_path):
    import threading
    import time as time_module
    from concurrent.futures import ThreadPoolExecutor

    started = threading.Event()

    class SlowExecutor(FakeExecutor):
        def __call__(self, workflow, run_id, input_hash):
            started.set()
            time_module.sleep(0.1)
            return super().__call__(workflow, run_id, input_hash)

    executor = SlowExecutor()
    service = VoiceWorkflowService(
        ledger_path=tmp_path / "evidence.jsonl", executor=executor
    )
    proposal = service.prepare("打开模板库")

    def run():
        started.wait(timeout=2)
        return service.execute(
            run_id=proposal["run_id"],
            confirm_token=proposal["confirm_token"],
            confirmed=True,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        results = [future.result() for future in futures]
    statuses = sorted(result["status"] for result in results)
    assert statuses == ["completed", "error"]
    assert len(executor.calls) == 1


def test_hermass_executor_chains_h04_h07_h08_h10_trace_ids(tmp_path):
    from fakes.hermass_api import FakeHermassApi
    from workbench_action.voice.hermass_executor import HermassWorkflowExecutor
    from workbench_action.voice.workflow_router import WorkflowCatalog

    with FakeHermassApi() as api:
        executor = HermassWorkflowExecutor(
            base_url=api.base_url,
            invite=api.INVITE_TOKEN,
            artifact_dir=tmp_path / "artifacts",
            chain_path=tmp_path / "hermass-chain.json",
        )
        catalog = WorkflowCatalog()

        def count(method, predicate):
            return sum(1 for m, p in api.request_log if m == method and predicate(p))

        h04 = executor(catalog.get("H04"), "run-h04", "a" * 64)
        trace_id = h04["detail"]["trace_id"]
        assert h04["detail"]["chain"]["reused_compile"] is False
        assert count("POST", lambda p: p == "/api/strategy-lab/conversation/sessions") == 1
        assert count("POST", lambda p: p.endswith("/compile")) == 1

        h07 = executor(catalog.get("H07"), "run-h07", "b" * 64)
        assert h07["detail"]["trace_id"] == trace_id
        assert h07["detail"]["chain"] == {
            "reused_compile": True,
            "reused_backtest": False,
        }
        assert count("POST", lambda p: p == "/api/strategy-lab/conversation/sessions") == 1
        assert count("POST", lambda p: p.endswith("/compile")) == 1
        assert count("POST", lambda p: p == "/api/strategy-lab/backtest") == 1

        h08 = executor(catalog.get("H08"), "run-h08", "c" * 64)
        assert h08["detail"]["trace_id"] == trace_id
        assert h08["detail"]["chain"] == {
            "reused_compile": True,
            "reused_backtest": True,
        }
        assert count("POST", lambda p: p == "/api/strategy-lab/conversation/sessions") == 1
        assert count("POST", lambda p: p.endswith("/compile")) == 1
        assert count("POST", lambda p: p == "/api/strategy-lab/backtest") == 1
        assert count("GET", lambda p: p.endswith(f"/runs/{trace_id}/evidence")) == 1

        h10 = executor(catalog.get("H10"), "run-h10", "d" * 64)
        assert h10["detail"]["trace_id"] == trace_id
        assert h10["detail"]["chain"] == {
            "reused_compile": True,
            "reused_backtest": True,
        }
        assert count("POST", lambda p: p == "/api/strategy-lab/conversation/sessions") == 1
        assert count("POST", lambda p: p.endswith("/compile")) == 1
        assert count("POST", lambda p: p == "/api/strategy-lab/backtest") == 1
        assert count("GET", lambda p: p.endswith(f"/runs/{trace_id}/report")) == 1
        assert h10["readback"]["sha256"] == h10["detail"]["artifact_sha256"]
        assert (tmp_path / "hermass-chain.json").stat().st_mode & 0o777 == 0o600

        # A fresh H04 compile invalidates the stale backtest link so H07 does
        # not silently reuse an unrelated old trace.
        h04_again = executor(catalog.get("H04"), "run-h04b", "e" * 64)
        new_trace = h04_again["detail"]["trace_id"]
        assert new_trace != trace_id
        h07_again = executor(catalog.get("H07"), "run-h07b", "f" * 64)
        assert h07_again["detail"]["trace_id"] == new_trace
        assert h07_again["detail"]["chain"]["reused_backtest"] is False


def test_prepare_extracts_strategy_and_dates_for_h07(tmp_path):
    service = VoiceWorkflowService(ledger_path=tmp_path / "evidence.jsonl")
    proposal = service.prepare(
        "做一次轻量回测，策略是MA10上穿MA30买入，跌破MA20卖出，止损5%，仓位15%，从2024年2月1日到2024年3月15日",
        draft_id="d-params",
    )
    assert proposal["status"] == "needs_confirmation"
    assert proposal["workflow_id"] == "H07"
    assert proposal["params_source"] == "voice"
    action_input = proposal["proposed_action"]["input"]
    assert action_input["message"] == "MA10上穿MA30买入，跌破MA20卖出，止损5%，仓位15%"
    assert action_input["start_date"] == "2024-02-01"
    assert action_input["end_date"] == "2024-03-15"
    by_field = {item["field"]: item for item in proposal["parsed_params"]}
    assert by_field["strategy.fast_ma"]["value"] == 10
    assert by_field["strategy.slow_ma"]["value"] == 30
    assert by_field["strategy.exit_ma"]["value"] == 20
    assert by_field["strategy.stop_pct"]["value"] == 5
    assert by_field["strategy.position_pct"]["value"] == 15
    assert by_field["start_date"]["source"] == "voice"
    assert proposal["param_warnings"] == []
    # input_hash binds the extracted values, not just the manifest defaults.
    default = VoiceWorkflowService(ledger_path=tmp_path / "evidence2.jsonl").prepare("做一次轻量回测")
    assert proposal["input_hash"] != default["input_hash"]


def test_prepare_partial_strategy_merges_defaults_and_warns(tmp_path):
    service = VoiceWorkflowService(ledger_path=tmp_path / "evidence.jsonl")
    proposal = service.prepare("编译策略，止损5%")
    assert proposal["workflow_id"] == "H04"
    action_input = proposal["proposed_action"]["input"]
    assert action_input["message"] == "MA5上穿MA20买入，跌破MA10卖出，止损5%"
    by_field = {item["field"]: item for item in proposal["parsed_params"]}
    assert by_field["strategy.stop_pct"]["source"] == "voice"
    assert by_field["strategy.fast_ma"]["source"] == "manifest_default"
    assert by_field["strategy.message"]["source"] == "voice+manifest_default"
    assert any("部分策略参数" in warning for warning in proposal["param_warnings"])


def test_prepare_invalid_date_range_falls_back_with_warning(tmp_path):
    service = VoiceWorkflowService(ledger_path=tmp_path / "evidence.jsonl")
    proposal = service.prepare("回测 2024-03-31 到 2024-01-01")
    action_input = proposal["proposed_action"]["input"]
    assert action_input["start_date"] == "2024-01-01"
    assert action_input["end_date"] == "2024-03-31"
    assert any("开始日期晚于结束日期" in warning for warning in proposal["param_warnings"])


def test_prepare_extracts_templates_for_h09(tmp_path):
    service = VoiceWorkflowService(ledger_path=tmp_path / "evidence.jsonl")
    proposal = service.prepare("用 MA 和状态量能 做模板对比报告，2024年2月1日到2024年2月29日")
    assert proposal["workflow_id"] == "H09"
    action_input = proposal["proposed_action"]["input"]
    assert action_input["template_ids"] == ["ma", "state_volume"]
    assert action_input["start_date"] == "2024-02-01"
    assert action_input["end_date"] == "2024-02-29"


def test_routing_generalizes_to_new_manifest_workflow_without_code_change(tmp_path):
    manifest = {
        "schema_version": 1,
        "workflow_id": "test-wf",
        "connector_version": "0.1.0",
        "workflows": [
            {
                "id": "H11",
                "title": "查看持仓",
                "risk": 1,
                "entry": "GET /api/portfolio",
                "input": {},
            },
            {
                "id": "H12",
                "title": "导出账单",
                "risk": 1,
                "entry": "GET /api/ledger",
                "input": {},
                "aliases": ["对账单"],
            },
        ],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    catalog = WorkflowCatalog(path)
    assert match_workflow("帮我查看持仓", catalog).workflow_id == "H11"
    assert match_workflow("看一下 portfolio", catalog).workflow_id == "H11"
    assert match_workflow("导出一份对账单", catalog).workflow_id == "H12"
    assert match_workflow("生成一份账单明细", catalog).workflow_id == "H12"


def test_mismatch_samples_are_recorded_redacted_and_reviewable(tmp_path):
    ledger = tmp_path / "evidence.jsonl"
    service = VoiceWorkflowService(ledger_path=ledger)
    text = "我的密码是abc12345，帮我查一下火星天气"
    result = service.prepare(text, draft_id="d-miss")
    assert result["status"] == "no_match"
    mismatch_file = tmp_path / "mismatches.jsonl"
    assert mismatch_file.is_file()
    assert (mismatch_file.stat().st_mode & 0o777) == 0o600
    raw = mismatch_file.read_text(encoding="utf-8")
    assert "abc12345" not in raw
    assert "[REDACTED]" in raw
    samples = service.list_mismatches()
    assert samples[-1]["status"] == "no_match"
    assert samples[-1]["text_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert not ledger.exists() or text not in ledger.read_text(encoding="utf-8")


def test_confirmation_card_is_fixed_and_mentions_risk_and_params(tmp_path):
    service = VoiceWorkflowService(ledger_path=tmp_path / "evidence.jsonl")
    proposal = service.prepare(
        "做一次轻量回测，MA10上穿MA30买入，跌破MA20卖出，止损5%，从2024年2月1日到2024年3月15日"
    )
    card = proposal["confirmation"]
    assert card["title"] == "H07 · 轻量回测 · R2"
    assert "POST /api/strategy-lab/backtest" in card["action"]
    assert "MA10上穿MA30买入，跌破MA20卖出，止损5%" in card["action"]
    assert card["risk"].startswith("R2：")
    joined = " ".join(card["what_to_confirm"])
    assert "工作流：H07 轻量回测" in joined
    assert "风险：R2" in joined
    assert "授权范围：仅本次 run_id 与 input_hash" in joined
    assert card["question"] == "确认执行 H07（轻量回测）吗？"
    assert card["reply_hint"]

    tools = VoiceMcpTools(workflow_service=service)
    bad = tools.approve_voice_workflow(
        run_id=proposal["run_id"],
        confirm_token="wrong",
        approved=True,
    )
    assert bad["code"] == "ERR_CONFIRMATION_TOKEN"
    assert "不匹配" in bad["message"]


def test_executor_exception_records_failed_without_finished(tmp_path):
    from workbench_action.hermass.client import HermassError

    class FailingExecutor(FakeExecutor):
        def __call__(self, workflow, run_id, input_hash):
            self.calls.append((workflow.workflow_id, run_id, input_hash))
            raise HermassError("upstream_down")

    executor = FailingExecutor()
    ledger = tmp_path / "evidence.jsonl"
    service = VoiceWorkflowService(ledger_path=ledger, executor=executor)
    proposal = service.prepare("打开模板库")
    result = service.execute(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        confirmed=True,
    )
    assert result["status"] == "failed"
    assert result["code"] == "ERR_HERMASS"
    rows = _ledger_rows(ledger)
    assert rows[-1]["event"] == "failed"
    assert rows[-1]["payload"]["error"] == "ERR_HERMASS"
    assert "finished" not in [row["event"] for row in rows]


def test_ledger_rotates_at_threshold_and_keeps_private(tmp_path):
    from workbench_action.evidence import EvidenceWriter

    ledger = tmp_path / "evidence.jsonl"
    pending_dir = tmp_path / "pending"
    writer = EvidenceWriter(ledger)
    for index in range(40):
        writer.append(f"old-{index}", "started", {"note": "x" * 80})
    assert ledger.stat().st_size > 1024

    service = VoiceWorkflowService(
        ledger_path=ledger,
        pending_dir=pending_dir,
        executor=FakeExecutor(),
        ledger_max_bytes=1024,
    )
    backup = tmp_path / "evidence.jsonl.1"
    assert backup.is_file()
    assert (backup.stat().st_mode & 0o777) == 0o600
    assert not ledger.exists()

    proposal = service.prepare("打开模板库")
    assert ledger.is_file()
    assert (ledger.stat().st_mode & 0o777) == 0o600
    assert [row["run_id"] for row in _ledger_rows(ledger)] == [proposal["run_id"]] * 2
    done = service.execute(
        run_id=proposal["run_id"],
        confirm_token=proposal["confirm_token"],
        confirmed=True,
    )
    assert done["status"] == "completed"

    # Runtime rotation before a new proposal when no proposal is pending.
    other = EvidenceWriter(ledger)
    for index in range(40):
        other.append(f"grow-{index}", "started", {"note": "y" * 80})
    second = service.prepare("打开新手指南")
    assert backup.is_file()
    assert [row["run_id"] for row in _ledger_rows(ledger)] == [second["run_id"]] * 2
