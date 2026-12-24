#!/usr/bin/env python3
"""Render UI action precheck, human takeover guard and payment admission diagram."""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_PNG = ROOT / "docs" / "UI动作预检与人类接管护栏-关系图.png"
W, H = 1900, 1360
BG = "#F4F7FB"
INK = "#14213D"
MUTED = "#4B5B74"
BLUE = "#1D4ED8"
BLUE_BG = "#E8F0FF"
TEAL = "#0F766E"
TEAL_BG = "#DFF5F1"
GOLD = "#9A6700"
GOLD_BG = "#FFF4D6"
PURPLE = "#6D28D9"
PURPLE_BG = "#F0EAFF"
ROSE = "#BE123C"
ROSE_BG = "#FFE7ED"
FONT_PATH = "/System/Library/Fonts/Hiragino Sans GB.ttc"
FONT_BOLD_PATH = "/System/Library/Fonts/STHeiti Medium.ttc"


def font(size: int, bold: bool = False):
    path = FONT_BOLD_PATH if bold else FONT_PATH
    try:
        return ImageFont.truetype(path, size, index=0)
    except OSError:
        return ImageFont.load_default()


BOXES = [
    (70, 165, 520, 205, "① 上层已授权动作", BLUE, BLUE_BG, [
        "prepare → 用户确认 → R2 精确 Grant",
        "原有 LocalPolicy 先验风险等级",
        "R3/R4 第一关即拒绝（永不放宽）",
    ]),
    (650, 165, 600, 205, "② 人类接管只读检查（可选开启）", TEAL, TEAL_BG, [
        "IOKit HIDIdleTime：只读物理键鼠空闲秒数",
        "AI 模拟事件不会刷新计时，零权限不弹窗",
        "人手 <0.6s 活动 → 推迟轮询等待",
        "超过 2s 未停手 → HumanTakeoverActive 零执行",
    ]),
    (1310, 165, 520, 205, "③ 目标区域证据准备", PURPLE, PURPLE_BG, [
        "显式 target_labels 或命令 --label",
        "可选 Vision 裁剪 OCR（2 秒硬超时）",
        "可选现场帧 observe（仅内存，不落盘）",
    ]),
    (70, 465, 840, 235, "④ 词表与像素双预检（ui_guard.py）", TEAL, TEAL_BG, [
        "支付/下单/交易词 → 硬拦截（有 R2 Grant 也拦、无开关）",
        "发送/删除/发布等风险词无 Grant → 拦截；剔除「删除线」",
        "局部灰度 32×32 MAD > 12 → StaleTargetError 停止盲点",
        "临时 OCR 图片 0600 用后 finally 立即删除，异常只记 code",
    ]),
    (990, 465, 840, 235, "⑤ 真实派发与独立回读（不变）", BLUE, BLUE_BG, [
        "全部预检通过 → 原 expected_frame 几何检查",
        "调用唯一工具 openskydive_act（action.lines）",
        "绝不自动按回车提交、绝不自动重试副作用",
        "回读与脱敏证据账本照常记录",
    ]),
    (70, 795, 840, 230, "人民币金额准入规范（SPEC 第 4 节可执行校验器）", GOLD, GOLD_BG, [
        "条件 1：屏显总价唯一且 == 报价（Decimal 比较 ¥/RMB/元）",
        "条件 2：用户回复为纯中文确认（拒绝夹带指令/否定犹豫）",
        "条件 3：confirmation_id 未消费（一次确认只管一单）",
        "当前 R3 支付/真实交易仍由 PolicyEngine 硬编码禁止自动执行",
    ]),
    (990, 795, 840, 230, "顺手修复的存量随机 CLI Bug", ROSE, ROSE_BG, [
        "原 token_urlsafe(24) 约 1/64 概率首字符为 '-'",
        "argparse 空格传参把 '-...' 误判成命令行选项报错",
        "改为 'ct_' 固定字母前缀，字符集与校验完全兼容",
        "新增 mock 以 '-' 开头 token 的防回归测试",
    ]),
    (70, 1115, 1760, 175, "2026-12-24 本机真实验收", TEAL, TEAL_BG, [
        "全量 493 passed, 1 skipped（含 FixtureApp 9 条真实 e2e 通过）；R3 PolicyEngine/LocalPolicy 拒绝断言保持为真",
        "真实 Vision OCR：「确认支付」识别后拦截且 TOOL_ACT=0 次；「保存草稿」「下一页」正常执行；词表 14/14、金额准入 6/6 通过",
    ]),
]

LINES = [
    ((590, 268), (650, 268), BLUE),
    ((1250, 268), (1310, 268), TEAL),
    ((330, 370), (330, 465), BLUE),
    ((950, 370), (950, 465), TEAL),
    ((1570, 370), (1570, 465), PURPLE),
    ((910, 582), (990, 582), TEAL),
    ((490, 700), (490, 795), GOLD),
    ((1410, 700), (1410, 795), ROSE),
    ((490, 1025), (490, 1115), GOLD),
    ((1410, 1025), (1410, 1115), ROSE),
]


def draw_arrow(draw, start, end, color=INK, width=4):
    x1, y1 = start
    x2, y2 = end
    draw.line((x1, y1, x2, y2), fill=color, width=width)
    angle = math.atan2(y2 - y1, x2 - x1)
    size = 15
    left = (x2 - size * math.cos(angle - 0.55), y2 - size * math.sin(angle - 0.55))
    right = (x2 - size * math.cos(angle + 0.55), y2 - size * math.sin(angle + 0.55))
    draw.polygon([(x2, y2), left, right], fill=color)


def render_png() -> None:
    image = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(image)
    draw.text((70, 38), "UI 动作前目标预检、人类接管保护与金额准入关系图", fill=INK, font=font(40, True))
    draw.text((72, 100), "吸收 Hover 本地护栏长处 + 补齐中文词表与人民币场景 + 坚持 R0–R4 硬授权与 R3 红线（纯本地零 API 费）", fill=MUTED, font=font(22))
    for start, end, color in LINES:
        draw_arrow(draw, start, end, color)
    for x, y, w, h, title, accent, fill, lines in BOXES:
        draw.rounded_rectangle((x, y, x + w, y + h), radius=22, fill=fill, outline=accent, width=3)
        draw.rounded_rectangle((x, y, x + 12, y + h), radius=6, fill=accent)
        draw.text((x + 30, y + 20), title, fill=INK, font=font(24, True))
        for idx, line in enumerate(lines):
            draw.text((x + 30, y + 64 + idx * 29), line, fill=MUTED, font=font(19))
    image.save(OUT_PNG)


if __name__ == "__main__":
    render_png()
    print(f"rendered: {OUT_PNG}")
