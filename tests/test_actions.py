import pytest

from workbench_action import Action, ActionValidationError, RiskLevel


def test_action_requires_lines_run_id_and_input_hash():
    with pytest.raises(ActionValidationError):
        Action((), RiskLevel.R1, "", "")


@pytest.mark.parametrize(
    "lines",
    [
        (),
        ("",),
        ("click 10 10", ""),
        ("  ",),
        ("click 10 10\nclick 20 20",),
        ("click 10 10\rclick 20 20",),
    ],
)
def test_action_rejects_empty_and_injected_lines(lines):
    with pytest.raises(ActionValidationError):
        Action(lines, RiskLevel.R1, "run-1", "sha256:x")


def test_action_rejects_batch_larger_than_32_lines():
    lines = tuple(f"click {i} {i}" for i in range(33))
    with pytest.raises(ActionValidationError):
        Action(lines, RiskLevel.R1, "run-1", "sha256:x")


def test_action_accepts_batch_of_exactly_32_lines():
    lines = tuple(f"click {i} {i}" for i in range(32))
    action = Action(lines, RiskLevel.R1, "run-1", "sha256:x")
    assert len(action.lines) == 32


def test_action_strips_whitespace_from_each_line():
    action = Action(("  click 10 10  ",), RiskLevel.R1, "run-1", "sha256:x")
    assert action.lines == ("click 10 10",)


def test_action_requires_run_id():
    with pytest.raises(ActionValidationError):
        Action(("click 10 10",), RiskLevel.R1, "", "sha256:x")


def test_action_requires_input_hash():
    with pytest.raises(ActionValidationError):
        Action(("click 10 10",), RiskLevel.R1, "run-1", "")
