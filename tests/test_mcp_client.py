import asyncio

import pytest

from workbench_action import (
    Action,
    ActionValidationError,
    FrameGeometryChangedError,
    LocalPolicy,
    RiskLevel,
    StaleTargetError,
    WorkbenchActionError,
)
from workbench_action.mcp_client import McpExecutionClient, Observation, TaskResult

from fakes.fake_mcp_session import FakeMcpSession

from mcp.types import CallToolResult, TextContent


@pytest.fixture
def fake_session():
    return FakeMcpSession()


def test_geometry_change_blocks_action_before_mcp_act(fake_session):
    async def run():
        client = McpExecutionClient(fake_session, LocalPolicy())
        fake_session.frame_size = (376, 326)
        action = Action(("click 628 515",), RiskLevel.R1, "run-geo", "sha256:z")
        with pytest.raises(FrameGeometryChangedError):
            await client.act(action, expected_frame=(1280, 755))
        assert fake_session.act_calls == []

    asyncio.run(run())


def test_r3_never_reaches_mcp_act(fake_session):
    async def run():
        action = Action(("press return",), RiskLevel.R3, "run-risk", "sha256:z")
        with pytest.raises(PermissionError):
            await McpExecutionClient(fake_session, LocalPolicy()).act(action)
        assert fake_session.act_calls == []

    asyncio.run(run())


@pytest.mark.parametrize("risk", [RiskLevel.R3, RiskLevel.R4])
def test_high_risk_never_reaches_mcp_act(fake_session, risk):
    async def run():
        action = Action(("send payment",), risk, "run-high", "sha256:z")
        with pytest.raises(PermissionError):
            await McpExecutionClient(fake_session, LocalPolicy()).act(action)
        assert fake_session.act_calls == []

    asyncio.run(run())


def test_r2_requires_grant_before_mcp_act(fake_session):
    async def run():
        action = Action(("click 1 1",), RiskLevel.R2, "run-r2", "sha256:z")
        with pytest.raises(PermissionError):
            await McpExecutionClient(fake_session, LocalPolicy()).act(action)
        assert fake_session.act_calls == []
        lines = await McpExecutionClient(fake_session, LocalPolicy()).act(
            action, workflow_grant=True
        )
        assert lines == ["ok: click 628 515"]
        assert len(fake_session.act_calls) == 1

    asyncio.run(run())


def test_done_is_not_renamed_to_passed(fake_session):
    async def run():
        result = await McpExecutionClient(
            fake_session, LocalPolicy(), poll_interval_s=0
        ).dry_run("type hello")
        assert isinstance(result, TaskResult)
        assert result.state == "done"
        assert result.state != "passed"
        assert result.task_id == fake_session.task_id
        assert result.latency_ms >= 0
        assert fake_session.run_task_calls == [{"text": "type hello", "mode": "dry-run"}]
        assert fake_session.status_calls == 1

    asyncio.run(run())


def test_dry_run_polls_until_terminal(fake_session):
    async def run():
        fake_session.task_status_plan = ["active", "queued", "done"]
        result = await McpExecutionClient(
            fake_session, LocalPolicy(), poll_interval_s=0
        ).dry_run("scroll down")
        assert result.state == "done"
        assert fake_session.status_calls == 2

    asyncio.run(run())


def test_invalid_command_batch_maps_to_stale_target_error(fake_session):
    async def run():
        fake_session.act_error = "invalid command batch"
        action = Action(("click 628 515",), RiskLevel.R1, "run-stale", "sha256:z")
        with pytest.raises(StaleTargetError):
            await McpExecutionClient(fake_session, LocalPolicy()).act(action)
        assert len(fake_session.act_calls) == 1

    asyncio.run(run())


def test_stop_always_calls_upstream_stop(fake_session):
    async def run():
        client = McpExecutionClient(fake_session, LocalPolicy())
        denied = Action(("press return",), RiskLevel.R3, "run-stop", "sha256:z")
        with pytest.raises(PermissionError):
            await client.act(denied)
        assert await client.stop() is None
        assert fake_session.stop_calls == 1

    asyncio.run(run())


def test_act_calls_upstream_once_and_returns_lines(fake_session):
    async def run():
        action = Action(("click 628 515", "wait 1"), RiskLevel.R1, "run-ok", "sha256:z")
        lines = await McpExecutionClient(fake_session, LocalPolicy()).act(action)
        assert lines == ["ok: click 628 515"]
        assert fake_session.act_calls == [{"lines": ["click 628 515", "wait 1"]}]

    asyncio.run(run())


