#!/usr/bin/env python3
"""Render the M2 Skydive-sublimation (multi-step plan + review-web) diagram."""

from __future__ import annotations

import html
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT_SVG = ROOT / "docs" / "向Skydive升华-多步编排与审核关系图.svg"
OUT_PNG = ROOT / "docs" / "向Skydive升华-多步编排与审核关系图.png"
W, H = 1900, 1500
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
    (70, 165, 550, 175, "输入 · 语音草稿 / 文本指令", BLUE, BLUE_BG, [
        "F8 / 蓝牙耳机 / EasyInput 热键送入草稿",
        "可含顺序词：然后 / 接着 / 最后 / ；",
        "账本只记文本 SHA-256，不落原文",
    ]),
    (675, 165, 550, 175, "引号与括号感知的顺序分句", TEAL, TEAL_BG, [
        "split_plan_clauses：不拆引号/括号内部",
        "限 2–6 步；少于 2 步提示走单步接口",
        "每步匹配 manifest 或显式 workflow_ids",
    ]),
    (1280, 165, 550, 175, "指代与参数预解析", PURPLE, PURPLE_BG, [
        "「用这段文案」显式继承前序步骤 text",
        "来源标 plan_inherited 并写进确认卡",
        "确认前算好最终 input_hash（不偷换）",
    ]),
    (240, 410, 1420, 185, "VoicePlanService · 多步计划引擎（0700 目录 / 0600 文件）", ROSE, ROSE_BG, [
        "冻结每步 workflow_key / connector_version / run_id / input_hash，plan_hash 覆盖整链",
        "R3/R4 整单拒绝（绝不混入发布/支付/删除）；歧义不建计划并清理已建的临时待确认项",
        "状态机 pending → approved → executing → completed / aborted（单次消费 + 排他锁文件）",
    ]),
    (70, 670, 540, 265, "确认入口 · Kimi / 终端 / 本地 F8", BLUE, BLUE_BG, [
        "Kimi：一张多步 confirmation 卡片",
        "MCP：approve_voice_plan → execute",
        "CLI：run-plan 一句话确认一次连续跑",
        "或 plan-prepare / approve / execute",
        "本地 daemon：一次原生弹窗确认整链",
        "未确认执行返回 awaiting_confirmation",
    ]),
    (680, 670, 540, 265, "复用原单步内核 + 产物接力", TEAL, TEAL_BG, [
        "每步临执行前签发该步 R2 Grant（900s）",
        "V03→V04 自动绑定 speech_run_id 接力配音",
        "复用前校验：WAV 哈希+文案+音色一致",
        "一致就直接用同一 WAV，不重复合成 TTS",
        "每步独立 readback.verified 强校验",
    ]),
    (1290, 670, 540, 265, "失败即停与如实回执", ROSE, ROSE_BG, [
        "任一步失败或回读未通过立即停止",
        "剩余步骤自动取消待确认项（不执行）",
        "分别列出 completed / failed / skipped",
        "重放同一计划返回 ERR_PLAN_CONSUMED",
        "账本记 voice_plan_finished / aborted",
    ]),
    (70, 1010, 840, 200, "AISI 审核确认网页 review-web（免改 JSON）", TEAL, TEAL_BG, [
        "只绑 127.0.0.1 + 随机 token + Host 校验 + 请求体上限",
        "下拉框选真实席位；发言/行动/候选逐项勾选与改字",
        "双勾选闸：human_reviewed + confirm_target_db",
        "出错保留表单输入并整单回滚；草稿可存 0600 JSON",
    ]),
    (990, 1010, 840, 200, "AISI 官方领域层与正式纪要", PURPLE, PURPLE_BG, [
        "复用 commit_review_to_aisi（app.domain / repos）",
        "结论只进投票池（conclusions 不伪造）",
        "正式纪要由 domain.generate_minutes 生成并预览",
        "点「关闭本地审核服务」→ 后端停服且 CLI 自退",
    ]),
    (70, 1285, 1720, 170, "2026-12-23 真实端到端实测与边界", GOLD, GOLD_BG, [
        "本地产物接力 run-plan 实测：9.699s 完成 V03→V04，TTS 仅合成 1 次，成片直接用前步 WAV（未复用参考 33.962s）",
        "本地 F8 daemon 也支持一次原生弹窗确认整份计划（默认取消；多步拒绝绝不退化成只跑第 1 步），进同一串行队列",
        "全量测试 420 passed, 1 skipped；缓做通用自由点屏与实时音视频模型直连（重启信号见路线图 3.6）",
    ]),
]

