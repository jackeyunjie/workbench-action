"""H09 template comparison, H10 report export and signed workflow packs.

Run against the isolated fake in ``tests/fakes/hermass_api.py``; no real
Hermass service or real market data is involved. H09 must run the real
template ids with the frozen 2024-Q1 window, initial cash and duckdb data
source, and an unsupported template yields status ``unsupported`` with no
compare request and no substituted template. H10 persists the run report
locally with an atomic write and a SHA-256 that anyone can recompute from
the bytes on disk, and never shares it externally.

Signing is canonical and deterministic: HMAC-SHA256 over the canonical
JSON serialization of the manifest. Wrong schema, empty workflows, a
missing trace anchor, a non-HMAC-SHA256 envelope and a missing NOTICE must
all fail verification.
"""

import hashlib
import json
import os
from pathlib import Path

import pytest

from workbench_action.hermass import (
    COMPARE_REPORT_PATH,
    HMAC_SHA256,
    SIGNING_KEY_ENV,
    SUPPORTED_TEMPLATE_IDS,
    HermassConnector,
    HermassForbiddenError,
    HermassIncompleteResponseError,
    PackError,
    ReportArtifact,
    sign_manifest,
    verify_manifest,
)
from fakes.hermass_api import (
    AVAILABLE_DATA_VERSION,
    COMPARE_REPORT_PATH as FAKE_COMPARE_PATH,
    FakeHermassApi,
    KNOWN_TEMPLATES,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = REPO_ROOT / "workflows" / "hermass" / "v1" / "manifest.json"
TEST_SIGNING_KEY = os.environ.get(SIGNING_KEY_ENV) or "test-only-signing-key"
FROZEN_SAMPLE = "MA5上穿MA20买入，跌破MA10卖出，止损8%"


@pytest.fixture()
def fake_api():
    with FakeHermassApi() as api:
        yield api


@pytest.fixture()
def connector(fake_api):
    return HermassConnector(fake_api.base_url, timeout_s=5)


@pytest.fixture()
def logged_in(connector):
    connector.login_with_invite(FakeHermassApi.INVITE_TOKEN, next_path="/")
    return connector


# -- H09 template comparison --------------------------------------------------


def _working_api(fake_api):
    fake_api.template_route_working = True
    return fake_api


def test_h09_comparison_runs_both_templates_with_frozen_window(fake_api,
                                                               logged_in):
    _working_api(fake_api)
    result = logged_in.run_template_comparison(
        start_date="2024-01-01", end_date="2024-03-31")
    assert result.status == "completed"
    assert result.template_ids == SUPPORTED_TEMPLATE_IDS
    assert [run.template_id for run in result.runs] == ["ma", "state_volume"]
    assert all(run.status == "completed" for run in result.runs)
    assert all(run.data_version == AVAILABLE_DATA_VERSION
               for run in result.runs)
    assert set(result.trace_ids) == set(KNOWN_TEMPLATES)
    compare = fake_api.compare_bodies[0]
    assert "selected_template_ids=ma" in compare
    assert "selected_template_ids=state_volume" in compare
    methods_paths = list(fake_api.request_log)
    compare_at = methods_paths.index(("POST", COMPARE_REPORT_PATH))
    run_ats = [index for index, item in enumerate(methods_paths)
               if item == ("POST", "/strategy-lab/templates/ma/run")
               or item == ("POST", "/strategy-lab/templates/state_volume/run")]
    assert len(run_ats) == 2
    report_ats = [index for index, item in enumerate(methods_paths)
                  if item[0] == "GET" and item[1].endswith("/report")]
    assert len(report_ats) == 2
    assert compare_at > max(run_ats) and compare_at > max(report_ats)


def test_h09_report_rows_match_each_template_run(fake_api, logged_in):
    _working_api(fake_api)
    result = logged_in.run_template_comparison()
    runs = {run.template_id: run for run in result.runs}
    assert runs["ma"].metrics["trade_count"] == 2
    assert runs["state_volume"].metrics["trade_count"] == 5
    assert result.report["selected_template_ids"] == ["ma", "state_volume"]
    assert sorted(result.report["compare_mentions"]) == \
        ["ma", "state_volume"]
    expected_hash = hashlib.sha256(
        json.dumps(result.report, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":")).encode("utf-8")).hexdigest()
    assert result.report_hash == expected_hash


