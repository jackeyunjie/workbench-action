#!/usr/bin/env python3
"""Render M4 deterministic preview binding & drift-guard diagram."""

from __future__ import annotations

import html
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_SVG = ROOT / "docs" / "预览预绑定与防漂移-关系图.svg"
OUT_PNG = ROOT / "docs" / "预览预绑定与防漂移-关系图.png"
W, H = 1900, 1380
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
    (70, 165, 540, 175, "前提 · 可精确预算的纯函数步骤", BLUE, BLUE_BG, [
        "仅限已转写 ready 会议的 M03 离线摘要",
        "build_deterministic_summary 无时钟无随机",
        "LLM 摘要或未转写上游一律不可预算",
    ]),
    (680, 165, 540, 175, "确认前 · 预览预算与文案冻结", TEAL, TEAL_BG, [
        "prepare 阶段只读预算 summary_text 全文",
        "下游说「这段摘要」→ 填入 text 与哈希",
        "来源标 plan_preview，卡片原样展示文案",
    ]),
    (1290, 165, 540, 175, "不可预算却要求引用 → 直接拒绝", ROSE, ROSE_BG, [
        "如 M02 新会议尚未转写却指代「这段摘要」",
        "或前序用了非确定性 LLM 摘要",
        "返回 ERR_PLAN_PREVIEW_UNAVAILABLE 清理",
    ]),
    (240, 410, 1420, 185, "一张确认总卡 · 所见文案即所得文案", PURPLE, PURPLE_BG, [
        "确认卡展示第 1 步预览摘要全文，第 2 步 V03 text = 该摘要，第 3 步 V04 继承同一 text 与 speech_run_id",
        "下游 run_id、input_hash 与整链 plan_hash 在确认前全部冻结（不是运行时偷换哈希）",
        "账本 voice_plan_proposed 只记 preview_sha256s 哈希列表，不记录预览摘要正文",
    ]),
    (70, 670, 540, 265, "执行前 · 单步常规授权照常走", BLUE, BLUE_BG, [
        "approve_plan 确认整份计划",
        "各步 R2 Grant 临执行前签发",
        "绑定精确 run_id 与 input_hash",
        "用户不确认则计划保持未授权",
    ]),
    (680, 670, 540, 265, "M03 执行后 · 防漂移哈希闸", TEAL, TEAL_BG, [
        "比较实际 detail.summary_text_sha256",
        "与确认前 preview 哈希逐一比对",
        "一致才放行后续 V03 / V04",
        "不一致 → ERR_PLAN_PREVIEW_DRIFT",
    ]),
    (1290, 670, 540, 265, "漂移时 · 中止并保护算力与一致性", ROSE, ROSE_BG, [
        "M03 不被计入可信完成步骤",
        "后续 V03/V04 绝不拿新文案去配音",
        "后续步骤自动取消待确认项",
        "账本记 voice_plan_preview_drift",
    ]),
    (70, 1010, 840, 200, "长计划实时进度与 plan-status", TEAL, TEAL_BG, [
        "每步 running/completed/failed/skipped 与耗时实时 0600 落盘",
        "workbench-voice plan-status [--plan-id] [--json] 只读查询",
        "严格不返回任何计划或步骤 confirm_token",
    ]),
    (990, 1010, 840, 200, "顺手修掉的两个真实 V04 长文案缺陷", PURPLE, PURPLE_BG, [
        "长配音超采：-framerate 30 + trim + -t，音画差 0.5s 收紧到 0.2s 容差",
        "字幕排版：底部安全区锚定 + 字号自适应不截字 + 悬挂标点避孤括号",
    ]),
    (70, 1280, 1720, 90, "2026-12-23 真实实测：M03→V03→V04 预览哈希=配音哈希=成片哈希，TTS 1 次 job，全链 13.572s，全量 436 passed, 1 skipped", GOLD, GOLD_BG, []),
]

