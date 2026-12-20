#!/usr/bin/env python3
"""Render the Workbench Voice / EasyInput relationship diagram (SVG + PNG)."""

from __future__ import annotations

import html
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_SVG = ROOT / "docs" / "语音输入插件-关系图.svg"
OUT_PNG = ROOT / "docs" / "语音输入插件-关系图.png"
W, H = 1900, 1320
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
WHITE = "#FFFFFF"

FONT_PATH = "/System/Library/Fonts/Hiragino Sans GB.ttc"
FONT_BOLD_PATH = "/System/Library/Fonts/STHeiti Medium.ttc"


def font(size: int, bold: bool = False):
    path = FONT_BOLD_PATH if bold else FONT_PATH
    try:
        return ImageFont.truetype(path, size, index=0)
    except OSError:
        return ImageFont.load_default()


BOXES: list[tuple[int, int, int, int, str, str, list[str], str]] = [
    (70, 165, 520, 165, "蓝牙耳机 / 系统默认麦克风", BLUE, BLUE_BG,
     ["macOS「声音 → 输入」", "主要拾音 · HFP 通话带宽", "语音采集"], ""),
    (680, 165, 520, 165, "EasyInput V2.0", TEAL, TEAL_BG,
     ["S1–S8 · 编码器 · LED", "蓝牙/USB HID 物理控制台", "Ctrl+Option+Space 热键映射（待实板确认）"], ""),
    (1290, 165, 540, 165, "边界说明", GOLD, GOLD_BG,
     ["EasyInput 当前是 HID 键盘入口", "不是即插即用 USB 麦克风", "板载 I2S 麦克风 GPIO9/10/11"], ""),
    (240, 450, 1420, 190, "macOS 语音伴侣  Workbench Voice", BLUE, BLUE_BG,
     ["全局热键 Ctrl+Option+Space · AVAudioEngine 录音 · zh-CN Apple Speech",
      "候选文字只进入剪贴板；不合成 Cmd+V，不按 Enter，不自动提交"], ""),
    (70, 785, 550, 185, "本地语音桥  Unix Socket", TEAL, TEAL_BG,
     ["目录 0700 · Socket 0600 · 仅当前用户", "一次性草稿 · 120 秒过期 · 队列有界",
      "状态接口不返回正文"], ""),
    (760, 785, 500, 185, "Kimi Code 插件 / MCP", PURPLE, PURPLE_BG,
     ["/workbench-action-voice:listen", "voice_bridge_status", "listen_for_voice（只取文字草稿）"], ""),
    (1400, 785, 430, 185, "Workbench Action", ROSE, ROSE_BG,
     ["R0–R4 策略与精确授权", "连接器 · 独立回读", "脱敏证据与失败恢复"], ""),
    (70, 1075, 550, 165, "剪贴板 → Kimi Code 输入框", BLUE, BLUE_BG,
     ["用户按 Cmd+V 粘贴、检查并编辑", "用户自己按 Enter 提交", "最终文字不是自动执行命令"], ""),
    (760, 1075, 1070, 165, "安全边界", GOLD, GOLD_BG,
     ["原始音频不落盘 · 桥只服务当前用户 · 不自动粘贴/发送 · R3/R4 禁止自动执行",
      "语音草稿是不可信输入：R2 仍需精确授权；失败、超时、过期均关闭处理",
      "EasyInput 与 QCA 保持原链路；Kimi Code / QCA 模式不得同时触发"], ""),
]


def _box(box):
    x, y, w, h, title, accent, fill, lines, _ = box
    return x, y, w, h, title, accent, fill, lines


def draw_arrow(draw, start, end, color=INK, width=4, dashed=False):
    x1, y1 = start
    x2, y2 = end
    if dashed:
        total = math.hypot(x2 - x1, y2 - y1)
        steps = max(1, int(total / 18))
        for i in range(steps):
            if i % 2 == 0:
                t0, t1 = i / steps, min(1.0, (i + 1) / steps)
                draw.line((x1 + (x2 - x1) * t0, y1 + (y2 - y1) * t0,
                           x1 + (x2 - x1) * t1, y1 + (y2 - y1) * t1), fill=color, width=width)
    else:
        draw.line((x1, y1, x2, y2), fill=color, width=width)
    angle = math.atan2(y2 - y1, x2 - x1)
    size = 16
    left = (x2 - size * math.cos(angle - 0.55), y2 - size * math.sin(angle - 0.55))
    right = (x2 - size * math.cos(angle + 0.55), y2 - size * math.sin(angle + 0.55))
    draw.polygon([(x2, y2), left, right], fill=color)


def draw_polyline_arrow(draw, points, color=INK, width=4, dashed=False):
    for a, b in zip(points[:-2], points[1:-1]):
        draw.line((*a, *b), fill=color, width=width)
    draw_arrow(draw, points[-2], points[-1], color=color, width=width, dashed=dashed)


