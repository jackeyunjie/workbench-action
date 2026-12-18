import pytest

from workbench_action import Action, LocalPolicy, RiskLevel


def test_r3_trade_is_rejected_even_with_workflow_grant():
    action = Action(("click 10 10",), RiskLevel.R3, "run-1", "sha256:x")
    assert LocalPolicy().authorize(action, workflow_grant=True) is False


def test_r2_requires_a_workflow_grant():
    action = Action(("click 10 10",), RiskLevel.R2, "run-2", "sha256:y")
    policy = LocalPolicy()
    assert policy.authorize(action) is False
    assert policy.authorize(action, workflow_grant=True) is True


@pytest.mark.parametrize("risk", [RiskLevel.R0, RiskLevel.R1])
def test_low_risk_needs_no_workflow_grant(risk):
    action = Action(("click 10 10",), risk, "run-low", "sha256:z")
    assert LocalPolicy().authorize(action) is True


@pytest.mark.parametrize("risk", [RiskLevel.R3, RiskLevel.R4])
@pytest.mark.parametrize("workflow_grant", [False, True])
def test_high_risk_is_always_denied(risk, workflow_grant):
    action = Action(("send message",), risk, "run-high", "sha256:w")
    assert LocalPolicy().authorize(action, workflow_grant=workflow_grant) is False


def make_action(risk):
    return Action(("click 10 10",), risk, "run-compat", "sha256:c")


def test_existing_r0_r1_r2_r3_r4_behavior_is_stable():
    assert LocalPolicy().authorize(make_action(RiskLevel.R0)) is True
    assert LocalPolicy().authorize(make_action(RiskLevel.R1)) is True
    assert LocalPolicy().authorize(make_action(RiskLevel.R2)) is False
    assert LocalPolicy().authorize(make_action(RiskLevel.R2), workflow_grant=True) is True
    assert LocalPolicy().authorize(make_action(RiskLevel.R3), workflow_grant=True) is False
    assert LocalPolicy().authorize(make_action(RiskLevel.R4), workflow_grant=True) is False
