#!/usr/bin/env python3
"""Render the AISI meeting capability M0 relationship diagram (SVG + PNG)."""

from __future__ import annotations

import html
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_SVG = ROOT / "docs" / "AISI会议能力-关系图.svg"
OUT_PNG = ROOT / "docs" / "AISI会议能力-关系图.png"
W, H = 1900, 1520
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
    (70, 165, 550, 175, "输入 · 文件 ingest 与现场录音 record", BLUE, BLUE_BG, [
        "ingest：wav / m4a / mp3 / mp4 等音视频导入",
        "record：ffmpeg 采集麦克风或 BlackHole 回环",
        "统一 16kHz 单声道 PCM16 WAV（0600）+ 哈希",
    ]),
    (675, 165, 550, 175, "本地推理 · MOSS 转写与说话人分离", TEAL, TEAL_BG, [
        "moss_transcribe_diarize_server（仅绑 loopback）",
        "OpenMOSS 官方钉死权重（非第三方 8bit）",
        "SSE 读取 transcript.text.done 的 segments",
    ]),
    (1280, 165, 550, 175, "AISI 只读桥（日常席位核对）", PURPLE, PURPLE_BG, [
        "sqlite3 URI mode=ro + PRAGMA query_only=ON",
        "只读 seats / meetings 获取席位编号与角色",
        "只读查询不写库，用于 S01/S02 绑定席位",
    ]),
    (240, 410, 1420, 185, "MeetingStore · 独立私有 SQLite（0700 目录 / 0600 文件）", ROSE, ROSE_BG, [
        "独立 meetings.db，与 AISI 生产库物理隔离；记录 audio_sha256 与引用分段 segment_indices",
        "状态机 imported → transcribing → ready / failed（失败保留原 WAV，支持 retry 与全文搜索）",
        "说话人映射与改派审计；aisi_commit_json 记录已提交的 commit_hash（幂等防重复）",
    ]),
    (70, 670, 840, 265, "带引用摘要与候选提取（summary.py）", BLUE, BLUE_BG, [
        "默认确定性规则：纯本地离线、零 LLM 费用",
        "可选本地 Ollama（--llm-url，默认超时 600s）",
        "实测 qwen3:8b 25.1s 出稿、4 条候选引用驳回 0",
        "无效引用强制剔除；外部云模型标 cloud_llm_used",
        "结论候选只作投票候选，不冒充投票结果",
    ]),
    (990, 670, 840, 265, "搜索导出与审核入口（review / review-web）", TEAL, TEAL_BG, [
        "list --query 全文搜索；导出 MD / JSONL / 候选包",
        "review：导出 review.json（0600）手工编辑后 CLI 提交",
        "review-web：本地网页下拉选席位、勾选确认（免改 JSON）",
        "网页双勾选闸 + token/Host 校验；失败保留表单并回滚",
        "默认 confirmed=false、human_reviewed=false",
    ]),
    (70, 1010, 840, 200, "AISI 确认式写入桥（commit-aisi / review-web）", PURPLE, PURPLE_BG, [
        "双闸门：人工确认 + 显式 confirm（CLI --confirm / 网页双勾选）",
        "只调 AISI 官方 domain 状态机与 add_* 函数",
        "BEGIN IMMEDIATE 单事务，异常整单回滚",
        "commit_hash 幂等：重放返回 already_committed",
    ]),
    (990, 1010, 840, 200, "独立回读与 AISI 官方正式纪要", TEAL, TEAL_BG, [
        "提交后新开 mode=ro 只读连接 + AISI repos 核对",
        "核对发言席位、行动项(pending)、投票候选池",
        "不直写 minutes / conclusions 表",
        "正式纪要由 AISI domain.generate_minutes 生成",
    ]),
    (70, 1285, 1720, 170, "验收证据与隐私硬边界（2026-12-22 本机实测）", GOLD, GOLD_BG, [
        "写入验收只在生产库临时副本执行：4 发言 / 1 行动 / 1 候选 + 官方纪要成功，生产库 SHA-256 零变化",
        "全部测试 375 passed, 1 skipped；package_core 隔离清单未新增任何会议模块文件",
        "音频与数据默认全在本机（0700/0600）；只有用户显式指定非 loopback LLM 才外发并显著告警",
    ]),
]

