"""Voice MCP tools and stdio protocol used by Kimi Code."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from workbench_action.voice.bridge import VoiceClient
from workbench_action.voice.mcp_server import VoiceMcpTools


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_broker_helper():
    spec = importlib.util.spec_from_file_location(
        "voice_bridge_test_helpers", REPO_ROOT / "tests" / "test_voice_bridge.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _short_socket_file():
    import uuid
    from pathlib import Path

    return Path("/tmp") / f"wba-voice-mcp-{uuid.uuid4().hex[:12]}" / "voice.sock"


def test_tools_status_and_listen_round_trip():
    socket_file = _short_socket_file()
    BrokerThread = _load_broker_helper().BrokerThread
    with BrokerThread(socket_file):
        Publisher = VoiceClient(socket_file)
        Publisher.publish("  帮我看这个策略的风险  ")
        tools = VoiceMcpTools(socket_file=socket_file)
        status = tools.voice_bridge_status()
        assert status["status"] == "ok"
        assert status["pending"] == 1

        draft = tools.listen_for_voice(timeout_s=1)
        assert draft["status"] == "ok"
        assert draft["text"] == "帮我看这个策略的风险"
        assert "approval" in draft["boundary"].lower()
        assert tools.listen_for_voice(timeout_s=0.05)["status"] == "timeout"


def test_tools_fail_closed_when_bridge_is_not_running():
    tools = VoiceMcpTools(socket_file=_short_socket_file().parent / "absent.sock")
    status = tools.voice_bridge_status()
    assert status["status"] == "error"
    assert status["code"] == "bridge_unavailable"
    assert "本地语音桥未运行" in status["message"]
    listen = tools.listen_for_voice(timeout_s=0.1)
    assert listen["status"] == "error"
    assert listen["code"] == "bridge_unavailable"
    assert listen["message"]


def test_tool_timeout_is_bounded():
    tools = VoiceMcpTools(socket_file=_short_socket_file().parent / "absent.sock")
    assert tools._clamp_timeout(-5) == 0.05
    assert tools._clamp_timeout(9999) == 120.0
    assert tools._clamp_timeout(True) == 60.0


def test_mcp_stdio_exposes_only_voice_draft_tools():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    socket_file = _short_socket_file()
    BrokerThread = _load_broker_helper().BrokerThread

    async def scenario():
        params = StdioServerParameters(
            command=str(REPO_ROOT / "kimi-plugin" / "bin" / "voice-mcp.sh"),
            args=[],
            env={
                **__import__("os").environ,
                "WORKBENCH_VOICE_SOCKET": str(socket_file),
            },
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                assert names == {
                    "voice_bridge_status",
                    "listen_for_voice",
                    "prepare_voice_workflow",
                    "approve_voice_workflow",
                    "execute_voice_workflow",
                    "prepare_voice_plan",
                    "approve_voice_plan",
                    "execute_voice_plan",
                }
                publisher = VoiceClient(socket_file)
                import threading

                threading.Thread(
                    target=lambda: (
                        __import__("time").sleep(0.15),
                        publisher.publish("用语音说出的测试请求"),
                    ),
                    daemon=True,
                ).start()
                result = await session.call_tool(
                    "listen_for_voice", {"timeout_s": 2}
                )
                assert not result.isError
                payload = json.loads(result.content[0].text)
                assert payload["status"] == "ok"
                assert payload["text"] == "用语音说出的测试请求"

    with BrokerThread(socket_file):
        asyncio.run(scenario())


def test_voice_mcp_module_has_main_entrypoint():
    assert callable(__import__(
        "workbench_action.voice.mcp_server", fromlist=["main"]
    ).main)


def test_mcp_stdio_full_r2_flow_through_fake_hermass(tmp_path):
    from fakes.hermass_api import FakeHermassApi
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    import os
    import time

    socket_file = _short_socket_file()
    BrokerThread = _load_broker_helper().BrokerThread
    ledger = tmp_path / "evidence.jsonl"
    seen = {}

    async def scenario(api):
        env = {
            **os.environ,
            "WORKBENCH_VOICE_SOCKET": str(socket_file),
            "WORKBENCH_ACTION_HERMASS_BASE_URL": api.base_url,
            "WORKBENCH_ACTION_HERMASS_INVITE": api.INVITE_TOKEN,
            "WORKBENCH_VOICE_EVIDENCE": str(ledger),
            "WORKBENCH_VOICE_PENDING_DIR": str(tmp_path / "pending"),
            "WORKBENCH_VOICE_MISMATCHES": str(tmp_path / "mismatches.jsonl"),
            "WORKBENCH_VOICE_CHAIN_PATH": str(tmp_path / "chain.json"),
        }
        params = StdioServerParameters(
            command=str(REPO_ROOT / "kimi-plugin" / "bin" / "voice-mcp.sh"),
            args=[],
            env=env,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                publisher = VoiceClient(socket_file)
                import threading
                threading.Thread(
                    target=lambda: (
                        time.sleep(0.15),
                        publisher.publish(
                            "做一次轻量回测，策略是MA10上穿MA30买入，跌破MA20卖出，止损5%，仓位15%，从2024年2月1日到2024年3月15日"
                        ),
                    ),
                    daemon=True,
                ).start()
                listened = json.loads((await session.call_tool(
                    "listen_for_voice", {"timeout_s": 2}
                )).content[0].text)
                assert listened["status"] == "ok"
                prepared = json.loads((await session.call_tool(
                    "prepare_voice_workflow",
                    {"text": listened["text"], "draft_id": listened["draft_id"]},
                )).content[0].text)
                assert prepared["status"] == "needs_confirmation"
                assert prepared["workflow_id"] == "H07"
                assert prepared["proposed_action"]["input"]["message"] == (
                    "MA10上穿MA30买入，跌破MA20卖出，止损5%，仓位15%"
                )
                assert prepared["proposed_action"]["input"]["start_date"] == "2024-02-01"
                assert prepared["confirmation"]["title"].startswith("H07")
                assert prepared["confirmation"]["question"]
                seen["run_id"] = prepared["run_id"]
                awaiting = json.loads((await session.call_tool(
                    "approve_voice_workflow",
                    {
                        "run_id": prepared["run_id"],
                        "confirm_token": prepared["confirm_token"],
                        "approved": False,
                    },
                )).content[0].text)
                assert awaiting["status"] == "awaiting_confirmation"
                assert "明确确认" in awaiting["message"]
                issued = json.loads((await session.call_tool(
                    "approve_voice_workflow",
                    {
                        "run_id": prepared["run_id"],
                        "confirm_token": prepared["confirm_token"],
                        "approved": True,
                        "ttl_s": 120,
                    },
                )).content[0].text)
                assert issued["status"] == "grant_issued"
                done = json.loads((await session.call_tool(
                    "execute_voice_workflow",
                    {
                        "run_id": prepared["run_id"],
                        "confirm_token": prepared["confirm_token"],
                        "confirmed": True,
                        "grant": issued["grant"],
                    },
                )).content[0].text)
                assert done["status"] == "completed"
                assert done["readback"]["verified"] is True
                assert done["detail"]["start_date"] == "2024-02-01"
                assert done["detail"]["end_date"] == "2024-03-15"

    with FakeHermassApi() as api, BrokerThread(socket_file):
        asyncio.run(scenario(api))
    body = api.backtest_bodies[-1]
    assert body["start_date"] == "2024-02-01"
    assert body["end_date"] == "2024-03-15"
    assert body["dsl"]["risk"]["max_position_pct"] == 0.15
    assert body["dsl"]["exit"][-1]["params"]["value"] == 0.05
    rows = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    run_id = seen["run_id"]
    events = [row["event"] for row in rows if row["run_id"] == run_id]
    assert events == [
        "voice_draft_received",
        "voice_workflow_proposed",
        "grant_issued",
        "started",
        "readback",
        "finished",
    ]
    raw = ledger.read_text(encoding="utf-8")
    assert "MA10上穿MA30" not in raw
    assert "做一次轻量回测" not in raw


def test_mcp_stdio_plan_two_backtests_end_to_end(tmp_path):
    from fakes.hermass_api import FakeHermassApi
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    import os

    socket_file = _short_socket_file()
    BrokerThread = _load_broker_helper().BrokerThread
    ledger = tmp_path / "evidence.jsonl"

    async def scenario(api):
        env = {
            **os.environ,
            "WORKBENCH_VOICE_SOCKET": str(socket_file),
            "WORKBENCH_ACTION_HERMASS_BASE_URL": api.base_url,
            "WORKBENCH_ACTION_HERMASS_INVITE": api.INVITE_TOKEN,
            "WORKBENCH_VOICE_EVIDENCE": str(ledger),
            "WORKBENCH_VOICE_PENDING_DIR": str(tmp_path / "pending"),
            "WORKBENCH_VOICE_MISMATCHES": str(tmp_path / "mismatches.jsonl"),
            "WORKBENCH_VOICE_CHAIN_PATH": str(tmp_path / "chain.json"),
        }
        params = StdioServerParameters(
            command=str(REPO_ROOT / "kimi-plugin" / "bin" / "voice-mcp.sh"),
            args=[],
            env=env,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                text = (
                    "做一次轻量回测，策略是MA10上穿MA30买入，止损5%，仓位10%，从2024年2月1日到2024年3月15日"
                    "；然后再做一次轻量回测，策略是MA5上穿MA20买入，止损3%，仓位20%，从2024年4月1日到2024年4月20日"
                )
                prep = json.loads((await session.call_tool(
                    "prepare_voice_plan",
                    {"text": text, "workflow_ids": ["H07", "H07"]},
                )).content[0].text)
                assert prep["status"] == "needs_confirmation", prep
                assert prep["step_count"] == 2
                assert prep["steps"][0]["proposed_action"]["input"]["start_date"] == "2024-02-01"
                assert prep["steps"][1]["proposed_action"]["input"]["start_date"] == "2024-04-01"

                unapproved = json.loads((await session.call_tool(
                    "execute_voice_plan",
                    {"plan_id": prep["plan_id"], "confirm_token": prep["confirm_token"], "confirmed": True},
                )).content[0].text)
                assert unapproved["status"] == "awaiting_grant"
                assert api.backtest_bodies == []

                ap = json.loads((await session.call_tool(
                    "approve_voice_plan",
                    {"plan_id": prep["plan_id"], "confirm_token": prep["confirm_token"], "approved": True},
                )).content[0].text)
                assert ap["status"] == "plan_approved", ap

                done = json.loads((await session.call_tool(
                    "execute_voice_plan",
                    {"plan_id": prep["plan_id"], "confirm_token": prep["confirm_token"], "confirmed": True},
                )).content[0].text)
                assert done["status"] == "completed", done
                assert done["readback"]["verified"] is True
                assert len(api.backtest_bodies) == 2
                assert api.backtest_bodies[0]["start_date"] == "2024-02-01"
                assert api.backtest_bodies[1]["start_date"] == "2024-04-01"

    with FakeHermassApi() as api, BrokerThread(socket_file):
        asyncio.run(scenario(api))
    raw = ledger.read_text("utf-8")
    assert "voice_plan_finished" in raw
    assert "MA10上穿MA30" not in raw and "MA5上穿MA20" not in raw