def render_png():
    image = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(image)
    draw.text((70, 42), "Workbench Voice × EasyInput × Kimi Code 关系图", fill=INK, font=font(44, True))
    draw.text((72, 104), "第一阶段：蓝牙耳机拾音 · 本地转写 · 用户确认 · 授权执行", fill=MUTED, font=font(25))

    # Connections
    draw_arrow(draw, (300, 330), (420, 450), BLUE)
    draw_arrow(draw, (920, 330), (1050, 450), TEAL)
    draw_arrow(draw, (390, 640), (345, 785), TEAL)
    draw_arrow(draw, (620, 870), (760, 870), PURPLE)
    draw.polygon([(620, 850), (620, 890), (600, 870)], fill=PURPLE)
    draw_arrow(draw, (1260, 870), (1400, 870), ROSE)
    # Companion -> clipboard path around right edge
    draw_polyline_arrow(draw, [(1660, 545), (1840, 545), (1840, 1155), (620, 1155)], color=BLUE, dashed=True)
    # Labels
    draw.text((760, 830), "publish →", fill=MUTED, font=font(21))
    draw.text((1020, 835), "listen / MCP", fill=PURPLE, font=font(21))
    draw.text((958, 900), "等待一轮草稿", fill=MUTED, font=font(20))
    draw.text((1320, 672), "最终文字复制（用户确认前不提交）", fill=BLUE, font=font(22))
    draw.text((1160, 833), "R0–R4", fill=ROSE, font=font(21))

    for box in BOXES:
        x, y, w, h, title, accent, fill, lines = _box(box)
        draw.rounded_rectangle((x, y, x + w, y + h), radius=22, fill=fill, outline=accent, width=3)
        draw.rounded_rectangle((x, y, x + 12, y + h), radius=6, fill=accent)
        draw.text((x + 34, y + 22), title, fill=INK, font=font(29, True))
        for idx, line in enumerate(lines):
            draw.text((x + 34, y + 72 + idx * 31), line, fill=MUTED, font=font(20))

    image.save(OUT_PNG)
    return image


def render_svg():
    items = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        f'<rect width="{W}" height="{H}" fill="{BG}"/>',
        f'<text x="70" y="78" font-family="Hiragino Sans GB, sans-serif" font-size="44" font-weight="700" fill="{INK}">Workbench Voice × EasyInput × Kimi Code 关系图</text>',
        f'<text x="72" y="122" font-family="Hiragino Sans GB, sans-serif" font-size="25" fill="{MUTED}">第一阶段：蓝牙耳机拾音 · 本地转写 · 用户确认 · 授权执行</text>',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#4B5B74"/></marker></defs>',
    ]
    paths = [
        (300, 330, 420, 450, BLUE),
        (920, 330, 1050, 450, TEAL),
        (390, 640, 345, 785, TEAL),
        (620, 870, 760, 870, PURPLE),
        (1260, 870, 1400, 870, ROSE),
    ]
    for x1, y1, x2, y2, color in paths:
        items.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="4" marker-end="url(#arrow)"/>')
    items.append('<path d="M 1660 545 L 1840 545 L 1840 1155 L 620 1155" fill="none" stroke="#1D4ED8" stroke-width="4" stroke-dasharray="11 10" marker-end="url(#arrow)"/>')
    labels = [
        (760, 830, "publish →", MUTED),
        (1020, 835, "listen / MCP", PURPLE),
        (958, 900, "等待一轮草稿", MUTED),
        (1320, 672, "最终文字复制（用户确认前不提交）", BLUE),
        (1160, 833, "R0–R4", ROSE),
    ]
    for x, y, text, color in labels:
        items.append(f'<text x="{x}" y="{y}" font-family="Hiragino Sans GB, sans-serif" font-size="21" fill="{color}">{html.escape(text)}</text>')
    for box in BOXES:
        x, y, w, h, title, accent, fill, lines = _box(box)
        items.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="22" fill="{fill}" stroke="{accent}" stroke-width="3"/>')
        items.append(f'<rect x="{x}" y="{y}" width="12" height="{h}" rx="6" fill="{accent}"/>')
        items.append(f'<text x="{x + 34}" y="{y + 45}" font-family="Hiragino Sans GB, sans-serif" font-size="29" font-weight="700" fill="{INK}">{html.escape(title)}</text>')
        for idx, line in enumerate(lines):
            items.append(f'<text x="{x + 34}" y="{y + 86 + idx * 31}" font-family="Hiragino Sans GB, sans-serif" font-size="20" fill="{MUTED}">{html.escape(line)}</text>')
    items.append("</svg>")
    OUT_SVG.write_text("\n".join(items) + "\n", encoding="utf-8")


if __name__ == "__main__":
    render_png()
    render_svg()
    print(f"rendered: {OUT_PNG}")
    print(f"rendered: {OUT_SVG}")
