#!/usr/bin/env python3
"""Render M5 offline speech-script to video preview chain diagram."""

from __future__ import annotations

import html
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_SVG = ROOT / "docs" / "会议口播稿生成链-关系图.svg"
OUT_PNG = ROOT / "docs" / "会议口播稿生成链-关系图.png"
W, H = 1900, 1240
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
    (70, 165, 550, 175, "输入 · 已转写 ready 的会议", BLUE, BLUE_BG, [
        "私有 MeetingStore 内真实 MOSS 转写分段",
        "只读读取 segments 与 speaker_names",
        "不要求预先写 AISI，不猜说话人姓名",
    ]),
    (675, 165, 550, 175, "M05 · 纯函数口播稿生成器（R2）", TEAL, TEAL_BG, [
        "build_speech_script 纯本地纯函数、无 LLM",
        "四段式：开场点题→结论→风险→行动期限",
        "过滤「不急着拍板」与自报家门/统计腔",
    ]),
    (1280, 165, 550, 175, "确认前预览绑定 plan_preview", PURPLE, PURPLE_BG, [
        "把预算出的口播稿全文填入 V03/V04 text",
        "锁定 text 与 input_hash（所见即所得）",
        "默认 260 字内，可说「控制在 150 字」",
    ]),
    (240, 410, 1420, 185, "一张确认总卡 · 用户只确认一次", PURPLE, PURPLE_BG, [
        "第 1 步 M05 口播稿预览 → 第 2 步 V03 配音（同一文案）→ 第 3 步 V04 复用 V03 WAV（speech_run_id）",
        "不可预览（如改走 LLM 或未转写）却引用口播稿 → ERR_PLAN_PREVIEW_UNAVAILABLE 拒绝",
        "账本只记口播稿 SHA-256，不记口播稿正文；口播稿正文只存 0600 私有 script_file",
    ]),
    (70, 670, 540, 265, "M05 执行后 · 哈希防漂移闸", TEAL, TEAL_BG, [
        "detail.text_sha256 对比预算 text_sha256",
        "确认后会议分段被改动 → 哈希不符",
        "立即中止：ERR_PLAN_PREVIEW_DRIFT",
        "后续 V03/V04 一步不跑、不烧 TTS",
    ]),
    (680, 670, 540, 265, "V03 · 本地配音一次（R2）", BLUE, BLUE_BG, [
        "Qwen3-TTS 预设音色朗读口播稿",
        "只合成这一次（同一 job_id）",
        "生成 0600 WAV 并 ffprobe 回读",
    ]),
    (1290, 670, 540, 265, "V04 · 复用配音出字幕成片（R2）", BLUE, BLUE_BG, [
        "speech_run_id 直接用上一步 WAV 不重复 TTS",
        "字幕底框安全区锚定 + 避孤括号/孤字",
        "-framerate 30 + trim + -t 音画帧级对齐",
        "ffprobe 独立回读后访达定位产物",
    ]),
    (70, 1010, 1720, 170, "2026-12-23 M5 本机真实验收与边界", GOLD, GOLD_BG, [
        "真实 MOSS 转写 + M05 113 字口播稿预览 → V03/V04 出片：全链 14.812s，三重哈希一致、同一 TTS job、音画 21.51s=21.51s",
        "全量 443 passed, 1 skipped；默认 catalog 20 个工作流（新增 M05）；未 commit/push，写入 AISI 仍走人工审核页",
    ]),
]

LINES = [
    ((345, 340), (560, 410), BLUE),
    ((950, 340), (950, 410), TEAL),
    ((1555, 340), (1340, 410), PURPLE),
    ((610, 595), (340, 670), PURPLE),
    ((950, 595), (950, 670), PURPLE),
    ((1290, 595), (1560, 670), PURPLE),
    ((610, 802), (680, 802), TEAL),
    ((1220, 802), (1290, 802), BLUE),
    ((340, 935), (520, 1010), TEAL),
    ((950, 935), (950, 1010), BLUE),
    ((1560, 935), (1380, 1010), BLUE),
]
LABELS = [(1226, 778, "复用", BLUE), (1226, 756, "", BLUE)]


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
    draw.text((70, 38), "M5 · 会议口播稿生成到短视频的预览绑定链", fill=INK, font=font(42, True))
    draw.text((72, 100), "把「统计腔摘要」升级为通顺口播稿，且确认时看到的稿子就是配音/成片实际念的稿子", fill=MUTED, font=font(23))
    for start, end, color in LINES:
        draw_arrow(draw, start, end, color)
    draw.text((622, 778), "放行", fill=TEAL, font=font(20))
    draw.text((1226, 778), "复用", fill=BLUE, font=font(20))
    for x, y, w, h, title, accent, fill, lines in BOXES:
        draw.rounded_rectangle((x, y, x + w, y + h), radius=22, fill=fill, outline=accent, width=3)
        draw.rounded_rectangle((x, y, x + 12, y + h), radius=6, fill=accent)
        draw.text((x + 30, y + 20), title, fill=INK, font=font(25, True))
        for idx, line in enumerate(lines):
            draw.text((x + 30, y + 64 + idx * 36), line, fill=MUTED, font=font(19))
    image.save(OUT_PNG)


def render_svg() -> None:
    items = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        f'<rect width="{W}" height="{H}" fill="{BG}"/>',
        f'<text x="70" y="78" font-family="Hiragino Sans GB, sans-serif" font-size="42" font-weight="700" fill="{INK}">M5 · 会议口播稿生成到短视频的预览绑定链</text>',
        f'<text x="72" y="120" font-family="Hiragino Sans GB, sans-serif" font-size="23" fill="{MUTED}">把「统计腔摘要」升级为通顺口播稿，且确认时看到的稿子就是配音/成片实际念的稿子</text>',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#4B5B74"/></marker></defs>',
    ]
    for (x1, y1), (x2, y2), color in LINES:
        items.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="4" marker-end="url(#arrow)"/>')
    items.append(f'<text x="622" y="778" font-family="Hiragino Sans GB, sans-serif" font-size="20" fill="{TEAL}">放行</text>')
    items.append(f'<text x="1226" y="778" font-family="Hiragino Sans GB, sans-serif" font-size="20" fill="{BLUE}">复用</text>')
    for x, y, w, h, title, accent, fill, lines in BOXES:
        items.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="22" fill="{fill}" stroke="{accent}" stroke-width="3"/>')
        items.append(f'<rect x="{x}" y="{y}" width="12" height="{h}" rx="6" fill="{accent}"/>')
        items.append(f'<text x="{x + 30}" y="{y + 44}" font-family="Hiragino Sans GB, sans-serif" font-size="25" font-weight="700" fill="{INK}">{html.escape(title)}</text>')
        for idx, line in enumerate(lines):
            items.append(f'<text x="{x + 30}" y="{y + 82 + idx * 36}" font-family="Hiragino Sans GB, sans-serif" font-size="19" fill="{MUTED}">{html.escape(line)}</text>')
    items.append("</svg>")
    OUT_SVG.write_text("\n".join(items) + "\n", encoding="utf-8")


if __name__ == "__main__":
    render_png()
    render_svg()
    print(f"rendered: {OUT_PNG}")
