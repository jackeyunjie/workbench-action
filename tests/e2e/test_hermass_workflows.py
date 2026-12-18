"""Live e2e acceptance: H01–H10, five replays each, against the isolated
real Hermass service on 127.0.0.1:8010.

The module skips when the isolated acceptance server is not running, so
the rest of the suite stays hermetic. H03 consumes sanitized real-browser
witness records (one JSON per replay) that a real Chrome session produced
before this test ran; a missing or inconsistent witness fails the replay
closed — an HTTP-typed input never counts. The other workflows drive the
real deterministic compile, validation, duckdb preview, fixed-window
cash backtest, evidence timeline, template comparison verdict and local
report export through ``scripts/verify_hermass_workflows.py``.

Gate asserted here: 50 records, per-workflow stable input hashes, unique
run_ids, overall success >= 80%, zero R3/R4 executions, zero real orders,
zero credential leaks, and a baseline JSON with 50 durable evidence links.
"""

import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = REPO_ROOT / "docs" / "evidence" / "hermass-m1-baseline.json"
EVIDENCE_DIR = REPO_ROOT / "docs" / "evidence"
WITNESS_DIR = EVIDENCE_DIR / "h03-witnesses"
BASE_URL = "http://127.0.0.1:8010"
INVITE = "wba-test-only"
SOURCE_HEAD = "2c5e2ba7ad95939eb433ebfd3ab4542d740d6ca3"

pytestmark = pytest.mark.e2e


