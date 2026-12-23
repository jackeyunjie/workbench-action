#!/usr/bin/env bash
# Restore / verify Workbench Voice Accessibility & microphone permissions after a rebuild.
# Safe: never modifies TCC database directly (uses tccutil reset for stale ad-hoc cdhash entries
# and macOS's own authorization prompts), never auto-checks the toggle in System Settings.
set -euo pipefail

APP="${WORKBENCH_VOICE_APP:-/Applications/Workbench Voice.app}"
RESET_TCC=1
DO_REQUEST=1
OPEN_SETTINGS=1
WAIT_S=0

usage() {
  cat <<'USAGE'
用法: scripts/restore-voice-permissions.sh [options]

  --app <path>       Workbench Voice.app 路径（默认 /Applications/Workbench Voice.app）
  --no-reset         不执行 tccutil reset Accessibility（默认在辅助功能未信任时清理旧签名残留）
  --no-request       不主动调用系统授权弹窗（只检查并提示）
  --no-open-settings 不自动打开系统设置「辅助功能」面板
  --wait <秒>        轮询等待用户在系统设置勾选完成的最长秒数（默认 0 = 不等待）
  -h, --help         显示帮助

输出：stdout 最后一行为最终权限 JSON（accessibility_trusted / microphone_status / default_input_device_name 等）。
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --app) APP="$2"; shift 2 ;;
    --no-reset) RESET_TCC=0; shift ;;
    --no-request) DO_REQUEST=0; shift ;;
    --no-open-settings) OPEN_SETTINGS=0; shift ;;
    --wait) WAIT_S="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown option $1" >&2; exit 2 ;;
  esac
done

BIN="$APP/Contents/MacOS/WorkbenchVoice"
if [ ! -x "$BIN" ]; then
  echo "error: executable not found: $BIN" >&2
  exit 1
fi

check_json() {
  "$BIN" --check-permissions 2>/dev/null | tail -n 1
}

is_ax_trusted() {
  local json="$1"
  python3 -c 'import json,sys; d=json.loads(sys.argv[1]); sys.exit(0 if d.get("accessibility_trusted") is True else 1)' "$json" 2>/dev/null
}

initial="$(check_json || echo '{}')"
echo "current: $initial" >&2

if is_ax_trusted "$initial"; then
  echo "辅助功能权限已信任。" >&2
  echo "$initial"
  exit 0
fi

# Stop running companion before resetting TCC so it restarts with a clean TCC record.
pkill -f "$APP/Contents/MacOS/WorkbenchVoice" >/dev/null 2>&1 || true
sleep 1

if [ "$RESET_TCC" = "1" ] && command -v tccutil >/dev/null 2>&1; then
  tccutil reset Accessibility pro.workbench.voice.companion >/dev/null 2>&1 || true
  echo "已重置辅助功能旧记录（清理 Ad Hoc cdhash 残留）：pro.workbench.voice.companion" >&2
fi

if [ "$OPEN_SETTINGS" = "1" ]; then
  open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility" >/dev/null 2>&1 || true
fi

if [ "$DO_REQUEST" = "1" ]; then
  "$BIN" --request-permissions --accessibility >/dev/null 2>&1 || true
fi

open -a "$APP" >/dev/null 2>&1 || open "$APP" >/dev/null 2>&1 || true

final_json="$(check_json || echo '{}')"
if [ "$WAIT_S" != "0" ]; then
  waited=0
  while ! is_ax_trusted "$final_json" && [ "$waited" -lt "$WAIT_S" ]; do
    sleep 2
    waited=$((waited + 2))
    final_json="$(check_json || echo '{}')"
  done
fi

echo "final: $final_json" >&2
if is_ax_trusted "$final_json"; then
  echo "$final_json"
  exit 0
fi
echo "$final_json"
echo "action_required: 请在已打开的 系统设置 → 隐私与安全性 → 辅助功能 中勾选「Workbench Voice」（若列表已有旧项可先点「-」删除再勾选，或勾一次新项）。完成后本脚本可用 --no-reset --no-request --wait 60 复查。" >&2
exit 3
