#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="pro.workbench.voice.companion"
APP_NAME="Workbench Voice.app"
if [ -n "${WORKBENCH_VOICE_APP_DIR:-}" ]; then
  APP_DEST_DIR="$WORKBENCH_VOICE_APP_DIR"
elif [ -w /Applications ]; then
  APP_DEST_DIR="/Applications"
else
  APP_DEST_DIR="$HOME/Applications"
fi
LAUNCH_DIR="${WORKBENCH_VOICE_LAUNCH_AGENT_DIR:-$HOME/Library/LaunchAgents}"
DO_BUILD=1
DO_LAUNCH_AGENT=1
START_SERVICE=1

usage() {
  cat <<'USAGE'
用法: scripts/install-voice-companion.sh [options]

  --app-dir <dir>            安装 .app 的目标目录（默认 ~/Applications）
  --launch-agent-dir <dir>   LaunchAgent plist 目录（默认 ~/Library/LaunchAgents）
  --no-build                 复用 build/Workbench Voice.app，不重新编译
  --no-launch-agent          不写/不加载 LaunchAgent
  --no-start                 不禁用旧实例、不 bootstrap 新实例
  -h, --help                 显示帮助

环境变量:
  WORKBENCH_VOICE_APP_DIR / WORKBENCH_VOICE_LAUNCH_AGENT_DIR
  与对应参数等效。
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --app-dir)
      APP_DEST_DIR="$2"
      shift 2
      ;;
    --launch-agent-dir)
      LAUNCH_DIR="$2"
      shift 2
      ;;
    --no-build)
      DO_BUILD=0
      shift
      ;;
    --no-launch-agent)
      DO_LAUNCH_AGENT=0
      shift
      ;;
    --no-start)
      START_SERVICE=0
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown option $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ "$DO_BUILD" = "1" ]; then
  "$ROOT/scripts/build-voice-companion.sh"
fi

SOURCE_APP="$ROOT/build/$APP_NAME"
if [ ! -d "$SOURCE_APP" ]; then
  echo "error: missing $SOURCE_APP; run scripts/build-voice-companion.sh first" >&2
  exit 1
fi

mkdir -p "$APP_DEST_DIR"
DEST_APP="$APP_DEST_DIR/$APP_NAME"
rm -rf "$DEST_APP"
if command -v ditto >/dev/null 2>&1; then
  ditto "$SOURCE_APP" "$DEST_APP"
else
  cp -R "$SOURCE_APP" "$DEST_APP"
fi
DEST_EXECUTABLE="$DEST_APP/Contents/MacOS/WorkbenchVoice"
if [ ! -x "$DEST_EXECUTABLE" ]; then
  echo "error: installed executable missing: $DEST_EXECUTABLE" >&2
  exit 1
fi
"$DEST_EXECUTABLE" --self-test

VOICE_CONFIG="$HOME/.config/workbench-voice"
mkdir -p "$VOICE_CONFIG"
chmod 700 "$VOICE_CONFIG" 2>/dev/null || true
HOTWORDS="$VOICE_CONFIG/hotwords.txt"
if [ ! -f "$HOTWORDS" ]; then
  for candidate in \
    "${WORKBENCH_VOICE_HOTWORDS_SRC:-}" \
    "$ROOT/../../../语音输入词库/easy-input-dictionary.txt"; do
    if [ -n "$candidate" ] && [ -f "$candidate" ]; then
      cp "$candidate" "$HOTWORDS"
      chmod 600 "$HOTWORDS"
      break
    fi
  done
fi

PLIST="$LAUNCH_DIR/$LABEL.plist"
if [ "$DO_LAUNCH_AGENT" = "1" ]; then
  mkdir -p "$LAUNCH_DIR"
  cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/open</string>
    <string>-a</string>
    <string>$DEST_APP</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <false/>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>StandardOutPath</key>
  <string>$HOME/Library/Logs/WorkbenchVoice.log</string>
  <key>StandardErrorPath</key>
  <string>$HOME/Library/Logs/WorkbenchVoice.err.log</string>
</dict>
</plist>
PLIST
  if command -v plutil >/dev/null 2>&1; then
    plutil -lint "$PLIST" >/dev/null
  fi
fi

if [ "$START_SERVICE" = "1" ] && command -v launchctl >/dev/null 2>&1; then
  UID_NUM="$(id -u)"
  # Only touch the real login domain; temp/test launch-agent dirs stay dry.
  if [ "$DO_LAUNCH_AGENT" = "1" ] && [ "$LAUNCH_DIR" = "$HOME/Library/LaunchAgents" ]; then
    launchctl bootout "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
    pkill -f "$APP_NAME/Contents/MacOS/WorkbenchVoice" >/dev/null 2>&1 || true
    if launchctl bootstrap "gui/$UID_NUM" "$PLIST" >/dev/null 2>&1; then
      launchctl enable "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
    else
      open "$DEST_APP" >/dev/null 2>&1 || true
    fi
  elif [ "$DO_LAUNCH_AGENT" = "0" ]; then
    open "$DEST_APP" >/dev/null 2>&1 || true
  fi
fi

echo "installed: $DEST_APP"
if [ "$DO_LAUNCH_AGENT" = "1" ]; then
  echo "launch_agent: $PLIST"
fi
if [ -f "$HOTWORDS" ]; then
  echo "hotwords: $HOTWORDS"
fi
echo "next: 如首次安装或签名变化，到 系统设置 → 隐私与安全性 → 辅助功能/麦克风/语音识别 勾选 Workbench Voice，然后重启伴侣。"