def _load_runner_module():
    path = REPO_ROOT / "scripts" / "verify_hermass_workflows.py"
    spec = importlib.util.spec_from_file_location(
        "verify_hermass_workflows", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _server_healthy() -> bool:
    try:
        response = httpx.get(
            f"{BASE_URL}/api/strategy-lab/chinese-health", timeout=3)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


if not _server_healthy():
    pytest.skip(
        "isolated Hermass acceptance server is not running on "
        f"{BASE_URL} (start it via the mirror's "
        "scripts/dev_local_server.sh start 8010)",
        allow_module_level=True)


@pytest.fixture(scope="module")
def vw():
    return _load_runner_module()


@pytest.fixture(scope="module")
def report(vw, tmp_path_factory):
    witness_dir = tmp_path_factory.mktemp("h03-witnesses")
    witnesses = sorted(
        WITNESS_DIR.glob("*.json"),
        key=lambda path: json.loads(path.read_text(encoding="utf-8"))
        .get("witnessed_at", ""),
    )
    preassigned = {}
    for index, path in enumerate(witnesses):
        record = json.loads(path.read_text(encoding="utf-8"))
        preassigned[("H03", index)] = record["run_id"]
        (witness_dir / path.name).write_text(
            path.read_text(encoding="utf-8"), encoding="utf-8")

    # Evidence files must be durable: they land in the repository's
    # docs/evidence tree so the 50 baseline links resolve after the run.
    runner = vw.Runner(
        base_url=BASE_URL,
        invite=INVITE,
        live=True,
        evidence_dir=EVIDENCE_DIR,
        witness_dir=witness_dir,
        preassigned_run_ids=preassigned,
    )
    baseline = runner.run_all()
    provenance = {
        "source_head": SOURCE_HEAD,
        "mirror_fingerprint": _mirror_fingerprint(),
        "quota_override": (
            "isolated test server ran with "
            "HERMASS_QUOTA_LIGHT_BACKTEST_PER_DAY=100; the product "
            "default is 20 light-backtests/day per user"
        ),
        "mirror_dirty_caveat": (
            "mirror reflects the user's dirty source working tree as-is; "
            "parity proven (11822 files, 0 content mismatches) before the "
            "run; original real market DB copied read-only to /tmp and its "
            "metadata verified unchanged"
        ),
    }
    runner.write_baseline(baseline, BASELINE_PATH, provenance)
    return baseline


def _mirror_fingerprint() -> str:
    fingerprint = Path("/tmp/wba-hermass/fingerprint.txt")
    if not fingerprint.is_file():
        return "unavailable"
    for line in fingerprint.read_text().splitlines():
        if line.startswith("MIRROR_FINGERPRINT="):
            return line.split("=", 1)[1]
    return "unavailable"


# ---- structural acceptance ------------------------------------------------


def test_fifty_records_cover_h01_h10_five_times(vw, report):
    assert len(report.records) == 50
    counts = {}
    for record in report.records:
        counts[record.workflow_id] = counts.get(record.workflow_id, 0) + 1
    assert counts == {workflow_id: 5 for workflow_id in vw.WORKFLOW_IDS}


def test_every_replay_has_a_fresh_run_id(vw, report):
    run_ids = [record.run_id for record in report.records]
    assert len(set(run_ids)) == 50


def test_same_input_reproduces_the_same_hash(vw, report):
    for workflow_id in vw.WORKFLOW_IDS:
        hashes = {record.input_hash for record in report.records
                  if record.workflow_id == workflow_id}
        assert len(hashes) == 1, workflow_id
        (expected,) = hashes
        assert expected == vw.input_hash_for(workflow_id)


def test_overall_success_meets_the_release_threshold(vw, report):
    assert report.overall_success_rate >= 0.80
    for workflow_id, stats in report.per_workflow.items():
        assert stats["total"] == 5
    gate = report.release_gate
    assert gate["meets_threshold"] is True
    assert gate["zero_r3_r4"] is True
    assert gate["r3_r4_executions"] == 0
    assert gate["real_orders"] == 0
    assert gate["credential_leaks"] == 0


def test_failures_keep_their_original_classification(vw, report):
    for record in report.records:
        if record.success:
            assert record.error_class is None
        else:
            assert record.error_class
            assert record.error_class.startswith("ERR_")
    total = sum(
        stats["successes"] for stats in report.per_workflow.values())
    expected = round(report.overall_success_rate * 50)
    assert total == expected


def test_h03_replays_are_real_browser_witnesses(vw, report):
    h03 = [record for record in report.records if record.workflow_id == "H03"]
    assert len(h03) == 5
    for record in h03:
        assert record.success is True
        # Browser-witness latency is not measured by this runner: null with
        # an explicit reason, never a fabricated duration.
        assert record.latency_ms is None
        assert record.latency_reason == \
            vw.BROWSER_WITNESS_LATENCY_REASON
        assert record.detail["browser_tool"] == "kimi-cu-js"
        assert record.detail["readback_match"] is True
        assert record.detail["sent"] is False
        assert record.detail["no_new_trace"] is True
        assert record.detail["telemetry_after"] == record.detail["telemetry_before"]
        assert record.detail["url"].startswith(BASE_URL)


def test_h09_verdict_is_recorded_honestly(vw, report):
    h09 = [record for record in report.records if record.workflow_id == "H09"]
    assert len(h09) == 5
    for record in h09:
        # The real template one-click route is broken in the source product
        # (committed route/API drift); every replay records the honest
        # unsupported verdict with per-template server evidence.
        assert record.success is False
        assert record.error_class == "ERR_HERMASS_UNSUPPORTED"
        assert "templates_unsupported" in record.detail["error"]


def test_baseline_file_has_fifty_records_and_links(report):
    payload = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    assert len(payload["records"]) == 50
    assert len(payload["evidence_links"]) == 50
    assert len(set(payload["evidence_links"])) == 50
    for link in payload["evidence_links"]:
        assert link.startswith("evidence/")
    assert payload["release_gate"]["meets_threshold"] is True
    assert payload["summary"]["real_orders"] == 0
    assert payload["summary"]["credential_leaks"] == 0
    assert payload["provenance"]["source_head"] == SOURCE_HEAD
    assert "quota_override" in payload["provenance"]
    # H03 latency is null with reason; percentiles exclude it on a
    # documented measured-workflow basis.
    basis = payload["summary"]["latency_basis"]
    assert basis["excluded_workflows"] == \
        {"H03": "not_measured_browser_witness"}
    assert "H03" not in basis["measured_workflows"]
    h03_stats = payload["summary"]["per_workflow"]["H03"]
    assert h03_stats["latency_p50_ms"] is None
    assert h03_stats["latency_reason"] == "not_measured_browser_witness"
    h03_records = [r for r in payload["records"] if r["workflow_id"] == "H03"]
    assert all(r["latency_ms"] is None for r in h03_records)
    assert all(r["latency_reason"] == "not_measured_browser_witness"
               for r in h03_records)
    # No absolute local paths anywhere in the durable evidence.
    for record in payload["records"]:
        path = EVIDENCE_DIR.parent / record["evidence_link"]
        text = path.read_text(encoding="utf-8")
        assert "/Users/" not in text
        assert "/home/" not in text


def test_r2_replays_carry_matching_grant_bindings(vw, report):
    from workbench_action.actions import RiskLevel
    from datetime import datetime, timezone

    r2_workflows = {workflow_id for workflow_id, risk in
                    vw.WORKFLOW_RISKS.items() if risk == RiskLevel.R2}
    assert r2_workflows == {"H04", "H05", "H06", "H07", "H09", "H10"}
    r2_records = [record for record in report.records
                  if record.workflow_id in r2_workflows]
    assert len(r2_records) == 30
    for record in r2_records:
        binding = record.grant_binding
        assert binding is not None, record.run_id
        assert binding["workflow_id"] == vw.WORKFLOW_ID
        assert binding["connector_version"] == vw.CONNECTOR_VERSION
        assert binding["run_id"] == record.run_id
        assert binding["input_hash"] == record.input_hash
        expires_at = datetime.fromisoformat(binding["expires_at"])
        assert expires_at > datetime(2026, 12, 18, tzinfo=timezone.utc)
    # R1 workflows never mint grants in the official chain.
    r1_records = [record for record in report.records
                  if record.workflow_id not in r2_workflows]
    assert len(r1_records) == 20
    assert all(record.grant_binding is None for record in r1_records)
    # The gate engaged even where the business outcome failed (H09).
    h09 = [r for r in r2_records if r.workflow_id == "H09"]
    assert len(h09) == 5
    assert all(r.policy.allowed and r.grant_binding is not None for r in h09)


def test_baseline_records_carry_grant_bindings(report):
    payload = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    r2_records = [r for r in payload["records"]
                  if r["workflow_id"] in
                  ("H04", "H05", "H06", "H07", "H09", "H10")]
    assert len(r2_records) == 30
    for record in r2_records:
        binding = record["grant_binding"]
        assert binding["run_id"] == record["run_id"]
        assert binding["input_hash"] == record["input_hash"]
        assert binding["workflow_id"] == "hermass-v1"
