#!/usr/bin/env python3
"""Render transcript post-processing & cooperative stop diagram (clean grid layout)."""

from __future__ import annotations

import html
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_SVG = ROOT / "docs" / "语音清理改口与停机-关系图.svg"
OUT_PNG = ROOT / "docs" / "语音清理改口与停机-关系图.png"
W, H = 1900, 1400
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
    (70, 165, 550, 200, "输入 · 语音伴侣草稿", BLUE, BLUE_BG, [
        "Swift 伴侣只发一次转写，不重编",
        "不改已有辅助功能/麦克风授权",
        "原句只记 raw_sha256 哈希入账",
    ]),
    (675, 165, 550, 200, "优先闸 · 停机与重来撤销", ROSE, ROSE_BG, [
        "整句「重来 / 算了」→ 丢弃草稿",
        "「…，不对」后无新内容 → 也丢弃",
        "daemon 停机口令「停止剩余步骤」",
        "不弹确认窗、不执行任何动作",
    ]),
    (1280, 165, 550, 200, "clean_transcript 清理规则", TEAL, TEAL_BG, [
        "口误标记分句回退：不对，改成…",
        "「把仓位改成20%」绝不当改口",
        "去嗯/呃/就是说，保留指代「那个」",
        "hotwords 规范 github→GitHub 单次替换",
    ]),
    (240, 465, 1420, 200, "清洗后草稿统一去三端（Kimi MCP / 本地 CLI / F8 daemon）", TEAL, TEAL_BG, [
        "Kimi listen_for_voice：正常返回 text 与 cleanup 信息；撤销返回 status=\"discarded\"（无 text，按 SKILL 提示用户重说）",
        "本地 run / run-plan 与 F8 daemon 同样先清理再 prepare；daemon 停机口令直接走下方停机链，免确认",
        "未撤销的草稿进入常规 prepare → 确认 → 授权 → 执行（R0–R4、精确 Grant、独立回读边界完全不变）",
    ]),
    (70, 755, 840, 250, "随时停机入口（对齐 Skydive Stop）", ROSE, ROSE_BG, [
        "命令：workbench-voice plan-cancel --plan-id <id>",
        "或 daemon 下说「停止剩余步骤 / 取消当前计划」",
        "保护性停机属安全动作，无需授权确认",
        "跨进程只写 0600 .cancel 旗标文件",
        "执行进程独占写 plan JSON（零写冲突）",
    ]),
    (990, 755, 840, 250, "执行计划步间检查停机旗标", PURPLE, PURPLE_BG, [
        "未开始：立即取消并清空全部待确认项",
        "执行中：当前这一步自然完成、回读记录后",
        "在下一步开始前立刻停止（不强杀线程）",
        "返回 ERR_PLAN_CANCELLED_BY_USER，保留已完成步",
        "后续步骤自动取消、账本记 cancelled 事件",
    ]),
    (70, 1095, 1720, 190, "2026-12-24 真实验收证据", GOLD, GOLD_BG, [
        "真实桥：「嗯，生成 V零二，不对，生成 V零三」→「生成 V零三」成功匹配 V03；「重来」返回 discarded 且无 text",
        "真实跨进程：外部 plan-status CLI 看到子进程 running → plan-cancel → 第 2 步零执行（只执行了 V01）",
        "业务参数句「把止损改成 5%，把仓位改成 20%」原样保留；全量测试 453 passed, 1 skipped",
    ]),
]

LINES = [
    ((620, 265), (675, 265), BLUE),
    ((1225, 265), (1280, 265), ROSE),
    ((345, 365), (345, 465), BLUE),
    ((950, 365), (950, 465), ROSE),
    ((1555, 365), (1555, 465), TEAL),
    ((910, 880), (990, 880), ROSE),
    ((490, 665), (490, 755), TEAL),
    ((1555, 665), (1555, 755), PURPLE),
    ((490, 1005), (490, 1095), ROSE),
    ((1410, 1005), (1410, 1095), PURPLE),
]
LABELS = [(922, 850, "停机", ROSE), (500, 698, "草稿", TEAL)]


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
    draw.text((70, 38), "语音转写后清理改口与合作式停机关系图", fill=INK, font=font(42, True))
    draw.text((72, 100), "最佳实践落地：Wispr Flow 式改口与去口头禅 + 词库规范拼写 + Skydive 式 Stop 随时停机（纯本地规则，零幻觉）", fill=MUTED, font=font(22))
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
        f'<text x="70" y="78" font-family="Hiragino Sans GB, sans-serif" font-size="42" font-weight="700" fill="{INK}">语音转写后清理改口与合作式停机关系图</text>',
        f'<text x="72" y="120" font-family="Hiragino Sans GB, sans-serif" font-size="22" fill="{MUTED}">最佳实践落地：Wispr Flow 式改口与去口头禅 + 词库规范拼写 + Skydive 式 Stop 随时停机（纯本地规则，零幻觉）</text>',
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
