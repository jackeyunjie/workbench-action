#!/usr/bin/env python3
"""Sync Workbench Voice hotwords into Hex's local Vocabulary."""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_HOTWORDS = Path.home() / ".config" / "workbench-voice" / "hotwords.txt"


def find_hex() -> str | None:
    candidates = [
        os.environ.get("WORKBENCH_VOICE_HEX_BIN", ""),
        shutil.which("hex") or "",
        "/Applications/Hex.app/Contents/MacOS/hex",
        str(Path.home() / "Applications" / "Hex.app" / "Contents" / "MacOS" / "hex"),
        str(Path.home() / ".local" / "bin" / "hex"),
        "/opt/homebrew/bin/hex",
        "/usr/local/bin/hex",
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def list_terms(hex_bin: str) -> set[str]:
    proc = subprocess.run(
        [hex_bin, "vocabulary", "list"],
        capture_output=True, text=True, timeout=20, check=False,
    )
    if proc.returncode != 0:
        return set()
    terms: set[str] = set()
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            terms.add(line.lower())
    return terms


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sync Workbench Voice hotwords to Hex vocabulary")
    ap.add_argument("--hotwords", default=str(DEFAULT_HOTWORDS))
    ap.add_argument("--hex-bin", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    hotwords_path = Path(args.hotwords).expanduser()
    if not hotwords_path.is_file():
        print(f"error: hotwords file not found: {hotwords_path}", file=sys.stderr)
        return 2
    terms = []
    seen = set()
    for raw in hotwords_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        word = raw.strip()
        if not word or word.startswith("#") or len(word) > 40:
            continue
        if word.lower() not in seen:
            seen.add(word.lower())
            terms.append(word)
    terms = terms[:200]

    hex_bin = args.hex_bin or find_hex()
    if not hex_bin:
        if not args.quiet:
            print("hex_missing: skipped vocabulary sync")
        return 0
    existing = list_terms(hex_bin)
    missing = [term for term in terms if term.lower() not in existing]
    if args.dry_run:
        print(f"would_add={len(missing)} existing={len(existing)} total={len(terms)}")
        return 0
    added = 0
    failed = 0
    for term in missing:
        proc = subprocess.run(
            [hex_bin, "vocabulary", "add", term],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if proc.returncode == 0:
            added += 1
        else:
            failed += 1
    if not args.quiet:
        print(f"hex_vocabulary: added={added} failed={failed} total={len(terms)}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
