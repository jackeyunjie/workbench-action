"""Kimi Code plugin contract and local companion source invariants."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def _manifest():
    return json.loads((REPO_ROOT / "kimi.plugin.json").read_text("utf-8"))


def test_kimi_plugin_manifest_declares_only_supported_surface():
    manifest = _manifest()
    assert manifest["name"] == "workbench-action-voice"
    assert manifest["version"]
    assert manifest["skills"] == "./kimi-plugin/skills/"
    assert manifest["commands"] == "./kimi-plugin/commands/"
    assert set(manifest["mcpServers"]) == {"voice"}
    for unsupported in ("tools", "apps", "inject", "configFile"):
        assert unsupported not in manifest
    server = manifest["mcpServers"]["voice"]
    assert server["command"].startswith("./")
    assert server["cwd"].startswith("./")
    assert 1 <= server["toolTimeoutMs"] <= 1_000_000


def test_plugin_paths_stay_inside_repo_and_launcher_is_executable():
    manifest = _manifest()
    root = REPO_ROOT.resolve()
    server = manifest["mcpServers"]["voice"]
    launcher = (REPO_ROOT / server["command"]).resolve()
    assert launcher.is_relative_to(root)
    assert launcher.is_file()
    mode = stat.S_IMODE(launcher.stat().st_mode)
    assert mode & stat.S_IXUSR
    text = launcher.read_text("utf-8")
    assert "workbench_action.voice.mcp_server" in text
    assert "uv run" in text
    assert "--project" in text

    for key in ("skills", "commands"):
        assert (REPO_ROOT / manifest[key]).resolve().is_relative_to(root)


def test_voice_skill_and_command_keep_voice_as_untrusted_draft():
    skill = (REPO_ROOT / "kimi-plugin/skills/voice-input/SKILL.md").read_text("utf-8")
    command = (REPO_ROOT / "kimi-plugin/commands/listen.md").read_text("utf-8")

    for text in (skill, command):
        assert "listen_for_voice" in text
        assert "voice_bridge_status" in text
    assert "draft" in skill.lower()
    assert "R2" in skill and "R3" in skill and "R4" in skill
    assert "never" in skill.lower() or "不得" in skill
    assert "approval" in skill.lower() or "授权" in skill
    assert "不自动提交" in skill or "never auto-submit" in skill.lower()
    assert "voice_bridge_status" in command
    assert "listen_for_voice" in command


def test_macos_companion_source_covers_permissions_bridge_and_no_auto_submit():
    swift = (REPO_ROOT / "native/macos/VoiceCompanion.swift").read_text("utf-8")
    build = (REPO_ROOT / "scripts/build-voice-companion.sh").read_text("utf-8")
    assert "SFSpeechRecognizer" in swift
    assert "AVAudioEngine" in swift
    assert "NSPasteboard" in swift
    assert "RegisterEventHotKey" in swift
    assert "OutputRules" in swift and "TranscriptHistory" in swift
    assert "applySpokenPunctuation" in swift and "applyTechWords" in swift
    assert "applyDateNormalization" in swift and "WORKBENCH_VOICE_HEX_MODEL" in swift
    assert "pasteLastTranscript" in swift
    assert "WORKBENCH_VOICE_SOCKET" in swift
    assert "WORKBENCH_VOICE_HOTKEY" in swift
    assert "self-test" in swift
    assert "auto-submit" not in swift.lower() or "no" in swift.lower()
    assert "NSSpeechRecognitionUsageDescription" in build
    assert "NSMicrophoneUsageDescription" in build
    assert "LSUIElement" in build
    assert "codesign" in build
    assert "VoiceCompanion.swift" in build


def test_public_core_preserves_plugin_launcher_mode_and_voice_docs(tmp_path):
    from workbench_action.hermass import package_core

    result = package_core(tmp_path / "core")
    launcher = Path("kimi-plugin/bin/voice-mcp.sh")
    assert launcher in result.files
    assert Path("kimi.plugin.json") in result.files
    assert Path("docs/语音输入插件-使用说明书.md") in result.files
    assert Path("docs/语音输入插件-关系图.png") in result.files
    copied = tmp_path / "core" / launcher
    assert stat.S_IMODE(copied.stat().st_mode) & stat.S_IXUSR


def test_plan_and_usage_manual_cover_confirmed_hardware_boundaries():
    plan = (REPO_ROOT / "docs/语音输入与EasyInput方案.md").read_text("utf-8")
    manual = (REPO_ROOT / "docs/语音输入插件-使用说明书.md").read_text("utf-8")
    assert "不是即插即用的 USB 麦克风" in plan
    assert "GPIO9/10/11" in plan
    assert "Control+Option+Space" in plan
    assert "蓝牙耳机" in manual
    assert "Apple Speech" in manual
    assert "不自动" in manual
    assert "R3/R4" in manual
    assert "权限" in manual and "验收" in manual
    assert "/Users/" not in manual


def test_install_script_and_swift_privacy_updates_are_declared():
    swift = (REPO_ROOT / "native/macos/VoiceCompanion.swift").read_text("utf-8")
    build = (REPO_ROOT / "scripts/build-voice-companion.sh").read_text("utf-8")
    install = (REPO_ROOT / "scripts/install-voice-companion.sh").read_text("utf-8")
    assert "WORKBENCH_VOICE_CLEAR_CLIPBOARD" in swift
    assert "scheduleClipboardClear" in swift
    assert "clearContents()" in swift
    assert "WORKBENCH_VOICE_SIGN_IDENTITY" in build
    assert "notarytool" in build
    assert stat.S_IMODE((REPO_ROOT / "scripts/install-voice-companion.sh").stat().st_mode) & stat.S_IXUSR
    assert "LaunchAgents" in install
    assert "RunAtLoad" in install
    assert "plutil -lint" in install
    skill = (REPO_ROOT / "kimi-plugin/skills/voice-input/SKILL.md").read_text("utf-8")
    command = (REPO_ROOT / "kimi-plugin/commands/listen.md").read_text("utf-8")
    assert "confirmation" in skill and "confirmation" in command
    assert "parsed_params" in skill and "param_warnings" in skill


def test_install_script_copies_app_and_writes_private_launch_agent(tmp_path):
    import subprocess

    built = REPO_ROOT / "build" / "Workbench Voice.app"
    if not built.is_dir():
        import pytest
        pytest.skip("companion not built in this checkout")
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home)}
    result = subprocess.run(
        [
            str(REPO_ROOT / "scripts/install-voice-companion.sh"),
            "--no-build",
            "--no-start",
            "--app-dir", str(tmp_path / "apps"),
            "--launch-agent-dir", str(tmp_path / "launch"),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    installed = tmp_path / "apps" / "Workbench Voice.app" / "Contents/MacOS/WorkbenchVoice"
    assert installed.is_file() and os.access(installed, os.X_OK)
    plist = tmp_path / "launch" / "pro.workbench.voice.companion.plist"
    text = plist.read_text("utf-8")
    assert str(tmp_path / "apps" / "Workbench Voice.app") in text
    assert "/usr/bin/open" in text
    assert "<key>RunAtLoad</key>" in text
    assert str(tmp_path / "apps") in result.stdout