LINES = [
    ((345, 340), (580, 410), BLUE),
    ((950, 340), (950, 410), TEAL),
    ((1555, 340), (1320, 410), PURPLE),
    ((650, 595), (490, 670), ROSE),
    ((1250, 595), (1410, 670), ROSE),
    ((910, 802), (990, 802), BLUE),
    ((1130, 935), (700, 1010), PURPLE),
    ((910, 1110), (990, 1110), TEAL),
    ((1410, 1210), (1410, 1285), GOLD),
]

LABELS = [
    (1485, 372, "只读席位", PURPLE),
    (928, 772, "候选", BLUE),
    (995, 960, "人工确认后提交", PURPLE),
    (928, 1080, "回读", TEAL),
    (1425, 1242, "审计与回执", GOLD),
]


def draw_arrow(draw, start, end, color=INK, width=4):
    x1, y1 = start
    x2, y2 = end
    draw.line((x1, y1, x2, y2), fill=color, width=width)
    angle = math.atan2(y2 - y1, x2 - x1)
    size = 16
    left = (x2 - size * math.cos(angle - 0.55), y2 - size * math.sin(angle - 0.55))
    right = (x2 - size * math.cos(angle + 0.55), y2 - size * math.sin(angle + 0.55))
    draw.polygon([(x2, y2), left, right], fill=color)


def render_png() -> None:
    image = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(image)
    draw.text((70, 38), "AISI 私董会平台 · 会议能力关系图（M0 + M1）", fill=INK, font=font(44, True))
    draw.text((72, 100), "本地 MOSS 转写分离 · 文件/现场录音 · 本地 LLM 引用摘要 · 人工审核后走 AISI 官方领域层入账与生成纪要", fill=MUTED, font=font(23))
    for start, end, color in LINES:
        draw_arrow(draw, start, end, color)
    for x, y, text, color in LABELS:
        draw.text((x, y), text, fill=color, font=font(20))
    for x, y, w, h, title, accent, fill, lines in BOXES:
        draw.rounded_rectangle((x, y, x + w, y + h), radius=22, fill=fill, outline=accent, width=3)
        draw.rounded_rectangle((x, y, x + 12, y + h), radius=6, fill=accent)
        draw.text((x + 34, y + 20), title, fill=INK, font=font(28, True))
        for idx, line in enumerate(lines):
            draw.text((x + 34, y + 62 + idx * 30), line, fill=MUTED, font=font(20))
    image.save(OUT_PNG)


def render_svg() -> None:
    items = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        f'<rect width="{W}" height="{H}" fill="{BG}"/>',
        f'<text x="70" y="80" font-family="Hiragino Sans GB, sans-serif" font-size="44" font-weight="700" fill="{INK}">AISI 私董会平台 · 会议能力关系图（M0 + M1）</text>',
        f'<text x="72" y="120" font-family="Hiragino Sans GB, sans-serif" font-size="23" fill="{MUTED}">本地 MOSS 转写分离 · 文件/现场录音 · 本地 LLM 引用摘要 · 人工审核后走 AISI 官方领域层入账与生成纪要</text>',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#4B5B74"/></marker></defs>',
    ]
    for (x1, y1), (x2, y2), color in LINES:
        items.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="4" marker-end="url(#arrow)"/>')
    for x, y, text, color in LABELS:
        items.append(f'<text x="{x}" y="{y}" font-family="Hiragino Sans GB, sans-serif" font-size="20" fill="{color}">{html.escape(text)}</text>')
    for x, y, w, h, title, accent, fill, lines in BOXES:
        items.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="22" fill="{fill}" stroke="{accent}" stroke-width="3"/>')
        items.append(f'<rect x="{x}" y="{y}" width="12" height="{h}" rx="6" fill="{accent}"/>')
        items.append(f'<text x="{x + 34}" y="{y + 46}" font-family="Hiragino Sans GB, sans-serif" font-size="28" font-weight="700" fill="{INK}">{html.escape(title)}</text>')
        for idx, line in enumerate(lines):
            items.append(f'<text x="{x + 34}" y="{y + 80 + idx * 30}" font-family="Hiragino Sans GB, sans-serif" font-size="20" fill="{MUTED}">{html.escape(line)}</text>')
    items.append("</svg>")
    OUT_SVG.write_text("\n".join(items) + "\n", encoding="utf-8")


if __name__ == "__main__":
    render_png()
    render_svg()
    print(f"rendered: {OUT_PNG}")
    print(f"rendered: {OUT_SVG}")
