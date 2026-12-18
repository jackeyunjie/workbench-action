"""Real-contract regressions for the Hermass connector.

Every expectation here was root-caused against the isolated live Hermass
service on 127.0.0.1:8010 (see docs/evidence/hermass-m1-baseline.json
provenance and the task-5 report). The recorded sanitized fixtures under
tests/fixtures/hermass_real/ pin the exact response envelopes; MockTransport
asserts both what we send (``initial_capital``, never broker state) and what
we accept (no ``done``-only pass, no stub data version, no foreign trace).
"""

import copy
import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from workbench_action.hermass import (
    DataVersionUnavailable,
    HermassConnector,
    HermassError,
    HermassIncompleteResponseError,
    HermassUnsupportedError,
    HermassValidationFailedError,
    canonical_json_hash,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "hermass_real"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def fixture_trace(name):
    payload = fixture(name)
    return payload["trace_id"]


class Recorder:
    """MockTransport that records requests and replays scripted answers."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests = []

    def handler(self, request):
        self.requests.append(request)
        if not self.answers:
            return httpx.Response(500, json={"detail": "script exhausted"})
        answer = self.answers.pop(0)
        if callable(answer):
            return answer(request)
        return answer


def make_connector(recorder, cookie="session=ok"):
    return HermassConnector(
        base_url="http://127.0.0.1:8010",
        transport=httpx.MockTransport(recorder.handler),
    )


def json_answer(payload, status=200):
    return lambda request: httpx.Response(status, json=payload)


# ---- H04: deterministic session dialogue -------------------------------


def test_session_view_uses_session_id_not_id():
    recorder = Recorder([
        json_answer(fixture("session_created.json")),
    ])
    connector = make_connector(recorder)
    session = connector.start_deterministic_session(
        "MA5上穿MA20买入，跌破MA10卖出，止损8%")
    assert session["session_id"].startswith("conv-")
    assert session["status"] == "needs_clarification"
    assert session["missing_fields"] == ["max_position_pct"]
    assert session["revision"] == 1
    sent = json.loads(recorder.requests[0].content)
    assert sent == {"message": "MA5上穿MA20买入，跌破MA10卖出，止损8%",
                    "mode": "deterministic"}


def test_compile_deterministic_session_reads_real_bundle():
    bundle = fixture("compile_bundle.json")
    recorder = Recorder([
        json_answer({"session": fixture("session_created.json")["session"]}),
        json_answer(bundle),
    ])
    connector = make_connector(recorder)
    session = connector.start_deterministic_session("msg")
    compiled = connector.compile_deterministic_session(
        session["session_id"], expected_revision=session["revision"])
    assert compiled.dsl["schema_version"] == "strategy_dsl_v2"
    assert compiled.trace_id == bundle["session"]["root_trace_id"]
    assert compiled.input_hash == canonical_json_hash(compiled.dsl)
    compile_request = recorder.requests[1]
    assert compile_request.url.path.endswith(
        f"/api/strategy-lab/conversation/sessions/{session['session_id']}/compile")
    assert json.loads(compile_request.content) == {"expected_revision": 1}


def test_add_turn_carries_expected_revision():
    session = fixture("session_created.json")["session"]
    after_turn = dict(session, revision=2, status="draft_ready")
    recorder = Recorder([
        json_answer(fixture("session_created.json")),
        json_answer({"session": after_turn}),
    ])
    connector = make_connector(recorder)
    first = connector.start_deterministic_session("msg")
    second = connector.add_deterministic_turn(
        first["session_id"], "仓位20%", expected_revision=first["revision"])
    assert second["status"] == "draft_ready"
    body = json.loads(recorder.requests[1].content)
    assert body == {"message": "仓位20%", "expected_revision": 1}


# ---- H05: validation envelope ------------------------------------------


def test_validate_reads_real_envelope():
    recorder = Recorder([json_answer(fixture("validate_ok.json"))])
    connector = make_connector(recorder)
    expected = fixture_trace("validate_ok.json")
    result = connector.validate_dsl({"dsl": 1}, trace_id=expected)
    assert result.passed is True
    assert result.triggered_rules == ()
    assert result.trace_id == expected


def test_validate_redline_probe_triggers_real_rule():
    recorder = Recorder([json_answer(fixture("validate_redline.json"))])
    connector = make_connector(recorder)
    expected = fixture_trace("validate_redline.json")
    result = connector.validate_dsl({"exit": []}, trace_id=expected)
    assert result.passed is False
    assert result.triggered_rules == ("RL_EXIT_MUST_HAVE_STOP_LOSS",)


def test_validate_done_only_is_incomplete():
    recorder = Recorder([json_answer({"status": "done"})])
    connector = make_connector(recorder)
    with pytest.raises(HermassIncompleteResponseError):
        connector.validate_dsl({}, trace_id="t")


# ---- H06/H07: preview and backtest envelopes ----------------------------


def test_preview_reads_real_envelope_without_data_version():
    recorder = Recorder([json_answer(fixture("preview_ok.json"))])
    connector = make_connector(recorder)
    compiled = connector.compile_deterministic_session(
        "s", expected_revision=0) if False else None
    from workbench_action.hermass import CompiledStrategy
    expected = fixture_trace("preview_ok.json")
    compiled = CompiledStrategy(
        dsl=fixture("compile_bundle.json")["dsl"], trace_id=expected,
        input_hash="h", raw_validation=None)
    result = connector.preview_strategy(compiled)
    assert result.passed is True
    assert result.overall_status == "partial"
    assert result.total_estimated_hits == 140505
    assert result.data_version is None  # real preview carries none
    body = json.loads(recorder.requests[0].content)
    assert body["data_source"] == "duckdb"
    assert body["trace_id"] == expected


def test_backtest_sends_initial_capital_and_no_broker_state():
    recorder = Recorder([
        json_answer(fixture("preview_ok.json")),
        json_answer(fixture("backtest_ok.json")),
    ])
    connector = make_connector(recorder)
    from workbench_action.hermass import CompiledStrategy
    expected = fixture_trace("backtest_ok.json")
    compiled = CompiledStrategy(
        dsl=fixture("compile_bundle.json")["dsl"], trace_id=expected,
        input_hash="h", raw_validation=None)
    result = connector.backtest_strategy(
        compiled, start_date="2024-01-01", end_date="2024-03-31")
    assert result.status == "success"
    assert result.data_version == "data-p116-foundation-2024-v1"
    assert result.metrics["trade_count"] == 24
    body = json.loads(recorder.requests[1].content)
    assert body["initial_capital"] == 1_000_000
    assert "initial_cash" not in body
    assert "existing_positions" not in body
    assert "broker_snapshot" not in body


def test_backtest_mock_data_version_is_not_real():
    payload = fixture("backtest_ok.json")
    payload["backtest"]["data_version"] = "mock_v1_seed42"
    recorder = Recorder([
        json_answer(fixture("preview_ok.json")),
        json_answer(payload),
    ])
    connector = make_connector(recorder)
    from workbench_action.hermass import CompiledStrategy
    expected = fixture_trace("backtest_ok.json")
    compiled = CompiledStrategy(
        dsl=fixture("compile_bundle.json")["dsl"], trace_id=expected,
        input_hash="h", raw_validation=None)
    with pytest.raises(DataVersionUnavailable):
        connector.backtest_strategy(compiled)


def test_backtest_unknown_version_maps_to_data_unavailable():
    payload = fixture("backtest_bad_version.json")
    recorder = Recorder([
        json_answer(fixture("preview_ok.json")),
        httpx.Response(payload["status_hint"],
                       json={"detail": payload["detail"]}),
    ])
    connector = make_connector(recorder)
    from workbench_action.hermass import CompiledStrategy
    expected = fixture_trace("backtest_ok.json")
    compiled = CompiledStrategy(
        dsl=fixture("compile_bundle.json")["dsl"], trace_id=expected,
        input_hash="h", raw_validation=None)
    with pytest.raises(DataVersionUnavailable):
        connector.backtest_strategy(compiled, data_version="nope-v9")


def test_backtest_done_only_is_incomplete():
    recorder = Recorder([
        json_answer(fixture("preview_ok.json")),
        json_answer({"trace_id": "t-done", "success": True,
                     "backtest": {"status": "done"}}),
    ])
    connector = make_connector(recorder)
    from workbench_action.hermass import CompiledStrategy
    compiled = CompiledStrategy(
        dsl=fixture("compile_bundle.json")["dsl"], trace_id="t-done",
        input_hash="h", raw_validation=None)
    with pytest.raises(HermassIncompleteResponseError):
        connector.backtest_strategy(compiled)


# ---- H08: evidence envelope ----------------------------------------------


def test_evidence_reads_real_timeline_envelope():
    recorder = Recorder([json_answer(fixture("evidence_ok.json"))])
    connector = make_connector(recorder)
    expected = fixture_trace("evidence_ok.json")
    summary = fixture("evidence_ok.json")["evidence"]["summary"]
    result = connector.read_evidence(expected)
    assert result.audit_record_count == summary["audit_record_count"] >= 1
    assert result.trade_count == summary["trade_count"] >= 1
    assert "audit" in result.entry_kinds
    assert "trade" in result.entry_kinds
    assert result.trace_id == expected


def test_evidence_without_trades_is_incomplete():
    payload = fixture("evidence_ok.json")
    payload["evidence"]["summary"]["trade_count"] = 0
    payload["evidence"]["entries"] = [
        e for e in payload["evidence"]["entries"]
        if e["kind"] not in ("trade", "trade_event")
    ]
    recorder = Recorder([json_answer(payload)])
    connector = make_connector(recorder)
    with pytest.raises(HermassIncompleteResponseError):
        connector.read_evidence(fixture_trace("evidence_ok.json"))


# ---- H09: template run real route -----------------------------------------


def _template_run_answer(template_id):
    def _answer(request):
        assert request.headers["Content-Type"].startswith(
            "application/x-www-form-urlencoded")
        body = dict(
            pair.split("=", 1) for pair in request.content.decode().split("&"))
        assert body == {"start_date": "2024-01-01", "end_date": "2024-03-31"}
        return httpx.Response(
            500, text="Internal Server Error",
            headers={"Content-Type": "text/plain"})
    return _answer


def test_template_run_records_honest_unsupported_on_server_error():
    recorder = Recorder([
        _template_run_answer("ma"),
        _template_run_answer("state_volume"),
    ])
    connector = make_connector(recorder)
    result = connector.run_template_comparison(
        template_ids=("ma", "state_volume"),
        start_date="2024-01-01", end_date="2024-03-31")
    assert result.status == "unsupported"
    assert all(run.status == "unsupported" for run in result.runs)
    assert result.report is None
    assert {run.template_id for run in result.runs} == {"ma", "state_volume"}


def test_template_run_completed_path_verifies_trace_and_compares():
    traces = {"ma": "772272df-ec10-4a89-b23b-46320102ee44",
              "state_volume": "883283ea-fd20-5b90-c34c-57431213ff55"}

    def run_ok(template_id):
        def _answer(request):
            html = (f'<html><body><input type="text" id="trace_id" '
                    f'name="trace_id" value="{traces[template_id]}" required>'
                    f'<p>模板一键运行完成</p></body></html>')
            return httpx.Response(200, text=html,
                                  headers={"Content-Type": "text/html"})
        return _answer

    def report_ok(request):
        trace = request.url.path.rsplit("/", 2)[-2]
        return httpx.Response(200, json={
            "trace_id": trace, "success": True,
            "report": {"data_version": "data-p116-foundation-2024-v1",
                       "status": "success",
                       "metrics": {"trade_count": 3}}})

    def compare_ok(request):
        form = request.content.decode().split("&")
        assert ("selected_template_ids=ma" in form
                and "selected_template_ids=state_volume" in form)
        html = ("<html><body><h2>模板对比报告</h2><p>短线均线金叉</p>"
                "<table>ma vs state_volume</table></body></html>")
        return httpx.Response(200, text=html,
                              headers={"Content-Type": "text/html"})

    recorder = Recorder([
        run_ok("ma"), report_ok, run_ok("state_volume"), report_ok,
        compare_ok,
    ])
    connector = make_connector(recorder)
    result = connector.run_template_comparison(
        template_ids=("ma", "state_volume"),
        start_date="2024-01-01", end_date="2024-03-31")
    assert result.status == "completed"
    by_id = {run.template_id: run for run in result.runs}
    assert by_id["ma"].status == "completed"
    assert by_id["ma"].trace_id == traces["ma"]
    assert by_id["ma"].data_version == "data-p116-foundation-2024-v1"
    assert by_id["state_volume"].status == "completed"
    assert result.report is not None
    assert sorted(result.report["compare_mentions"]) ==         ["ma", "state_volume"]


def test_template_run_error_page_marks_unsupported_not_completed():
    def run_error(request):
        html = ("<html><body><p>模板一键运行初始化失败: 'dict' object has no "
                "attribute 'natural_language'</p></body></html>")
        return httpx.Response(200, text=html,
                              headers={"Content-Type": "text/html"})

    recorder = Recorder([run_error])
    connector = make_connector(recorder)
    result = connector.run_template_comparison(
        template_ids=("momentum_6m",),
        start_date="2024-01-01", end_date="2024-03-31")
    assert result.status == "unsupported"
    (run,) = result.runs
    assert run.status == "unsupported"
    assert "natural_language" in run.raw["error"]


# ---- H10: report export ----------------------------------------------------


def test_export_report_reads_real_envelope(tmp_path):
    recorder = Recorder([json_answer(fixture("report_ok.json"))])
    connector = make_connector(recorder)
    expected = fixture_trace("report_ok.json")
    artifact = connector.export_report(expected, out_dir=tmp_path)
    assert artifact.sha256
    assert json.loads(artifact.path.read_text(encoding="utf-8"))["trace_id"] \
        == expected


# ---- H01/H02: page readback -------------------------------------------------


def test_probe_login_wall_and_fetch_page():
    recorder = Recorder([
        httpx.Response(303, headers={
            "Location": "/onboarding/login?next=/strategy-lab/templates"}),
        httpx.Response(200, text="<html><h1>策略模板库</h1></html>",
                       headers={"Content-Type": "text/html"}),
    ])
    connector = make_connector(recorder)
    wall = connector.probe_login_wall("/strategy-lab/templates")
    assert wall.reached is False
    assert wall.login_required is True
    assert wall.url == "/onboarding/login?next=/strategy-lab/templates"
    nav, text = connector.fetch_page("/strategy-lab/templates")
    assert nav.reached is True
    assert "策略模板库" in text


def test_login_posts_real_form_fields():
    recorder = Recorder([
        httpx.Response(303, headers={"Location": "/strategy-lab/templates",
                                     "Set-Cookie": "hermass_invite_token=x; Path=/"}),
    ])
    connector = HermassConnector(
        base_url="http://127.0.0.1:8010",
        transport=httpx.MockTransport(recorder.handler),
    )
    result = connector.login_with_invite(
        "wba-test-only", next_path="/strategy-lab/templates")
    request = recorder.requests[0]
    assert request.url.path == "/onboarding/login"
    assert request.headers["Content-Type"].startswith(
        "application/x-www-form-urlencoded")
    form = {key: values[0] for key, values in
            parse_qs(request.content.decode()).items()}
    assert form == {
        "login_mode": "token",
        "invite_token": "wba-test-only",
        "agree_disclaimer": "on",
        "next": "/strategy-lab/templates",
    }
    assert result.reached is True