def test_h09_unknown_template_returns_unsupported_and_never_substitutes(
        fake_api, logged_in):
    _working_api(fake_api)
    result = logged_in.run_template_comparison(("ma", "mystery_template"))
    assert result.status == "unsupported"
    unknown = [run for run in result.runs if run.template_id == "mystery_template"]
    assert len(unknown) == 1
    assert unknown[0].status == "unsupported"
    assert unknown[0].trace_id is None
    assert unknown[0].metrics is None
    assert "mystery_template" not in result.trace_ids
    assert result.report is None
    assert result.report_hash is None
    assert fake_api.compare_bodies == []


def test_h09_broken_route_records_honest_unsupported(fake_api, logged_in):
    # Real service behavior: the template one-click route is broken in the
    # source product; both legacy ids fail and no template is substituted.
    result = logged_in.run_template_comparison()
    assert result.status == "unsupported"
    assert all(run.status == "unsupported" for run in result.runs)
    assert result.report is None
    assert fake_api.compare_bodies == []


def test_h09_template_run_without_trace_is_unsupported(fake_api, logged_in):
    _working_api(fake_api)
    fake_api.template_run_omits_trace = True
    result = logged_in.run_template_comparison()
    assert result.status == "unsupported"
    assert all(run.reason == "trace_not_rendered" for run in result.runs)
    assert fake_api.compare_bodies == []


def test_h09_compare_report_missing_template_mention_is_incomplete(fake_api,
                                                                   logged_in):
    _working_api(fake_api)
    fake_api.compare_omits_mentions = True
    with pytest.raises(HermassIncompleteResponseError) as err:
        logged_in.run_template_comparison()
    assert err.value.code == "ERR_HERMASS_INCOMPLETE"


def test_h09_rejects_malformed_template_id_list(fake_api, logged_in):
    with pytest.raises(PackError):
        logged_in.run_template_comparison(())
    with pytest.raises(PackError):
        logged_in.run_template_comparison(("ma", "ma"))


def test_h09_requires_authentication(fake_api):
    anon = HermassConnector(fake_api.base_url, timeout_s=5)
    with pytest.raises(HermassForbiddenError) as err:
        anon.run_template_comparison()
    assert err.value.code == "ERR_HERMASS_FORBIDDEN"
    assert fake_api.compare_bodies == []


# -- H10 report export ----------------------------------------------------------


def _completed_comparison(fake_api, logged_in):
    fake_api.template_route_working = True
    return logged_in.run_template_comparison()


def test_h10_export_report_writes_atomic_json_with_sha256(fake_api, logged_in,
                                                          tmp_path):
    comparison = _completed_comparison(fake_api, logged_in)
    trace_id = comparison.trace_ids["ma"]
    artifact = logged_in.export_report(trace_id, tmp_path)
    assert isinstance(artifact, ReportArtifact)
    assert artifact.path == tmp_path / f"{trace_id}.report.json"
    written = artifact.path.read_bytes()
    assert hashlib.sha256(written).hexdigest() == artifact.sha256
    payload = json.loads(written)
    assert payload["trace_id"] == trace_id
    assert payload["report"]["template_id"] == "ma"
    assert payload["report"]["metrics"]


def test_h10_export_missing_trace_id_fails_before_any_request(fake_api,
                                                              logged_in,
                                                              tmp_path):
    requests_before = list(fake_api.request_log)
    with pytest.raises(PackError) as err:
        logged_in.export_report("", tmp_path)
    with pytest.raises(PackError):
        logged_in.export_report("   ", tmp_path)
    assert err.value.code == "ERR_HERMASS_PACK"
    assert fake_api.request_log == requests_before
    assert list(tmp_path.iterdir()) == []


