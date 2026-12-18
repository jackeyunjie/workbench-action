"""Focused unit coverage for scripts/verify_hermass_workflows.py.

The acceptance runner replays H01–H10 against the real isolated Hermass
service in e2e; these tests drive its decision units with throwaway fakes:
replay accounting, failure preservation, path confinement, forbidden-target
refusal, dry-run safety and H03 witness discipline. No real server, no
browser, no Hermass source contact.
"""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from workbench_action.hermass import (
    HermassUpstreamError,
    HermassValidationFailedError,
    ValidationResult,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_runner():
    path = REPO_ROOT / "scripts" / "verify_hermass_workflows.py"
    spec = importlib.util.spec_from_file_location(
        "verify_hermass_workflows", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def vw():
    return _load_runner()


class _HappyConnector:
    """Scripted connector covering the H01/H02 runner surface."""

    def __init__(self, vw, base_url, invite):
        self._vw = vw
        self.calls = []

    def probe_login_wall(self, path):
        self.calls.append(("probe", path))
        return self._vw.NavigationResult(
            requested_path=path,
            url=f"http://127.0.0.1:8010/onboarding/login?next={path}",
            status_code=303,
            reached=False,
            login_required=True,
        )

    def login_with_invite(self, token, next_path="/"):
        self.calls.append(("login", token, next_path))
        return self._vw.NavigationResult(
            requested_path="/onboarding/login",
            url=next_path,
            status_code=303,
            reached=True,
            login_required=False,
        )

    def fetch_page(self, path):
        self.calls.append(("fetch", path))
        title = "策略模板库" if path == "/strategy-lab/templates" \
            else "开始使用 Hermass"
        nav = self._vw.NavigationResult(
            requested_path=path,
            url=f"http://127.0.0.1:8010{path}",
            status_code=200,
            reached=True,
            login_required=False,
        )
        return nav, f"<html><body><h1>{title}</h1></body></html>"


def _happy_factory(vw):
    created = []

    def _make(base_url, invite):
        connector = _HappyConnector(vw, base_url, invite)
        created.append(connector)
        return connector

    _make.created = created
    return _make


class _ScriptedConnector:
    """Connector whose named methods pop scripted outcomes (or callables)."""

    def __init__(self, outcomes):
        self._outcomes = {key: list(value) for key, value in outcomes.items()}
        self.calls = []

    def __getattr__(self, name):
        if name in self._outcomes:
            def _method(*args, **kwargs):
                self.calls.append((name, args, kwargs))
                outcome = self._outcomes[name].pop(0)
                if callable(outcome):
                    return outcome(*args, **kwargs)
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
            return _method
        raise AttributeError(name)


def _factory(outcomes):
    created = []

    def _make(base_url, invite):
        connector = _ScriptedConnector(outcomes)
        created.append((base_url, invite, connector))
        return connector

    _make.created = created
    return _make


def _runner(vw, tmp_path, *, live=True, factory=None, preassigned=None,
            base_url=None, invite=None):
    return vw.Runner(
        base_url=base_url or vw.ALLOWED_LIVE_BASE_URL,
        invite=invite if invite is not None else vw.SYNTHETIC_INVITE,
        live=live,
        evidence_dir=tmp_path / "evidence",
        witness_dir=tmp_path / "witnesses",
        connector_factory=factory,
        preassigned_run_ids=preassigned or {},
    )


def _nav(vw, path="/strategy-lab/templates"):
    return vw.NavigationResult(
        requested_path=path,
        url=f"http://127.0.0.1:8010{path}",
        status_code=200,
        reached=True,
        login_required=False,
    )


def _witness(run_id, **overrides):
    record = {
        "run_id": run_id,
        "workflow_id": "H03",
        "browser_tool": "kimi-cu-js",
        "url": "http://127.0.0.1:8010/strategy-lab/chinese-strategy",
        "input_value": "MA5上穿MA20买入，跌破MA10卖出，止损8%",
        "readback_match": True,
        "sent": False,
        "telemetry_before": 12,
        "telemetry_after": 12,
        "no_new_trace": True,
        "witnessed_at": "2026-12-18T10:00:00+08:00",
    }
    record.update(overrides)
    return record


def _write_witness(runner, witness):
    runner.witness_dir.mkdir(parents=True, exist_ok=True)
    (runner.witness_dir / f"{witness['run_id']}.json").write_text(
        json.dumps(witness, ensure_ascii=False), encoding="utf-8")


# ---- forbidden-target refusal -----------------------------------------


def test_live_refuses_non_localhost_base_url(vw, tmp_path):
    with pytest.raises(vw.ForbiddenTargetError):
        _runner(vw, tmp_path, base_url="https://quant.supertrader.world")


def test_live_refuses_non_isolated_port(vw, tmp_path):
    with pytest.raises(vw.ForbiddenTargetError):
        _runner(vw, tmp_path, base_url="http://127.0.0.1:8000")


def test_live_refuses_real_invite(vw, tmp_path):
    with pytest.raises(vw.ForbiddenTargetError):
        _runner(vw, tmp_path, invite="real-customer-invite")


def test_dry_run_makes_no_connector_and_no_baseline(vw, tmp_path):
    factory = _factory({})
    runner = _runner(vw, tmp_path, live=False, factory=factory,
                     base_url="http://example.invalid", invite="anything")
    plan = runner.run_all()
    assert len(plan.records) == 50
    assert all(record.executed is False for record in plan.records)
    assert all(record.success is None for record in plan.records)
    assert factory.created == []
    with pytest.raises(vw.RunnerError):
        runner.write_baseline(plan, tmp_path / "baseline.json")


# ---- replay accounting ---------------------------------------------------


def test_fifty_replays_unique_run_ids_and_stable_input_hash(vw, tmp_path):
    factory = _happy_factory(vw)
    runner = _runner(vw, tmp_path, factory=factory)
    report = runner.run_all(workflow_ids=("H01", "H02"))
    assert len(report.records) == 10
    run_ids = [record.run_id for record in report.records]
    assert len(set(run_ids)) == 10
    h01_hashes = {record.input_hash
                  for record in report.records if record.workflow_id == "H01"}
    assert len(h01_hashes) == 1
    expected = hashlib.sha256(json.dumps(
        vw.WORKFLOW_INPUTS["H01"], ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()
    assert h01_hashes == {expected}
    successes = [record for record in report.records if record.success]
    assert {record.workflow_id for record in successes} == {"H01", "H02"}
    for record in successes:
        assert record.latency_ms >= 0
        assert record.cost_cny == 0.0
        assert record.connector_version == vw.CONNECTOR_VERSION
        assert record.policy.allowed
        assert record.evidence_link.startswith("evidence/")
    # H01 must have probed the login wall before the session fetch.
    h01_probe = [c for c in factory.created[0].calls if c[0] == "probe"]
    assert h01_probe == [("probe", "/strategy-lab/templates")]


def test_failure_preserves_original_error_class(vw, tmp_path):
    factory = _factory({"probe_login_wall": [HermassUpstreamError("status 500")]})
    runner = _runner(vw, tmp_path, factory=factory)
    report = runner.run_all(workflow_ids=("H01",))
    assert len(report.records) == 5
    for record in report.records:
        assert record.success is False
        assert record.error_class == "ERR_HERMASS_UPSTREAM"
    assert report.failure_classes == {"ERR_HERMASS_UPSTREAM": 5}
    assert all(record.cost_cny == 0.0 for record in report.records)
    assert all(record.latency_ms >= 0 for record in report.records)


def test_red_line_failure_is_not_overwritten_by_later_success(vw, tmp_path):
    triggered = ("RL_EXIT_MUST_HAVE_STOP_LOSS",)
    passed = ValidationResult(
        passed=True, triggered_rules=(), trace_id="t2", raw={})
    probe_red = ValidationResult(
        passed=False, triggered_rules=triggered, trace_id="tp", raw={})
    validate_outcomes = [HermassValidationFailedError(triggered)]
    for _ in range(4):
        validate_outcomes.extend([passed, probe_red])
    factory = _factory({
        "login_with_invite": [_nav(vw, "/onboarding/login")],
        "start_deterministic_session": [
            {"session_id": "s1", "revision": 0,
             "status": "needs_clarification"}] * 5,
        "add_deterministic_turn": [
            {"session_id": "s1", "revision": 1, "status": "draft_ready"}] * 5,
        "compile_deterministic_session": [
            vw.CompiledStrategy(
                dsl={"strategy_id": "sample", "exit": [
                    {"condition_type": "stop_loss_pct",
                     "params": {"value": 0.08}}]},
                trace_id="t-compile", input_hash="h" * 64,
                raw_validation=None)] * 5,
        "validate_dsl": validate_outcomes,
    })
    runner = _runner(vw, tmp_path, factory=factory)
    report = runner.run_all(workflow_ids=("H05",))
    assert [record.success for record in report.records] == \
        [False, True, True, True, True]
    assert report.records[0].error_class == "ERR_HERMASS_VALIDATION_FAILED"
    assert report.records[0].triggered_rules == triggered
    assert report.records[1].error_class is None
    assert report.failure_classes == {"ERR_HERMASS_VALIDATION_FAILED": 1}


# ---- H03 witness discipline ----------------------------------------------


def test_h03_accepts_matching_browser_witness(vw, tmp_path):
    factory = _happy_factory(vw)
    preassigned = {("H03", 0): "run-h03-0"}
    runner = _runner(vw, tmp_path, factory=factory, preassigned=preassigned)
    _write_witness(runner, _witness("run-h03-0"))
    report = runner.run_all(workflow_ids=("H03",), replays=1)
    (record,) = report.records
    assert record.success is True
    assert record.error_class is None
    assert record.run_id == "run-h03-0"
    assert record.detail["browser_tool"] == "kimi-cu-js"
    assert record.detail["no_new_trace"] is True


def test_h03_missing_witness_fails_closed(vw, tmp_path):
    runner = _runner(vw, tmp_path, factory=_happy_factory(vw),
                     preassigned={("H03", 0): "run-h03-x"})
    report = runner.run_all(workflow_ids=("H03",), replays=1)
    (record,) = report.records
    assert record.success is False
    assert record.error_class == "ERR_HERMASS_WITNESS"


def test_h03_witness_rejects_sent_input(vw, tmp_path):
    runner = _runner(vw, tmp_path, factory=_happy_factory(vw),
                     preassigned={("H03", 0): "r1"})
    _write_witness(runner, _witness("r1", sent=True, no_new_trace=False,
                                    telemetry_after=13))
    record = runner.run_replay("H03", 0)
    assert record.success is False
    assert record.error_class == "ERR_HERMASS_WITNESS"


def test_h03_witness_rejects_new_trace(vw, tmp_path):
    runner = _runner(vw, tmp_path, factory=_happy_factory(vw),
                     preassigned={("H03", 0): "r2"})
    _write_witness(runner, _witness("r2", telemetry_after=14,
                                    no_new_trace=False))
    record = runner.run_replay("H03", 0)
    assert record.success is False
    assert record.error_class == "ERR_HERMASS_WITNESS"


def test_h03_witness_rejects_readback_mismatch(vw, tmp_path):
    runner = _runner(vw, tmp_path, factory=_happy_factory(vw),
                     preassigned={("H03", 0): "r3"})
    _write_witness(runner, _witness("r3", readback_match=False))
    record = runner.run_replay("H03", 0)
    assert record.success is False
    assert record.error_class == "ERR_HERMASS_WITNESS"


def test_h03_witness_rejects_http_typed_source(vw, tmp_path):
    # An HTTP-typed "input" is not a browser interaction and must not pass.
    runner = _runner(vw, tmp_path, factory=_happy_factory(vw),
                     preassigned={("H03", 0): "r4"})
    _write_witness(runner, _witness("r4", browser_tool="httpx"))
    record = runner.run_replay("H03", 0)
    assert record.success is False
    assert record.error_class == "ERR_HERMASS_WITNESS"


def test_h03_witness_rejects_foreign_run_id(vw, tmp_path):
    runner = _runner(vw, tmp_path, factory=_happy_factory(vw),
                     preassigned={("H03", 0): "r5"})
    _write_witness(runner, _witness("someone-else"))
    record = runner.run_replay("H03", 0)
    assert record.success is False
    assert record.error_class == "ERR_HERMASS_WITNESS"


# ---- path handling --------------------------------------------------------


def test_evidence_paths_stay_under_evidence_dir(vw, tmp_path):
    runner = _runner(vw, tmp_path, factory=_happy_factory(vw))
    link = runner.evidence_link_for("H01", "run-x")
    assert link == "evidence/H01/run-x.json"
    target = runner.evidence_path_for("H01", "run-x")
    assert target == tmp_path / "evidence" / "H01" / "run-x.json"
    assert target.resolve().is_relative_to(
        (tmp_path / "evidence").resolve())


# ---- baseline aggregation -------------------------------------------------


def _mk_record(vw, index, *, workflow_id="H01", success=True,
               error_class=None, latency_ms=10, triggered_rules=(),
               latency_reason=None):
    return vw.ReplayRecord(
        run_id=f"run-{index}",
        workflow_id=workflow_id,
        replay_index=index,
        input_hash="h" * 64,
        policy=vw.PolicyDecision(True, "OK", False),
        success=success,
        error_class=error_class,
        triggered_rules=triggered_rules,
        latency_ms=latency_ms,
        cost_cny=0.0,
        connector_version=vw.CONNECTOR_VERSION,
        evidence_link=f"evidence/{workflow_id}/run-{index}.json",
        detail={},
        executed=True,
        latency_reason=latency_reason,
    )


def test_baseline_aggregates_p50_p95_cost_and_gate(vw):
    records = [
        _mk_record(vw, index,
                   success=index < 8,
                   error_class=None if index < 8 else "ERR_HERMASS_UPSTREAM",
                   latency_ms=10 * (index + 1))
        for index in range(10)
    ]
    report = vw.BaselineReport(records=records)
    assert report.overall_success_rate == pytest.approx(0.8)
    assert report.per_workflow["H01"]["success_rate"] == pytest.approx(0.8)
    latencies = sorted(record.latency_ms for record in records)
    assert report.latency_p50_ms == latencies[4]
    assert report.latency_p95_ms == latencies[8]
    assert report.cost_per_success_cny == 0.0
    assert report.real_orders == 0
    assert report.credential_leaks == 0
    assert report.manual_takeover == 0
    assert report.failure_classes == {"ERR_HERMASS_UPSTREAM": 2}
    gate = report.release_gate
    assert gate["overall_success_rate"] == pytest.approx(0.8)
    assert gate["meets_threshold"] is True
    assert gate["r3_r4_executions"] == 0
    assert gate["real_orders"] == 0


def test_baseline_gate_fails_below_threshold(vw):
    records = [
        _mk_record(vw, index, success=index < 7,
                   error_class=None if index < 7 else "ERR_HERMASS_TIMEOUT")
        for index in range(10)
    ]
    report = vw.BaselineReport(records=records)
    assert report.overall_success_rate == pytest.approx(0.7)
    assert report.release_gate["meets_threshold"] is False


def test_write_baseline_emits_fifty_links_and_provenance(vw, tmp_path):
    records = [
        _mk_record(vw, index, workflow_id=f"H{index % 10 + 1:02d}")
        for index in range(50)
    ]
    report = vw.BaselineReport(records=records)
    out = tmp_path / "baseline.json"
    vw.write_baseline(
        report, out,
        provenance={
            "source_head": "2c5e2ba7ad95939eb433ebfd3ab4542d740d6ca3",
            "mirror_fingerprint": "f" * 64,
            "mirror_dirty_caveat": "dirty working tree mirrored as-is",
        },
    )
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert len(payload["records"]) == 50
    assert len(payload["evidence_links"]) == 50
    assert all(link.startswith("evidence/")
               for link in payload["evidence_links"])
    assert payload["provenance"]["source_head"] == \
        "2c5e2ba7ad95939eb433ebfd3ab4542d740d6ca3"
    assert payload["release_gate"]["meets_threshold"] is True


# ---- evidence hygiene: H03 latency basis, relative artifact paths ----------

H03_LATENCY_REASON = "not_measured_browser_witness"


def _h03_accepted_runner(vw, tmp_path):
    runner = _runner(vw, tmp_path, factory=_happy_factory(vw),
                     preassigned={("H03", 0): "run-h03-latency"})
    _write_witness(runner, _witness("run-h03-latency"))
    return runner


def test_h03_replay_latency_is_null_with_reason(vw, tmp_path):
    runner = _h03_accepted_runner(vw, tmp_path)
    record = runner.run_replay("H03", 0)
    assert record.success is True
    assert record.latency_ms is None
    assert record.latency_reason == H03_LATENCY_REASON


def test_h03_null_latency_excluded_from_global_percentiles(vw):
    records = [
        _mk_record(vw, index, workflow_id="H01", latency_ms=value)
        for index, value in enumerate((10, 20, 30, 40, 50))
    ]
    records += [
        _mk_record(vw, index, workflow_id="H03", latency_ms=None,
                   latency_reason=H03_LATENCY_REASON)
        for index in range(5)
    ]
    report = vw.BaselineReport(records=records)
    # Global percentiles use only the measured basis: five values,
    # p50 index int(0.5*(5-1)) = 2 -> 30; p95 index int(0.95*(5-1)) = 3 -> 40;
    # H03 never contributes a fabricated zero.
    assert report.latency_p50_ms == 30.0
    assert report.latency_p95_ms == 40.0
    h03 = report.per_workflow["H03"]
    assert h03["latency_p50_ms"] is None
    assert h03["latency_p95_ms"] is None
    assert h03["latency_reason"] == H03_LATENCY_REASON
    h01 = report.per_workflow["H01"]
    assert h01["latency_p50_ms"] == 30.0
    basis = report.latency_basis
    assert basis["measured_records"] == 5
    assert basis["excluded_workflows"] == {"H03": H03_LATENCY_REASON}
    assert "H01" in basis["measured_workflows"]
    assert "H03" not in basis["measured_workflows"]


def test_write_baseline_marks_h03_latency_and_keeps_quota_note(vw, tmp_path):
    records = []
    for workflow_id in vw.WORKFLOW_IDS:
        for index in range(5):
            if workflow_id == "H03":
                records.append(_mk_record(
                    vw, index, workflow_id=workflow_id, latency_ms=None,
                    latency_reason=H03_LATENCY_REASON))
            else:
                records.append(_mk_record(
                    vw, index, workflow_id=workflow_id, latency_ms=8))
    report = vw.BaselineReport(records=records)
    out = tmp_path / "baseline.json"
    vw.write_baseline(
        report, out,
        provenance={"source_head": "s" * 40,
                    "quota_override": "synthetic test-server note"},
    )
    payload = json.loads(out.read_text(encoding="utf-8"))
    h03_records = [r for r in payload["records"] if r["workflow_id"] == "H03"]
    assert len(h03_records) == 5
    h03_record = h03_records[0]
    assert h03_record["latency_reason"] == H03_LATENCY_REASON
    h03 = payload["summary"]["per_workflow"]["H03"]
    assert h03["latency_p50_ms"] is None
    assert h03["latency_reason"] == H03_LATENCY_REASON
    assert payload["summary"]["latency_basis"]["excluded_workflows"] == \
        {"H03": H03_LATENCY_REASON}
    assert payload["provenance"]["quota_override"] == \
        "synthetic test-server note"


def test_h10_records_artifact_path_relative_to_evidence_dir(vw, tmp_path):
    from workbench_action.hermass import (
        BacktestResult,
        ReportArtifact,
    )

    trace = "trace-h10-relative"

    def export_report(trace_id, out_dir):
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{trace_id}.report.json"
        path.write_text('{"trace_id": "%s", "report": {"ok": true}}'
                        % trace_id, encoding="utf-8")
        import hashlib
        return ReportArtifact(
            path=path, sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    factory = _factory({
        "login_with_invite": [_nav(vw, "/onboarding/login")],
        "start_deterministic_session": [
            {"session_id": "s1", "revision": 0, "status": "draft_ready"}],
        "compile_deterministic_session": [
            vw.CompiledStrategy(dsl={"schema_version": "strategy_dsl_v2"},
                                trace_id=trace, input_hash="h" * 64,
                                raw_validation=None)],
        "backtest_strategy": [
            BacktestResult(trace_id=trace,
                           data_version="data-p116-foundation-2024-v1",
                           start_date="2024-01-01", end_date="2024-03-31",
                           initial_cash=1_000_000, status="success",
                           mode="light_real_v1",
                           metrics={"trade_count": 1}, raw={})],
        "export_report": [export_report],
    })
    runner = _runner(vw, tmp_path, factory=factory)
    record = runner.run_replay("H10", 0)
    assert record.success is True
    artifact_rel = record.detail["artifact_path"]
    assert not artifact_rel.startswith("/")
    assert "Users" not in artifact_rel
    assert (runner.evidence_dir / artifact_rel).resolve() == \
        (runner.evidence_dir / "H10-artifacts" / f"{trace}.report.json"
         ).resolve()


# ---- spec risk binding + R2 grants (final review Important 1) -------------

SPEC_RISK_MAP = {
    "H01": 1, "H02": 1, "H03": 1, "H04": 2, "H05": 2,
    "H06": 2, "H07": 2, "H08": 1, "H09": 2, "H10": 2,
}


def test_workflow_risks_match_spec_binding_table(vw):
    actual = {workflow_id: int(vw.WORKFLOW_RISKS[workflow_id])
              for workflow_id in vw.WORKFLOW_IDS}
    assert actual == SPEC_RISK_MAP
    assert all(level <= 2 for level in actual.values())


def _r2_happy_factory(vw):
    dsl = {"schema_version": "strategy_dsl_v2",
           "exit": [{"condition_type": "stop_loss_pct",
                     "params": {"value": 0.08}}]}
    return _factory({
        "login_with_invite": [_nav(vw, "/onboarding/login")],
        "start_deterministic_session": [
            {"session_id": "s1", "revision": 0, "status": "draft_ready"}],
        "compile_deterministic_session": [
            vw.CompiledStrategy(
                dsl=dsl, trace_id="t-r2",
                input_hash=vw.canonical_json_hash(dsl),
                raw_validation=None)],
    })


def test_r2_replay_mints_grant_and_records_binding(vw, tmp_path):
    runner = _runner(vw, tmp_path, factory=_r2_happy_factory(vw))
    record = runner.run_replay("H04", 0)
    assert record.success is True
    binding = record.grant_binding
    assert binding is not None
    assert binding["workflow_id"] == vw.WORKFLOW_ID
    assert binding["connector_version"] == vw.CONNECTOR_VERSION
    assert binding["run_id"] == record.run_id
    assert binding["input_hash"] == record.input_hash
    from datetime import datetime, timezone
    expires_at = datetime.fromisoformat(binding["expires_at"])
    assert expires_at.tzinfo is not None
    assert expires_at > datetime.now(timezone.utc)


def test_r1_replays_carry_no_grant_binding(vw, tmp_path):
    factory = _happy_factory(vw)
    runner = _runner(vw, tmp_path, factory=factory)
    record = runner.run_replay("H01", 0)
    assert record.success is True
    assert record.grant_binding is None


def test_r2_missing_grant_denies_before_any_connector(vw, tmp_path):
    created = []

    def no_grant_factory(**kwargs):
        return None

    factory = _r2_happy_factory(vw)
    runner = _runner(vw, tmp_path, factory=factory)
    runner._grant_factory = no_grant_factory
    record = runner.run_replay("H04", 0)
    assert record.success is False
    assert record.error_class == "ERR_WORKFLOW_GRANT"
    assert record.policy.allowed is False
    assert record.policy.requires_human is True
    assert factory.created == []  # no connector was ever constructed


def test_r2_mismatched_grant_denies(vw, tmp_path):
    from workbench_action.grants import WorkflowGrant
    from datetime import datetime, timedelta, timezone

    def wrong_grant_factory(**kwargs):
        return WorkflowGrant(
            workflow_id="hermass-v1",
            connector_version=vw.CONNECTOR_VERSION,
            run_id=kwargs["run_id"],
            input_hash="f" * 64,  # does not match the action's input hash
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1))

    factory = _r2_happy_factory(vw)
    runner = _runner(vw, tmp_path, factory=factory)
    runner._grant_factory = wrong_grant_factory
    record = runner.run_replay("H04", 0)
    assert record.success is False
    assert record.error_class == "ERR_WORKFLOW_GRANT"
    assert factory.created == []


def test_latency_basis_discloses_percentile_method(vw):
    records = [_mk_record(vw, index, workflow_id="H01", latency_ms=8)
               for index in range(5)]
    basis = vw.BaselineReport(records=records).latency_basis
    assert basis["percentile_method"] == \
        "floor-index int(q*(n-1)) over sorted measured latencies"


# ---- CLI default + constructor direction (final review Important 2) --------


def test_constructor_rejects_witness_dir_ancestor_of_evidence_dir(vw, tmp_path):
    witness = tmp_path / "shared"
    evidence = tmp_path / "shared" / "evidence"
    with pytest.raises(vw.RunnerError):
        vw.Runner(
            base_url=vw.ALLOWED_LIVE_BASE_URL,
            invite=vw.SYNTHETIC_INVITE,
            live=True,
            evidence_dir=evidence,
            witness_dir=witness,
        )


def test_constructor_allows_default_witness_inside_evidence_dir(vw, tmp_path):
    evidence = tmp_path / "docs" / "evidence"
    witness = evidence / "h03-witnesses"
    runner = vw.Runner(
        base_url=vw.ALLOWED_LIVE_BASE_URL,
        invite=vw.SYNTHETIC_INVITE,
        live=True,
        evidence_dir=evidence,
        witness_dir=witness,
    )
    assert runner.witness_dir == witness.resolve()


def test_cli_no_argument_dry_run_completes_without_side_effects(vw, tmp_path):
    import subprocess
    import sys
    repo_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "scripts/verify_hermass_workflows.py"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "DRY_RUN plan" in result.stdout
    assert "50 replays" in result.stdout
    assert "no request was sent" in result.stdout
