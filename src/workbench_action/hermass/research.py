"""H06/H07 research execution: condition-hit preview and light backtest.

Preview runs against ``data_source="duckdb"``; the real preview envelope is
``{"trace_id", "success", "preview"}`` and carries no data version, so the
version gate lives on the backtest, whose real envelope is
``{"trace_id", "success", "backtest": {"status", "metrics", "data_version",
...}}``. A ``light_stub``/``mock``/``unversioned`` data version, a missing
version on the backtest, or a 404 ``BT_DATA_VERSION_NOT_FOUND`` answer is
never a real-data pass. A preview red line (HTTP 403) blocks the chain
before anything else is submitted. The backtest posts ``initial_capital``
(the field the real API reads) and never sends ``existing_positions``,
``broker_snapshot`` or any order payload. A ``done``/HTTP 200 without
metrics and a matching ``trace_id`` is an incomplete response, never proof
of success.
"""

from dataclasses import dataclass
from typing import Any, Mapping

import httpx

from .client import (
    HermassError,
    HermassHttpError,
    HermassIncompleteResponseError,
    HermassTimeoutError,
    HermassValidationFailedError,
)
from .models import CompiledStrategy

PREVIEW_PATH = "/api/strategy-lab/preview"
BACKTEST_PATH = "/api/strategy-lab/backtest"
DATA_SOURCE = "duckdb"
DEFAULT_START_DATE = "2024-01-01"
DEFAULT_END_DATE = "2024-03-31"
INITIAL_CASH = 1_000_000
STUB_DATA_VERSIONS = frozenset({"light_stub", "unversioned"})


class DataVersionUnavailable(HermassError):
    """No real database/data version backs the research response."""

    code = "ERR_HERMASS_DATA_VERSION_UNAVAILABLE"

    def __init__(self, detail: str = "data_version_unavailable"):
        super().__init__(detail)


@dataclass(frozen=True)
class PreviewResult:
    """H06 condition-hit preview bound to the compiled trace.

    The real preview response does not carry a data version; ``data_version``
    stays ``None`` there and the real-version gate applies to the backtest.
    """

    trace_id: str
    data_source: str
    passed: bool
    overall_status: str
    total_estimated_hits: int | None
    data_version: str | None
    raw: Mapping[str, Any]


@dataclass(frozen=True)
class BacktestResult:
    """H07 light backtest report with real metrics on the compiled trace."""

    trace_id: str
    data_version: str
    start_date: str
    end_date: str
    initial_cash: int
    status: str
    mode: str
    metrics: Mapping[str, Any]
    raw: Mapping[str, Any]


def _is_real_data_version(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    lowered = value.strip().lower()
    if lowered in STUB_DATA_VERSIONS:
        return False
    return "mock" not in lowered


class HermassResearch:
    """Preview/backtest methods mixed into ``HermassConnector``.

    Relies on the connector's ``_client``/``_json``/``_raise_for_status``
    transport helpers and adds body-aware status classification for the
    data-version 404.
    """

    # -- shared transport ---------------------------------------------------

    def _json_request(self, method: str, path: str,
                      **kwargs) -> Mapping[str, Any]:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise HermassTimeoutError("timeout") from exc
        except httpx.TransportError as exc:
            raise HermassHttpError("transport_error") from exc
        payload = self._json(response)
        if response.status_code == 404 and _marks_data_unavailable(payload):
            raise DataVersionUnavailable("data_version_unavailable")
        self._raise_for_status(response)
        return payload

    # -- H06 preview ----------------------------------------------------------

    def preview_strategy(self, compiled: CompiledStrategy) -> PreviewResult:
        payload = self._json_request(
            "POST", PREVIEW_PATH,
            json={
                "dsl": dict(compiled.dsl),
                "trace_id": compiled.trace_id,
                "data_source": DATA_SOURCE,
            },
        )
        if str(payload.get("trace_id") or "") != compiled.trace_id:
            raise HermassIncompleteResponseError("trace_mismatch")
        preview = payload.get("preview")
        if not isinstance(preview, dict):
            raise HermassIncompleteResponseError("missing_preview")
        overall = preview.get("overall")
        if not isinstance(overall, dict):
            raise HermassIncompleteResponseError("missing_overall")
        overall_status = overall.get("overall_status")
        if overall_status not in ("success", "partial", "failed"):
            raise HermassIncompleteResponseError("missing_overall_status")
        raw_hits = overall.get("total_estimated_hits")
        hits = raw_hits if isinstance(raw_hits, int) \
            and not isinstance(raw_hits, bool) else None
        data_version = payload.get("data_version")
        return PreviewResult(
            trace_id=compiled.trace_id,
            data_source=str(payload.get("data_source") or DATA_SOURCE),
            passed=bool(payload.get("success")) and overall_status != "failed",
            overall_status=str(overall_status),
            total_estimated_hits=hits,
            data_version=str(data_version) if _is_real_data_version(
                data_version) else None,
            raw=payload,
        )

    # -- H07 backtest ---------------------------------------------------------

    def backtest_strategy(self, compiled: CompiledStrategy,
                          start_date: str = DEFAULT_START_DATE,
                          end_date: str = DEFAULT_END_DATE,
                          data_version: str | None = None) -> BacktestResult:
        preview = self.preview_strategy(compiled)
        if not preview.passed:
            raise HermassValidationFailedError(
                ("preview_red_line", preview.overall_status))
        version = data_version if data_version is not None \
            else preview.data_version
        payload = self._json_request(
            "POST", BACKTEST_PATH,
            json={
                "dsl": dict(compiled.dsl),
                "trace_id": compiled.trace_id,
                "start_date": start_date,
                "end_date": end_date,
                "initial_capital": INITIAL_CASH,
                "data_version": version,
            },
        )
        if str(payload.get("trace_id") or "") != compiled.trace_id:
            raise HermassIncompleteResponseError("trace_mismatch")
        backtest = payload.get("backtest")
        if not isinstance(backtest, dict):
            raise HermassIncompleteResponseError("missing_backtest")
        metrics = backtest.get("metrics")
        if not isinstance(metrics, dict) or not metrics:
            raise HermassIncompleteResponseError("missing_metrics")
        response_version = backtest.get("data_version")
        if not _is_real_data_version(response_version):
            raise DataVersionUnavailable("data_version_unavailable")
        status = backtest.get("status")
        if not status:
            raise HermassIncompleteResponseError("missing_status")
        return BacktestResult(
            trace_id=compiled.trace_id,
            data_version=str(response_version),
            start_date=start_date,
            end_date=end_date,
            initial_cash=INITIAL_CASH,
            status=str(status),
            mode=str(backtest.get("mode") or ""),
            metrics=metrics,
            raw=payload,
        )


def _marks_data_unavailable(payload: Mapping[str, Any]) -> bool:
    detail = payload.get("detail")
    if detail == "data_version_unavailable":
        return True
    if isinstance(detail, Mapping):
        if detail.get("code") == "data_version_unavailable":
            return True
        errors = detail.get("errors")
        if isinstance(errors, list):
            return any("DATA_VERSION_NOT_FOUND" in str(error)
                       or "data_version_unavailable" in str(error)
                       for error in errors)
    return False
