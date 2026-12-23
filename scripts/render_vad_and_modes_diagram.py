#!/usr/bin/env python3
"""Render VAD auto-stop & safe scene Modes relationship diagram (orthogonal grid)."""

from __future__ import annotations

import html
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_PNG = ROOT / "docs" / "VAD自动停顿与安全场景Modes-关系图.png"
OUT_SVG = ROOT / "docs" / "VAD自动停顿与安全场景Modes-关系图.svg"
W, H = 1900, 1420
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
    (70, 165, 550, 205, "① 按一次 F8 开始（两种模式通用）", BLUE, BLUE_BG, [
        "日常听写：目标写入当前光标输入框",
        "指挥命令：目标把草稿发到本地语音桥",
        "VAD 默认开启，菜单栏可开关并持久化",
    ]),
    (675, 165, 550, 205, "② 实时能量 VAD 状态机（纯本地）", TEAL, TEAL_BG, [
        "RMS dBFS + 慢升快降底噪估计",
        "门限 max(-45dB, 底噪+10dB)，两路 tap 共用",
        "说话满 0.25s 进入语音态，防咳嗽误触发",
        "说话中 0.4s 换气（<1.2s）绝不误截断",
    ]),
    (1280, 165, 550, 205, "③ 自动收尾与随时取消出口", ROSE, ROSE_BG, [
        "说完停顿 ≥1.2s（可调）→ 自动收尾",
        "单轮最长 120s 保护自动收尾",
        "前导 20s 未开口 → 取消并提示当前输入源",
        "录音期临时注册 Esc：按下立即取消本轮",
    ]),
    (140, 475, 1620, 210, "④ 复用原有收尾分流（不重写转写、不改安全边界）", BLUE, BLUE_BG, [
        "日常听写：原有转写与菜单栏状态 → 自动粘贴到当前光标（绝不自动按回车提交）",
        "指挥命令：转写文本 + 前台 bundle_id 一起 publish 到 Unix socket（只发桥、不粘贴）",
        "Kimi listen_for_voice：text 走清理与命令匹配；附带 scene 预览（绝不静默替换命令）",
        "执行链不变：prepare → 用户确认卡 → R2 精确 Grant → 执行 → 独立回读 → 脱敏账本",
    ]),
    (70, 790, 840, 255, "⑤ 安全场景 Modes（默认纯规则、零外发）", TEAL, TEAL_BG, [
        "六种内置：raw / dictation / message / code / email / prompt",
        "按 bundle_id 自动路由（可用 modes.json 自定义覆盖）",
        "message：去句首嗯/那个填充、单行去句号（指代「那个」保留）",
        "code：snake/camel/kebab 词组、下划线、点 py、热词大小写",
        "命令链只给 scene 参考预览；整理文案走 workbench-voice scene",
    ]),
    (990, 790, 840, 255, "⑥ 可选本地 LLM 润色（默认关 + 防漂移硬闸）", PURPLE, PURPLE_BG, [
        "仅限 127.0.0.1 / localhost / ::1（非本地 URL 连接前拒绝）",
        "Ollama 原生 /api/chat（think:false）或 OpenAI 兼容 /v1",
        "硬闸：数字/百分比/中文量词/星期、英文标识符 Counter 完全一致",
        "禁止解释前缀、think 泄漏、代码围栏，长度比 0.5–1.8 倍",
        "超时/报错/篡改 → 立即回退纯规则版并标 fallback=true",
    ]),
    (70, 1140, 1760, 200, "⑦ 2026-12-24 本机真实验收证据（全部实测通过）", GOLD, GOLD_BG, [
        "真实 Swift 二进制 VAD→Hex→隔离桥：0.35s 换气未截断，5.632s 自动停，识别「把方案再核对一遍，然后检查止损比例。」一字不差，剪贴板零改动",
        "防漂移矩阵 16/16 恶意篡改全拦截回退、合规对照放行；真实本地 qwen3:8b 三条全放行（热态 0.726s / 0.788s），临时服务零残留",
        "伴侣用稳定证书 SnapFlow Local CodeSign 重签：DR 固定证书根，辅助功能 true、麦克风 authorized（未需重授权）；全量 470 passed, 1 skipped",
    ]),
]