def test_h10_report_done_status_without_report_body_is_not_proof(fake_api,
                                                                 logged_in,
                                                                 tmp_path):
    comparison = _completed_comparison(fake_api, logged_in)
    fake_api.report_done_only = True
    with pytest.raises(HermassIncompleteResponseError) as err:
        logged_in.export_report(comparison.trace_ids["ma"], tmp_path)
    assert err.value.code == "ERR_HERMASS_INCOMPLETE"
    assert list(tmp_path.iterdir()) == []


def test_h10_report_trace_mismatch_is_not_proof(fake_api, logged_in,
                                                tmp_path):
    comparison = _completed_comparison(fake_api, logged_in)
    fake_api.report_wrong_trace = True
    with pytest.raises(HermassIncompleteResponseError) as err:
        logged_in.export_report(comparison.trace_ids["ma"], tmp_path)
    assert err.value.code == "ERR_HERMASS_INCOMPLETE"
    assert list(tmp_path.iterdir()) == []


def test_h10_unknown_trace_is_not_synthesized(fake_api, logged_in, tmp_path):
    with pytest.raises(Exception) as err:
        logged_in.export_report("trace-never-run", tmp_path)
    assert "ERR_HERMASS_HTTP" in str(err.value)
    assert list(tmp_path.iterdir()) == []


def test_h10_never_shares_report_externally(fake_api, logged_in, tmp_path):
    comparison = _completed_comparison(fake_api, logged_in)
    requests_before = len(fake_api.request_log)
    logged_in.export_report(comparison.trace_ids["state_volume"], tmp_path)
    afterwards = fake_api.request_log[requests_before:]
    assert afterwards[0][0] == "GET"
    posts = [path for method, path in afterwards if method == "POST"]
    assert posts == []


@pytest.mark.parametrize("bad_trace_id", [
    "../escape",
    "a/b",
    "..\\x",
    ".hidden",
    "x" * 129,
])
def test_h10_export_rejects_path_like_trace_id(fake_api, logged_in,
                                               tmp_path, bad_trace_id):
    requests_before = list(fake_api.request_log)
    with pytest.raises(PackError) as err:
        logged_in.export_report(bad_trace_id, tmp_path / "out")
    assert "invalid_trace_id" in str(err.value)
    assert fake_api.request_log == requests_before
    out_dir = tmp_path / "out"
    assert not out_dir.exists() or list(out_dir.iterdir()) == []
    assert not (tmp_path / "escape.report.json").exists()


def test_h10_export_accepts_legitimate_dotted_trace_id(fake_api, logged_in,
                                                       tmp_path):
    fake_api.template_runs["trace.2024.abc"] = {
        "trace_id": "trace.2024.abc",
        "template_id": "ma",
        "data_version": "if-daily-2024q1",
        "metrics": {"total_return_pct": 1.0},
    }
    artifact = logged_in.export_report("trace.2024.abc", tmp_path)
    assert artifact.path == tmp_path / "trace.2024.abc.report.json"
    assert artifact.path.is_file()


# -- signed workflow packs ------------------------------------------------------


def _load_manifest():
    return json.loads(MANIFEST_PATH.read_text("utf-8"))


def _write_manifest(path, manifest):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                    "utf-8")


def _signed_manifest(tmp_path, manifest=None, notice=True):
    target = tmp_path / "workflows" / "hermass" / "v1" / "manifest.json"
    _write_manifest(target, _load_manifest() if manifest is None else manifest)
    if notice:
        (tmp_path / "NOTICE").write_text("attribution\n", "utf-8")
    sign_manifest(target, TEST_SIGNING_KEY)
    return target, Path(str(target) + ".sig"), TEST_SIGNING_KEY


def test_signed_manifest_verifies_true(tmp_path):
    manifest_path, signature_path, key = _signed_manifest(tmp_path)
    assert verify_manifest(manifest_path, signature_path, key) is True