LINES = [
    ((340, 340), (500, 410), BLUE),
    ((950, 340), (950, 410), TEAL),
    ((610, 595), (340, 670), PURPLE),
    ((950, 595), (950, 670), PURPLE),
    ((1290, 595), (1560, 670), PURPLE),
    ((610, 802), (680, 802), BLUE),
    ((1220, 802), (1290, 802), TEAL),
    ((340, 935), (490, 1010), TEAL),
    ((1560, 935), (1410, 1010), PURPLE),
    ((490, 1210), (490, 1280), TEAL),
    ((1410, 1210), (1410, 1280), PURPLE),
]
LABELS = [(622, 778, "确认", BLUE), (1233, 778, "漂移", ROSE)]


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
    draw.text((70, 38), "M4 · 纯函数预览预绑定与防漂移哈希闸关系图", fill=INK, font=font(42, True))
    draw.text((72, 100), "把「确认即承诺」从参数级推进到数据内容级：确认时看到的摘要文案，就是配音/成片实际消费的文案", fill=MUTED, font=font(23))
    for start, end, color in LINES:
        draw_arrow(draw, start, end, color)
    for x, y, text, color in LABELS:
        draw.text((x, y), text, fill=color, font=font(20))
    for x, y, w, h, title, accent, fill, lines in BOXES:
        draw.rounded_rectangle((x, y, x + w, y + h), radius=22, fill=fill, outline=accent, width=3)
        draw.rounded_rectangle((x, y, x + 12, y + h), radius=6, fill=accent)
        if not lines:
            draw.text((x + 30, y + 30), title, fill=INK, font=font(23, True))
            continue
        draw.text((x + 30, y + 20), title, fill=INK, font=font(25, True))
        for idx, line in enumerate(lines):
            draw.text((x + 30, y + 64 + idx * 36), line, fill=MUTED, font=font(19))
    image.save(OUT_PNG)


def render_svg() -> None:
    items = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        f'<rect width="{W}" height="{H}" fill="{BG}"/>',
        f'<text x="70" y="78" font-family="Hiragino Sans GB, sans-serif" font-size="42" font-weight="700" fill="{INK}">M4 · 纯函数预览预绑定与防漂移哈希闸关系图</text>',
        f'<text x="72" y="120" font-family="Hiragino Sans GB, sans-serif" font-size="23" fill="{MUTED}">把「确认即承诺」从参数级推进到数据内容级：确认时看到的摘要文案，就是配音/成片实际消费的文案</text>',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#4B5B74"/></marker></defs>',
    ]
    for (x1, y1), (x2, y2), color in LINES:
        items.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="4" marker-end="url(#arrow)"/>')
    for x, y, text, color in LABELS:
        items.append(f'<text x="{x}" y="{y}" font-family="Hiragino Sans GB, sans-serif" font-size="20" fill="{color}">{html.escape(text)}</text>')
    for x, y, w, h, title, accent, fill, lines in BOXES:
        items.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="22" fill="{fill}" stroke="{accent}" stroke-width="3"/>')
        items.append(f'<rect x="{x}" y="{y}" width="12" height="{h}" rx="6" fill="{accent}"/>')
        if not lines:
            items.append(f'<text x="{x + 30}" y="{y + 54}" font-family="Hiragino Sans GB, sans-serif" font-size="23" font-weight="700" fill="{INK}">{html.escape(title)}</text>')
            continue
        items.append(f'<text x="{x + 30}" y="{y + 44}" font-family="Hiragino Sans GB, sans-serif" font-size="25" font-weight="700" fill="{INK}">{html.escape(title)}</text>')
        for idx, line in enumerate(lines):
            items.append(f'<text x="{x + 30}" y="{y + 82 + idx * 36}" font-family="Hiragino Sans GB, sans-serif" font-size="19" fill="{MUTED}">{html.escape(line)}</text>')
    items.append("</svg>")
    OUT_SVG.write_text("\n".join(items) + "\n", encoding="utf-8")


if __name__ == "__main__":
    render_png()
    render_svg()
    print(f"rendered: {OUT_PNG}")
