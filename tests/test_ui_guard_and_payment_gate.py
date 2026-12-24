"""UI action precheck (CN/EN labels, local Vision OCR, pixel diff), human takeover guard,
and RMB/Chinese payment-order admission spec executable validator.

R3 hard-deny in PolicyEngine / LocalPolicy remains unchanged.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import sys

import pytest
from PIL import Image, ImageDraw, ImageFont

from workbench_action import (
    Action,
    FrameGeometryChangedError,
    LocalPolicy,
    RiskLevel,
    StaleTargetError,
)
from workbench_action.errors import HumanTakeoverActiveError
from workbench_action.grants import PolicyEngine
from workbench_action.mcp_client import McpExecutionClient
from workbench_action.ui_guard import (
    HumanActivityMonitor,
    UIActionGuard,
    check_payment_order_consent,
    match_risky_phrases,
    ocr_image_texts,
    region_mad,
)
from workbench_action.voice import cli

from fakes.fake_mcp_session import FakeMcpSession


def _jpeg_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------- Phrase matching (CN + EN, boundary aware) ----------


@pytest.mark.parametrize("label", [
    "确认支付", "立即支付", "立即下单", "提交订单", "微信支付", "支付宝",
    "确认转账", "全部提现", "确认买入", "立即卖出", "平仓", "开通免密支付",
])
def test_payment_trade_phrases_hard_block(label):
    pay, risky = match_risky_phrases(label)
    assert pay, f"expected payment/trade hit for {label}, got {(pay, risky)}"


def test_risky_action_and_false_positive_guards():
    pay, risky = match_risky_phrases("发送")
    assert not pay and "发送" in risky
    # strikethrough editor button "删除线" is not destructive delete
    pay_s, risky_s = match_risky_phrases("删除线")
    assert not pay_s and not risky_s
    # English word boundaries: "sender" must not match "send"
    assert match_risky_phrases("sender")[1] == []
    assert match_risky_phrases("send")[1]
    assert match_risky_phrases("place order")[0]


# ---------- Payment order three-condition admission (spec executable reference) ----------


def test_payment_consent_three_conditions_and_r3_policy_unchanged():
    base = dict(
        requested_total="¥1,299.00",
        screen_totals=["¥1,299.00"],
        user_reply="好的",
        consumed_confirmation_ids=set(),
        confirmation_id="ord-1",
    )
    ok = check_payment_order_consent(**base)
    assert ok.allowed is True and ok.code == "OK"

    # screen total increased by shipping fee -> reject
    fee = check_payment_order_consent(**{**base, "screen_totals": ["¥1,309.00"]})
    assert fee.allowed is False and fee.code == "ERR_ORDER_TOTAL_MISMATCH"

    # ambiguous multiple candidate totals -> reject
    amb = check_payment_order_consent(**{**base, "screen_totals": ["¥1,299.00", "¥1,309.00"]})
    assert amb.allowed is False and amb.code == "ERR_ORDER_TOTAL_MISMATCH"

    # mixed extra instruction is NOT a plain yes
    extra = check_payment_order_consent(**{**base, "user_reply": "好，顺便把地址改成北京"})
    assert extra.allowed is False and extra.code == "ERR_ORDER_REPLY_NOT_PLAIN_YES"
    neg = check_payment_order_consent(**{**base, "user_reply": "不好，先别下单"})
    assert neg.allowed is False

    # replay of consumed confirmation rejected
    reused = check_payment_order_consent(**{**base, "consumed_confirmation_ids": {"ord-1"}})
    assert reused.allowed is False and reused.code == "ERR_ORDER_CONSENT_REUSED"

    # zero / invalid total rejected
    zero = check_payment_order_consent(**{**base, "requested_total": "¥0"})
    assert zero.allowed is False

    # R3 / R4 automatic execution stays forbidden (spec validator does NOT loosen policy)
    assert PolicyEngine().authorize(Action(("click 1 1",), RiskLevel.R3, "r3-1", "h1")).allowed is False
    assert LocalPolicy().authorize(Action(("click 1 1",), RiskLevel.R3, "r3-2", "h2")) is False


# ---------- Local pixel MAD ----------


def test_region_mad_and_geometry_guard():
    a = Image.new("RGB", (400, 300), (20, 24, 28))
    b = a.copy()
    assert region_mad(_jpeg_bytes(a), _jpeg_bytes(b), (50, 50, 100, 60)) < 1.0
    draw = ImageDraw.Draw(b)
    draw.rectangle((50, 50, 150, 110), fill=(255, 255, 255))
    assert region_mad(_jpeg_bytes(a), _jpeg_bytes(b), (50, 50, 100, 60)) > 20.0
    with pytest.raises(FrameGeometryChangedError):
        region_mad(_jpeg_bytes(a), _png_bytes(Image.new("RGB", (200, 200))), (0, 0, 50, 50))


# ---------- McpExecutionClient.act wiring ----------


def test_act_hard_blocks_payment_label_even_with_r2_grant():
    async def run():
        fake = FakeMcpSession()
        client = McpExecutionClient(fake, LocalPolicy(), ui_guard=UIActionGuard())
        action = Action(("click 100 200",), RiskLevel.R1, "run-pay-1", "h")
        with pytest.raises(PermissionError):
            await client.act(action, target_labels=["确认支付"])
        assert fake.act_calls == []

        # even with workflow_grant=True on R2, payment/trade button is hard-blocked (R3 red line)
        r2 = Action(("click 100 200",), RiskLevel.R2, "run-pay-2", "h")
        with pytest.raises(PermissionError):
            await client.act(r2, workflow_grant=True, target_labels=["微信支付"])
        assert fake.act_calls == []

        # label parsed from command batch --label ...
        line_action = Action(('click 100 200 --label "立即下单"',), RiskLevel.R1, "run-pay-3", "h")
        with pytest.raises(PermissionError):
            await client.act(line_action)
        assert fake.act_calls == []

        # press return near payment label also blocked
        press = Action(("press return",), RiskLevel.R1, "run-pay-4", "h")
        with pytest.raises(PermissionError):
            await client.act(press, target_labels=["立即支付"])
        assert fake.act_calls == []

    asyncio.run(run())


def test_act_risky_label_requires_grant_and_normal_label_passes():
    async def run():
        fake = FakeMcpSession()
        client = McpExecutionClient(fake, LocalPolicy(), ui_guard=UIActionGuard())
        send_r1 = Action(("click 100 200",), RiskLevel.R1, "run-send-1", "h")
        with pytest.raises(PermissionError):
            await client.act(send_r1, target_labels=["发送"])
        assert fake.act_calls == []

        # explicit R2 with grant and non-payment risky label passes when target text matches
        r2 = Action(("click 100 200",), RiskLevel.R2, "run-send-2", "h")
        out = await client.act(r2, workflow_grant=True, target_labels=["发送"])
        assert isinstance(out, list) and len(fake.act_calls) == 1

        # normal navigation label always fine
        nav = Action(("click 100 200",), RiskLevel.R1, "run-nav", "h")
        await client.act(nav, target_labels=["下一页"])
        assert len(fake.act_calls) == 2

    asyncio.run(run())


def test_act_pixel_drift_blocks_before_dispatch_and_normalizes_observe():
    async def run():
        fake = FakeMcpSession()
        client = McpExecutionClient(fake, LocalPolicy(), ui_guard=UIActionGuard(max_mad=12.0))
        base = Image.new("RGB", (1280, 755), (20, 24, 28))
        ref = _jpeg_bytes(base)
        changed_img = base.copy()
        ImageDraw.Draw(changed_img).rectangle((100, 100, 300, 180), fill=(250, 250, 250))
        changed = _jpeg_bytes(changed_img)
        action = Action(("click 150 120",), RiskLevel.R1, "run-pix-1", "h")

        with pytest.raises(StaleTargetError):
            await client.act(action, reference_jpeg=ref, current_jpeg=changed, target_box=(100, 100, 200, 80))
        assert fake.act_calls == []

        # unchanged explicit current_jpeg passes
        await client.act(action, reference_jpeg=ref, current_jpeg=ref, target_box=(100, 100, 200, 80))
        assert len(fake.act_calls) == 1

        # unchanged via internal observe() path (fake session background is (20,24,28))
        await client.act(action, reference_jpeg=ref, target_box=(100, 100, 200, 80))
        assert len(fake.act_calls) == 2

    asyncio.run(run())


# ---------- Real local Vision OCR (Swift helper) end-to-end ----------


def _render_label_png(text: str) -> bytes:
    img = Image.new("RGB", (520, 120), (255, 255, 255))
    font = ImageFont.truetype("/System/Library/Fonts/Hiragino Sans GB.ttc", 64)
    draw = ImageDraw.Draw(img)
    draw.text((40, 20), text, fill=(10, 10, 10), font=font)
    return _png_bytes(img)


def test_real_vision_ocr_chinese_button_blocks_payment_and_allows_normal():
    if sys.platform != "darwin":
        pytest.skip("Vision OCR is macOS only")
    pay_png = _render_label_png("确认支付")
    texts = ocr_image_texts(pay_png)
    assert texts is not None and any("确认支付" in t.replace(" ", "") for t in texts), texts

    safe_png = _render_label_png("保存草稿")
    safe_texts = ocr_image_texts(safe_png)
    assert safe_texts is not None and any("保存" in t.replace(" ", "") for t in safe_texts), safe_texts

    async def run():
        fake = FakeMcpSession()
        client = McpExecutionClient(fake, LocalPolicy(), ui_guard=UIActionGuard())
        pay_act = Action(("click 50 50",), RiskLevel.R1, "run-ocr-1", "h")
        with pytest.raises(PermissionError):
            await client.act(pay_act, target_box=(0, 0, 520, 120), current_jpeg=pay_png, enable_ocr=True)
        assert fake.act_calls == []

        safe_act = Action(("click 50 50",), RiskLevel.R1, "run-ocr-2", "h")
        await client.act(safe_act, target_box=(0, 0, 520, 120), current_jpeg=safe_png, enable_ocr=True)
        assert len(fake.act_calls) == 1

    asyncio.run(run())


# ---------- Human takeover guard (HIDIdleTime + injected idle source) ----------


def test_real_hid_idle_reader_on_macos():
    if sys.platform != "darwin":
        pytest.skip("IOKit HIDIdleTime is macOS only")
    mon = HumanActivityMonitor()
    v = mon.idle_seconds()
    assert isinstance(v, float) and v >= 0.0


def test_human_takeover_defers_and_stops_without_dispatch():
    async def run():
        # 1) human keeps moving mouse -> abort with HumanTakeoverActiveError, zero MCP act
        fake1 = FakeMcpSession()
        mon_busy = HumanActivityMonitor(idle_reader=lambda: 0.05)
        client1 = McpExecutionClient(fake1, LocalPolicy(), ui_guard=UIActionGuard(), human_activity=mon_busy)
        action = Action(("click 100 200",), RiskLevel.R1, "run-hum-1", "h")
        with pytest.raises(HumanTakeoverActiveError):
            await client1.act(action, human_guard=True, human_idle_threshold_s=0.5, human_max_wait_s=0.2, human_poll_interval_s=0.05)
        assert fake1.act_calls == []

        # 2) human stops after two polls -> deferred then executes once
        seq = [0.05, 0.1, 5.0]
        mon_soon = HumanActivityMonitor(idle_reader=lambda: seq.pop(0) if len(seq) > 1 else seq[0])
        fake2 = FakeMcpSession()
        client2 = McpExecutionClient(fake2, LocalPolicy(), ui_guard=UIActionGuard(), human_activity=mon_soon)
        await client2.act(action, human_guard=True, human_idle_threshold_s=0.5, human_max_wait_s=1.0, human_poll_interval_s=0.05)
        assert len(fake2.act_calls) == 1

        # 3) default human_guard is off: idle_reader never queried (CI determinism)
        def explode():
            raise AssertionError("idle_reader must not be called when human_guard is off")
        fake3 = FakeMcpSession()
        client3 = McpExecutionClient(fake3, LocalPolicy(), ui_guard=UIActionGuard(), human_activity=HumanActivityMonitor(idle_reader=explode))
        await client3.act(action)
        assert len(fake3.act_calls) == 1

    asyncio.run(run())


# ---------- Token CLI safety (regression for leading-dash urlsafe token bug) ----------


def test_generated_confirm_tokens_never_break_space_separated_cli(tmp_path, monkeypatch):
    import secrets

    from workbench_action.voice.workflow_router import VoiceWorkflowService

    monkeypatch.setenv("WORKBENCH_VOICE_EVIDENCE", str(tmp_path / "ev.jsonl"))
    monkeypatch.setenv("WORKBENCH_VOICE_PENDING_DIR", str(tmp_path / "pending"))
    monkeypatch.setenv("WORKBENCH_VOICE_MISMATCHES", str(tmp_path / "mm.jsonl"))
    monkeypatch.setattr(secrets, "token_urlsafe", lambda n=24: "-" + "A" * (n * 2))
    svc = VoiceWorkflowService(executor=lambda w, r, h: {"detail": {}, "readback": {"verified": True}})
    prop = svc.prepare("做一次轻量回测")
    tok = prop["confirm_token"]
    assert tok.startswith("ct_") and not tok.startswith("-")
    # Space-separated --confirm-token <tok> is now immune to leading '-' tokens
    assert cli.main(["approve", "--run-id", prop["run_id"], "--confirm-token", tok]) == 3


# ---------- CLI read-only precheck preview ----------


def test_cli_ui_precheck(capsys):
    rc = cli.main(["ui-precheck", "--text", "确认支付", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["allowed"] is False and data["payment_trade_hits"]

    rc2 = cli.main(["ui-precheck", "--text", "下一页", "--json"])
    assert rc2 == 0
    data2 = json.loads(capsys.readouterr().out)
    assert data2["allowed"] is True

    if sys.platform == "darwin":
        rc3 = cli.main(["ui-precheck", "--human-check", "--json"])
        assert rc3 == 0
        d3 = json.loads(capsys.readouterr().out)
        assert "human_idle_s" in d3