LINES = [
    ((620, 268), (675, 268), BLUE),
    ((1225, 268), (1280, 268), TEAL),
    ((345, 370), (345, 475), BLUE),
    ((950, 370), (950, 475), TEAL),
    ((1555, 370), (1555, 475), ROSE),
    ((490, 685), (490, 790), TEAL),
    ((1410, 685), (1410, 790), PURPLE),
    ((910, 918), (990, 918), PURPLE),
    ((490, 1045), (490, 1140), TEAL),
    ((1410, 1045), (1410, 1140), PURPLE),
]
LABELS = [(500, 718, "草稿", TEAL), (924, 888, "润色", PURPLE)]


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
    draw.text((70, 36), "VAD 自动停顿断句与安全场景 Modes 关系图", fill=INK, font=font(42, True))
    draw.text((72, 100), "免按第二次 F8 · Esc 随时取消本轮 · 按 App 场景整理文案 · 本地 LLM 可选润色 + 数字/标识符防漂移闸（R2/R3 边界不变）", fill=MUTED, font=font(21))
    for start, end, color in LINES:
        draw_arrow(draw, start, end, color)
    for x, y, text, color in LABELS:
        draw.text((x, y), text, fill=color, font=font(20))
    for x, y, w, h, title, accent, fill, lines in BOXES:
        draw.rounded_rectangle((x, y, x + w, y + h), radius=22, fill=fill, outline=accent, width=3)
        draw.rounded_rectangle((x, y, x + 12, y + h), radius=6, fill=accent)
        draw.text((x + 30, y + 20), title, fill=INK, font=font(25, True))
        for idx, line in enumerate(lines):
            draw.text((x + 30, y + 64 + idx * 29), line, fill=MUTED, font=font(19))
    image.save(OUT_PNG)


def render_svg() -> None:
    items = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        f'<rect width="{W}" height="{H}" fill="{BG}"/>',
        f'<text x="70" y="76" font-family="Hiragino Sans GB, sans-serif" font-size="42" font-weight="700" fill="{INK}">VAD 自动停顿断句与安全场景 Modes 关系图</text>',
        f'<text x="72" y="120" font-family="Hiragino Sans GB, sans-serif" font-size="21" fill="{MUTED}">免按第二次 F8 · Esc 随时取消本轮 · 按 App 场景整理文案 · 本地 LLM 可选润色 + 数字/标识符防漂移闸（R2/R3 边界不变）</text>',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#4B5B74"/></marker></defs>',
    ]
    for (x1, y1), (x2, y2), color in LINES:
        items.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="4" marker-end="url(#arrow)"/>')
    for x, y, text, color in LABELS:
        items.append(f'<text x="{x}" y="{y}" font-family="Hiragino Sans GB, sans-serif" font-size="20" fill="{color}">{html.escape(text)}</text>')
    for x, y, w, h, title, accent, fill, lines in BOXES:
        items.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="22" fill="{fill}" stroke="{accent}" stroke-width="3"/>')
        items.append(f'<rect x="{x}" y="{y}" width="12" height="{h}" rx="6" fill="{accent}"/>')
        items.append(f'<text x="{x + 30}" y="{y + 44}" font-family="Hiragino Sans GB, sans-serif" font-size="25" font-weight="700" fill="{INK}">{html.escape(title)}</text>')
        for idx, line in enumerate(lines):
            items.append(f'<text x="{x + 30}" y="{y + 82 + idx * 29}" font-family="Hiragino Sans GB, sans-serif" font-size="19" fill="{MUTED}">{html.escape(line)}</text>')
    items.append("</svg>")
    OUT_SVG.write_text("\n".join(items) + "\n", encoding="utf-8")


if __name__ == "__main__":
    render_png()
    render_svg()
    print(f"rendered: {OUT_PNG}")