LINES = [
    ((345, 340), (600, 410), BLUE),
    ((950, 340), (950, 410), TEAL),
    ((1555, 340), (1300, 410), PURPLE),
    ((610, 595), (340, 670), ROSE),
    ((950, 595), (950, 670), ROSE),
    ((1290, 595), (1560, 670), ROSE),
    ((610, 802), (680, 802), BLUE),
    ((1220, 802), (1290, 802), TEAL),
    ((910, 1110), (990, 1110), TEAL),
    ((490, 1210), (490, 1285), TEAL),
    ((1410, 1210), (1410, 1285), GOLD),
]

LABELS = [
    (622, 778, "确认", BLUE),
    (1232, 778, "执行", TEAL),
    (928, 1084, "提交", TEAL),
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
    draw.text((70, 38), "Workbench Action · 向 Skydive 升华关系图（M2 多步编排与审核）", fill=INK, font=font(42, True))
    draw.text((72, 100), "参数先冻结 → 一张总卡确认 → 逐步精确授权与独立回读；会议审核网页直达 AISI 官方状态机与纪要", fill=MUTED, font=font(23))
    for start, end, color in LINES:
        draw_arrow(draw, start, end, color)
    for x, y, text, color in LABELS:
        draw.text((x, y), text, fill=color, font=font(20))
    for x, y, w, h, title, accent, fill, lines in BOXES:
        draw.rounded_rectangle((x, y, x + w, y + h), radius=22, fill=fill, outline=accent, width=3)
        draw.rounded_rectangle((x, y, x + 12, y + h), radius=6, fill=accent)
        draw.text((x + 34, y + 20), title, fill=INK, font=font(26, True))
        for idx, line in enumerate(lines):
            draw.text((x + 34, y + 62 + idx * 30), line, fill=MUTED, font=font(19))
    image.save(OUT_PNG)


def render_svg() -> None:
    items = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        f'<rect width="{W}" height="{H}" fill="{BG}"/>',
        f'<text x="70" y="78" font-family="Hiragino Sans GB, sans-serif" font-size="42" font-weight="700" fill="{INK}">Workbench Action · 向 Skydive 升华关系图（M2 多步编排与审核）</text>',
        f'<text x="72" y="120" font-family="Hiragino Sans GB, sans-serif" font-size="23" fill="{MUTED}">参数先冻结 → 一张总卡确认 → 逐步精确授权与独立回读；会议审核网页直达 AISI 官方状态机与纪要</text>',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#4B5B74"/></marker></defs>',
    ]
    for (x1, y1), (x2, y2), color in LINES:
        items.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="4" marker-end="url(#arrow)"/>')
    for x, y, text, color in LABELS:
        items.append(f'<text x="{x}" y="{y}" font-family="Hiragino Sans GB, sans-serif" font-size="20" fill="{color}">{html.escape(text)}</text>')
    for x, y, w, h, title, accent, fill, lines in BOXES:
        items.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="22" fill="{fill}" stroke="{accent}" stroke-width="3"/>')
        items.append(f'<rect x="{x}" y="{y}" width="12" height="{h}" rx="6" fill="{accent}"/>')
        items.append(f'<text x="{x + 34}" y="{y + 44}" font-family="Hiragino Sans GB, sans-serif" font-size="26" font-weight="700" fill="{INK}">{html.escape(title)}</text>')
        for idx, line in enumerate(lines):
            items.append(f'<text x="{x + 34}" y="{y + 80 + idx * 30}" font-family="Hiragino Sans GB, sans-serif" font-size="19" fill="{MUTED}">{html.escape(line)}</text>')
    items.append("</svg>")
    OUT_SVG.write_text("\n".join(items) + "\n", encoding="utf-8")


if __name__ == "__main__":
    render_png()
    render_svg()
    print(f"rendered: {OUT_PNG}")
