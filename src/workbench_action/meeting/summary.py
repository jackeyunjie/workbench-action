"""Cited meeting summary builders: deterministic rules and user-selected LLM.

Every item must cite real segment indices. Invalid citation references are
dropped and counted (`rejected_citations`); items left with zero valid citations
are removed. Non-loopback LLM endpoints are explicitly flagged `cloud_llm_used`.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

import httpx

ITEM_KINDS = ("conclusion", "action", "risk", "topic")

_DUE_RE = re.compile(
    r"下周[一二三四五六日天]?|本周[一二三四五六日天]?|下个月?[一二三四五六日天]?|"
    r"\d{1,2}月\d{1,2}日?|月底前|月底|明天|后天|\d+天内|\d{4}-\d{2}-\d{2}"
)

_KIND_KEYWORDS = {
    "action": ("负责", "跟进", "落地", "行动项", "下一步", "待办", "需在", "完成", "交付", "截止", "下周", "本周内", "明天", "月底", "执行"),
    "risk": ("风险", "担心", "隐患", "拍砖", "不成立", "证伪", "矛盾", "踩坑"),
    "conclusion": ("结论", "决定", "共识", "拍板", "定为", "就选", "通过", "投票结果"),
}


def _seg_dict(s: Any) -> dict[str, Any]:
    if hasattr(s, "to_dict"):
        return s.to_dict()
    return dict(s)


def _speaker_name(label: str, speaker_names: Mapping[str, str] | None) -> str:
    if speaker_names and speaker_names.get(label):
        return str(speaker_names[label])
    return f"说话人 {label}"


def extract_due_hint(text: str) -> str:
    m = _DUE_RE.search(text or "")
    return m.group(0) if m else ""


def _validate_citation_items(
    items: Sequence[Mapping[str, Any]],
    valid_indices: set[int],
    source: str,
) -> tuple[list[dict[str, Any]], int]:
    valid_items: list[dict[str, Any]] = []
    rejected = 0
    for item in items or []:
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind") or "topic").strip()
        if kind == "decision":
            kind = "conclusion"
        if kind not in ITEM_KINDS:
            kind = "topic"
        text = str(item.get("text") or "").strip()[:2000]
        if not text:
            continue
        raw_indices = item.get("segment_indices")
        if not isinstance(raw_indices, list):
            rejected += 1
            continue
        ints = [i for i in raw_indices if isinstance(i, int) and not isinstance(i, bool)]
        good: list[int] = []
        bad = 0
        for i in ints:
            if i in valid_indices:
                if i not in good:
                    good.append(i)
            else:
                bad += 1
        rejected += bad
        if not good:
            continue
        due_hint = str(item.get("due_hint") or extract_due_hint(text) or "").strip()[:80]
        owner = item.get("owner_seat_id")
        if not isinstance(owner, int) or isinstance(owner, bool):
            owner = None
        valid_items.append({
            "kind": kind,
            "text": text,
            "owner_seat_id": owner,
            "due_hint": due_hint,
            "segment_indices": good,
            "source": source,
        })
    return valid_items, rejected


def build_deterministic_summary(
    segments: Sequence[Any],
    speaker_names: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    rows = [_seg_dict(s) for s in segments]
    stats: dict[str, list[int]] = {}
    order: list[str] = []
    for r in rows:
        label = str(r["speaker_label"])
        if label not in stats:
            stats[label] = [0, 0]
            order.append(label)
        stats[label][0] += 1
        stats[label][1] += len(str(r["text"]))

    lines = [f"发言概览：共 {len(rows)} 段发言，涉及 {len(order)} 位说话人。"]
    for label in order:
        turns, chars = stats[label]
        lines.append(f"- {_speaker_name(label, speaker_names)}：{turns} 段（约 {chars} 字）")

    items: list[dict[str, Any]] = []
    for kind, keywords in _KIND_KEYWORDS.items():
        candidates: list[tuple[int, int, dict[str, Any]]] = []
        for r in rows:
            text = str(r["text"]).strip()
            if len(text) < 6:
                continue
            score = sum(1 for kw in keywords if kw in text)
            if score <= 0:
                continue
            due_hint = extract_due_hint(text)
            cand = {
                "kind": kind,
                "text": text[:2000],
                "owner_seat_id": None,
                "due_hint": due_hint,
                "segment_indices": [int(r["idx"])],
                "source": "deterministic",
            }
            candidates.append((score, int(r["idx"]), cand))
        candidates.sort(key=lambda t: (-t[0], t[1]))
        for _, _, cand in candidates[:10]:
            items.append(cand)

    items.sort(key=lambda c: (c["segment_indices"][0], c["kind"]))
    counts = {k: sum(1 for it in items if it["kind"] == k) for k in ("action", "risk", "conclusion")}
    lines.append(
        f"候选提取（按规则匹配，均附引用分段）：行动项 {counts['action']} 条、"
        f"风险点 {counts['risk']} 条、结论 {counts['conclusion']} 条。"
    )
    return {
        "summary_text": "\n".join(lines),
        "items": items,
        "model_label": "deterministic-citation-rules-v1",
        "source": "deterministic",
        "cloud_llm_used": False,
        "rejected_citations": 0,
    }


def _is_loopback_url(base_url: str) -> bool:
    return urlparse(base_url).hostname in {"127.0.0.1", "localhost", "::1"}


def _chat_url(base_url: str) -> str:
    b = base_url.rstrip("/")
    if b.endswith("/chat/completions"):
        return b
    if b.endswith("/v1"):
        return b + "/chat/completions"
    return b + "/v1/chat/completions"


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text or "", flags=re.IGNORECASE)
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    candidate = fenced.group(1) if fenced else cleaned
    candidate = candidate.strip()
    try:
        obj = json.loads(candidate)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start >= 0 and end > start:
        obj = json.loads(candidate[start:end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError("LLM response did not contain a JSON object")


def build_llm_summary(
    segments: Sequence[Any],
    *,
    base_url: str,
    model: str,
    api_key: str | None = None,
    timeout_s: float = 120.0,
    speaker_names: Mapping[str, str] | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    if not base_url or not model:
        raise ValueError("base_url and model are required for LLM summary")
    rows = [_seg_dict(s) for s in segments]
    valid_indices = {int(r["idx"]) for r in rows}
    cloud = not _is_loopback_url(base_url)

    seg_lines = []
    for r in rows:
        name = _speaker_name(str(r["speaker_label"]), speaker_names)
        seg_lines.append(f"[#{int(r['idx'])}] ({name}, {float(r['start_s']):.2f}-{float(r['end_s']):.2f}s) {r['text']}")
    user_content = "\n".join(seg_lines)[:80_000]
    if sum(len(x) for x in seg_lines) > 80_000:
        user_content += "\n（注：超长部分已截断，请在结果中注明。）"

    system_prompt = (
        "你是私董会会议整理助手。只根据给定转写分段输出 JSON 对象，不要输出其他文字。"
        'JSON 结构：{"summary": "200字内客观摘要", "items": [{"kind": "conclusion|action|risk|topic", '
        '"text": "候选条目内容", "segment_indices": [整数分段编号], "due_hint": "原文期限说法或空字符串"}]}。'
        "纪律：每条 item 必须给出真实存在的分段编号（如 0、1、2）；没有原文依据的结论或行动项不要写；"
        "不得编造人名、日期或数字。"
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.2,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    client = http_client or httpx.Client(timeout=timeout_s)
    own_client = http_client is None
    try:
        resp = client.post(_chat_url(base_url), json=payload, headers=headers, timeout=timeout_s)
    except httpx.HTTPError as exc:
        raise MeetingSummaryError("ERR_LLM_UNREACHABLE", type(exc).__name__) from exc
    finally:
        if own_client:
            client.close()
    if resp.status_code != 200:
        raise MeetingSummaryError("ERR_LLM_HTTP", f"HTTP {resp.status_code}")
    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        obj = _extract_json_object(str(content or ""))
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise MeetingSummaryError("ERR_LLM_BAD_RESPONSE", str(exc)) from exc

    raw_items = obj.get("items") if isinstance(obj.get("items"), list) else []
    clean_items, rejected = _validate_citation_items(raw_items, valid_indices, "llm")
    summary_text = str(obj.get("summary") or "").strip()[:4000]
    if not summary_text:
        summary_text = build_deterministic_summary(rows, speaker_names)["summary_text"]
    return {
        "summary_text": summary_text,
        "items": clean_items,
        "model_label": model,
        "source": "llm",
        "cloud_llm_used": cloud,
        "rejected_citations": rejected,
    }


class MeetingSummaryError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
