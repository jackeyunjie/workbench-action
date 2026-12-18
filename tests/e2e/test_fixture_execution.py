"""FixtureApp end-to-end acceptance through the real Open Skydive stack.

The module-scoped fixture runs ``scripts/verify_fixture.py`` once, which
starts the real FixtureApp, the Open Skydive brain (scripted ``fake:``
planner) and the headless client, then drives the product's
``McpExecutionClient`` over stdio MCP. The result label is read back
independently with the native ``openskydive-client`` binary, never through
the MCP/brain path. No mocks anywhere: FixtureApp is a real app receiving
real (synthetic) input. The runner is started in its own session and its
whole process group is killed on timeout, so a hung run cannot orphan the
vendor stack.

Requires the pinned vendor checkout (see ``vendor.lock.json``) at
``<worktree>/.work/skydive-poc/open-skydive``.
"""

import json
import sys
from pathlib import Path

import pytest

from runner_support import run_with_group_cleanup

WORKBENCH_ACTION = Path(__file__).resolve().parents[2]
REPO_ROOT = Path(__file__).resolve().parents[3]
VENDOR = REPO_ROOT / ".work" / "skydive-poc" / "open-skydive"
RUNNER = WORKBENCH_ACTION / "scripts" / "verify_fixture.py"
RUNNER_TIMEOUT_S = 300

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def fixture_report(tmp_path_factory):
    if not RUNNER.is_file():
        pytest.fail(
            f"缺少真实 runner/进程管理: {RUNNER} 不存在"
            "（不允许用 mock 替代此处的真实应用回读）"
        )
    out = tmp_path_factory.mktemp("fixture-e2e") / "result.json"
    result = run_with_group_cleanup(
        [
            sys.executable,
            str(RUNNER),
            "--vendor",
            str(VENDOR),
            "--json",
            str(out),
        ],
        timeout_s=RUNNER_TIMEOUT_S,
    )
    if result.timed_out:
        pytest.fail(
            f"verify_fixture.py timed out after {RUNNER_TIMEOUT_S}s; "
            f"its process group was killed:\n{result.output[-4000:]}"
        )
    if result.returncode != 0:
        pytest.fail(
            f"verify_fixture.py exited {result.returncode}:\n{result.output[-4000:]}"
        )
    return json.loads(out.read_text(encoding="utf-8"))


def test_overall_status_passed(fixture_report):
    assert fixture_report["status"] == "passed"


def test_dry_run_plans_search_input_without_touching_the_app(fixture_report):
    plan = fixture_report["dry_run"]
    assert plan["state"] == "done"
    assert plan["label_after"] == "No search yet"
    assert plan["fixture_events"] == 0


def test_approved_r1_background_action_reaches_fixture_app(fixture_report):
    acted = fixture_report["approved_r1"]
    assert acted["label"] == "Results for Jev"
    assert acted["acked"]
    assert all("(ok)" in line for line in acted["acked"])


def test_independent_native_label_readback(fixture_report):
    readback = fixture_report["independent_readback"]
    assert readback["command"].startswith("openskydive-client read")
    assert readback["label"] == "Results for Jev"


def test_duplicate_run_id_after_stop_has_no_second_side_effect(fixture_report):
    dup = fixture_report["duplicate_run"]
    assert dup["error_code"] == "ERR_DUPLICATE_RUN"
    # the duplicate phase re-attempted the kernel-act execution path with
    # the same run_id; the refusal must come from the ledger bind and the
    # client must execute zero new vendor commands (measured, not literal)
    assert dup["execution_path_reattempted"] is True
    assert dup["vendor_command_delta"] == 0
    assert dup["fixture_events"] == 0
    assert dup["label"] == "Results for Jev"
    assert dup["label"] == dup["label_before"]


def test_r3_send_action_never_reaches_the_executor(fixture_report):
    r3 = fixture_report["negatives"]["r3_send"]
    assert r3["error_code"] == "ERR_POLICY_DENIED"
    # measured on the client log: no vendor command may execute for the
    # denied R3 action
    assert r3["vendor_command_delta"] == 0
    assert r3["fixture_events"] == 0


def test_stale_element_returns_stale_target_error(fixture_report):
    stale = fixture_report["negatives"]["stale_element"]
    assert stale["error_code"] == "ERR_STALE_TARGET"
    # measured on the client log: the batch is rejected before any command
    # is dispatched, so zero new vendor commands may execute
    assert stale["vendor_command_delta"] == 0
    assert stale["fixture_events"] == 0


def test_geometry_was_verified_before_acting(fixture_report):
    assert fixture_report["geometry"]["expected_frame"] == [
        fixture_report["geometry"]["observed_width"],
        fixture_report["geometry"]["observed_height"],
    ]


def test_every_started_process_really_exited(fixture_report):
    states = fixture_report["processes"]
    assert states["fixture_app"] == "stopped"
    assert states["brain"] == "stopped"
    assert states["client"] == "stopped"
    assert states["mcp_bridge"] == "stopped"
