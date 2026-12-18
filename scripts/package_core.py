#!/usr/bin/env python3
"""Package the MIT-open public core of workbench-action.

Copies a strict path allowlist (source, tests, docs, scripts, the signed
workflow pack, dependency metadata, README, LICENSE, NOTICE) into the
output directory, quarantines files matching sensitive patterns and
refuses to package the output directory itself. Exits non-zero if the
packaged contents still match a sensitive pattern.

Usage:
    uv run python scripts/package_core.py [out_dir]   # default: dist/core
"""

import sys
from pathlib import Path

try:
    from workbench_action.hermass import PackError, package_core
except ModuleNotFoundError:  # plain `python scripts/package_core.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from workbench_action.hermass import PackError, package_core

REPO_ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str]) -> int:
    out_dir = Path(argv[1]) if len(argv) > 1 else REPO_ROOT / "dist" / "core"
    try:
        result = package_core(out_dir)
    except PackError as exc:
        print(f"error: packaging refused: {exc}", file=sys.stderr)
        return 1
    print(f"packaged {len(result.files)} files into {result.root}")
    for rel in result.quarantined:
        print(f"quarantined: {rel}")
    if result.contains_secret_patterns():
        print("error: sensitive pattern found in packaged output",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
