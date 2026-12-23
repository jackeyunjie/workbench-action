#!/usr/bin/env python3
"""Render the meeting-v1 (M01-M04) voice pack relationship diagram."""

from __future__ import annotations

import html
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_SVG = ROOT / "docs" / "会议语音工作流包-关系图.svg"
OUT_PNG = ROOT / "docs" / "会议语音工作流包-关系图.png"
W, H = 1900, 1470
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
    (70, 165, 520, 175, "语音入口 · Kimi / F8 / CLI", BLUE, BLUE_BG, [
        "按 F8 说会议需求 → listen_for_voice",
        "run / run-plan / plan-prepare 共用",
        "草稿仅作匹配输入，不作授权",
    ]),
    (680, 165, 540, 175, "统一路由与多步计划引擎", TEAL, TEAL_BG, [
        "默认 catalog 19 个工作流（3 个领域包）",
        "编号 M01 / M零一 / M二 自动识别",
        "plan.py 预冻结参数与 meeting_id 继承",
    ]),
    (1310, 165, 520, 175, "确认与精确授权内核", PURPLE, PURPLE_BG, [
        "单步确认卡 / 多步一张确认总卡",
        "R1 确认执行；R2 签发精确 Grant",
        "R3/R4 永不进自动执行链",
    ]),
    (70, 410, 400, 260, "M01 搜索历史会议（R1）", BLUE, BLUE_BG, [
        "语音：查一下渠道成本相关会议",
        "关键词 / 状态过滤私有会议库",
        "新开只读连接核对真实命中项",
        "实测 4ms 完成、回读 verified",
    ]),
    (505, 410, 400, 260, "M02 导入录音转写（R2）", TEAL, TEAL_BG, [
        "支持路径或「桌面上的 xx.m4a」",
        "MOSS 本地转写与说话人分离",
        "计划内预分配 meeting_id 冻结",
        "只读回读段数 + 原 WAV 哈希",
    ]),
    (940, 410, 400, 260, "M03 生成会议摘要（R2）", TEAL, TEAL_BG, [
        "默认离线确定性引用摘要",
        "llm_url 强制本机 loopback",
        "非本机模型地址一律拒绝防外发",
        "只写私有会议库，不写 AISI",
    ]),
    (1375, 410, 400, 260, "M04 打开审核网页（R2）", PURPLE, PURPLE_BG, [
        "分离子进程启动 review-web",
        "默认浏览器自动打开审核页面",
        "同会议存活服务自动复用同 PID",
        "带 token 链接只存 0600 文件",
    ]),
    (70, 760, 840, 200, "私有会议库 MeetingStore（0700 / 0600）", TEAL, TEAL_BG, [
        "独立于 AISI 的私有 SQLite；原 WAV 与 SHA-256 留存",
        "转写失败保留原录音 status=failed，可用 retry 恢复",
        "M03 候选存 items 表（未确认候选，不是 AISI 正式台账）",
    ]),
    (990, 760, 840, 200, "浏览器审核确认台 review-web", PURPLE, PURPLE_BG, [
        "下拉选真实席位、改错字、勾条目、日期选择器",
        "必须人工同时勾 human_reviewed + confirm_target_db",
        "失败保留表单并回滚；页面按钮关停或超时自退",
    ]),
    (240, 1035, 1420, 180, "AISI 官方领域层（aisi-board app.domain / repos）", ROSE, ROSE_BG, [
        "只经 domain 状态机与 add_speech / add_action / add_candidate 写台账",
        "结论只进投票池（不伪造 conclusions），正式纪要由 domain.generate_minutes 生成",
        "语音和程序永不替你勾那两个确认框，也永不绕过 AISI 状态机",
    ]),
    (70, 1290, 1720, 150, "2026-12-23 M3 真实验收与边界", GOLD, GOLD_BG, [
        "M02→M03→M04 真 MOSS 转写 + 引用摘要 + 自动打开审核网页全链 3.789s 完成，账本零 token",
        "M01 语音搜索 4ms 命中并回读；全量 429 passed, 1 skipped；AISI 生产库 SHA-256 零变化",
    ]),
]

LINES = [
    ((590, 252), (680, 252), BLUE),
    ((1220, 252), (1310, 252), TEAL),
    ((800, 340), (270, 410), BLUE),
    ((900, 340), (705, 410), TEAL),
    ((1000, 340), (1140, 410), TEAL),
    ((1100, 340), (1575, 410), PURPLE),
    ((270, 670), (240, 760), BLUE),
    ((705, 670), (520, 760), TEAL),
    ((1140, 670), (780, 760), TEAL),
    ((1575, 670), (1390, 760), PURPLE),
    ((910, 860), (990, 860), TEAL),
    ((1410, 960), (1200, 1035), PURPLE),
    ((950, 1215), (950, 1290), GOLD),
]

LABELS = [
    (918, 830, "读取", TEAL),
    (1330, 986, "人工确认后入账", PURPLE),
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
    draw.text((70, 38), "AISI 会议语音工作流包 meeting-v1（M01–M04）关系图", fill=INK, font=font(42, True))
    draw.text((72, 100), "第三个可插拔领域包（默认目录 H01–H10 + V01–V05 + M01–M04 = 19 个工作流）· 语音链式到审核页，最终写入留给人", fill=MUTED, font=font(22))
    for start, end, color in LINES:
        draw_arrow(draw, start, end, color)
    for x, y, text, color in LABELS:
        draw.text((x, y), text, fill=color, font=font(20))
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
        f'<text x="70" y="78" font-family="Hiragino Sans GB, sans-serif" font-size="42" font-weight="700" fill="{INK}">AISI 会议语音工作流包 meeting-v1（M01–M04）关系图</text>',
        f'<text x="72" y="120" font-family="Hiragino Sans GB, sans-serif" font-size="22" fill="{MUTED}">第三个可插拔领域包（默认目录 H01–H10 + V01–V05 + M01–M04 = 19 个工作流）· 语音链式到审核页，最终写入留给人</text>',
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
            items.append(f'<text x="{x + 30}" y="{y + 82 + idx * 36}" font-family="Hiragino Sans GB, sans-serif" font-size="19" fill="{MUTED}">{html.escape(line)}</text>')
    items.append("</svg>")
    OUT_SVG.write_text("\n".join(items) + "\n", encoding="utf-8")


if __name__ == "__main__":
    render_png()
    render_svg()
    print(f"rendered: {OUT_PNG}")
