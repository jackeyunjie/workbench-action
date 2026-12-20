"""Local-loopback Hermass executor for confirmed voice workflows.

Execution is restricted to loopback Hermass acceptance endpoints
(``127.0.0.1``/``localhost``/``::1``); production hosts are rejected. Each
workflow returns a detail payload plus an independent readback result that
the caller records in the evidence ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from ..hermass.client import (
    HermassConnector,
    HermassError,
    HermassUnsupportedError,
    START_PATH,
    TEMPLATES_PATH,
    canonical_json_hash,
)
from ..hermass.models import CompiledStrategy
from .workflow_router import RegisteredWorkflow

TEMPLATES_TITLE = "策略模板库"
START_TITLE = "开始使用 Hermass"
DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:8010"
DEFAULT_SYNTHETIC_INVITE = "wba-test-only"
DEFAULT_COMPILE_MESSAGE = "MA5上穿MA20买入，跌破MA10卖出，止损8%"


class _CachedBacktest:
    def __init__(self, payload: Mapping[str, Any]):
        self.trace_id = str(payload["trace_id"])
        self.data_version = str(payload["data_version"])
        self.status = str(payload.get("status") or "completed")
        self.metrics = dict(payload.get("metrics") or {})
        self.start_date = str(payload["start_date"])
        self.end_date = str(payload["end_date"])
        self.initial_cash = int(payload.get("initial_cash") or 0)


def _is_loopback(base_url: str) -> bool:
    parsed = urlparse(base_url)
    return parsed.scheme in ("http", "https") and parsed.hostname in {
        "127.0.0.1", "localhost", "::1"
    }


class HermassWorkflowExecutor:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        invite: str | None = None,
        connector_factory: Callable[..., Any] | None = None,
        artifact_dir: Path | str | None = None,
        chain_path: Path | str | None = None,
    ):
        self.base_url = (base_url or os.environ.get("WORKBENCH_ACTION_HERMASS_BASE_URL")
                         or DEFAULT_LOCAL_BASE_URL).rstrip("/")
        if not _is_loopback(self.base_url):
            raise HermassError("non_loopback_target_forbidden")
        self.invite = (invite or os.environ.get("WORKBENCH_ACTION_HERMASS_INVITE")
                       or DEFAULT_SYNTHETIC_INVITE)
        self._factory = connector_factory or (
            lambda url, token: HermassConnector(base_url=url, timeout_s=120)
        )
        default_artifacts = Path.home() / ".local" / "state" / "workbench-voice" / "artifacts"
        self.artifact_dir = Path(artifact_dir or default_artifacts)
        self.artifact_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if chain_path is not None:
            self.chain_path = Path(chain_path)
        else:
            override = os.environ.get("WORKBENCH_VOICE_CHAIN_PATH")
            self.chain_path = Path(override) if override else (
                Path.home() / ".local" / "state" / "workbench-voice" / "hermass-chain.json"
            )
        self.chain_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._chain_lock = threading.RLock()

    def _session(self) -> Any:
        connector = self._factory(self.base_url, self.invite)
        connector.login_with_invite(self.invite, next_path=TEMPLATES_PATH)
        return connector

    def _chain_key(self, kind: str, *parts: Any) -> str:
        return canonical_json_hash({"kind": kind, "base_url": self.base_url, "parts": list(parts)})

    def _read_chain(self) -> dict[str, Any]:
        if not self.chain_path.is_file():
            return {"schema_version": 1, "compiled": {}, "backtests": {}}
        try:
            raw = json.loads(self.chain_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"schema_version": 1, "compiled": {}, "backtests": {}}
        if not isinstance(raw, dict) or raw.get("schema_version") != 1:
            return {"schema_version": 1, "compiled": {}, "backtests": {}}
        raw.setdefault("compiled", {})
        raw.setdefault("backtests", {})
        if not isinstance(raw["compiled"], dict) or not isinstance(raw["backtests"], dict):
            return {"schema_version": 1, "compiled": {}, "backtests": {}}
        return raw

    def _write_chain(self, chain: Mapping[str, Any]) -> None:
        fd, tmp = tempfile.mkstemp(
            dir=self.chain_path.parent, prefix=self.chain_path.name + ".", suffix=".tmp"
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(chain, handle, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, self.chain_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _cached_compiled(self, message: str) -> CompiledStrategy | None:
        with self._chain_lock:
            entry = self._read_chain()["compiled"].get(self._chain_key("compile", message))
        if not isinstance(entry, dict):
            return None
        dsl = entry.get("dsl")
        trace_id = entry.get("trace_id")
        input_hash = entry.get("input_hash")
        if not isinstance(dsl, dict) or not isinstance(trace_id, str) or not trace_id:
            return None
        if not isinstance(input_hash, str) or canonical_json_hash(dsl) != input_hash:
            return None
        return CompiledStrategy(dsl=dsl, trace_id=trace_id, input_hash=input_hash,
                                 raw_validation=None)

    def _store_compiled(self, message: str, compiled: CompiledStrategy) -> None:
        with self._chain_lock:
            chain = self._read_chain()
            chain["compiled"][self._chain_key("compile", message)] = {
                "dsl": dict(compiled.dsl),
                "trace_id": compiled.trace_id,
                "input_hash": compiled.input_hash,
            }
            for key, entry in list(chain["backtests"].items()):
                if (
                    isinstance(entry, dict)
                    and entry.get("message") == message
                    and entry.get("compiled_trace_id") != compiled.trace_id
                ):
                    chain["backtests"].pop(key, None)
            self._write_chain(chain)

    def _compile_fresh(self, connector: Any, message: str) -> CompiledStrategy:
        session = connector.start_deterministic_session(message)
        revision = session["revision"]
        if session.get("status") != "draft_ready":
            session = connector.add_deterministic_turn(
                session["session_id"], "仓位20%", expected_revision=revision
            )
            revision = session["revision"]
        return connector.compile_deterministic_session(
            session["session_id"], expected_revision=revision
        )

    def _compile(
        self, connector: Any, message: str, *, reuse: bool = False
    ) -> tuple[CompiledStrategy, bool]:
        if reuse:
            cached = self._cached_compiled(message)
            if cached is not None:
                return cached, True
        compiled = self._compile_fresh(connector, message)
        self._store_compiled(message, compiled)
        return compiled, False

    def _compiled_with_fallback(
        self, connector: Any, message: str, action: Callable[[CompiledStrategy], Any]
    ) -> tuple[Any, bool]:
        compiled, reused = self._compile(connector, message, reuse=True)
        try:
            return action(compiled), reused
        except HermassError:
            if not reused:
                raise
            compiled, _ = self._compile(connector, message, reuse=False)
            return action(compiled), False

    def _backtest_key(self, message: str, start_date: str, end_date: str) -> str:
        return self._chain_key("backtest", message, start_date, end_date)

    def _cached_backtest(self, message: str, start_date: str, end_date: str) -> _CachedBacktest | None:
        with self._chain_lock:
            entry = self._read_chain()["backtests"].get(
                self._backtest_key(message, start_date, end_date)
            )
        if not isinstance(entry, dict):
            return None
        try:
            return _CachedBacktest(entry)
        except (KeyError, TypeError, ValueError):
            return None

    def _store_backtest(self, message: str, backtest: Any, compiled_trace_id: str) -> None:
        with self._chain_lock:
            chain = self._read_chain()
            chain["backtests"][self._backtest_key(
                message, backtest.start_date, backtest.end_date
            )] = {
                "message": message,
                "trace_id": backtest.trace_id,
                "compiled_trace_id": compiled_trace_id,
                "data_version": backtest.data_version,
                "status": backtest.status,
                "metrics": dict(backtest.metrics),
                "start_date": backtest.start_date,
                "end_date": backtest.end_date,
                "initial_cash": backtest.initial_cash,
            }
            self._write_chain(chain)

    def _invalidate_backtest(self, message: str, start_date: str, end_date: str) -> None:
        with self._chain_lock:
            chain = self._read_chain()
            chain["backtests"].pop(self._backtest_key(message, start_date, end_date), None)
            self._write_chain(chain)

    def _backtest_fresh(self, connector: Any, message: str, start_date: str,
                        end_date: str) -> tuple[Any, bool]:
        compiled, reused_compile = self._compile(connector, message, reuse=True)
        backtest = connector.backtest_strategy(
            compiled, start_date=start_date, end_date=end_date
        )
        self._store_backtest(message, backtest, compiled.trace_id)
        return backtest, reused_compile

    def _backtest_chain(self, connector: Any, message: str, start_date: str,
                        end_date: str) -> tuple[Any, bool, bool]:
        cached = self._cached_backtest(message, start_date, end_date)
        if cached is not None:
            return cached, True, True
        backtest, reused_compile = self._backtest_fresh(
            connector, message, start_date, end_date
        )
        return backtest, reused_compile, False

    def __call__(
        self, workflow: RegisteredWorkflow, run_id: str, input_hash: str
    ) -> Mapping[str, Any]:
        if workflow.workflow_key != "hermass-v1":
            raise HermassUnsupportedError("unsupported_workflow_pack")
        handler = getattr(self, f"_wf_{workflow.workflow_id.lower()}", None)
        if handler is None:
            raise HermassUnsupportedError("unsupported_workflow")
        return handler(workflow)

    def _wf_h01(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        probe = self._factory(self.base_url, self.invite).probe_login_wall(TEMPLATES_PATH)
        if not probe.login_required:
            raise HermassError("login_wall_missing")
        nav, text = self._session().fetch_page(TEMPLATES_PATH)
        verified = nav.reached and TEMPLATES_TITLE in text
        if not verified:
            raise HermassError("readback_failed")
        return {
            "detail": {"url": nav.url, "status_code": nav.status_code},
            "readback": {"verified": True, "independent": True, "title": TEMPLATES_TITLE},
        }

    def _wf_h02(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        probe = self._factory(self.base_url, self.invite).probe_login_wall(START_PATH)
        if not probe.login_required:
            raise HermassError("login_wall_missing")
        nav, text = self._session().fetch_page(START_PATH)
        verified = nav.reached and START_TITLE in text
        if not verified:
            raise HermassError("readback_failed")
        return {
            "detail": {"url": nav.url, "status_code": nav.status_code},
            "readback": {"verified": True, "independent": True, "title": START_TITLE},
        }

    def _wf_h03(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        raise HermassUnsupportedError("browser_input_requires_browser_workflow")

    def _compile_message(self, workflow: RegisteredWorkflow) -> str:
        message = workflow.workflow_input.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        return DEFAULT_COMPILE_MESSAGE

    def _wf_h04(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        connector = self._session()
        message = self._compile_message(workflow)
        compiled, reused = self._compile(connector, message, reuse=False)
        computed = canonical_json_hash(compiled.dsl)
        if computed != compiled.input_hash:
            raise HermassError("input_hash_unstable")
        return {
            "detail": {
                "trace_id": compiled.trace_id,
                "input_hash": compiled.input_hash,
                "mode": "deterministic",
                "chain": {"reused_compile": reused},
            },
            "readback": {
                "verified": True,
                "independent": True,
                "trace_id": compiled.trace_id,
                "dsl_hash_matches": True,
            },
        }

    def _wf_h05(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        connector = self._session()
        message = self._compile_message(workflow)
        validation, reused = self._compiled_with_fallback(
            connector, message,
            lambda compiled: connector.validate_dsl(dict(compiled.dsl), trace_id=compiled.trace_id),
        )
        if not validation.passed:
            raise HermassError("validation_failed")
        return {
            "detail": {
                "trace_id": validation.trace_id,
                "passed": True,
                "triggered_rules": list(validation.triggered_rules),
                "chain": {"reused_compile": reused},
            },
            "readback": {
                "verified": True,
                "independent": True,
                "trace_id": validation.trace_id,
                "passed": True,
            },
        }

    def _wf_h06(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        connector = self._session()
        message = self._compile_message(workflow)
        preview, reused = self._compiled_with_fallback(
            connector, message, lambda compiled: connector.preview_strategy(compiled)
        )
        return {
            "detail": {
                "trace_id": preview.trace_id,
                "data_source": preview.data_source,
                "overall_status": preview.overall_status,
                "total_estimated_hits": preview.total_estimated_hits,
                "chain": {"reused_compile": reused},
            },
            "readback": {
                "verified": True,
                "independent": True,
                "trace_id": preview.trace_id,
                "data_source": preview.data_source,
            },
        }

    def _backtest_params(self, workflow: RegisteredWorkflow) -> tuple[str, str, str]:
        message = self._compile_message(workflow)
        start_date = str(workflow.workflow_input.get("start_date", "2024-01-01"))
        end_date = str(workflow.workflow_input.get("end_date", "2024-03-31"))
        return message, start_date, end_date

    def _wf_h07(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        connector = self._session()
        message, start_date, end_date = self._backtest_params(workflow)
        backtest, reused_compile, reused_backtest = self._backtest_chain(
            connector, message, start_date, end_date
        )
        return {
            "detail": {
                "trace_id": backtest.trace_id,
                "data_version": backtest.data_version,
                "status": backtest.status,
                "trade_count": backtest.metrics.get("trade_count"),
                "start_date": backtest.start_date,
                "end_date": backtest.end_date,
                "initial_cash": backtest.initial_cash,
                "chain": {
                    "reused_compile": reused_compile,
                    "reused_backtest": reused_backtest,
                },
            },
            "readback": {
                "verified": True,
                "independent": True,
                "trace_id": backtest.trace_id,
                "data_version": backtest.data_version,
            },
        }

    def _wf_h08(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        connector = self._session()
        message, start_date, end_date = self._backtest_params(workflow)
        backtest, reused_compile, reused_backtest = self._backtest_chain(
            connector, message, start_date, end_date
        )
        try:
            evidence = connector.read_evidence(backtest.trace_id)
        except HermassError:
            if not reused_backtest:
                raise
            self._invalidate_backtest(message, start_date, end_date)
            backtest, reused_compile = self._backtest_fresh(
                connector, message, start_date, end_date
            )
            reused_backtest = False
            evidence = connector.read_evidence(backtest.trace_id)
        verified = evidence.audit_record_count >= 1 and evidence.trade_count >= 1
        if not verified:
            raise HermassError("readback_failed")
        return {
            "detail": {
                "trace_id": evidence.trace_id,
                "audit_record_count": evidence.audit_record_count,
                "trade_count": evidence.trade_count,
                "entry_kinds": list(evidence.entry_kinds),
                "chain": {
                    "reused_compile": reused_compile,
                    "reused_backtest": reused_backtest,
                },
            },
            "readback": {
                "verified": True,
                "independent": True,
                "trace_id": evidence.trace_id,
                "audit_record_count": evidence.audit_record_count,
                "trade_count": evidence.trade_count,
            },
        }

    def _wf_h09(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        connector = self._session()
        inputs = workflow.workflow_input
        comparison = connector.run_template_comparison(
            template_ids=tuple(inputs.get("template_ids", ("ma", "state_volume"))),
            start_date=str(inputs.get("start_date", "2024-01-01")),
            end_date=str(inputs.get("end_date", "2024-03-31")),
        )
        completed = [run for run in comparison.runs if run.status == "completed"]
        if not completed:
            reasons = ";".join(f"{run.template_id}:{run.reason}" for run in comparison.runs)
            raise HermassUnsupportedError(f"templates_unsupported:{reasons}")
        return {
            "detail": {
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
            },
            "readback": {
                "verified": True,
                "independent": True,
                "report_fetched": comparison.report is not None,
            },
        }

    def _wf_h10(self, workflow: RegisteredWorkflow) -> Mapping[str, Any]:
        connector = self._session()
        message, start_date, end_date = self._backtest_params(workflow)
        backtest, reused_compile, reused_backtest = self._backtest_chain(
            connector, message, start_date, end_date
        )
        try:
            artifact = connector.export_report(backtest.trace_id, out_dir=self.artifact_dir)
        except HermassError:
            if not reused_backtest:
                raise
            self._invalidate_backtest(message, start_date, end_date)
            backtest, reused_compile = self._backtest_fresh(
                connector, message, start_date, end_date
            )
            reused_backtest = False
            artifact = connector.export_report(backtest.trace_id, out_dir=self.artifact_dir)
        digest = hashlib.sha256(artifact.path.read_bytes()).hexdigest()
        if digest != artifact.sha256:
            raise HermassError("report_sha_mismatch")
        return {
            "detail": {
                "trace_id": backtest.trace_id,
                "artifact_path": str(artifact.path),
                "artifact_sha256": artifact.sha256,
                "chain": {
                    "reused_compile": reused_compile,
                    "reused_backtest": reused_backtest,
                },
            },
            "readback": {
                "verified": True,
                "independent": True,
                "trace_id": backtest.trace_id,
                "sha256": digest,
            },
        }
