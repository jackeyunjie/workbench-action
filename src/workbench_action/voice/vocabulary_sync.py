"""Domain vocabulary packs and homophone replacement sync for Workbench Voice.

Merges user existing hotwords first (preserving priority and comments), then
registered workflow manifest titles/aliases, then selected domain packs, capped
at 200 entries to match VoiceCompanion.swift VoiceVocabulary.maxEntries and
scripts/sync-hex-vocabulary.py. Writes files atomically with .bak backups and
optionally invokes the real Hex vocabulary sync script. Never touches Swift
binaries; replacements.txt is re-read by the companion on every transcription.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .workflow_router import default_manifest_paths

MAX_HOTWORDS = 200

DEFAULT_DOMAIN_PACKS: dict[str, tuple[str, ...]] = {
    "vibe-coding": (
        "GitHub", "GitLab", "Kimi Code", "Cursor", "Trae", "Qoder", "DeepSeek",
        "Claude", "Codex", "OpenAI", "API", "SDK", "CLI", "MCP", "PRs",
        "pull request", "merge request", "commit", "push", "rebase", "worktree",
        "TypeScript", "JavaScript", "Python", "Rust", "FastAPI", "Next.js",
        "React", "Tailwind", "Docker", "SQLite", "DuckDB", "Redis", "Pytest",
        "npm", "pnpm",
    ),
    "video-gen": (
        "LTX", "LTX-2.5", "Seedance", "Wan", "Veo", "Kling", "Runway", "Sora",
        "Hailuo", "MiniMax", "Phosphene", "ComfyUI", "Voxt", "Hex", "Whisper",
        "Qwen", "Qwen3-ASR", "Qwen3-TTS", "TTS", "ASR", "MLX", "SGLang",
        "AniShort", "剪映", "即梦", "可灵", "海螺", "文生视频", "图生视频",
        "口播视频", "分镜", "首帧", "尾帧", "运镜", "提示词",
    ),
    "quant": (
        "Hermass", "StrategyQuant", "SQX", "策略模板库", "确定性编译",
        "红线校验", "条件命中预览", "轻量回测", "独立证据回放", "模板对比报告",
    ),
}

DEFAULT_HOTWORDS_PATH = Path.home() / ".config" / "workbench-voice" / "hotwords.txt"
DEFAULT_REPLACEMENTS_PATH = Path.home() / ".config" / "workbench-voice" / "replacements.txt"
DEFAULT_HEX_SYNC_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "sync-hex-vocabulary.py"

_HEX_ADDED_RE = re.compile(r"added=(\d+)")


def _clean_word(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    word = value.strip()
    if not (2 <= len(word) <= 40):
        return None
    if word.startswith("#") or any(ord(ch) < 32 for ch in word):
        return None
    return word


def _read_hotword_lines(path: Path) -> tuple[list[str], list[str]]:
    if not path.is_file():
        return [], []
    comments: list[str] = []
    words: list[str] = []
    for raw in path.read_text("utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            comments.append(line)
            continue
        cleaned = _clean_word(line)
        if cleaned:
            words.append(cleaned)
    return comments, words


def _manifest_items(manifest_paths: Sequence[Path | str] | None) -> tuple[list[str], list[str]]:
    paths = [Path(p) for p in manifest_paths] if manifest_paths is not None else default_manifest_paths()
    titles: list[str] = []
    aliases: list[str] = []
    for path in paths:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        for item in raw.get("workflows", []):
            if not isinstance(item, dict):
                continue
            title_clean = _clean_word(item.get("title"))
            if title_clean:
                titles.append(title_clean)
            raw_aliases = item.get("aliases") or []
            if isinstance(raw_aliases, str):
                raw_aliases = [raw_aliases]
            if isinstance(raw_aliases, list):
                for cand in raw_aliases:
                    cleaned = _clean_word(cand)
                    if cleaned:
                        aliases.append(cleaned)
    return titles, aliases


def build_domain_vocabulary(
    *,
    packs: Sequence[str] = ("vibe-coding", "video-gen"),
    manifest_paths: Sequence[Path | str] | None = None,
    existing_hotwords_path: Path | str | None = None,
    max_terms: int = MAX_HOTWORDS,
) -> dict[str, Any]:
    cap = max(1, min(MAX_HOTWORDS, int(max_terms)))
    existing_path = Path(existing_hotwords_path).expanduser() if existing_hotwords_path else None
    comments, existing_words = _read_hotword_lines(existing_path) if existing_path else ([], [])

    for pack in packs:
        if pack not in DEFAULT_DOMAIN_PACKS:
            raise ValueError(f"unknown vocabulary pack: {pack}")
    titles, aliases = _manifest_items(manifest_paths)

    ordered_candidates: list[str] = list(existing_words)
    for pack in packs:
        ordered_candidates.extend(DEFAULT_DOMAIN_PACKS[pack])
    ordered_candidates.extend(titles)
    ordered_candidates.extend(aliases)

    seen: set[str] = set()
    unique: list[str] = []
    for cand in ordered_candidates:
        key = cand.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(cand)

    truncated = len(unique) > cap
    terms = unique[:cap]
    existing_lower = {w.lower() for w in existing_words}
    added = [t for t in terms if t.lower() not in existing_lower]
    kept = [w for w in existing_words if w.lower() in {t.lower() for t in terms}]
    return {
        "terms": terms,
        "comments": comments,
        "added": added,
        "existing_kept": kept,
        "total": len(terms),
        "would_add_count": len(added),
        "truncated": truncated,
        "max_terms": cap,
    }


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _parse_replacement_entry(entry: Any) -> tuple[str, str] | None:
    if isinstance(entry, str):
        text = entry.strip()
        if not text or text.startswith("#") or "\n" in text or "\r" in text:
            return None
        if "=>" in text:
            left, _, right = text.partition("=>")
        elif "\t" in text:
            left, _, right = text.partition("\t")
        elif "=" in text:
            left, _, right = text.partition("=")
        else:
            return None
    elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
        left, right = str(entry[0]), str(entry[1])
    else:
        return None
    wrong, right_s = left.strip(), right.strip()
    if not wrong or not right_s:
        return None
    if len(wrong) > 40 or len(right_s) > 80:
        return None
    if any(ch in wrong or ch in right_s for ch in ("\n", "\r", "\t")) or "=>" in wrong:
        return None
    return wrong, right_s


def _read_existing_replacements(path: Path) -> tuple[list[str], set[str]]:
    if not path.is_file():
        return [], set()
    kept_lines: list[str] = []
    wrongs: set[str] = set()
    for raw in path.read_text("utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line:
            continue
        kept_lines.append(line)
        if line.startswith("#"):
            continue
        parsed = _parse_replacement_entry(line)
        if parsed:
            wrongs.add(parsed[0])
    return kept_lines, wrongs


def sync_vocabulary(
    *,
    packs: Sequence[str] = ("vibe-coding", "video-gen"),
    hotwords_path: Path | str | None = None,
    replacements_path: Path | str | None = None,
    add_replacements: Iterable[Any] = (),
    manifest_paths: Sequence[Path | str] | None = None,
    max_terms: int = MAX_HOTWORDS,
    install_hex: bool = True,
    hex_bin: str | None = None,
    hex_script: Path | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    hot_path = Path(hotwords_path).expanduser() if hotwords_path else DEFAULT_HOTWORDS_PATH
    rep_path = Path(replacements_path).expanduser() if replacements_path else DEFAULT_REPLACEMENTS_PATH

    vocab = build_domain_vocabulary(
        packs=packs,
        manifest_paths=manifest_paths,
        existing_hotwords_path=hot_path,
        max_terms=max_terms,
    )
    old_rep_lines, existing_wrongs = _read_existing_replacements(rep_path)
    planned_rep: list[str] = []
    seen_new_wrong: set[str] = set()
    for item in add_replacements:
        parsed = _parse_replacement_entry(item)
        if parsed is None:
            continue
        wrong, right_s = parsed
        if wrong in existing_wrongs or wrong in seen_new_wrong:
            continue
        seen_new_wrong.add(wrong)
        planned_rep.append(f"{wrong} => {right_s}")

    summary = {
        "terms": vocab["terms"],
        "total": vocab["total"],
        "added": vocab["added"],
        "would_add_count": vocab["would_add_count"],
        "truncated": vocab["truncated"],
        "replacements_added": planned_rep,
    }
    if dry_run:
        return {**summary, "dry_run": True, "hex_returncode": None, "hex_added": 0}

    if hot_path.is_file():
        shutil.copyfile(hot_path, hot_path.with_name(hot_path.name + ".bak"))
        os.chmod(hot_path.with_name(hot_path.name + ".bak"), 0o600)
    comments_block = ("\n".join(vocab["comments"]) + "\n") if vocab["comments"] else ""
    hot_content = comments_block + ("\n".join(vocab["terms"]) + "\n")
    _atomic_write_text(hot_path, hot_content)

    if planned_rep:
        if rep_path.is_file():
            shutil.copyfile(rep_path, rep_path.with_name(rep_path.name + ".bak"))
            os.chmod(rep_path.with_name(rep_path.name + ".bak"), 0o600)
        base_lines = list(old_rep_lines)
        rep_content = "\n".join(base_lines + planned_rep) + "\n"
        _atomic_write_text(rep_path, rep_content)

    hex_returncode: int | None = None
    hex_added = 0
    if install_hex:
        script = Path(hex_script) if hex_script else DEFAULT_HEX_SYNC_SCRIPT
        cmd = [sys.executable, str(script), "--hotwords", str(hot_path)]
        if hex_bin:
            cmd += ["--hex-bin", hex_bin]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
            hex_returncode = proc.returncode
            m = _HEX_ADDED_RE.search(proc.stdout or "")
            if m:
                hex_added = int(m.group(1))
        except (OSError, subprocess.SubprocessError):
            hex_returncode = 1

    return {
        **summary,
        "dry_run": False,
        "hotwords_path": str(hot_path),
        "replacements_path": str(rep_path) if planned_rep else None,
        "hex_returncode": hex_returncode,
        "hex_added": hex_added,
    }
