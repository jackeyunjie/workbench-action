"""H06/H07 research execution tests: preview and light backtest.

Run against the isolated fake in ``tests/fakes/hermass_api.py``; no real
Hermass service, real market data or assisted model is involved. Preview
red lines, missing data versions and incomplete run payloads must fail
loudly instead of passing as synthetic successes.
"""

import pytest

from workbench_action.hermass import (
    BacktestResult,
    DataVersionUnavailable,
    HermassConnector,
    HermassForbiddenError,
    HermassIncompleteResponseError,
    HermassUpstreamError,
    PreviewResult,
)
from fakes.hermass_api import (
    AVAILABLE_DATA_VERSION,
    PREVIEW_HITS,
    PREVIEW_PATH,
    TEMPLATES_PATH,
    FakeHermassApi,
)

FROZEN_MA_SAMPLE = "MA5上穿MA20买入，跌破MA10卖出，止损8%"


@pytest.fixture()
def fake_api():
    with FakeHermassApi() as api:
        yield api


@pytest.fixture()
def connector(fake_api):
    return HermassConnector(fake_api.base_url, timeout_s=5)


@pytest.fixture()
def logged_in(connector):
    connector.login_with_invite(FakeHermassApi.INVITE_TOKEN,
                                next_path=TEMPLATES_PATH)
    return connector


@pytest.fixture()
def compiled(logged_in):
    return logged_in.compile_strategy(FROZEN_MA_SAMPLE)


# -- H06 preview ------------------------------------------------------------


def test_preview_reads_back_data_source_trace_status_and_hits(fake_api,
                                                              compiled,
                                                              logged_in):
    preview = logged_in.preview_strategy(compiled)
    assert isinstance(preview, PreviewResult)
    assert preview.trace_id == compiled.trace_id
    assert preview.data_source == "duckdb"
    # The real preview envelope carries no data version; the version gate
    # lives on the backtest response.
    assert preview.data_version is None
    assert preview.overall_status == "partial"
    assert preview.total_estimated_hits == PREVIEW_HITS
    assert preview.passed is True
    request = fake_api.preview_bodies[-1]
    assert request["data_source"] == "duckdb"
    assert request["trace_id"] == compiled.trace_id
    assert request["dsl"] == dict(compiled.dsl)


def test_preview_red_line_is_a_forbidden_stop(fake_api, logged_in):
    fake_api.compile_drops_stop = True
    draft = logged_in.compile_strategy(FROZEN_MA_SAMPLE)
    with pytest.raises(HermassForbiddenError) as err:
        logged_in.preview_strategy(draft)
    assert err.value.code == "ERR_HERMASS_FORBIDDEN"


def test_mock_data_version_is_not_a_real_pass(fake_api, compiled, logged_in):
    fake_api.backtest_data_version = "mock_v1_seed42"
    with pytest.raises(DataVersionUnavailable) as err:
        logged_in.backtest_strategy(compiled)
    assert err.value.code == "ERR_HERMASS_DATA_VERSION_UNAVAILABLE"


# -- H07 backtest -------------------------------------------------------------


def test_research_chain_has_real_trace_and_evidence(fake_api, compiled,
                                                    logged_in):
    backtest = logged_in.backtest_strategy(compiled)
    assert isinstance(backtest, BacktestResult)
    assert backtest.trace_id == compiled.trace_id
    assert backtest.metrics
    evidence = logged_in.read_evidence(backtest.trace_id)
    assert evidence.audit_record_count >= 1
    assert evidence.trade_count >= 1


def test_backtest_payload_uses_frozen_window_and_no_broker_state(fake_api,
                                                                 compiled,
                                                                 logged_in):
    logged_in.backtest_strategy(compiled)
    request = fake_api.backtest_bodies[-1]
    assert request["start_date"] == "2024-01-01"
    assert request["end_date"] == "2024-03-31"
    assert request["initial_capital"] == 1_000_000
    assert "initial_cash" not in request
    assert "existing_positions" not in request
    assert "broker_snapshot" not in request


def test_backtest_forwards_explicit_real_data_version(fake_api, compiled,
                                                      logged_in):
    logged_in.backtest_strategy(compiled, data_version=AVAILABLE_DATA_VERSION)
    assert fake_api.backtest_bodies[-1]["data_version"] == AVAILABLE_DATA_VERSION


def test_missing_data_version_is_not_a_pass(fake_api, compiled, logged_in):
    with pytest.raises(DataVersionUnavailable) as err:
        logged_in.backtest_strategy(compiled, data_version="missing-v1")
    assert err.value.code == "ERR_HERMASS_DATA_VERSION_UNAVAILABLE"
    assert "data_version_unavailable" in str(err.value)


def test_preview_red_line_blocks_backtest(fake_api, logged_in):
    fake_api.compile_drops_stop = True
    draft = logged_in.compile_strategy(FROZEN_MA_SAMPLE)
    with pytest.raises(HermassForbiddenError):
        logged_in.backtest_strategy(draft)
    assert fake_api.backtest_bodies == []


def test_mock_data_version_never_counts_as_real(fake_api, compiled, logged_in):
    fake_api.backtest_data_version = "mock_v1_seed42"
    with pytest.raises(DataVersionUnavailable):
        logged_in.backtest_strategy(compiled)
    # The server answered and the client refused the version: the record
    # of what was actually sent stays visible.
    assert len(fake_api.backtest_bodies) == 1


def test_backtest_done_status_without_metrics_is_not_proof(fake_api, compiled,
                                                           logged_in):
    fake_api.backtest_done_only = True
    with pytest.raises(HermassIncompleteResponseError) as err:
        logged_in.backtest_strategy(compiled)
    assert err.value.code == "ERR_HERMASS_INCOMPLETE"


def test_backtest_trace_mismatch_is_not_proof(fake_api, compiled, logged_in):
    fake_api.backtest_wrong_trace = True
    with pytest.raises(HermassIncompleteResponseError) as err:
        logged_in.backtest_strategy(compiled)
    assert err.value.code == "ERR_HERMASS_INCOMPLETE"


# -- stable error mapping on research endpoints -------------------------------


def test_preview_http_errors_map_to_stable_codes(fake_api, logged_in, compiled):
    fake_api.fail_with(PREVIEW_PATH, 500)
    with pytest.raises(HermassUpstreamError) as err:
        logged_in.preview_strategy(compiled)
    assert err.value.code == "ERR_HERMASS_UPSTREAM"


def test_backtest_requires_authentication(fake_api, compiled, logged_in):
    anon = HermassConnector(fake_api.base_url, timeout_s=5)
    with pytest.raises(HermassForbiddenError) as err:
        anon.backtest_strategy(compiled)
    assert err.value.code == "ERR_HERMASS_FORBIDDEN"
    assert fake_api.backtest_bodies == []