def test_act_accepts_flattened_ack_lines_from_real_wire(fake_session):
    """The real vendor returns list[str]; FastMCP flattens it into one
    TextContent per line instead of one JSON list (found by the FixtureApp
    e2e). The kernel must accept that format unchanged."""

    async def run():
        fake_session.act_flattened = True
        fake_session.act_lines = [
            'click 108 192 (ok)',
            'type "Jev" (ok)',
            'click 396 192 (ok)',
        ]
        action = Action(
            ("click 108 192", 'type "Jev"', "click 396 192"),
            RiskLevel.R1,
            "run-flat",
            "sha256:z",
        )
        lines = await McpExecutionClient(fake_session, LocalPolicy()).act(action)
        assert lines == fake_session.act_lines
        assert len(fake_session.act_calls) == 1

    asyncio.run(run())


def test_matching_expected_frame_allows_act(fake_session):
    async def run():
        action = Action(("click 628 515",), RiskLevel.R1, "run-frame", "sha256:z")
        lines = await McpExecutionClient(fake_session, LocalPolicy()).act(
            action, expected_frame=(1280, 755)
        )
        assert lines == ["ok: click 628 515"]
        assert len(fake_session.act_calls) == 1

    asyncio.run(run())


def test_observe_returns_typed_observation(fake_session):
    async def run():
        obs = await McpExecutionClient(fake_session, LocalPolicy()).observe()
        assert isinstance(obs, Observation)
        assert obs.seq == fake_session.seq
        assert obs.mode == "background"
        assert (obs.width, obs.height) == (1280, 755)
        assert obs.jpeg is not None
        assert obs.jpeg.startswith(b"\xff\xd8")

    asyncio.run(run())


def test_observe_raises_on_vendor_error_result(fake_session):
    """A vendor isError (e.g. no screen frame) must surface as a typed
    kernel error, never be parsed as a payload."""

    async def run():
        fake_session.observe_error = "no screen frame"
        with pytest.raises(WorkbenchActionError):
            await McpExecutionClient(fake_session, LocalPolicy()).observe()

    asyncio.run(run())


def test_observe_maps_stale_marker_to_stale_target_error(fake_session):
    """Only _raise_for_error maps the vendor 'stale_target' marker; catching
    it proves observe() routes isError results through that gate."""

    async def run():
        fake_session.observe_error = "stale_target"
        with pytest.raises(StaleTargetError):
            await McpExecutionClient(fake_session, LocalPolicy()).observe()

    asyncio.run(run())


def test_dry_run_raises_on_vendor_error_at_start(fake_session):
    async def run():
        fake_session.run_task_error = "planner unavailable"
        with pytest.raises(WorkbenchActionError):
            await McpExecutionClient(fake_session, LocalPolicy()).dry_run("type hello")
        assert fake_session.status_calls == 0

    asyncio.run(run())


def test_dry_run_raises_on_vendor_error_while_polling(fake_session):
    async def run():
        fake_session.task_status_plan = ["active", "done"]
        fake_session.status_error = "task lost"
        with pytest.raises(WorkbenchActionError):
            await McpExecutionClient(
                fake_session, LocalPolicy(), poll_interval_s=0
            ).dry_run("scroll down")

    asyncio.run(run())


def test_act_lines_empty_json_list_returns_empty_list():
    """A vendor ack of zero lines must parse as [], not as the literal
    text '[]'."""
    from workbench_action.mcp_client import _act_lines

    result = CallToolResult(content=[TextContent(type="text", text="[]")])
    assert _act_lines(result) == []


def test_set_mode_returns_vendor_confirmed_mode(fake_session):
    async def run():
        client = McpExecutionClient(fake_session, LocalPolicy())
        assert await client.set_mode("background") == "background"
        assert await client.set_mode("guide") == "guide"
        assert fake_session.set_mode_calls == [
            {"mode": "background"},
            {"mode": "guide"},
        ]

    asyncio.run(run())


def test_set_mode_rejected_transition_raises_and_keeps_mode(fake_session):
    async def run():
        client = McpExecutionClient(fake_session, LocalPolicy())
        with pytest.raises(WorkbenchActionError):
            await client.set_mode("sideways")
        assert fake_session.mode == "background"

    asyncio.run(run())


def test_set_mode_rejects_empty_mode_before_any_call(fake_session):
    async def run():
        client = McpExecutionClient(fake_session, LocalPolicy())
        with pytest.raises(ActionValidationError):
            await client.set_mode("   ")
        assert fake_session.set_mode_calls == []

    asyncio.run(run())
