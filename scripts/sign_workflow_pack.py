#!/usr/bin/env python3
"""Sign the Hermass workflow pack manifest with the test signing key.

The key is read only from the WORKBENCH_ACTION_SIGNING_KEY environment
variable; this script never generates, requests or prints a key, and no
real signing private key belongs in this repository.

Usage:
    WORKBENCH_ACTION_SIGNING_KEY=<test key> uv run python scripts/sign_workflow_pack.py
"""

import os
import sys
from pathlib import Path

try:
    from workbench_action.hermass import SIGNING_KEY_ENV, PackError, sign_manifest
except ModuleNotFoundError:  # plain `python scripts/sign_workflow_pack.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from workbench_action.hermass import SIGNING_KEY_ENV, PackError, sign_manifest

MANIFEST_PATH = Path(__file__).resolve().parents[1] / "workflows" / "hermass" / "v1" / "manifest.json"


def main() -> int:
    key = os.environ.get(SIGNING_KEY_ENV, "")
    if not key:
        print(f"error: {SIGNING_KEY_ENV} is not set; refusing to invent a key",
              file=sys.stderr)
        return 2
    try:
        result = sign_manifest(MANIFEST_PATH, key)
    except PackError as exc:
        print(f"error: manifest rejected: {exc}", file=sys.stderr)
        return 1
    print(f"algorithm: {result.algorithm}")
    print(f"manifest: {result.manifest_path}")
    print(f"manifest_sha256: {result.manifest_sha256}")
    print(f"signature: {result.signature_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
