#!/usr/bin/env python3
"""Build domain hotword packs and sync them to Workbench Voice and Hex.

Examples:
  python scripts/sync-domain-vocabulary.py --dry-run
  python scripts/sync-domain-vocabulary.py --packs vibe-coding,video-gen,quant
  python scripts/sync-domain-vocabulary.py --add-replacement "赫尔玛斯=>Hermass"
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from workbench_action.voice.vocabulary_sync import (  # noqa: E402
    DEFAULT_DOMAIN_PACKS,
    DEFAULT_HOTWORDS_PATH,
    DEFAULT_REPLACEMENTS_PATH,
    sync_vocabulary,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sync domain vocabulary packs to Workbench Voice and Hex")
    ap.add_argument("--packs", default="vibe-coding,video-gen,quant",
                    help="comma-separated packs: " + ", ".join(DEFAULT_DOMAIN_PACKS))
    ap.add_argument("--hotwords", default=str(DEFAULT_HOTWORDS_PATH))
    ap.add_argument("--replacements", default=str(DEFAULT_REPLACEMENTS_PATH))
    ap.add_argument("--max-terms", type=int, default=200)
    ap.add_argument("--add-replacement", action="append", default=[],
                    help='Chinese homophone mapping like "错词=>正词" (repeatable)')
    ap.add_argument("--merge-replacements", default="",
                    help="file with draft lines (wrong => right) to merge into replacements.txt")
    ap.add_argument("--no-hex", action="store_true", help="skip Hex vocabulary sync")
    ap.add_argument("--hex-bin", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    packs = [p.strip() for p in args.packs.split(",") if p.strip()]
    for p in packs:
        if p not in DEFAULT_DOMAIN_PACKS:
            print(f"unknown pack: {p}; available: {', '.join(DEFAULT_DOMAIN_PACKS)}", file=sys.stderr)
            return 2

    extra_repl = list(args.add_replacement)
    if args.merge_replacements:
        draft = Path(args.merge_replacements).expanduser()
        if not draft.is_file():
            print(f"replacement draft file not found: {draft}", file=sys.stderr)
            return 2
        extra_repl.extend(draft.read_text("utf-8").splitlines())

    result = sync_vocabulary(
        packs=packs,
        hotwords_path=args.hotwords,
        replacements_path=args.replacements,
        add_replacements=extra_repl,
        max_terms=args.max_terms,
        install_hex=not args.no_hex,
        hex_bin=args.hex_bin or None,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("hex_returncode") not in (None, 0):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
