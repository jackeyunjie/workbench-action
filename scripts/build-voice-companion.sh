#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="${1:-$ROOT/build/Workbench Voice.app}"
SOURCE="$ROOT/native/macos/VoiceCompanion.swift"
EXECUTABLE="$APP/Contents/MacOS/WorkbenchVoice"
PLIST="$APP/Contents/Info.plist"

if ! command -v swiftc >/dev/null 2>&1; then
  echo "error: swiftc is required (install Xcode Command Line Tools)" >&2
  exit 1
fi

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

cat > "$PLIST" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleDisplayName</key>
  <string>Workbench Voice</string>
  <key>CFBundleExecutable</key>
  <string>WorkbenchVoice</string>
  <key>CFBundleIdentifier</key>
  <string>pro.workbench.voice.companion</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>Workbench Voice</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>0.1.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSMicrophoneUsageDescription</key>
  <string>Workbench Voice 需要使用麦克风，将你的语音转成可由你确认后粘贴的文字。</string>
  <key>NSSpeechRecognitionUsageDescription</key>
  <string>Workbench Voice 使用系统语音识别将麦克风内容转成文字，不自动发送任何操作。</string>
</dict>
</plist>
PLIST

plutil -lint "$PLIST" >/dev/null

swiftc -O -swift-version 5 \
  -framework AppKit \
  -framework AVFoundation \
  -framework Speech \
  -framework Carbon \
  "$SOURCE" \
  -o "$EXECUTABLE"

chmod +x "$EXECUTABLE"
if command -v codesign >/dev/null 2>&1; then
  if [ -n "${WORKBENCH_VOICE_SIGN_IDENTITY:-}" ]; then
    # Distribution build: set WORKBENCH_VOICE_SIGN_IDENTITY to a Developer ID
    # Application identity, then notarize with `xcrun notarytool submit`.
    if [[ "$WORKBENCH_VOICE_SIGN_IDENTITY" == *"Developer ID"* ]]; then
      codesign --force --options runtime --timestamp \
        --sign "$WORKBENCH_VOICE_SIGN_IDENTITY" "$APP" >/dev/null
    else
      # Local stable self-signed certificate (e.g. WORKBENCH_VOICE_SIGN_IDENTITY="SnapFlow Local CodeSign"):
      # stable designated requirement across rebuilds, no online Apple timestamp needed.
      codesign --force --timestamp=none \
        --sign "$WORKBENCH_VOICE_SIGN_IDENTITY" "$APP" >/dev/null
    fi
  else
    codesign --force --sign - --timestamp=none "$APP" >/dev/null
  fi
  codesign --verify --deep --strict "$APP"
fi
"$EXECUTABLE" --self-test
echo "built: $APP"
