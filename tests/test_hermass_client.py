"""H01–H05 contract and negative tests for the Hermass HTTP connector.

Run against the isolated fake in ``tests/fakes/hermass_api.py``; no real
Hermass service, credentials or assisted model is involved.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from workbench_action import (
    Action,
    EvidenceWriter,
    RiskLevel,
    WorkbenchActionError,
)
from workbench_action.grants import PolicyEngine, WorkflowGrant
from workbench_action.hermass import (
    CONNECTOR_VERSION,
    WORKFLOW_ID,
    CompiledStrategy,
    HermassConnector,
    HermassForbiddenError,
    HermassIncompleteResponseError,
    HermassTimeoutError,
    HermassUnprocessableError,
    HermassUpstreamError,
    HermassValidationFailedError,
    NavigationResult,
    ValidationResult,
    canonical_json_hash,
)
from fakes.hermass_api import (
    LOGIN_PATH,
    START_PATH,
    TEMPLATES_PATH,
    VALIDATE_PATH,
    FakeHermassApi,
)

FROZEN_MA_SAMPLE = "MA5上穿MA20买入，跌破MA10卖出，止损8%"


def sha256_json(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def dsl_without_stop():
    return {
        "schema_version": "strategy_dsl_v2",
        "name": "MA 双均线交叉",
        "entry": [{"condition_type": "ma_golden_cross",
                   "params": {"fast_period": 5, "slow_period": 20}}],
        "exit": [{"condition_type": "price_cross_ma",
                  "params": {"timeframe": "D1", "ma_period": 10,
                             "direction": "below"}}],
    }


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


# -- H01/H02 navigation ---------------------------------------------------


def test_h01_templates_requires_login_and_stops_without_cookie(fake_api, connector):
    result = connector.open_templates()
    assert isinstance(result, NavigationResult)
    assert result.reached is False
    assert result.login_required is True
    assert fake_api.set_cookie_paths == []


def test_h01_templates_reaches_template_list_after_invite_login(fake_api, logged_in):
    result = logged_in.open_templates()
    assert result.reached is True
    assert result.login_required is False
    assert result.status_code == 200
    assert result.url.endswith(TEMPLATES_PATH)
    assert fake_api.set_cookie_paths == [LOGIN_PATH]


def test_h02_getting_started_page_is_read_back(logged_in):
    result = logged_in.open_getting_started()
    assert result.reached is True
    assert result.url.endswith(START_PATH)
    assert result.status_code == 200


# -- invite cookie acquisition --------------------------------------------


def test_invite_cookie_only_issued_by_onboarding_login(fake_api, connector):
    with pytest.raises(HermassForbiddenError) as err:
        connector.compile_strategy(FROZEN_MA_SAMPLE)
    assert err.value.code == "ERR_HERMASS_FORBIDDEN"
    assert fake_api.set_cookie_paths == []


def test_login_rejects_invalid_invite_token(fake_api, connector):
    with pytest.raises(HermassForbiddenError) as err:
        connector.login_with_invite("not-a-real-token",
                                    next_path=TEMPLATES_PATH)
    assert err.value.code == "ERR_HERMASS_FORBIDDEN"
    assert fake_api.set_cookie_paths == []


# -- H04 deterministic compile --------------------------------------------


def test_h04_compile_returns_dsl_trace_and_input_hash(fake_api, logged_in):
    result = logged_in.compile_strategy(FROZEN_MA_SAMPLE)
    assert result.dsl["schema_version"] == "strategy_dsl_v2"
    stop = [cond for cond in result.dsl["exit"]
            if cond["condition_type"] == "stop_loss_pct"]
    assert stop and stop[0]["params"]["value"] == 0.08
    assert result.trace_id
    assert result.input_hash == sha256_json(result.dsl)


def test_h04_deterministic_compile_never_calls_assisted_model(fake_api, logged_in):
    logged_in.compile_strategy(FROZEN_MA_SAMPLE)
    assert fake_api.assisted_model_calls == []
    assert [body["mode"] for body in fake_api.session_create_bodies] \
        == ["deterministic"]
    assert fake_api.session_create_bodies[0]["message"] == FROZEN_MA_SAMPLE


def test_h04_done_status_without_dsl_is_not_proof(fake_api, logged_in):
    fake_api.compile_done_only = True
    with pytest.raises(HermassIncompleteResponseError) as err:
        logged_in.compile_strategy(FROZEN_MA_SAMPLE)
    assert err.value.code == "ERR_HERMASS_INCOMPLETE"


def test_h04_compile_input_hash_binds_r2_workflow_grant(logged_in):
    compiled = logged_in.compile_strategy(FROZEN_MA_SAMPLE)
    engine = PolicyEngine(WORKFLOW_ID, CONNECTOR_VERSION)
    action = Action(("hermass.compile",), RiskLevel.R2, "run-h04",
                    compiled.input_hash)
    future = datetime.now(timezone.utc) + timedelta(minutes=30)
    grant = WorkflowGrant(WORKFLOW_ID, CONNECTOR_VERSION, "run-h04",
                          compiled.input_hash, future)

    denied = engine.authorize(action)
    assert denied.allowed is False
    assert denied.code == "ERR_WORKFLOW_GRANT"
    assert engine.authorize(action, grant).allowed is True

    stale = WorkflowGrant(WORKFLOW_ID, CONNECTOR_VERSION, "run-h04",
                          "sha256:other", future)
    assert engine.authorize(action, stale).allowed is False
    expired = WorkflowGrant(WORKFLOW_ID, CONNECTOR_VERSION, "run-h04",
                            compiled.input_hash,
                            datetime.now(timezone.utc) - timedelta(seconds=1))
    assert engine.authorize(action, expired).allowed is False


# -- H05 validation red lines ----------------------------------------------


def test_h05_compliant_sample_passes(fake_api, logged_in):
    result = logged_in.create_and_validate_sample(FROZEN_MA_SAMPLE)
    assert isinstance(result, CompiledStrategy)
    assert result.raw_validation["validation"]["passed"] is True
    validation = logged_in.validate_dsl(result.dsl, trace_id=result.trace_id)
    assert isinstance(validation, ValidationResult)
    assert validation.passed is True
    assert validation.triggered_rules == ()


def test_h05_missing_stop_is_blocked(fake_api, logged_in):
    result = logged_in.validate_dsl(dsl_without_stop(), trace_id="h05-negative")
    assert result.passed is False
    assert "RL_EXIT_MUST_HAVE_STOP_LOSS" in result.triggered_rules


def test_create_and_validate_sample_raises_on_red_line(fake_api, logged_in):
    fake_api.compile_drops_stop = True
    with pytest.raises(HermassValidationFailedError) as err:
        logged_in.create_and_validate_sample(FROZEN_MA_SAMPLE)
    assert err.value.code == "ERR_HERMASS_VALIDATION_FAILED"
    assert "RL_EXIT_MUST_HAVE_STOP_LOSS" in err.value.triggered_rules


def test_validate_done_status_response_is_not_proof(fake_api, logged_in):
    fake_api.validate_done_only = True
    with pytest.raises(HermassIncompleteResponseError) as err:
        logged_in.validate_dsl(dsl_without_stop(), trace_id="h05-done")
    assert err.value.code == "ERR_HERMASS_INCOMPLETE"


# -- stable error mapping ---------------------------------------------------


@pytest.mark.parametrize(
    "status,expected,code",
    [
        (403, HermassForbiddenError, "ERR_HERMASS_FORBIDDEN"),
        (422, HermassUnprocessableError, "ERR_HERMASS_UNPROCESSABLE"),
        (500, HermassUpstreamError, "ERR_HERMASS_UPSTREAM"),
    ],
)
def test_http_errors_map_to_stable_codes(fake_api, logged_in, status, expected, code):
    fake_api.fail_with(VALIDATE_PATH, status)
    with pytest.raises(expected) as err:
        logged_in.validate_dsl(dsl_without_stop(), trace_id="h05-err")
    assert err.value.code == code
    assert isinstance(err.value, WorkbenchActionError)
    assert str(err.value) == f"{code}: status {status}"


def test_timeout_maps_to_stable_error(fake_api):
    fake_api.hang(VALIDATE_PATH)
    slow = HermassConnector(fake_api.base_url, timeout_s=0.3)
    slow.login_with_invite(FakeHermassApi.INVITE_TOKEN,
                           next_path=TEMPLATES_PATH)
    with pytest.raises(HermassTimeoutError) as err:
        slow.validate_dsl(dsl_without_stop(), trace_id="h05-timeout")
    assert err.value.code == "ERR_HERMASS_TIMEOUT"


# -- canonical hash + evidence redaction ------------------------------------


def test_canonical_json_hash_is_stable_regardless_of_key_order():
    left = {"b": [2, {"x": 1}], "a": "冻结样例", "c": None}
    right = {"c": None, "a": "冻结样例", "b": [2, {"x": 1}]}
    assert canonical_json_hash(left) == canonical_json_hash(right)
    assert canonical_json_hash(left) == sha256_json(left)


def test_evidence_writer_redacts_invite_material(tmp_path, logged_in):
    path = tmp_path / "evidence.jsonl"
    writer = EvidenceWriter(path)
    writer.append("run-h01", "login", {
        "url": LOGIN_PATH,
        "invite_token": FakeHermassApi.INVITE_TOKEN,
        "set_cookie": "hermass_session=fake-session-1",
        "status": 302,
    })
    text = path.read_text(encoding="utf-8")
    assert FakeHermassApi.INVITE_TOKEN not in text
    assert "fake-session-1" not in text
    assert "[REDACTED]" in text
