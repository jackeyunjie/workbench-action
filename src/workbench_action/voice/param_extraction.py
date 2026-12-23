"""Deterministic extraction of workflow parameters from a voice draft.

The transcript stays an untrusted draft: extraction only produces a
normalized proposal input that is shown to the user and bound into the
confirmation hash. Anything not confidently extracted keeps the manifest
default and is reported as such.
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any, Mapping

from .workflow_router import RegisteredWorkflow

DEFAULT_STRATEGY_MESSAGE = "MA5上穿MA20买入，跌破MA10卖出，止损8%"
STRATEGY_WORKFLOW_IDS = frozenset({"H04", "H05", "H06", "H07", "H08", "H10"})
DATE_WORKFLOW_IDS = frozenset({"H07", "H09"})
TEMPLATE_WORKFLOW_IDS = frozenset({"H09"})

MA_CROSS_RE = re.compile(
    r"ma\s*(\d{1,3})\s*(?:上穿|金叉|穿越|站上)\s*ma\s*(\d{1,3})", re.IGNORECASE
)
MA_EXIT_RE = re.compile(
    r"(?:跌破|下穿|低于)\s*ma\s*(\d{1,3})|"
    r"ma\s*(\d{1,3})\s*(?:下方)?\s*(?:卖出|离场|平仓)",
    re.IGNORECASE,
)
STOP_RE = re.compile(r"止损\s*(?:设在|设为|放在|为|是)?\s*(\d+(?:\.\d+)?)\s*(?:%|％|个?百分点)?")
STOP_CN_RE = re.compile(r"止损\s*(?:设在|设为|放在|为|是)?\s*百分之([零一二两三四五六七八九十百\d.]+)")
POSITION_RE = re.compile(r"仓位\s*(?:设为|放在|控制在|为|是|用)?\s*(\d+(?:\.\d+)?)\s*(?:%|％)")
POSITION_CN_RE = re.compile(r"仓位\s*(?:设为|放在|控制在|为|是|用)?\s*百分之([零一二两三四五六七八九十百\d.]+)")

DATE_PAIR_RE = re.compile(
    r"(?P<y1>\d{4})\s*(?:年|[-/.])\s*(?P<m1>\d{1,2})\s*(?:月|[-/.])\s*(?P<d1>\d{1,2})\s*日?"
    r"\s*(?:到|至|~|～|—|–|to)\s*"
    r"(?:(?P<y2>\d{4})\s*(?:年|[-/.])\s*)?"
    r"(?P<m2>\d{1,2})\s*(?:月|[-/.])\s*(?P<d2>\d{1,2})\s*日?",
    re.IGNORECASE,
)
ISO_PAIR_RE = re.compile(
    r"(?P<y1>\d{4})-(?P<m1>\d{1,2})-(?P<d1>\d{1,2})"
    r"\s*(?:到|至|~|～|—|–|to)\s*"
    r"(?P<y2>\d{4})-(?P<m2>\d{1,2})-(?P<d2>\d{1,2})",
    re.IGNORECASE,
)
MONTH_PAIR_RE = re.compile(
    r"(?P<y1>\d{4})\s*年\s*(?P<m1>\d{1,2})\s*月"
    r"\s*(?:到|至|~|～|—|–|-|to)\s*"
    r"(?:(?P<y2>\d{4})\s*年\s*)?(?P<m2>\d{1,2})\s*月",
    re.IGNORECASE,
)

TEMPLATE_ALIASES: dict[str, tuple[str, ...]] = {
    "ma": ("ma", "ma策略", "均线", "均线金叉", "短线均线金叉", "短线均线"),
    "state_volume": (
        "state_volume", "state volume", "状态量能", "状态量能共振", "量能共振",
    ),
}
UNSUPPORTED_TEMPLATE_HINTS = ("动量", "momentum")

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip()


def _cn_number(raw: str) -> float | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    if raw == "十":
        return 10.0
    if "十" in raw:
        left, _, right = raw.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        if left and left not in _CN_DIGITS:
            return None
        if right and right not in _CN_DIGITS:
            return None
        return float(tens * 10 + ones)
    if len(raw) == 1 and raw in _CN_DIGITS:
        return float(_CN_DIGITS[raw])
    return None


def _fmt_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def _parse_default_strategy(message: str) -> dict[str, float | None]:
    text = _normalize(message)
    cross = MA_CROSS_RE.search(text)
    exit_match = MA_EXIT_RE.search(text)
    stop = STOP_RE.search(text)
    position = POSITION_RE.search(text)
    return {
        "fast_ma": float(cross.group(1)) if cross else None,
        "slow_ma": float(cross.group(2)) if cross else None,
        "exit_ma": float(
            (exit_match.group(1) or exit_match.group(2))
        ) if exit_match else None,
        "stop_pct": float(stop.group(1)) if stop else None,
        "position_pct": float(position.group(1)) if position else None,
    }


def _extract_strategy_slots(text: str) -> dict[str, tuple[float, str]]:
    found: dict[str, tuple[float, str]] = {}
    cross = MA_CROSS_RE.search(text)
    if cross:
        fast, slow = float(cross.group(1)), float(cross.group(2))
        if 1 <= fast <= 250 and 1 <= slow <= 250:
            found["fast_ma"] = (fast, cross.group(0))
            found["slow_ma"] = (slow, cross.group(0))
    exit_match = MA_EXIT_RE.search(text)
    if exit_match:
        raw_exit = exit_match.group(1) or exit_match.group(2)
        exit_ma = float(raw_exit)
        if 1 <= exit_ma <= 250:
            found["exit_ma"] = (exit_ma, exit_match.group(0))
    stop = STOP_RE.search(text)
    if stop:
        stop_pct = float(stop.group(1))
        if 0.1 <= stop_pct <= 100:
            found["stop_pct"] = (stop_pct, stop.group(0))
    else:
        stop_cn = STOP_CN_RE.search(text)
        if stop_cn:
            value = _cn_number(stop_cn.group(1))
            if value is not None and 0.1 <= value <= 100:
                found["stop_pct"] = (value, stop_cn.group(0))
    position = POSITION_RE.search(text)
    if position:
        position_pct = float(position.group(1))
        if 1 <= position_pct <= 100:
            found["position_pct"] = (position_pct, position.group(0))
    else:
        pos_cn = POSITION_CN_RE.search(text)
        if pos_cn:
            value = _cn_number(pos_cn.group(1))
            if value is not None and 1 <= value <= 100:
                found["position_pct"] = (value, pos_cn.group(0))
    return found


def _format_strategy(slots: Mapping[str, float | None]) -> str:
    message = (
        f"MA{_fmt_number(slots['fast_ma'] or 5)}上穿MA{_fmt_number(slots['slow_ma'] or 20)}买入，"
        f"跌破MA{_fmt_number(slots['exit_ma'] or 10)}卖出，"
        f"止损{_fmt_number(slots['stop_pct'] or 8)}%"
    )
    if slots.get("position_pct") is not None:
        message += f"，仓位{_fmt_number(slots['position_pct'])}%"
    return message


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        parsed = date(year, month, day)
    except ValueError:
        return None
    if not (2000 <= parsed.year <= 2100):
        return None
    return parsed


def _extract_dates(text: str) -> tuple[tuple[date, date] | None, str | None]:
    match = DATE_PAIR_RE.search(text) or ISO_PAIR_RE.search(text)
    if match:
        y1, m1, d1 = int(match.group("y1")), int(match.group("m1")), int(match.group("d1"))
        y2 = int(match.group("y2") or y1)
        m2, d2 = int(match.group("m2")), int(match.group("d2"))
        start = _safe_date(y1, m1, d1)
        end = _safe_date(y2, m2, d2)
        if start is None or end is None:
            return None, "语音中的日期无效，已沿用 manifest 默认日期区间"
        if start > end:
            return None, "语音中的开始日期晚于结束日期，已沿用 manifest 默认日期区间"
        return (start, end), None
    month_match = MONTH_PAIR_RE.search(text)
    if month_match:
        y1, m1 = int(month_match.group("y1")), int(month_match.group("m1"))
        y2 = int(month_match.group("y2") or y1)
        m2 = int(month_match.group("m2"))
        if not (1 <= m1 <= 12 and 1 <= m2 <= 12):
            return None, "语音中的月份无效，已沿用 manifest 默认日期区间"
        start = _safe_date(y1, m1, 1)
        end = _safe_date(y2, m2, calendar.monthrange(y2, m2)[1])
        if start is None or end is None or start > end:
            return None, "语音中的日期区间无效，已沿用 manifest 默认日期区间"
        return (start, end), None
    return None, None


def _extract_templates(text: str, supported: tuple[str, ...]) -> tuple[list[str] | None, list[str]]:
    lowered = text.lower()
    matched: list[str] = []
    warnings: list[str] = []
    for template_id in supported:
        for alias in TEMPLATE_ALIASES.get(template_id, (template_id,)):
            alias_l = alias.lower()
            if alias_l.isascii():
                pattern = rf"(?<![a-z0-9_]){re.escape(alias_l)}(?![a-z0-9_])"
            else:
                pattern = re.escape(alias_l)
            if re.search(pattern, lowered):
                if template_id not in matched:
                    matched.append(template_id)
                break
    if not matched:
        if any(hint in lowered for hint in UNSUPPORTED_TEMPLATE_HINTS):
            warnings.append("语音提到当前未支持的模板，已沿用 manifest 默认模板列表")
        return None, warnings
    if any(hint in lowered for hint in UNSUPPORTED_TEMPLATE_HINTS):
        warnings.append("语音提到当前未支持的模板，仅保留已支持模板")
    return matched, warnings


VIDEO_PRESET_VOICES = (
    "ryan", "aiden", "serena", "vivian", "uncle_fu", "dylan", "eric", "ono_anna", "sohee",
)
VIDEO_STYLES = (
    "natural", "warm", "excited", "deadpan", "dramatic", "whisper", "sad", "angry",
)

_DURATION_RE = re.compile(
    r"(?:时长|长度)?\s*(?:为|是|用)?\s*(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*(?:秒钟|秒)",
    re.IGNORECASE,
)
_RATIO_RULES = (
    ("9:16", re.compile(r"9\s*[:：比]\s*16|竖屏|竖版")),
    ("16:9", re.compile(r"16\s*[:：比]\s*9|横屏|横版")),
    ("1:1", re.compile(r"1\s*[:：比]\s*1|方屏|方形")),
)

_VIDEO_HEAD_RE = re.compile(
    r"^\s*(?:请|帮我|麻烦|给我|我要|我想|能不能|可以)?\s*(?:用|使用)?\s*"
    r"(?:本地|LTX|AI|人工智能)?\s*"
    r"(?:(?:生成|做|制作|创作|画)\s*(?:一)?\s*(?:段|条|个|支)?\s*[^，。,：:；;\n]{0,24}?视频|文生视频)"
    r"\s*[,，：:；;\s]*",
    re.IGNORECASE,
)

_DURATION_TAIL_RE = re.compile(
    r"[,，、\s]*(?:时长|长度)\s*(?:为|是|用)?\s*\d{1,2}\s*(?:秒钟|秒)"
    r"|[,，、]\s*\d{1,2}\s*(?:秒钟|秒)",
    re.IGNORECASE,
)
_RATIO_TAIL_RE = re.compile(
    r"[,，、\s]*(?:画幅|比例|画面比例)?\s*(?:为|是)?\s*"
    r"(?:16\s*[:：比]\s*9|16比9|9\s*[:：比]\s*16|9比16|1\s*[:：比]\s*1|1比1|横屏|横版|竖屏|竖版|方屏|方形)",
    re.IGNORECASE,
)
_QUALITY_TAIL_RE = re.compile(
    r"[,，、]\s*(?:画质|质量|模式|档位|档)?\s*(?:用|为|是)?\s*"
    r"(?:高清|快速|均衡|balanced|quick)(?:画质|档|模式)?"
    r"|\s+(?:quality\s+)?(?:balanced|quick)\b",
    re.IGNORECASE,
)

_VOICE_HINTS = (
    ("uncle_fu", re.compile(r"uncle\s*fu|大叔(?:音|音色|声音)|(?:用|换|用成)\s*大叔", re.IGNORECASE)),
    ("serena", re.compile(r"女声(?:音色|配音|朗读)|(?:用|换)\s*女声", re.IGNORECASE)),
    ("dylan", re.compile(r"男声(?:音色|配音|朗读)|(?:用|换)\s*男声", re.IGNORECASE)),
)
_STYLE_HINTS = (
    ("warm", re.compile(r"(?:温暖|温柔)(?:的)?(?:语气|风格)|(?:语气|风格|用)\s*(?:温暖|温柔)")),
    ("excited", re.compile(r"(?:兴奋|激动|热情)(?:的)?(?:语气|风格)|(?:语气|风格)\s*(?:兴奋|激动|热情)")),
    ("dramatic", re.compile(r"(?:戏剧|夸张)(?:的)?(?:语气|风格)|(?:语气|风格)\s*(?:戏剧|夸张)")),
    ("whisper", re.compile(r"耳语(?:的)?(?:语气|风格)?|悄悄(?:地)?(?:说|读|讲)|(?:语气|风格)\s*耳语")),
    ("sad", re.compile(r"(?:悲伤|难过)(?:的)?(?:语气|风格)|(?:语气|风格)\s*(?:悲伤|难过)")),
    ("angry", re.compile(r"(?:生气|愤怒)(?:的)?(?:语气|风格)|(?:语气|风格)\s*(?:生气|愤怒)")),
    ("deadpan", re.compile(r"(?:严肃|冷淡)(?:的)?(?:语气|风格)|(?:语气|风格)\s*(?:严肃|冷淡)")),
    ("natural", re.compile(r"自然(?:的)?(?:语气|风格)")),
)

_VOICE_TRAIL_RE = re.compile(
    r"[,，、]\s*(?:用|以)?\s*(?:大叔|女声|男声|女生|男生|serena|vivian|uncle[_ ]?fu|dylan|ryan|aiden)"
    r"(?:的)?(?:音色|声音)?$",
    re.IGNORECASE,
)
_STYLE_TRAIL_RE = re.compile(
    r"[,，、]\s*(?:用|以)?\s*(?:温暖|温柔|自然|兴奋|激动|热情|严肃|冷淡|戏剧|夸张|耳语|悲伤|生气|愤怒)"
    r"(?:的)?(?:语气|风格|感觉)?$",
)
_RATIO_TRAIL_SIMPLE_RE = re.compile(
    r"[,，、]\s*(?:横屏|横版|竖屏|竖版|方屏|方形|16\s*[:：比]\s*9|9\s*[:：比]\s*16|1\s*[:：比]\s*1)$",
    re.IGNORECASE,
)
_INSTRUCT_TRAIL_RE = re.compile(
    r"[,，、]\s*(?:用|以)?[^,，、]{0,20}(?:音色|语气|风格)[^,，、]*$"
)
_QUOTED_RE = re.compile(r"「([^」]{1,2000})」|“([^”]{1,2000})”|\"([^\"\n]{1,2000})\"")


def _field(label: str, value: Any, source: str, display: str | None = None) -> dict[str, Any]:
    return {
        "field": label[0],
        "label": label[1],
        "value": value,
        "display": display if display is not None else str(value),
        "source": source,
    }


def _video_ratio(text: str) -> tuple[str | None, str | None]:
    for ratio, pattern in _RATIO_RULES:
        m = pattern.search(text)
        if m:
            return ratio, m.group(0)
    return None, None


def _video_voice_style(text: str) -> tuple[str | None, str | None, str | None, str | None]:
    lowered = text.lower()
    voice = None
    voice_ev = None
    for preset in VIDEO_PRESET_VOICES:
        if preset.isascii() and re.search(rf"(?<![a-z0-9]){re.escape(preset)}(?![a-z0-9])", lowered):
            voice, voice_ev = preset, preset
            break
    if voice is None:
        for preset_id, pattern in _VOICE_HINTS:
            m = pattern.search(text)
            if m:
                voice, voice_ev = preset_id, m.group(0)
                break
    style = None
    style_ev = None
    for style_id, pattern in _STYLE_HINTS:
        m = pattern.search(text)
        if m:
            style, style_ev = style_id, m.group(0)
            break
    return voice, voice_ev, style, style_ev


def _extract_video_text(raw: str) -> str:
    quoted = _QUOTED_RE.search(raw)
    if quoted:
        candidate = next(g for g in quoted.groups() if g)
        return candidate.strip()
    parts = re.split(r"[:：]", raw, maxsplit=1)
    candidate = parts[1] if len(parts) == 2 else re.sub(
        r"^(?:请|帮我|麻烦)?\s*(?:生成配音|旁白配音|视频配音|文字转语音|配音|口播字幕成片|口播成片|口播视频|生成口播|旁白配音|配音生成|语音合成)\s*",
        "",
        raw,
        flags=re.IGNORECASE,
    )
    candidate = re.sub(r"^\s*文案\s*(?:是|为)?\s*", "", candidate)
    candidate = candidate.strip().strip("「」“”\"'").strip()
    for _ in range(3):
        before = candidate
        for pattern in (_INSTRUCT_TRAIL_RE, _VOICE_TRAIL_RE, _STYLE_TRAIL_RE, _RATIO_TRAIL_SIMPLE_RE):
            candidate = pattern.sub("", candidate).strip(" ,，、")
        if candidate == before:
            break
    return candidate


def _extract_video_params(workflow: RegisteredWorkflow, text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    workflow_input = dict(workflow.workflow_input)
    parsed: list[dict[str, Any]] = []
    warnings: list[str] = []
    wid = workflow.workflow_id

    if wid == "V01":
        return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}

    if wid == "V02":
        default_duration = int(workflow_input.get("duration_s") or 3)
        default_ratio = str(workflow_input.get("ratio") or "16:9")
        default_quality = str(workflow_input.get("quality") or "quick")
        default_prompt = str(workflow_input.get("prompt") or "").strip()

        duration = default_duration
        duration_source = "manifest_default"
        dur_match = _DURATION_RE.search(raw)
        if dur_match:
            value = _cn_number(dur_match.group(1))
            if value is not None and 2 <= int(value) <= 7 and float(value).is_integer():
                duration = int(value)
                duration_source = "voice"
            else:
                warnings.append(
                    f"语音中的时长不在 2–7 秒范围内，已沿用默认时长 {default_duration} 秒"
                )

        ratio, _ = _video_ratio(raw)
        ratio_source = "voice" if ratio is not None else "manifest_default"
        if ratio is None:
            ratio = default_ratio

        quality = default_quality
        quality_source = "manifest_default"
        qm = re.search(
            r"(?:画质|质量|模式|档)\s*(?:用|为|是)?\s*(高清|快速|均衡|balanced|quick)"
            r"|[,，、]\s*(高清|快速|均衡)(?:画质)?\s*$"
            r"|\b(quick|balanced)\b",
            raw,
            re.IGNORECASE,
        )
        if qm:
            token = (qm.group(1) or qm.group(2) or qm.group(3) or "").lower()
            if token in ("高清", "均衡", "balanced"):
                quality = "balanced"
                quality_source = "voice"
            elif token in ("快速", "quick"):
                quality = "quick"
                quality_source = "voice"

        prompt_candidate = _VIDEO_HEAD_RE.sub("", raw, count=1)
        for _ in range(3):
            before = prompt_candidate
            prompt_candidate = _DURATION_TAIL_RE.sub("", prompt_candidate)
            prompt_candidate = _RATIO_TAIL_RE.sub("", prompt_candidate)
            prompt_candidate = _QUALITY_TAIL_RE.sub("", prompt_candidate)
            prompt_candidate = prompt_candidate.strip(" \t\r\n,，、:：;；")
            if prompt_candidate == before:
                break
        bare_command = re.fullmatch(
            r"(?:请|帮我|执行|运行|跑一下|跑|用)?\s*[vV]\s*(?:0?\d{1,2}|[零〇一二两三四五六七八九十]{1,3})",
            prompt_candidate,
        )
        if len(prompt_candidate) >= 2 and not bare_command:
            prompt = prompt_candidate[:2000]
            prompt_source = "voice"
        else:
            prompt = default_prompt
            prompt_source = "manifest_default"
            warnings.append("未识别到具体画面描述，已沿用 manifest 默认提示词")

        workflow_input.update({
            "prompt": prompt,
            "duration_s": duration,
            "ratio": ratio,
            "quality": quality,
        })
        parsed.extend([
            _field(("prompt", "画面提示词"), prompt, prompt_source, prompt),
            _field(("duration_s", "时长(秒)"), duration, duration_source, f"{duration} 秒"),
            _field(("ratio", "画幅比例"), ratio, ratio_source),
            _field(("quality", "画质档位"), quality, quality_source),
        ])
        return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}

    if wid in ("V03", "V04"):
        default_text = str(workflow_input.get("text") or "").strip()
        default_voice = str(workflow_input.get("voice") or "serena")
        default_style = str(workflow_input.get("style") or "natural")

        extracted_text = _extract_video_text(raw)
        if len(extracted_text) >= 1:
            narration = extracted_text[:2000]
            text_source = "voice"
        else:
            narration = default_text
            text_source = "manifest_default"
            warnings.append("未识别到旁白文案，已沿用 manifest 默认文案")

        voice, _, style, _ = _video_voice_style(raw)
        voice_source = "voice" if voice is not None else "manifest_default"
        style_source = "voice" if style is not None else "manifest_default"
        voice = voice or default_voice
        style = style or default_style
        if "克隆" in raw:
            warnings.append("声音克隆需要本人明确授权，本工作流只使用预设音色，未启用声音克隆")

        workflow_input.update({"text": narration, "voice": voice, "style": style})
        parsed.extend([
            _field(("text", "旁白文案"), narration, text_source, narration),
            _field(("voice", "预设音色"), voice, voice_source),
            _field(("style", "朗读语气"), style, style_source),
        ])

        if wid == "V04":
            default_ratio = str(workflow_input.get("ratio") or "9:16")
            ratio, _ = _video_ratio(raw)
            ratio_source = "voice" if ratio is not None else "manifest_default"
            ratio = ratio or default_ratio
            workflow_input["ratio"] = ratio
            parsed.append(_field(("ratio", "画幅比例"), ratio, ratio_source))

        return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}

    return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}


_AUDIO_EXTS = r"(?:wav|m4a|mp3|mp4|mov|caf|flac|ogg|aiff|m4v)"


def _extract_meeting_params(workflow: RegisteredWorkflow, text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    workflow_input = dict(workflow.workflow_input)
    parsed: list[dict[str, Any]] = []
    warnings: list[str] = []
    wid = workflow.workflow_id

    if wid == "M01":
        default_query = str(workflow_input.get("query") or "")
        query, source = default_query, "manifest_default"
        m_q = re.match(
            r"^\s*(?:请|帮我|麻烦)?\s*(?:查询一下|查一下|查找一下|搜索一下|查一下|查询|查找|搜索|搜一下|搜|找一下|找找|找)\s*(.+)$",
            raw,
        )
        if m_q:
            body = m_q.group(1).strip(" 的了")
            for suf in ("相关的会议", "相关会议", "的会议记录", "的会议", "会议记录", "会议", "私董会"):
                if body.endswith(suf) and len(body) > len(suf):
                    body = body[: -len(suf)].rstrip(" 的了")
                    break
            if body and body not in ("相关", "历史", "最近"):
                query, source = body, "voice"
        status = str(workflow_input.get("status") or "")
        status_src = "manifest_default"
        if "失败" in raw:
            status, status_src = "failed", "voice"
        elif "已就绪" in raw or "转写完成的" in raw:
            status, status_src = "ready", "voice"
        workflow_input.update({"query": query, "status": status})
        parsed.append(_field(("query", "会议关键词"), query, source, query or "全部会议（无关键词）"))
        parsed.append(_field(("status", "状态过滤"), status, status_src, status or "不限状态"))
        parsed.append(_field(("limit", "最多返回条数"), workflow_input.get("limit", 10), "manifest_default"))
        return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}

    if wid == "M02":
        audio_path = str(workflow_input.get("audio_path") or "")
        source = "manifest_default"
        cand = ""
        quoted = re.search(r"[“\"「]([^”\"」]+)[”\"」]", raw)
        if quoted and ("/" in quoted.group(1) or re.search(rf"\.{_AUDIO_EXTS}$", quoted.group(1), flags=re.I)):
            cand = quoted.group(1).strip()
        if not cand:
            m_abs = re.search(rf"(?:~|/)[^\s，。；：“”\"'（）()]+\.{_AUDIO_EXTS}\b", raw, flags=re.I)
            if m_abs:
                cand = m_abs.group(0)
        expanded_from_word = False
        if not cand:
            m_dir = re.search(
                rf"(桌面(?:上)?|下载文件夹|下载目录|Downloads|Desktop)(?:里|中|的)?\s*([^，。；、\s“”\"']+\.{_AUDIO_EXTS})",
                raw, flags=re.I,
            )
            if m_dir:
                base = Path.home() / ("Desktop" if "桌面" in m_dir.group(1) else "Downloads")
                cand = str(base / m_dir.group(2))
                expanded_from_word = True
        if cand:
            audio_path = str(Path(cand).expanduser())
            source = "voice"
            if expanded_from_word:
                warnings.append(f"已按语音中的目录词展开为完整路径 {audio_path}，请核对确认卡片中的 audio_path 路径。")
        workflow_input["audio_path"] = audio_path
        parsed.append(_field(("audio_path", "音频/视频文件路径"), audio_path, source, audio_path or "（未指定，执行将拒绝）"))
        title = str(workflow_input.get("title") or "")
        m_title = re.search(r"标题(?:是|为)\s*[“\"「]?([^”\"」，。；]+)[”\"」]?", raw)
        if m_title and m_title.group(1).strip():
            title = m_title.group(1).strip()
            workflow_input["title"] = title
            parsed.append(_field(("title", "会议标题"), title, "voice"))
        else:
            parsed.append(_field(("title", "会议标题"), title, "manifest_default", title or "默认取音频文件名"))
        return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}

    if wid == "M05":
        mid = str(workflow_input.get("meeting_id") or "")
        source = "manifest_default"
        m_id = re.search(r"mtg-[0-9a-fA-F]{12}\b", raw)
        if m_id:
            mid, source = m_id.group(0).lower(), "voice"
        mc = int(workflow_input.get("max_chars") or 260)
        mc_source = "manifest_default"
        m_len = re.search(r"(\d{2,3})\s*字", raw)
        if m_len:
            mc = max(80, min(800, int(m_len.group(1))))
            mc_source = "voice"
        workflow_input.update({"meeting_id": mid, "max_chars": mc})
        parsed.append(_field(("meeting_id", "会议 ID"), mid, source, mid or "（未指定；多步可继承）"))
        parsed.append(_field(("max_chars", "口播稿字数上限"), mc, mc_source, f"{mc} 字以内"))
        return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}

    if wid in ("M03", "M04"):
        mid = str(workflow_input.get("meeting_id") or "")
        source = "manifest_default"
        m_id = re.search(r"mtg-[0-9a-fA-F]{12}\b", raw)
        if m_id:
            mid, source = m_id.group(0).lower(), "voice"
        workflow_input["meeting_id"] = mid
        parsed.append(_field(("meeting_id", "会议 ID"), mid, source, mid or "（未指定；单步需给 mtg-…，多步可继承）"))
        if wid == "M03":
            llm_url = str(workflow_input.get("llm_url") or "")
            parsed.append(_field(("llm_url", "摘要模型地址（仅本机回环）"), llm_url, "manifest_default", llm_url or "默认离线规则摘要"))
        else:
            ob = workflow_input.get("open_browser", True) is not False
            workflow_input["open_browser"] = ob
            parsed.append(_field(("open_browser", "自动打开默认浏览器"), ob, "manifest_default", "是（打开本地审核页，仍需人工勾选确认）" if ob else "否（只启动本地服务）"))
        return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}

    return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}


def extract_workflow_params(workflow: RegisteredWorkflow, text: str) -> dict[str, Any]:
    """Return effective input plus display-ready parsed parameter fields."""
    if workflow.workflow_key == "video-v1":
        return _extract_video_params(workflow, text)
    if workflow.workflow_key == "meeting-v1":
        return _extract_meeting_params(workflow, text)
    normalized = _normalize(text)
    workflow_input = dict(workflow.workflow_input)
    parsed: list[dict[str, Any]] = []
    warnings: list[str] = []

    if workflow.workflow_id in STRATEGY_WORKFLOW_IDS:
        default_message = str(workflow_input.get("message") or DEFAULT_STRATEGY_MESSAGE)
        defaults = _parse_default_strategy(default_message)
        voice_slots = _extract_strategy_slots(normalized)
        merged = dict(defaults)
        labels = {
            "fast_ma": "快线 MA",
            "slow_ma": "慢线 MA",
            "exit_ma": "离场 MA",
            "stop_pct": "止损比例(%)",
            "position_pct": "仓位上限(%)",
        }
        for slot, label in labels.items():
            if slot in voice_slots:
                value, evidence = voice_slots[slot]
                merged[slot] = value
                parsed.append({
                    "field": f"strategy.{slot}",
                    "label": label,
                    "value": value,
                    "display": _fmt_number(value),
                    "source": "voice",
                    "evidence": evidence,
                })
            elif defaults.get(slot) is not None:
                parsed.append({
                    "field": f"strategy.{slot}",
                    "label": label,
                    "value": defaults[slot],
                    "display": _fmt_number(defaults[slot]),
                    "source": "manifest_default",
                })
        if voice_slots:
            message = _format_strategy(merged)
            workflow_input["message"] = message
            missing = [labels[slot] for slot in ("fast_ma", "slow_ma", "exit_ma", "stop_pct")
                       if slot not in voice_slots]
            source = "voice+manifest_default" if missing else "voice"
            if missing:
                warnings.append("语音只识别到部分策略参数，未提到的槽位沿用默认值：" + "、".join(missing))
            parsed.insert(0, {
                "field": "strategy.message",
                "label": "规范化策略描述",
                "value": message,
                "display": message,
                "source": source,
            })
        else:
            workflow_input["message"] = default_message
            parsed.insert(0, {
                "field": "strategy.message",
                "label": "规范化策略描述",
                "value": default_message,
                "display": default_message,
                "source": "manifest_default",
            })
            warnings.append("未在语音中识别到策略参数，使用 manifest 默认示例策略")

    if workflow.workflow_id in DATE_WORKFLOW_IDS and (
        "start_date" in workflow_input or "end_date" in workflow_input
    ):
        dates, date_warning = _extract_dates(normalized)
        if date_warning:
            warnings.append(date_warning)
        if dates is not None:
            start, end = dates
            workflow_input["start_date"] = start.isoformat()
            workflow_input["end_date"] = end.isoformat()
            parsed.extend([
                {
                    "field": "start_date",
                    "label": "开始日期",
                    "value": start.isoformat(),
                    "display": start.isoformat(),
                    "source": "voice",
                },
                {
                    "field": "end_date",
                    "label": "结束日期",
                    "value": end.isoformat(),
                    "display": end.isoformat(),
                    "source": "voice",
                },
            ])
        else:
            parsed.extend([
                {
                    "field": "start_date",
                    "label": "开始日期",
                    "value": workflow_input.get("start_date"),
                    "display": workflow_input.get("start_date"),
                    "source": "manifest_default",
                },
                {
                    "field": "end_date",
                    "label": "结束日期",
                    "value": workflow_input.get("end_date"),
                    "display": workflow_input.get("end_date"),
                    "source": "manifest_default",
                },
            ])

    if workflow.workflow_id in TEMPLATE_WORKFLOW_IDS and "template_ids" in workflow_input:
        supported = tuple(workflow_input.get("template_ids") or ("ma", "state_volume"))
        templates, template_warnings = _extract_templates(normalized, supported)
        warnings.extend(template_warnings)
        if templates is not None:
            workflow_input["template_ids"] = templates
            parsed.append({
                "field": "template_ids",
                "label": "对比模板",
                "value": templates,
                "display": "、".join(templates),
                "source": "voice",
            })
        else:
            parsed.append({
                "field": "template_ids",
                "label": "对比模板",
                "value": list(workflow_input["template_ids"]),
                "display": "、".join(str(x) for x in workflow_input["template_ids"]),
                "source": "manifest_default",
            })

    return {"input": workflow_input, "parsed_params": parsed, "warnings": warnings}