def test_tampered_manifest_is_rejected(tmp_path):
    manifest_path, signature_path, key = _signed_manifest(tmp_path)
    manifest = json.loads(manifest_path.read_text("utf-8"))
    manifest["workflows"][0]["risk"] = 3
    _write_manifest(manifest_path, manifest)
    assert verify_manifest(manifest_path, signature_path, key) is False


def test_wrong_schema_version_is_rejected(tmp_path):
    manifest = _load_manifest()
    manifest["schema_version"] = 2
    manifest_path = tmp_path / "workflows" / "hermass" / "v1" / "manifest.json"
    _write_manifest(manifest_path, manifest)
    (tmp_path / "NOTICE").write_text("attribution\n", "utf-8")
    with pytest.raises(PackError) as err:
        sign_manifest(manifest_path, TEST_SIGNING_KEY)
    assert "unsupported_schema_version" in str(err.value)
    assert verify_manifest(manifest_path,
                           Path(str(manifest_path) + ".sig"),
                           TEST_SIGNING_KEY) is False


def test_empty_workflows_is_rejected(tmp_path):
    manifest = _load_manifest()
    manifest["workflows"] = []
    manifest_path = tmp_path / "workflows" / "hermass" / "v1" / "manifest.json"
    _write_manifest(manifest_path, manifest)
    (tmp_path / "NOTICE").write_text("attribution\n", "utf-8")
    with pytest.raises(PackError) as err:
        sign_manifest(manifest_path, TEST_SIGNING_KEY)
    assert "empty_workflows" in str(err.value)
    assert verify_manifest(manifest_path,
                           Path(str(manifest_path) + ".sig"),
                           TEST_SIGNING_KEY) is False


def test_missing_trace_id_is_rejected(tmp_path):
    manifest = _load_manifest()
    for workflow in manifest["workflows"]:
        if workflow["id"] == "H07":
            workflow["expected_evidence"].pop("trace_id")
    manifest_path = tmp_path / "workflows" / "hermass" / "v1" / "manifest.json"
    _write_manifest(manifest_path, manifest)
    (tmp_path / "NOTICE").write_text("attribution\n", "utf-8")
    with pytest.raises(PackError) as err:
        sign_manifest(manifest_path, TEST_SIGNING_KEY)
    assert "missing_trace_id" in str(err.value)
    assert verify_manifest(manifest_path,
                           Path(str(manifest_path) + ".sig"),
                           TEST_SIGNING_KEY) is False


def test_non_hmac_sha256_signature_is_rejected(tmp_path):
    manifest_path, _, key = _signed_manifest(tmp_path)
    envelope = json.loads(Path(str(manifest_path) + ".sig")
                          .read_text("utf-8"))
    forged = {
        "algorithm": "SHA256",
        "manifest_sha256": envelope["manifest_sha256"],
        "signature": envelope["signature"],
    }
    Path(str(manifest_path) + ".sig").write_text(
        json.dumps(forged, indent=2), "utf-8")
    assert verify_manifest(manifest_path, Path(str(manifest_path) + ".sig"),
                           key) is False


def test_missing_notice_is_rejected(tmp_path):
    manifest_path, signature_path, key = _signed_manifest(tmp_path,
                                                          notice=False)
    assert verify_manifest(manifest_path, signature_path, key) is False


def test_verify_with_wrong_key_is_false(tmp_path):
    manifest_path, signature_path, _ = _signed_manifest(tmp_path)
    assert verify_manifest(manifest_path, signature_path,
                           "another-test-key") is False


def test_sign_manifest_requires_a_key(tmp_path):
    manifest_path, _, _ = _signed_manifest(tmp_path)
    with pytest.raises(PackError) as err:
        sign_manifest(manifest_path, "")
    assert "missing_signing_key" in str(err.value)


