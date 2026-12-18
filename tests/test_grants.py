from datetime import datetime, timedelta, timezone

from workbench_action import Action, RiskLevel
from workbench_action.grants import PolicyEngine, WorkflowGrant

WORKFLOW_ID = "wf-hermass-strategy-lab"
CONNECTOR_VERSION = "hermass-connector/1.0.0"
RUN_ID = "run-20261218-001"
INPUT_HASH = "sha256:abc123"

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
FUTURE = NOW + timedelta(minutes=5)
PAST = NOW - timedelta(minutes=5)


def make_action(risk=RiskLevel.R2, run_id=RUN_ID, input_hash=INPUT_HASH):
    return Action(("click 10 10",), risk, run_id, input_hash)


def make_grant(**overrides):
    values = {
        "workflow_id": WORKFLOW_ID,
        "connector_version": CONNECTOR_VERSION,
        "run_id": RUN_ID,
        "input_hash": INPUT_HASH,
        "expires_at": FUTURE,
    }
    values.update(overrides)
    return WorkflowGrant(**values)


def make_engine():
    return PolicyEngine(
        workflow_id=WORKFLOW_ID, connector_version=CONNECTOR_VERSION
    )


def assert_grant_denied(decision):
    assert decision.allowed is False
    assert decision.code == "ERR_WORKFLOW_GRANT"
    assert decision.requires_human is True


def test_r2_rejects_wrong_workflow_hash_and_expired_grant():
    action = make_action(risk=RiskLevel.R2)
    grant = make_grant(input_hash="different", expires_at=PAST)
    assert PolicyEngine().authorize(action, grant).allowed is False
    assert PolicyEngine().authorize(action, grant).code == "ERR_WORKFLOW_GRANT"
    assert PolicyEngine().authorize(action, grant).requires_human is True


def test_r2_rejects_mismatched_workflow_id():
    grant = make_grant(workflow_id="wf-other")
    assert_grant_denied(make_engine().authorize(make_action(), grant))


def test_r2_rejects_mismatched_connector_version():
    grant = make_grant(connector_version="hermass-connector/2.0.0")
    assert_grant_denied(make_engine().authorize(make_action(), grant))


def test_r2_rejects_mismatched_run_id():
    grant = make_grant(run_id="run-other")
    assert_grant_denied(make_engine().authorize(make_action(), grant))


def test_r2_rejects_mismatched_input_hash():
    grant = make_grant(input_hash="sha256:other")
    assert_grant_denied(make_engine().authorize(make_action(), grant))


def test_r2_rejects_empty_grant():
    assert_grant_denied(make_engine().authorize(make_action(), grant=None))


def test_r2_rejects_expired_grant():
    grant = make_grant(expires_at=PAST)
    assert_grant_denied(
        make_engine().authorize(make_action(), grant, now=NOW)
    )


def test_r2_accepts_naive_expires_at_as_utc():
    grant = make_grant(expires_at=FUTURE.replace(tzinfo=None))
    decision = make_engine().authorize(make_action(), grant, now=NOW)
    assert decision.allowed is True
    assert decision.requires_human is False


def test_r2_accepts_fully_matching_unexpired_grant():
    grant = make_grant()
    decision = make_engine().authorize(make_action(), grant, now=NOW)
    assert decision.allowed is True
    assert decision.code == "OK"
    assert decision.requires_human is False


def test_r2_grant_expires_exactly_at_now():
    grant = make_grant(expires_at=NOW)
    assert_grant_denied(
        make_engine().authorize(make_action(), grant, now=NOW)
    )


def test_r3_r4_rejected_even_with_fully_matching_grant():
    grant = make_grant()
    cases = {
        RiskLevel.R3: True,   # human takeover is the M0 escape hatch
        RiskLevel.R4: False,  # hard deny
    }
    for risk, requires_human in cases.items():
        action = make_action(risk=risk)
        decision = make_engine().authorize(action, grant, now=NOW)
        assert decision.allowed is False
        assert decision.requires_human is requires_human


def test_r0_r1_allowed_without_grant():
    for risk in (RiskLevel.R0, RiskLevel.R1):
        decision = PolicyEngine().authorize(make_action(risk=risk))
        assert decision.allowed is True
        assert decision.requires_human is False
