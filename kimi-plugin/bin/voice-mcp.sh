#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
if [ -x "$ROOT/.venv/bin/python" ]; then
  exec "$ROOT/.venv/bin/python" -m workbench_action.voice.mcp_server
fi
exec uv run --quiet --project "$ROOT" python -m workbench_action.voice.mcp_server
