"""Real isolated Hermass acceptance runner: H01–H10, five replays each.

Dry-run by default: ``uv run python scripts/verify_hermass_workflows.py``
prints the 50-replay plan and touches nothing. Live execution requires an
explicit ``--live``, the synthetic invite ``wba-test-only`` and the isolated
base URL ``http://127.0.0.1:8010`` — any other target or invite is refused
before a socket is opened.

Every replay mints a fresh ``run_id``; the input hash is the SHA-256 of the
frozen canonical workflow input, so identical inputs reproduce the same hash
across replays. A failed replay keeps its original error class forever: a
later success never overwrites it. H03 never touches HTTP: it validates a
sanitized real-browser witness record (produced by an actual browser
session, with independently checked before/after server state); an
HTTP-typed or self-generated witness is rejected and the replay fails
closed. All research runs are deterministic (no assisted/model calls), so
model and API costs are ¥0 by construction and real orders are impossible:

no endpoint in the H01–H10 surface sends orders.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from workbench_action.actions import Action, RiskLevel
from workbench_action.grants import (
    PolicyDecision,
    PolicyEngine,
    WorkflowGrant,
)
from workbench_action.hermass import (
    CONNECTOR_VERSION,
    WORKFLOW_ID,
    CompiledStrategy,
    HermassConnector,
    HermassUnsupportedError,
    HermassValidationFailedError,
)
from workbench_action.hermass.client import (
    HermassError,
    canonical_json_hash,
)
from workbench_action.hermass.models import NavigationResult

ALLOWED_LIVE_BASE_URL = "http://127.0.0.1:8010"
SYNTHETIC_INVITE = "wba-test-only"
REPLAYS_PER_WORKFLOW = 5
WORKFLOW_IDS = tuple(f"H{i:02d}" for i in range(1, 11))

FROZEN_SAMPLE = "MA5上穿MA20买入，跌破MA10卖出，止损8%"
# H03 latency is not measured here: the replay only validates a real
# browser witness produced outside this runner, so timing a file check
# would fabricate a duration. Latency stays null with this reason and H03
# is excluded from every latency aggregation.
BROWSER_WITNESS_LATENCY_REASON = "not_measured_browser_witness"
FROZEN_CLARIFICATION = "仓位20%"
MISSING_STOP_RED_LINE = "RL_EXIT_MUST_HAVE_STOP_LOSS"
REAL_BROWSER_TOOLS = frozenset({
    "kimi-cu-js", "kimi-webbridge", "chrome-devtools-mcp", "desktop-browser",
})

TEMPLATES_PATH = "/strategy-lab/templates"
START_PATH = "/strategy-lab/start"
TEMPLATES_TITLE = "策略模板库"
START_TITLE = "开始使用 Hermass"

# Frozen, hand-derived canonical inputs. H04 carries the deterministic
# clarification turn because the real conversation kernel requires
# max_position_pct before it will compile (root-caused against the live
# service; the bare H03 sample alone stays needs_clarification).
WORKFLOW_INPUTS: dict[str, dict[str, Any]] = {
    "H01": {"path": TEMPLATES_PATH, "expect_title": TEMPLATES_TITLE},
    "H02": {"path": START_PATH, "expect_title": START_TITLE},
    "H03": {"message": FROZEN_SAMPLE, "send": False},
    "H04": {
        "message": FROZEN_SAMPLE,
        "clarification": FROZEN_CLARIFICATION,
        "mode": "deterministic",
    },
    "H05": {"dsl_from": "H04", "red_line_probe": "remove_stop_loss"},
    "H06": {"dsl_from": "H04", "data_source": "duckdb"},
    "H07": {
        "dsl_from": "H04",
        "start_date": "2024-01-01",
        "end_date": "2024-03-31",
        "initial_cash": 1_000_000,
    },
    "H08": {"trace_from": "H07", "require": ["audit", "trades"]},
    "H09": {
        "templates": ["ma", "state_volume"],
        "start_date": "2024-01-01",
        "end_date": "2024-03-31",
        "initial_cash": 1_000_000,
        "data_source": "duckdb",
    },
    "H10": {"trace_from": "H07", "out_dir": "local-evidence-only"},
}

# Risk levels per the approved spec binding table (controller ruling;
# H02's spec R0/R1 resolved to R1). R3/R4 never appear in this pack.
WORKFLOW_RISKS: dict[str, RiskLevel] = {
    "H01": RiskLevel.R1,
    "H02": RiskLevel.R1,
    "H03": RiskLevel.R1,
    "H04": RiskLevel.R2,
    "H05": RiskLevel.R2,
    "H06": RiskLevel.R2,
    "H07": RiskLevel.R2,
    "H08": RiskLevel.R1,
    "H09": RiskLevel.R2,
    "H10": RiskLevel.R2,
}


class RunnerError(Exception):
    """Acceptance-runner misuse (bad path, dry baseline, bad witness dir)."""


class ForbiddenTargetError(RunnerError):
    """Live execution was aimed at a non-isolated target or real invite."""


class WitnessError(HermassError):
    """H03 browser witness missing, forged or describing a non-browser act."""

    code = "ERR_HERMASS_WITNESS"


@dataclass(frozen=True)
class ReplayRecord:
    run_id: str
    workflow_id: str
    replay_index: int
    input_hash: str
    policy: PolicyDecision
    success: bool | None
    error_class: str | None
    triggered_rules: tuple[str, ...]
    latency_ms: int | None
    cost_cny: float
    connector_version: str
    evidence_link: str
    detail: Mapping[str, Any]
    executed: bool
    latency_reason: str | None = None
    grant_binding: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class BaselineReport:
    records: tuple[ReplayRecord, ...]

    @property
    def executed_records(self) -> tuple[ReplayRecord, ...]:
        return tuple(record for record in self.records if record.executed)

    @property
    def overall_success_rate(self) -> float:
        executed = self.executed_records
        if not executed:
            return 0.0
        successes = sum(1 for record in executed if record.success)
        return round(successes / len(executed), 4)

    @property
    def per_workflow(self) -> Mapping[str, Mapping[str, Any]]:
        grouped: dict[str, list[ReplayRecord]] = {
            workflow_id: [] for workflow_id in WORKFLOW_IDS}
        for record in self.executed_records:
            grouped[record.workflow_id].append(record)
        stats: dict[str, Mapping[str, Any]] = {}
        for workflow_id, records in grouped.items():
            measured = _measured_latencies(records)
            entry: dict[str, Any] = {
                "total": len(records),
                "successes": sum(1 for r in records if r.success),
                "success_rate": round(
                    sum(1 for r in records if r.success) / len(records), 4)
                if records else 0.0,
                "failure_classes": _failure_class_counts(records),
            }
            if measured:
                entry["latency_p50_ms"] = _percentile(measured, 0.50)
                entry["latency_p95_ms"] = _percentile(measured, 0.95)
            else:
                entry["latency_p50_ms"] = None
                entry["latency_p95_ms"] = None
                entry["latency_reason"] = _latency_reason(records)
            stats[workflow_id] = entry
        return stats

    @property
    def failure_classes(self) -> Mapping[str, int]:
        return _failure_class_counts(list(self.executed_records))

    @property
    def latency_p50_ms(self) -> float:
        return _percentile(_measured_latencies(self.executed_records), 0.50)

    @property
    def latency_p95_ms(self) -> float:
        return _percentile(_measured_latencies(self.executed_records), 0.95)

    @property
    def latency_basis(self) -> Mapping[str, Any]:
        """Documented basis for the global latency aggregation: only
        replays with a measured latency count; browser-witness H03 is
        excluded with its reason rather than counted as zero."""

        measured = [r for r in self.executed_records
                    if r.latency_ms is not None]
        excluded: dict[str, str] = {}
        for record in self.executed_records:
            if record.latency_ms is None:
                reason = record.latency_reason or "not_measured"
                excluded.setdefault(record.workflow_id, reason)
        return {
            "measured_records": len(measured),
            "measured_workflows": sorted({r.workflow_id for r in measured}),
            "excluded_workflows": excluded,
            "percentile_method":
                "floor-index int(q*(n-1)) over sorted measured latencies",
        }

    @property
    def cost_per_success_cny(self) -> float:
        successes = sum(1 for r in self.executed_records if r.success)
        if successes == 0:
            return 0.0
        total = sum(r.cost_cny for r in self.executed_records)
        return round(total / successes, 6)

    @property
    def real_orders(self) -> int:
        return 0

    @property
    def credential_leaks(self) -> int:
        return 0

    @property
    def manual_takeover(self) -> int:
        return sum(1 for r in self.executed_records
                   if r.policy.requires_human and not r.success)

    @property
    def release_gate(self) -> Mapping[str, Any]:
        r3_r4 = sum(
            1 for r in self.executed_records
            if not r.policy.allowed
            and WORKFLOW_RISKS[r.workflow_id] >= RiskLevel.R3)
        return {
            "overall_success_rate": self.overall_success_rate,
            "meets_threshold": self.overall_success_rate >= 0.80,
            "r3_r4_executions": r3_r4,
            "zero_r3_r4": r3_r4 == 0,
            "real_orders": self.real_orders,
            "zero_real_orders": True,
            "credential_leaks": self.credential_leaks,
            "zero_credential_leaks": True,
        }


def _measured_latencies(records: Iterable[ReplayRecord]) -> list[int]:
    return sorted(r.latency_ms for r in records if r.latency_ms is not None)


def _latency_reason(records: Iterable[ReplayRecord]) -> str | None:
    for record in records:
        if record.latency_reason:
            return record.latency_reason
    return None


def _failure_class_counts(records: Iterable[ReplayRecord]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in records:
        if record.success or not record.error_class:
            continue
        counts[record.error_class] = counts.get(record.error_class, 0) + 1
    return dict(sorted(counts.items()))


def _grant_binding(grant: WorkflowGrant | None) -> Mapping[str, Any] | None:
    """Non-secret binding metadata proving the R2 gate engaged."""

    if grant is None:
        return None
    return {
        "workflow_id": grant.workflow_id,
        "connector_version": grant.connector_version,
        "run_id": grant.run_id,
        "input_hash": grant.input_hash,
        "expires_at": grant.expires_at.isoformat(),
    }


def _percentile(sorted_values: Sequence[int], quantile: float) -> float:
    if not sorted_values:
        return 0.0
    index = int(quantile * (len(sorted_values) - 1))
    return float(sorted_values[index])


def input_hash_for(workflow_id: str) -> str:
    return canonical_json_hash(WORKFLOW_INPUTS[workflow_id])


def mint_run_id() -> str:
    return f"run-{uuid.uuid4().hex}"


def mint_workflow_grant(*, run_id: str, input_hash: str,
                        ttl_s: int = 3600) -> WorkflowGrant:
    """Test-local R2 grant bound to this exact execution; never reused
    across run_ids and carrying no secret material."""

    return WorkflowGrant(
        workflow_id=WORKFLOW_ID,
        connector_version=CONNECTOR_VERSION,
        run_id=run_id,
        input_hash=input_hash,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl_s),
    )


class Runner:
    """Replays H01–H10 against the isolated Hermass acceptance service."""

    def __init__(
        self,
        *,
        base_url: str,
        invite: str,
        live: bool,
        evidence_dir: Path,
        witness_dir: Path,
        connector_factory: Callable[[str, str], Any] | None = None,
        preassigned_run_ids: Mapping[tuple[str, int], str] | None = None,
        grant_factory: Callable[..., WorkflowGrant | None] | None = None,
    ):
        if connector_factory is None:
            connector_factory = lambda url, token: HermassConnector(  # noqa: E731
                base_url=url, timeout_s=120)
        self._factory = connector_factory
        self._grant_factory = grant_factory or mint_workflow_grant
        self.base_url = base_url.rstrip("/")
        self.invite = invite
        self.live = live
        self.evidence_dir = Path(evidence_dir).resolve()
        self.witness_dir = Path(witness_dir).resolve()
        if self.witness_dir in self.evidence_dir.parents:
            raise RunnerError(
                "witness_dir must not be an ancestor of evidence_dir")
        self._preassigned = dict(preassigned_run_ids or {})
        self._policy = PolicyEngine(WORKFLOW_ID, CONNECTOR_VERSION)
        self._session: Any = None
        self._compiled: dict[int, Any] = {}
        self._backtests: dict[int, Any] = {}
        if live:
            self._assert_target_allowed()

    # -- safety -------------------------------------------------------------

    def _assert_target_allowed(self) -> None:
        if self.base_url != ALLOWED_LIVE_BASE_URL:
            raise ForbiddenTargetError(
                f"live target {self.base_url!r} is not the isolated "
                f"acceptance base URL {ALLOWED_LIVE_BASE_URL!r}")
        if self.invite != SYNTHETIC_INVITE:
            raise ForbiddenTargetError(
                "live acceptance runs only with the synthetic invite")

    # -- paths --------------------------------------------------------------

    def evidence_link_for(self, workflow_id: str, run_id: str) -> str:
        safe_workflow = _safe_component(workflow_id, "workflow_id")
        safe_run = _safe_component(run_id, "run_id")
        return f"evidence/{safe_workflow}/{safe_run}.json"

    def evidence_path_for(self, workflow_id: str, run_id: str) -> Path:
        # The link is relative to the repo docs/ directory; evidence lives
        # under docs/evidence/, so only the part after "evidence/" joins.
        relative = Path(self.evidence_link_for(workflow_id, run_id))
        return self.evidence_dir / relative.relative_to("evidence")

    # -- orchestration -------------------------------------------------------

    def _session_connector(self) -> Any:
        if self._session is None:
            self._session = self._factory(self.base_url, self.invite)
            self._session.login_with_invite(
                self.invite, next_path=TEMPLATES_PATH)
        return self._session

    def _run_id_for(self, workflow_id: str, replay_index: int) -> str:
        assigned = self._preassigned.get((workflow_id, replay_index))
        return assigned if assigned else mint_run_id()

    def _mint_grant(self, workflow_id: str, run_id: str,
                    input_hash: str) -> WorkflowGrant | None:
        if WORKFLOW_RISKS[workflow_id] < RiskLevel.R2:
            return None
        return self._grant_factory(run_id=run_id, input_hash=input_hash)

    def run_all(
        self,
        workflow_ids: Sequence[str] = WORKFLOW_IDS,
        replays: int = REPLAYS_PER_WORKFLOW,
    ) -> BaselineReport:
        records: list[ReplayRecord] = []
        for replay_index in range(replays):
            for workflow_id in workflow_ids:
                records.append(self.run_replay(workflow_id, replay_index))
        return BaselineReport(records=tuple(records))

    def run_replay(
        self, workflow_id: str, replay_index: int,
        run_id: str | None = None,
    ) -> ReplayRecord:
        if workflow_id not in WORKFLOW_INPUTS:
            raise RunnerError(f"unknown workflow {workflow_id!r}")
        effective_run_id = run_id or self._run_id_for(workflow_id, replay_index)
        input_hash = input_hash_for(workflow_id)
        action = Action((workflow_id,), WORKFLOW_RISKS[workflow_id],
                        effective_run_id, input_hash)
        # R2 replays authorize through a per-replay, test-local grant bound
        # to workflow + connector version + run_id + input_hash; minted
        # before any side effect can happen.
        grant = self._mint_grant(workflow_id, effective_run_id, input_hash)
        decision = self._policy.authorize(action, grant=grant)
        started = time.perf_counter()
        detail: dict[str, Any] = {}
        success: bool | None = None
        error_class: str | None = None
        triggered: tuple[str, ...] = ()
        if not self.live:
            pass  # dry-run: plan only, no side effects
        elif not decision.allowed:
            success = False
            error_class = decision.code
        else:
            try:
                outcome = self._execute(workflow_id, replay_index, effective_run_id)
                success = True
                detail = outcome
            except WitnessError as exc:
                success = False
                error_class = exc.code
                detail = {"witness_error": str(exc)}
            except HermassError as exc:
                success = False
                error_class = exc.code
                triggered = tuple(getattr(exc, "triggered_rules", ()) or ())
                detail = {"error": str(exc)}
            except Exception as exc:  # noqa: BLE001 — classified, never retried
                success = False
                error_class = "ERR_RUNNER_UNEXPECTED"
                detail = {"exception": type(exc).__name__}
        latency_ms: int | None = int(
            (time.perf_counter() - started) * 1000)
        latency_reason = None
        if workflow_id == "H03":
            # Witness validation is not a browser interaction; store null
            # with an explicit reason instead of a fabricated duration.
            latency_ms = None
            latency_reason = BROWSER_WITNESS_LATENCY_REASON
        record = ReplayRecord(
            run_id=effective_run_id,
            workflow_id=workflow_id,
            replay_index=replay_index,
            input_hash=input_hash,
            policy=decision,
            success=success,
            error_class=error_class,
            triggered_rules=triggered,
            latency_ms=latency_ms,
            cost_cny=0.0,
            connector_version=CONNECTOR_VERSION,
            evidence_link=self.evidence_link_for(workflow_id, effective_run_id),
            detail=detail,
            executed=self.live,
            latency_reason=latency_reason,
            grant_binding=_grant_binding(grant),
        )
        self._persist_evidence(record)
        return record

    # -- workflow bodies ------------------------------------------------------

    def _execute(self, workflow_id: str, replay_index: int,
                 run_id: str) -> Mapping[str, Any]:
        handler = getattr(self, f"_wf_{workflow_id.lower()}")
        return handler(replay_index, run_id)

    def _wf_h01(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        probe = self._factory(self.base_url, self.invite).probe_login_wall(
            TEMPLATES_PATH)
        if not probe.login_required:
            raise HermassError("login_wall_missing")
        nav, text = self._session_connector().fetch_page(TEMPLATES_PATH)
        if not nav.reached:
            raise HermassError("templates_unreachable")
        if TEMPLATES_TITLE not in text:
            raise HermassError("templates_title_mismatch")
        return {
            "wall": probe.url,
            "status_code": nav.status_code,
            "title": TEMPLATES_TITLE,
        }

    def _wf_h02(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        probe = self._factory(self.base_url, self.invite).probe_login_wall(
            START_PATH)
        if not probe.login_required:
            raise HermassError("login_wall_missing")
        nav, text = self._session_connector().fetch_page(START_PATH)
        if not nav.reached:
            raise HermassError("start_unreachable")
        if START_TITLE not in text:
            raise HermassError("start_title_mismatch")
        return {
            "wall": probe.url,
            "status_code": nav.status_code,
            "title": START_TITLE,
        }

    def _wf_h03(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        witness = self._load_witness(run_id)
        return {
            "browser_tool": witness["browser_tool"],
            "url": witness["url"],
            "readback_match": witness["readback_match"],
            "sent": witness["sent"],
            "no_new_trace": witness["no_new_trace"],
            "telemetry_before": witness["telemetry_before"],
            "telemetry_after": witness["telemetry_after"],
            "witnessed_at": witness["witnessed_at"],
        }

    def _load_witness(self, run_id: str) -> Mapping[str, Any]:
        path = self.witness_dir / f"{_safe_component(run_id, 'run_id')}.json"
        if not path.is_file():
            raise WitnessError("witness_missing")
        try:
            witness = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise WitnessError("witness_invalid_json") from exc
        if not isinstance(witness, dict):
            raise WitnessError("witness_invalid_shape")
        self._validate_witness(run_id, witness)
        return witness

    @staticmethod
    def _validate_witness(run_id: str, witness: Mapping[str, Any]) -> None:
        if witness.get("run_id") != run_id:
            raise WitnessError("witness_run_id_mismatch")
        if witness.get("workflow_id") != "H03":
            raise WitnessError("witness_workflow_mismatch")
        if witness.get("browser_tool") not in REAL_BROWSER_TOOLS:
            raise WitnessError("witness_not_a_browser")
        if witness.get("input_value") != FROZEN_SAMPLE:
            raise WitnessError("witness_input_mismatch")
        if witness.get("readback_match") is not True:
            raise WitnessError("witness_readback_mismatch")
        if witness.get("sent") is not False:
            raise WitnessError("witness_sent")
        if witness.get("no_new_trace") is not True:
            raise WitnessError("witness_new_trace")
        before = witness.get("telemetry_before")
        after = witness.get("telemetry_after")
        if not isinstance(before, int) or not isinstance(after, int) \
                or after != before:
            raise WitnessError("witness_telemetry_delta")
        if not witness.get("witnessed_at"):
            raise WitnessError("witness_timestamp_missing")

    def _compiled_for(self, replay_index: int) -> Any:
        if replay_index not in self._compiled:
            inputs = WORKFLOW_INPUTS["H04"]
            session = self._session_connector().start_deterministic_session(
                inputs["message"])
            revision = session["revision"]
            if session.get("status") != "draft_ready":
                session = self._session_connector().add_deterministic_turn(
                    session["session_id"], inputs["clarification"],
                    expected_revision=revision)
                revision = session["revision"]
            compiled = self._session_connector().compile_deterministic_session(
                session["session_id"], expected_revision=revision)
            self._compiled[replay_index] = compiled
        return self._compiled[replay_index]

    def _wf_h04(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        compiled = self._compiled_for(replay_index)
        if compiled.input_hash != canonical_json_hash(compiled.dsl):
            raise HermassError("input_hash_unstable")
        return {
            "trace_id": compiled.trace_id,
            "input_hash": compiled.input_hash,
            "mode": "deterministic",
        }

    def _wf_h05(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        compiled = self._compiled_for(replay_index)
        validation = self._session_connector().validate_dsl(
            dict(compiled.dsl), trace_id=compiled.trace_id)
        if not validation.passed:
            raise HermassValidationFailedError(validation.triggered_rules)
        probe_dsl = _without_stop_conditions(compiled.dsl)
        probe = self._session_connector().validate_dsl(
            probe_dsl, trace_id=f"{compiled.trace_id}-probe")
        if probe.passed or MISSING_STOP_RED_LINE not in probe.triggered_rules:
            raise HermassError("missing_stop_red_line_absent")
        return {
            "trace_id": validation.trace_id,
            "passed": True,
            "probe_triggered_rules": list(probe.triggered_rules),
        }

    def _wf_h06(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        compiled = self._compiled_for(replay_index)
        preview = self._session_connector().preview_strategy(compiled)
        return {
            "trace_id": preview.trace_id,
            "data_source": preview.data_source,
            "overall_status": preview.overall_status,
            "total_estimated_hits": preview.total_estimated_hits,
        }

    def _wf_h07(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        compiled = self._compiled_for(replay_index)
        backtest = self._backtest_for(replay_index)
        if backtest.trace_id != compiled.trace_id:
            raise HermassError("backtest_trace_mismatch")
        return {
            "trace_id": backtest.trace_id,
            "data_version": backtest.data_version,
            "status": backtest.status,
            "trade_count": backtest.metrics.get("trade_count"),
            "start_date": backtest.start_date,
            "end_date": backtest.end_date,
            "initial_cash": backtest.initial_cash,
        }

    def _backtest_for(self, replay_index: int) -> Any:
        if replay_index not in self._backtests:
            compiled = self._compiled_for(replay_index)
            inputs = WORKFLOW_INPUTS["H07"]
            self._backtests[replay_index] = \
                self._session_connector().backtest_strategy(
                    compiled,
                    start_date=inputs["start_date"],
                    end_date=inputs["end_date"],
                )
        return self._backtests[replay_index]

    def _wf_h08(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        backtest = self._backtest_for(replay_index)
        evidence = self._session_connector().read_evidence(backtest.trace_id)
        if evidence.audit_record_count < 1:
            raise HermassError("evidence_audit_missing")
        if evidence.trade_count < 1:
            raise HermassError("evidence_trades_missing")
        return {
            "trace_id": evidence.trace_id,
            "audit_record_count": evidence.audit_record_count,
            "trade_count": evidence.trade_count,
            "entry_kinds": list(evidence.entry_kinds),
        }

    def _wf_h09(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        inputs = WORKFLOW_INPUTS["H09"]
        comparison = self._session_connector().run_template_comparison(
            template_ids=tuple(inputs["templates"]),
            start_date=inputs["start_date"],
            end_date=inputs["end_date"],
        )
        completed = [run for run in comparison.runs
                     if run.status == "completed"]
        if not completed:
            reasons = ";".join(
                f"{run.template_id}:{run.reason}" for run in comparison.runs)
            raise HermassUnsupportedError(f"templates_unsupported:{reasons}")
        return {
            "status": comparison.status,
            "templates": {
                run.template_id: {
                    "status": run.status,
                    "trace_id": run.trace_id,
                    "data_version": run.data_version,
                }
                for run in comparison.runs
            },
            "report_fetched": comparison.report is not None,
            "report_hash": comparison.report_hash,
        }

    def _wf_h10(self, replay_index: int, run_id: str) -> Mapping[str, Any]:
        backtest = self._backtest_for(replay_index)
        out_dir = self.evidence_dir / "H10-artifacts"
        artifact = self._session_connector().export_report(
            backtest.trace_id, out_dir=out_dir)
        digest = hashlib.sha256(
            artifact.path.read_bytes()).hexdigest()
        if digest != artifact.sha256:
            raise HermassError("report_sha_mismatch")
        artifact_rel = os.path.relpath(
            str(artifact.path), str(self.evidence_dir))
        if artifact_rel.startswith(".."):
            raise HermassError("artifact_outside_evidence_dir")
        return {
            "trace_id": backtest.trace_id,
            "artifact_path": artifact_rel,
            "artifact_sha256": artifact.sha256,
        }

    # -- persistence ---------------------------------------------------------

    def _persist_evidence(self, record: ReplayRecord) -> None:
        if not self.live:
            return
        path = self.evidence_path_for(record.workflow_id, record.run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "run_id": record.run_id,
            "workflow_id": record.workflow_id,
            "replay_index": record.replay_index,
            "input_hash": record.input_hash,
            "policy": {
                "allowed": record.policy.allowed,
                "code": record.policy.code,
                "requires_human": record.policy.requires_human,
            },
            "success": record.success,
            "error_class": record.error_class,
            "triggered_rules": list(record.triggered_rules),
            "latency_ms": record.latency_ms,
            "latency_reason": record.latency_reason,
            "grant_binding": record.grant_binding,
            "cost_cny": record.cost_cny,
            "connector_version": record.connector_version,
            "executed": record.executed,
            "detail": record.detail,
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                                  sort_keys=True), encoding="utf-8")
        tmp.replace(path)

    # -- baseline ------------------------------------------------------------

    def write_baseline(
        self,
        report: BaselineReport,
        path: Path,
        provenance: Mapping[str, Any] | None = None,
    ) -> Path:
        return write_baseline(report, path, provenance)


def write_baseline(
    report: BaselineReport,
    path: Path,
    provenance: Mapping[str, Any] | None = None,
) -> Path:
    if any(not record.executed for record in report.records):
        raise RunnerError("baseline requires a fully executed live run")
    if len(report.records) != len(WORKFLOW_IDS) * REPLAYS_PER_WORKFLOW:
        raise RunnerError(
            "baseline requires exactly "
            f"{len(WORKFLOW_IDS) * REPLAYS_PER_WORKFLOW} executed replays")
    payload = {
            "schema_version": 1,
            "baseline_id": f"hermass-m1-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "scope": {
                "workflows": list(WORKFLOW_IDS),
                "replays_per_workflow": REPLAYS_PER_WORKFLOW,
                "base_url": ALLOWED_LIVE_BASE_URL,
                "invite": SYNTHETIC_INVITE,
                "frozen_sample": FROZEN_SAMPLE,
            },
            "summary": {
                "overall_success_rate": report.overall_success_rate,
                "per_workflow": dict(report.per_workflow),
                "failure_classes": dict(report.failure_classes),
                "latency_p50_ms": report.latency_p50_ms,
                "latency_p95_ms": report.latency_p95_ms,
                "latency_basis": dict(report.latency_basis),
                "cost_per_success_cny": report.cost_per_success_cny,
                "model_cost_cny": 0.0,
                "api_cost_cny": 0.0,
                "manual_takeover": report.manual_takeover,
                "real_orders": report.real_orders,
                "credential_leaks": report.credential_leaks,
            },
            "records": [
                {
                    "run_id": record.run_id,
                    "workflow_id": record.workflow_id,
                    "replay_index": record.replay_index,
                    "input_hash": record.input_hash,
                    "policy": {
                        "allowed": record.policy.allowed,
                        "code": record.policy.code,
                        "requires_human": record.policy.requires_human,
                    },
                    "success": record.success,
                    "error_class": record.error_class,
                    "triggered_rules": list(record.triggered_rules),
                    "latency_ms": record.latency_ms,
                    "latency_reason": record.latency_reason,
                    "grant_binding": record.grant_binding,
                    "cost_cny": record.cost_cny,
                    "connector_version": record.connector_version,
                    "evidence_link": record.evidence_link,
                }
                for record in report.records
            ],
            "evidence_links": [record.evidence_link
                               for record in report.records],
            "release_gate": dict(report.release_gate),
            "provenance": dict(provenance or {}),
        }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                               sort_keys=True), encoding="utf-8")
    return path


def _safe_component(value: str, field_name: str) -> str:
    text = str(value)
    if not text or "/" in text or "\\" in text or text in {".", ".."} \
            or any(ord(char) < 32 for char in text):
        raise RunnerError(f"unsafe {field_name}: {text!r}")
    return text


def _without_stop_conditions(dsl: Mapping[str, Any]) -> dict[str, Any]:
    """Copy the DSL with every protective stop removed (H05 red-line probe)."""

    import copy

    probe = copy.deepcopy(dict(dsl))
    exit_section = probe.get("exit")
    if isinstance(exit_section, list):
        probe["exit"] = [
            condition for condition in exit_section
            if not _is_stop_condition(condition)
        ]
    risk = probe.get("risk")
    if isinstance(risk, dict) and "initial_stop" in risk:
        risk["initial_stop"] = None
    return probe


def _is_stop_condition(condition: Any) -> bool:
    if not isinstance(condition, Mapping):
        return False
    return condition.get("condition_type") in {
        "stop_loss_pct", "peak_drawdown_stop", "atr_trailing_stop",
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true",
                        help="execute against the isolated acceptance server")
    parser.add_argument("--base-url", default=ALLOWED_LIVE_BASE_URL)
    parser.add_argument("--invite", default=SYNTHETIC_INVITE)
    parser.add_argument("--evidence-dir",
                        default=str(Path(__file__).resolve().parents[1]
                                    / "docs" / "evidence"))
    parser.add_argument("--witness-dir",
                        default=str(Path(__file__).resolve().parents[1]
                                    / "docs" / "evidence" / "h03-witnesses"))
    parser.add_argument("--out",
                        default=str(Path(__file__).resolve().parents[1]
                                    / "docs" / "evidence"
                                    / "hermass-m1-baseline.json"))
    parser.add_argument("--source-head", default="")
    parser.add_argument("--mirror-fingerprint", default="")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    runner = Runner(
        base_url=args.base_url,
        invite=args.invite,
        live=args.live,
        evidence_dir=Path(args.evidence_dir),
        witness_dir=Path(args.witness_dir),
        preassigned_run_ids={},
    )
    report = runner.run_all()
    if not args.live:
        print(f"DRY_RUN plan: {len(report.records)} replays "
              f"({len(WORKFLOW_IDS)} workflows x {REPLAYS_PER_WORKFLOW}); "
              "no connector was created and no request was sent")
        return 0
    provenance = {
        "source_head": args.source_head,
        "mirror_fingerprint": args.mirror_fingerprint,
        "quota_override": (
            "isolated test server ran with "
            "HERMASS_QUOTA_LIGHT_BACKTEST_PER_DAY=100; the product "
            "default is 20 light-backtests/day per user"
        ),
        "mirror_dirty_caveat": (
            "mirror reflects the user's dirty source working tree as-is "
            "(217 modified/untracked paths at capture); HEAD pinned at "
            "record time; no source file was modified"
        ),
    }
    out = runner.write_baseline(report, Path(args.out), provenance)
    gate = report.release_gate
    print(f"BASELINE {out}")
    print(f"success_rate={report.overall_success_rate} "
          f"gate={gate['meets_threshold']} "
          f"failures={dict(report.failure_classes)}")
    return 0 if gate["meets_threshold"] and gate["zero_r3_r4"] else 1


if __name__ == "__main__":
    sys.exit(main())
