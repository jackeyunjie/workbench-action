"""Pure, deterministic spoken-script builder for meeting excerpts (no LLM, no clock).

Turns transcribed segments into a natural spoken narration script (opening topic
+ key conclusion(s) + risk warning + concrete action(s)/due hint), suitable for
TTS voiceover and subtitle video. Being a pure function of (segments, speaker_names,
max_chars), its output can be pre-computed ("preview-bound") before user confirmation.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping, Sequence

from .summary import build_deterministic_summary

_GREETING_ONLY_RE = re.compile(r"^(?:大家好|各位好|哈喽|嗨)[，,、\s]*(?:我是[^，。]{1,12})?[。！!]?$")


def _tidy_sentence(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    s = s.replace("，，", "，").replace("：，", "：").replace("：:", "：")
    s = s.strip(" ，,：:；;")
    if not s:
        return ""
    if s[-1] not in "。！？!?":
        s += "。"
    return s


def _shorten_at_clause(s: str, max_len: int) -> str:
    if len(s) <= max_len:
        return s
    cut = s.rfind("，", 0, max_len)
    if cut >= 8:
        return s[:cut] + "。"
    cut2 = s.rfind("、", 0, max_len)
    if cut2 >= 8:
        return s[:cut2] + "。"
    return s[: max(1, max_len - 1)] + "。"


def _clean_topic(texts: list[str]) -> str:
    for t in texts:
        m = re.search(r"议题(?:是|为|围绕)[:：]?([^，。；\n]{2,40})", t)
        if m:
            topic = m.group(1).strip(" 的了")
            if topic:
                return topic
    for t in texts:
        if _GREETING_ONLY_RE.match(t.strip()):
            continue
        first_clause = re.split(r"[，,。；]", t)[0].strip()
        first_clause = re.sub(r"^(?:今天|我们)?(?:聊一下|讨论一下|看一下)", "", first_clause).strip()
        if len(first_clause) >= 2:
            return first_clause[:24]
    return ""


def _clean_conclusion(t: str) -> str:
    s = t.strip()
    s = re.sub(r"^(?:所以)?结论(?:先)?(?:定为|是|就是)?[，,：:]?\s*", "", s)
    s = re.sub(r"[，,]\s*(?:大家对|各位对)[^。]*$", "", s)
    s = re.sub(r"[，,]?\s*(?:有没有共识|有没有问题|同不同意|觉得怎么样).*$", "", s)
    return _tidy_sentence(s)


def _clean_risk(t: str) -> str:
    s = t.strip()
    s = re.sub(r"^我是[^，。]{1,12}[，,]\s*", "", s)
    s = re.sub(r"^(?:我)?(?:拍砖的)?风险(?:是|在于)?[，,：:]?\s*", "", s)
    s = re.sub(r"^(?:主要)?风险(?:是|在于)?[，,：:]?\s*", "", s)
    return _tidy_sentence(s)


def _clean_action(t: str) -> str:
    s = t.strip()
    s = re.sub(r"^(?:我是[^，。]{1,12}[，,]\s*)", "", s)
    s = re.sub(r"^下一步(?:我们)?(?:要|需要)?\s*", "", s)
    s = re.sub(r"^接下来(?:我们)?(?:要|需要)?\s*", "", s)
    return _tidy_sentence(s)


def build_speech_script(
    segments: Sequence[Any],
    speaker_names: Mapping[str, str] | None = None,
    max_chars: int = 260,
) -> dict[str, Any]:
    try:
        budget = int(max_chars)
    except (TypeError, ValueError):
        budget = 260
    budget = max(80, min(1200, budget))

    rows = [
        {"idx": int(r["idx"] if isinstance(r, Mapping) else getattr(r, "idx")),
         "text": str(r["text"] if isinstance(r, Mapping) else getattr(r, "text") or "").strip()}
        for r in segments
    ]
    det = build_deterministic_summary(segments, speaker_names)
    items = det["items"]

    texts = [r["text"] for r in rows if r["text"]]
    topic = _clean_topic(texts)
    opening = f"今天重点聊{topic}这件事。" if topic else "这场会梳理了几个重点结论和接下来的安排。"

    raw_conclusions = [
        it["text"] for it in items if it["kind"] == "conclusion"
        and not re.search(r"(?:不急着|不急|先不|暂不|不要|别).{0,4}拍板", it["text"])
        and "议题是" not in it["text"] and "议题为" not in it["text"]
    ]
    conclusions: list[str] = []
    seen_c: set[str] = set()
    for t in raw_conclusions:
        c = _clean_conclusion(t)
        if c and c not in seen_c:
            seen_c.add(c)
            conclusions.append(c)
    risks = [_clean_risk(it["text"]) for it in items if it["kind"] == "risk"]
    risks = [r for r in risks if r]
    actions = [_clean_action(it["text"]) for it in items if it["kind"] == "action"]
    actions = [a for a in actions if a]

    entries: list[tuple[int, int, str]] = []  # (order_idx, drop_priority, sentence)
    order_idx = 0
    entries.append((order_idx, 0, opening))
    order_idx += 1
    for i, c in enumerate(conclusions[:2]):
        entries.append((order_idx, 1 if i == 0 else 4, f"结论很明确：{c}"))
        order_idx += 1
    for i, r in enumerate(risks[:1]):
        entries.append((order_idx, 3, f"这里有个风险得注意：{r}"))
        order_idx += 1
    for i, a in enumerate(actions[:2]):
        entries.append((order_idx, 2 if i == 0 else 5, f"接下来要落地的是：{a}"))
        order_idx += 1

    def render(active: list[tuple[int, int, str]]) -> str:
        ordered = sorted(active, key=lambda x: x[0])
        return "\n".join(x[2] for x in ordered)

    active = list(entries)
    # Drop lowest-priority optional parts first (never opening priority 0) to fit budget.
    while len(render(active)) > budget:
        candidates = [e for e in active if e[1] > 0]
        if not candidates:
            break
        drop_e = max(candidates, key=lambda e: (e[1], e[0]))
        active.remove(drop_e)

    # Gentle clause-level shortening of non-opening sentences if still over budget.
    active = sorted(active, key=lambda x: x[0])
    while len("\n".join(e[2] for e in active)) > budget:
        longest_i = max(range(len(active)), key=lambda i: len(active[i][2]))
        if longest_i == 0 and len(active) > 1:
            order = sorted(range(len(active)), key=lambda i: -len(active[i][2]))
            longest_i = next(i for i in order if len(active[i][2]) > 16) if any(len(active[i][2]) > 16 for i in range(len(active))) else 0
        sent = active[longest_i][2]
        if len(sent) <= 14:
            break
        new_sent = _shorten_at_clause(sent, max(14, len(sent) - 6))
        if new_sent == sent:
            new_sent = sent[: max(12, len(sent) - 5)].rstrip("，,、") + "。"
        active[longest_i] = (active[longest_i][0], active[longest_i][1], new_sent)
        # Merge shortenings so natural order is preserved

    script = "\n".join(e[2] for e in sorted(active, key=lambda x: x[0]))
    if len(script) > budget:
        script = script[: max(1, budget - 1)].rstrip("，,、") + "。"

    sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    return {
        "script_text": script,
        "char_count": len(script),
        "max_chars": budget,
        "text_sha256": sha,
        "script_sha256": sha,
        "model_label": "deterministic-speech-script-v1",
        "source": "deterministic",
        "cloud_llm_used": False,
    }