def test_signing_is_canonical_and_deterministic(tmp_path):
    manifest = _load_manifest()
    first, _, _ = _signed_manifest(tmp_path / "a", manifest)

    def reshuffle(value):
        if isinstance(value, dict):
            return {key: reshuffle(value[key]) for key in reversed(value)}
        if isinstance(value, list):
            return [reshuffle(item) for item in value]
        return value

    shuffled = reshuffle(json.loads(json.dumps(manifest)))
    second, _, _ = _signed_manifest(tmp_path / "b", shuffled)
    first_env = json.loads(Path(str(first) + ".sig").read_text("utf-8"))
    second_env = json.loads(Path(str(second) + ".sig").read_text("utf-8"))
    assert first_env["algorithm"] == HMAC_SHA256
    assert first_env["manifest_sha256"] == second_env["manifest_sha256"]
    assert first_env["signature"] == second_env["signature"]


def test_signature_envelope_binds_manifest_sha256(tmp_path):
    manifest_path, _, _ = _signed_manifest(tmp_path)
    envelope = json.loads(Path(str(manifest_path) + ".sig").read_text("utf-8"))
    canonical = json.dumps(_load_manifest(), ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert envelope["manifest_sha256"] == digest


# -- H03 manifest semantics -------------------------------------------------------


def _h03_workflow(manifest):
    return next(workflow for workflow in manifest["workflows"]
                if workflow["id"] == "H03")


def test_manifest_h03_records_frozen_sample_input_at_r1():
    h03 = _h03_workflow(_load_manifest())
    assert h03["risk"] == 1
    assert h03["input"]["message"] == FROZEN_SAMPLE
    assert h03["input"]["send"] is False
    assert "invite" not in json.dumps(h03["input"],
                                      ensure_ascii=False).lower()
    evidence = h03["expected_evidence"]
    assert evidence["input_readback_match"] is True
    assert evidence["sent"] is False
    assert evidence["new_trace_id"] is False


def test_manifest_h03_documents_invite_login_as_prerequisite_note():
    h03 = _h03_workflow(_load_manifest())
    note = str(h03.get("note", "")).lower()
    assert "invite" in note and "login" in note
    assert "prerequisite" in note


def test_readme_does_not_label_invite_login_as_h03():
    readme = (REPO_ROOT / "README.md").read_text("utf-8")
    login_lines = [line for line in readme.splitlines()
                   if "login_with_invite" in line]
    assert login_lines
    assert all("H03" not in line for line in login_lines)
    assert "H03" in readme
    assert FROZEN_SAMPLE in readme
    assert "never send" in readme


# ---- manifest contract: spec risk map + real routes (final review) ---------


def test_manifest_risk_map_matches_spec_binding_table():
    manifest = _load_manifest()
    actual = {workflow["id"]: workflow["risk"]
              for workflow in manifest["workflows"]}
    assert actual == {
        "H01": 1, "H02": 1, "H03": 1, "H04": 2, "H05": 2,
        "H06": 2, "H07": 2, "H08": 1, "H09": 2, "H10": 2,
    }


def test_manifest_h09_entry_names_real_form_routes():
    h09 = next(workflow for workflow in _load_manifest()["workflows"]
               if workflow["id"] == "H09")
    assert "POST /strategy-lab/templates/{id}/run" in h09["entry"]
    assert "/strategy-lab/templates/compare/report" in h09["entry"]
    assert "/api/strategy-lab/templates/runs" not in h09["entry"]


def test_manifest_h05_red_line_names_real_rule():
    h05 = next(workflow for workflow in _load_manifest()["workflows"]
               if workflow["id"] == "H05")
    assert h05["input"]["red_line"] == "RL_EXIT_MUST_HAVE_STOP_LOSS"


def test_manifest_h03_records_isolated_acceptance_entry():
    h03 = _h03_workflow(_load_manifest())
    note = json.dumps(h03, ensure_ascii=False)
    assert "127.0.0.1:8010" in note
    assert "quant.supertrader.world" in note  # product entry kept
