#!/usr/bin/env python3
"""Verify the Hermass workflow pack manifest signature.

The key is read only from the WORKBENCH_ACTION_SIGNING_KEY environment
variable. Exits non-zero on any rejection (wrong schema, empty workflows,
missing trace anchor, missing NOTICE, non-HMAC-SHA256 envelope, tampered
manifest or wrong key).

Usage:
    WORKBENCH_ACTION_SIGNING_KEY=<test key> uv run python scripts/verify_workflow_pack.py
"""

import os
import sys
from pathlib import Path

try:
    from workbench_action.hermass import SIGNING_KEY_ENV, verify_manifest
except ModuleNotFoundError:  # plain `python scripts/verify_workflow_pack.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from workbench_action.hermass import SIGNING_KEY_ENV, verify_manifest

MANIFEST_PATH = Path(__file__).resolve().parents[1] / "workflows" / "hermass" / "v1" / "manifest.json"
SIGNATURE_PATH = Path(str(MANIFEST_PATH) + ".sig")


def main() -> int:
    key = os.environ.get(SIGNING_KEY_ENV, "")
    if not key:
        print(f"error: {SIGNING_KEY_ENV} is not set", file=sys.stderr)
        return 2
    if verify_manifest(MANIFEST_PATH, SIGNATURE_PATH, key):
        print("verify: OK")
        return 0
    print("verify: FAILED (manifest, NOTICE, envelope or key mismatch)",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
