#!/usr/bin/env python3
"""Render the local video generation (video-v1) relationship diagram (SVG + PNG)."""

from __future__ import annotations

import html
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_SVG = ROOT / "docs" / "视频生成领域扩展-关系图.svg"
OUT_PNG = ROOT / "docs" / "视频生成领域扩展-关系图.png"
W, H = 1900, 1300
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
    (70, 165, 550, 175, "入口 A · 本地 CLI 一句话", BLUE, BLUE_BG, [
        "workbench-voice run \"...\" [--yes]",
        "workbench-voice video-status",
        "无需打开 Kimi Code · 终端显式确认",
    ]),
    (675, 165, 550, 175, "入口 B · F8 语音 + 本地守护", TEAL, TEAL_BG, [
        "F8（指挥命令模式）→ 本地语音桥",
        "workbench-voice daemon start",
        "macOS 原生确认弹窗（默认按钮=取消）",
    ]),
    (1280, 165, 550, 175, "入口 C · Kimi Code 插件 MCP", PURPLE, PURPLE_BG, [
        "/workbench-action-voice:listen",
        "prepare → 聊天确认 → approve（R2）",
        "同一组 5 个 MCP 工具（超时 900s）",
    ]),
    (240, 445, 1420, 210, "VoiceWorkflowService · 多工作流包与授权证据内核", ROSE, ROSE_BG, [
        "同时加载 hermass-v1（H01–H10）与 video-v1（V01–V05）· 确定性参数抽取 parsed_params",
        "确认令牌 + run_id + input_hash 绑定 · R2 签发精确短期 WorkflowGrant · 一次性消费防重",
        "脱敏证据账本 0600（只记哈希与路径）· R3 manual_takeover · R4 始终拒绝",
    ]),
    (70, 765, 840, 255, "video-v1 工作流包", BLUE, BLUE_BG, [
        "V01 本地视频引擎体检（R1 只读）",
        "V02 本地文生视频 LTX-2.5（R2）",
        "V03 本地旁白配音 Qwen3-TTS（R2，仅预设音色）",
        "V04 本地口播字幕成片（R2，配音 + FFmpeg 字幕）",
        "V05 发布到外部平台（R3，禁止自动提交）",
    ]),
    (990, 765, 840, 255, "本机执行后端（仅 loopback 127.0.0.1:8930）", TEAL, TEAL_BG, [
        "Phosphene（本机运行）· 模型位于外置盘 My PSSD",
        "LTX-2.5 4-bit 文生视频 · /queue/add + /status 轮询",
        "Qwen3-TTS 配音 · /speech/generate（不设 voice_consent）",
        "本地 FFmpeg 画幅归一化/合成 · Pillow 字幕 PNG 卡片",
        "幂等：video-jobs.json 绑定 run_id 与 job_id 防重复提交",
    ]),
    (70, 1100, 1120, 150, "独立回读（ffprobe + SHA-256）", TEAL, TEAL_BG, [
        "实测视频流/音轨、精确宽高、时长容差（V02 ≤0.35s）· 不通过记 ERR_READBACK_FAILED 且不重试",
    ]),
    (1260, 1100, 570, 150, "本地产物目录（0700）", GOLD, GOLD_BG, [
        "~/.local/state/workbench-voice/",
        "artifacts/video/<run_id>.mp4 / .wav",
    ]),
]

LINES = [
    ((345, 340), (520, 445), BLUE),
    ((950, 340), (950, 445), TEAL),
    ((1555, 340), (1380, 445), PURPLE),
    ((800, 655), (520, 765), ROSE),
    ((910, 890), (990, 890), BLUE),
    ((1410, 1020), (1100, 1100), TEAL),
    ((1190, 1175), (1260, 1175), GOLD),
]

LABELS = [
    (985, 395, "F8 草稿经 Unix Socket 送入", TEAL),
    (925, 852, "执行", BLUE),
    (1190, 1038, "ffprobe 回读", TEAL),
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
    draw.text((70, 38), "Workbench Voice × 本地视频生成（video-v1）关系图", fill=INK, font=font(44, True))
    draw.text((72, 100), "三种使用方式共享同一确认/授权/证据内核 · 全程本机 Phosphene + FFmpeg · 独立 ffprobe 回读", fill=MUTED, font=font(24))
    for start, end, color in LINES:
        draw_arrow(draw, start, end, color)
    for x, y, text, color in LABELS:
        draw.text((x, y), text, fill=color, font=font(20))
    for x, y, w, h, title, accent, fill, lines in BOXES:
        draw.rounded_rectangle((x, y, x + w, y + h), radius=22, fill=fill, outline=accent, width=3)
        draw.rounded_rectangle((x, y, x + 12, y + h), radius=6, fill=accent)
        draw.text((x + 34, y + 20), title, fill=INK, font=font(28, True))
        for idx, line in enumerate(lines):
            draw.text((x + 34, y + 68 + idx * 33), line, fill=MUTED, font=font(20))
    image.save(OUT_PNG)


def render_svg() -> None:
    items = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        f'<rect width="{W}" height="{H}" fill="{BG}"/>',
        f'<text x="70" y="80" font-family="Hiragino Sans GB, sans-serif" font-size="44" font-weight="700" fill="{INK}">Workbench Voice × 本地视频生成（video-v1）关系图</text>',
        f'<text x="72" y="120" font-family="Hiragino Sans GB, sans-serif" font-size="24" fill="{MUTED}">三种使用方式共享同一确认/授权/证据内核 · 全程本机 Phosphene + FFmpeg · 独立 ffprobe 回读</text>',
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
            items.append(f'<text x="{x + 34}" y="{y + 86 + idx * 33}" font-family="Hiragino Sans GB, sans-serif" font-size="20" fill="{MUTED}">{html.escape(line)}</text>')
    items.append("</svg>")
    OUT_SVG.write_text("\n".join(items) + "\n", encoding="utf-8")


if __name__ == "__main__":
    render_png()
    render_svg()
    print(f"rendered: {OUT_PNG}")
    print(f"rendered: {OUT_SVG}")
