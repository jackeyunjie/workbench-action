"""Deterministic transcript post-processing pipeline (Wispr Flow / Superwhisper style).

Best-practice capabilities, all rule-based and hallucination-free:
1. Voice self-discard ("重来 / 算了 / 当我没说 / start over") -> discard draft.
2. Mid-sentence self-correction backtracking ("文案是今天，不对，文案是明天")
   drops the clause immediately before the explicit correction marker. Real business
   instructions like "把止损改成 5%" are NEVER treated as corrections.
3. Filler removal ("嗯 / 呃 / 就是说" and comma-wrapped "那个") while preserving
   semantic "那个" (e.g. "打开那个文件夹").
4. Hotword-driven English case canonicalization (e.g. github -> GitHub using the
   user's own hotwords.txt) via a single boundary-checked regex pass (no cascades).
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

_DISCARD_FULL_RE = re.compile(
    r"^(?:重来|重来一遍|重新来|重新来一遍|重新说|重新说一遍|算了|算了算了|当我没说|当没说过|"
    r"上面那句不算|刚才那句不算|那句不算|撤掉刚才那句|start over)$",
    re.IGNORECASE,
)
_RESTART_PREFIX_RE = re.compile(r"^(?:重来一遍|重来|重新说一遍|重新说|重新来)[，,：:\s]+(.+)$")
_CORR_MARKER_RE = re.compile(
    r"^(?:不对|不对吧|错了|说错了|我说错了|口误|scratch that)$", re.IGNORECASE
)
_CODE_HINT_RE = re.compile(
    r"(?:snake[_ ]case|camel[_ ]case|kebab[_ ]case|github|api\b|python|sql\b|变量名|函数名|代码|下划线)",
    re.IGNORECASE,
)


def default_hotwords_path() -> Path:
    return Path.home() / ".config" / "workbench-voice" / "hotwords.txt"


def _load_case_terms(hotwords_path: Path | str | None) -> dict[str, str]:
    p = Path(hotwords_path).expanduser() if hotwords_path else default_hotwords_path()
    mapping: dict[str, str] = {}
    if not p.is_file():
        return {"github": "GitHub", "api": "API"}  # minimal safe fallback when hotwords absent
    try:
        lines = p.read_text("utf-8").splitlines()
    except OSError:
        return {}
    for line in lines:
        term = line.strip()
        if not (2 <= len(term) <= 40):
            continue
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.+\-]*", term):
            continue
        if not any(c.isupper() for c in term):
            continue
        key = term.lower()
        if key not in mapping:
            mapping[key] = term
    return mapping


def _canonicalize_case(text: str, mapping: dict[str, str]) -> tuple[str, int]:
    if not mapping:
        return text, 0
    terms = sorted(mapping.keys(), key=lambda k: (-len(k), k))
    pattern = re.compile(
        r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(t) for t in terms) + r")(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    count = 0

    def repl(m):
        nonlocal count
        target = mapping.get(m.group(0).lower(), m.group(0))
        if target != m.group(0):
            count += 1
        return target

    return pattern.sub(repl, text), count


def clean_transcript(
    text: str,
    *,
    hotwords_path: Path | str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    raw = str(text or "")
    raw_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    s = raw.strip()
    actions: list[dict[str, Any]] = []

    env_mode = os.environ.get("WORKBENCH_VOICE_CLEANUP", "").strip().lower()
    req_mode = (mode or env_mode or "auto").lower()
    if req_mode in ("0", "off", "false"):
        req_mode = "raw"
    if req_mode not in ("auto", "default", "code", "raw"):
        req_mode = "auto"
    eff_mode = "raw" if req_mode == "raw" else ("code" if (req_mode == "code" or (req_mode == "auto" and _CODE_HINT_RE.search(s))) else "default")

    def result_discard(reason: str) -> dict[str, Any]:
        return {
            "text": "",
            "discarded": True,
            "changed": True,
            "raw_sha256": raw_sha,
            "text_sha256": hashlib.sha256(b"").hexdigest(),
            "mode": eff_mode,
            "actions": actions + [{"type": "discard", "reason": reason}],
        }

    # 1. Full-utterance self-discard
    if _DISCARD_FULL_RE.fullmatch(s.strip(" ，,。!！")):
        return result_discard("explicit_discard_phrase")

    # 2. Leading restart prefix ("重来，...")
    m_pre = _RESTART_PREFIX_RE.match(s)
    if m_pre:
        s = m_pre.group(1).strip()
        actions.append({"type": "restart_prefix_trim"})

    # 3. Mid-sentence correction backtrack on comma-separated clauses (all modes)
    sep = "，" if re.search(r"[\u4e00-\u9fff]", s) else ", "
    parts = [p.strip() for p in re.split(r"[，,]", s)]
    out_parts: list[str] = []
    removed = 0
    trailing_marker = False
    for p in parts:
        key = p.strip(" ，,。.!！").lower()
        if _CORR_MARKER_RE.fullmatch(key):
            if out_parts:
                out_parts.pop()
                removed += 1
            trailing_marker = True
            continue
        if p:
            out_parts.append(p)
            trailing_marker = False
    if removed > 0:
        actions.append({"type": "backtrack_correction", "removed_clauses": removed})
        if not out_parts or trailing_marker:
            return result_discard("correction_without_replacement")
        s = sep.join(out_parts)

    # 4. Filler removal (skipped in raw mode)
    if eff_mode != "raw":
        before = s
        s = re.sub(r"(?:^|[\s，,、])(?:嗯+|呃+|额+)(?=[\s，,、]|$)", "，", s)
        s = re.sub(r"[，,]\s*那个(?=[，,])", "", s)
        s = re.sub(r"(?:^|[，,])\s*就是说\s*[，,]?", "，", s)
        s = re.sub(r"[，,]{2,}", "，", s).strip(" ，,")
        if s != before:
            actions.append({"type": "filler_removal"})

    # 5. Code formatting & hotword-driven case canonicalization
    if eff_mode != "raw":
        before_c = s
        if eff_mode == "code":
            s = re.sub(r"\bsnake\s+case\b", "snake_case", s, flags=re.IGNORECASE)
            s = re.sub(r"\bcamel\s+case\b", "camelCase", s, flags=re.IGNORECASE)
            s = re.sub(r"\bkebab\s+case\b", "kebab-case", s, flags=re.IGNORECASE)
        mapping = _load_case_terms(hotwords_path)
        s, case_cnt = _canonicalize_case(s, mapping)
        if s != before_c:
            actions.append({"type": "term_format_and_case", "case_fixes": case_cnt})

    text_sha = hashlib.sha256(s.encode("utf-8")).hexdigest()
    return {
        "text": s,
        "discarded": False,
        "changed": (s != raw.strip()),
        "raw_sha256": raw_sha,
        "text_sha256": text_sha,
        "mode": eff_mode,
        "actions": actions,
    }
