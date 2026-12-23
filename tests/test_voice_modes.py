"""Safe scene Modes, bundle_id routing, anti-drift polish guard, and R2/R3 invariants."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from workbench_action.voice import cli
from workbench_action.voice.bridge import VoiceBridgeError, VoiceClient
from workbench_action.voice.local_runner import run_text_command
from workbench_action.voice.mcp_server import VoiceMcpTools
from workbench_action.voice.modes import apply_scene, is_polish_safe
from workbench_action.voice.workflow_router import VoiceWorkflowService


def _make_svc(tmp_path: Path, calls: list):
    return VoiceWorkflowService(
        ledger_path=tmp_path / "evidence.jsonl",
        pending_dir=tmp_path / "pending",
        mismatch_path=tmp_path / "mismatches.jsonl",
        executor=lambda w, r, h: calls.append(w.workflow_id) or {"detail": {}, "readback": {"verified": True}},
    )


# ---------- Rule-based scene Modes ----------


def test_modes_message_and_dictation_rules(tmp_path):
    cfg = tmp_path / "modes.json"
    out = apply_scene("嗯，那个我们今天先小步测试一下。", mode="message", config_path=cfg)
    assert out["mode"] == "message" and out["text"] == "我们今天先小步测试一下"
    assert out["changed"] is True and out["polish"]["requested"] is False

    # question mark and multi-line content keep their punctuation
    assert apply_scene("方案行不行？", mode="message", config_path=cfg)["text"] == "方案行不行？"
    multi = apply_scene("第一条结论。换行第二条结论。", mode="message", config_path=cfg)["text"]
    assert "\n" in multi

    d = apply_scene("你好逗号世界换行再见", mode="dictation", config_path=cfg)
    assert d["text"] == "你好，世界\n再见" and d["mode"] == "dictation"

    raw = apply_scene("  嗯，你好逗号  ", mode="raw", config_path=cfg)
    assert raw["text"] == "嗯，你好逗号" and raw["mode"] == "raw"


def test_modes_code_and_prompt_rules(tmp_path):
    cfg = tmp_path / "modes.json"
    out = apply_scene("用 snake case user name 定义变量，文件名是 config 点 py，推到 git hub", mode="code", config_path=cfg)
    assert "user_name" in out["text"]
    assert "config.py" in out["text"]
    assert "GitHub" in out["text"]

    camel = apply_scene("camel case user name", mode="code", config_path=cfg)["text"]
    assert "userName" in camel

    kebab = apply_scene("kebab case my file name", mode="code", config_path=cfg)["text"]
    assert "my-file-name" in kebab

    p = apply_scene("帮我用 Python 写一个回测脚本，止损 5%，用 snake case max drawdown", mode="prompt", config_path=cfg)
    assert "5%" in p["text"] and "max_drawdown" in p["text"]


def test_modes_email_rules(tmp_path):
    cfg = tmp_path / "modes.json"
    e1 = apply_scene("嗯，请查收本周的报告", mode="email", config_path=cfg)["text"]
    assert e1 == "请查收本周的报告。"
    assert apply_scene("本周进度如何？", mode="email", config_path=cfg)["text"] == "本周进度如何？"


def test_modes_app_bundle_id_routing(tmp_path):
    cfg = tmp_path / "modes.json"
    cfg.write_text(json.dumps({
        "apps": {"com.example.chat": "message", "com.example.ide": "code"},
        "default_mode": "dictation",
    }), encoding="utf-8")

    m = apply_scene("嗯，你好。", mode="auto", bundle_id="com.example.chat", config_path=cfg)
    assert m["mode"] == "message" and m["text"] == "你好" and m["bundle_id"] == "com.example.chat"

    c = apply_scene("snake case foo bar", mode="auto", bundle_id="com.example.ide", config_path=cfg)
    assert c["mode"] == "code" and "foo_bar" in c["text"]

    # built-in defaults apply when config file does not exist
    missing_cfg = tmp_path / "nonexistent.json"
    w = apply_scene("嗯，你好。", mode="auto", bundle_id="com.tencent.xinWeChat", config_path=missing_cfg)
    assert w["mode"] == "message"

    # explicit mode always wins over app routing
    explicit = apply_scene("嗯，你好。", mode="email", bundle_id="com.example.chat", config_path=cfg)
    assert explicit["mode"] == "email"


# ---------- Anti-drift guard ----------


def test_polish_guard_blocks_numeric_identifier_and_chatter_drift():
    src = "把止损改成 5%，把仓位改成 20%，推送到 GitHub"
    assert is_polish_safe(src, "把止损比例改成 5%，把仓位比例改成 20%，推送到 GitHub") is True
    assert is_polish_safe(src, "把止损改成 3%，把仓位改成 20%，推送到 GitHub") is False
    assert is_polish_safe(src, "把止损改成 5%，推送到 GitHub") is False
    assert is_polish_safe(src, "把止损改成 5%，把仓位改成 20%，推送到 GitLab") is False
    assert is_polish_safe(src, "把止损改成 5%，把仓位改成 20%，用 Docker 推送到 GitHub") is False
    assert is_polish_safe(src, "以下是润色后的文本：把止损改成 5%，把仓位改成 20%，推送到 GitHub") is False
    assert is_polish_safe(src, "<think>想一下</think>把止损改成 5%，把仓位改成 20%，推送到 GitHub") is False
    assert is_polish_safe(src, "") is False


# ---------- Loopback-only LLM polish + fallback ----------


@pytest.fixture
def stub_llm_server():
    state = {"mode": "ok", "last_body": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8")
            state["last_body"] = json.loads(raw)
            m = state["mode"]
            if m == "slow":
                time.sleep(1.2)
            if m == "http500":
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"error")
                return
            content = "我们今天先把方案完整地跑一遍。"
            if m == "tamper_number":
                content = "止损改成 3%，仓位改成 20%。"
            elif m == "add_identifier":
                content = "我们今天先把方案完整地跑一遍，并用 Docker 部署。"
            elif m == "think_wrapped":
                content = "<think>内部思考不应外露</think>我们今天先把方案完整地跑一遍。"
            elif m == "chatter":
                content = "好的，以下是润色后的文本：我们今天先把方案完整地跑一遍。"
            payload = json.dumps({"choices": [{"message": {"content": content}}]}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    yield state, url
    server.shutdown()
    server.server_close()


def test_polish_loopback_only_rejects_non_local_urls(tmp_path):
    cfg = tmp_path / "modes.json"
    for bad_url in ("https://api.openai.com/v1", "http://192.168.1.100:11434/v1", "http://10.0.0.2:11434/v1"):
        out = apply_scene("我们今天先把方案跑一遍", mode="email", llm=True, llm_url=bad_url, config_path=cfg)
        assert out["polish"]["requested"] is True
        assert out["polish"]["applied"] is False and out["polish"]["fallback"] is True
        assert out["polish"]["reason"] == "non_loopback_url_rejected"
        assert out["text"] == "我们今天先把方案跑一遍。"


def test_polish_with_loopback_stub_normal_drift_fallback_timeout_and_think(tmp_path, stub_llm_server):
    cfg = tmp_path / "modes.json"
    state, url = stub_llm_server

    # 1. clean local rewrite is accepted
    state["mode"] = "ok"
    ok = apply_scene("嗯，我们今天先把方案跑一遍", mode="email", llm=True, llm_url=url, llm_model="stub-model", config_path=cfg)
    assert ok["polish"]["applied"] is True and ok["polish"]["fallback"] is False
    assert ok["text"] == "我们今天先把方案完整地跑一遍。"
    # verify think-tag stripping and temperature=0 contract
    assert state["last_body"]["temperature"] == 0

    # 2. malicious numeric tampering is rejected -> exact rule-based fallback
    src = "止损改成 5%，仓位改成 20%"
    baseline = apply_scene(src, mode="dictation", llm=False, config_path=cfg)["text"]
    state["mode"] = "tamper_number"
    bad = apply_scene(src, mode="dictation", llm=True, llm_url=url, config_path=cfg)
    assert bad["polish"]["applied"] is False and bad["polish"]["fallback"] is True
    assert "drift" in str(bad["polish"]["reason"])
    assert bad["text"] == baseline and "5%" in bad["text"] and "20%" in bad["text"]

    # 3. new code identifier injection is rejected
    state["mode"] = "add_identifier"
    inj = apply_scene("我们今天先把方案跑一遍", mode="email", llm=True, llm_url=url, config_path=cfg)
    assert inj["polish"]["applied"] is False and inj["polish"]["fallback"] is True
    assert "Docker" not in inj["text"]

    # 4. <think> blocks are stripped before verification, not leaked to output
    state["mode"] = "think_wrapped"
    th = apply_scene("嗯，我们今天先把方案跑一遍", mode="email", llm=True, llm_url=url, config_path=cfg)
    assert th["polish"]["applied"] is True and "<think>" not in th["text"]
    assert th["text"] == "我们今天先把方案完整地跑一遍。"

    # 5. assistant chatter prefix rejected
    state["mode"] = "chatter"
    ch = apply_scene("我们今天先把方案跑一遍", mode="email", llm=True, llm_url=url, config_path=cfg)
    assert ch["polish"]["applied"] is False and "以下是" not in ch["text"]

    # 6. HTTP 500 fails closed to rule version
    state["mode"] = "http500"
    h5 = apply_scene("我们今天先把方案跑一遍", mode="email", llm=True, llm_url=url, config_path=cfg)
    assert h5["polish"]["applied"] is False and h5["text"] == "我们今天先把方案跑一遍。"

    # 7. slow backend times out and falls back promptly
    state["mode"] = "slow"
    t0 = time.monotonic()
    sl = apply_scene("我们今天先把方案跑一遍", mode="email", llm=True, llm_url=url, timeout_s=0.3, config_path=cfg)
    elapsed = time.monotonic() - t0
    assert sl["polish"]["applied"] is False and sl["polish"]["fallback"] is True
    assert elapsed < 1.1 and sl["text"] == "我们今天先把方案跑一遍。"


def test_polish_with_ollama_native_api_chat_contract(tmp_path):
    captured = {}

    class NativeHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            captured["path"] = self.path
            length = int(self.headers.get("Content-Length") or 0)
            captured["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            payload = json.dumps({"message": {"role": "assistant", "content": "我们今天先把方案完整地跑一遍。"}}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), NativeHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{server.server_address[1]}/api"
    try:
        cfg = tmp_path / "modes.json"
        out = apply_scene("嗯，我们今天先把方案跑一遍", mode="email", llm=True, llm_url=base, llm_model="qwen3:8b", config_path=cfg)
        assert captured["path"] == "/api/chat"
        assert captured["body"]["think"] is False and captured["body"]["stream"] is False
        assert captured["body"]["options"]["temperature"] == 0
        assert out["polish"]["applied"] is True and out["text"] == "我们今天先把方案完整地跑一遍。"
        assert out["rule_text"] == "我们今天先把方案跑一遍。" and out["polish"]["requested"] is True
    finally:
        server.shutdown()
        server.server_close()


# ---------- Bridge bundle_id passthrough & MCP scene preview ----------


def test_bridge_bundle_id_passthrough_and_validation(tmp_path):
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("vbh_modes", Path(__file__).parent / "test_voice_bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sock = Path("/tmp") / f"wba-bid-test-{int(time.time()*1000)}" / "v.sock"
    with mod.BrokerThread(sock):
        client = VoiceClient(sock)
        client.publish("把方案发我看看", bundle_id="com.tencent.xinWeChat")
        client.publish("普通草稿")
        d1 = client.listen(timeout_s=1)
        d2 = client.listen(timeout_s=1)
        assert d1["bundle_id"] == "com.tencent.xinWeChat"
        assert d2.get("bundle_id") is None

        with pytest.raises(VoiceBridgeError):
            client.publish("坏 bundle", bundle_id="bad\nbundle")
        with pytest.raises(VoiceBridgeError):
            client.publish("超长 bundle", bundle_id="x" * 200)

        tools = VoiceMcpTools(socket_file=sock, ledger_path=tmp_path / "ev.jsonl")
        client.publish("嗯，把方案发我看看。", bundle_id="com.tencent.xinWeChat")
        res = tools.listen_for_voice(timeout_s=1.0)
        assert res["status"] == "ok"
        # command text is never rewritten by message-scene punctuation stripping
        assert "scene" in res and res["scene"]["mode"] == "message"
        assert res["scene"]["bundle_id"] == "com.tencent.xinWeChat"
        assert res["scene"]["text"] == "把方案发我看看"
        assert res["boundary"]


# ---------- CLI scene & unchanged R2/R3 safety boundaries ----------


def test_scene_cli_outputs(tmp_path, capsys):
    cfg = tmp_path / "modes.json"
    rc = cli.main(["scene", "嗯，你好。", "--mode", "message", "--config", str(cfg), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "message" and data["text"] == "你好"

    rc2 = cli.main(["scene", "嗯，你好。", "--mode", "message", "--config", str(cfg)])
    assert rc2 == 0
    assert capsys.readouterr().out.strip() == "你好"


def test_r2_confirmation_and_grant_never_skipped_and_r3_never_executes(tmp_path):
    calls = []
    svc = _make_svc(tmp_path, calls)

    # unconfirmed R2 (H04) must stop at awaiting_confirmation with zero side effects
    r1 = run_text_command("帮我回测这个策略", workflow_id="H04", confirmed=False, interactive=False, service=svc)
    assert r1["status"] == "awaiting_confirmation" and calls == []

    # confirm_fn returning False also produces zero side effects
    r2 = run_text_command("帮我回测这个策略", workflow_id="H04", confirmed=False,
                          confirm_fn=lambda p: False, interactive=False, service=svc)
    assert r2["status"] == "awaiting_confirmation" and calls == []

    # direct service.execute on an R2 proposal without grant / confirmed=False must fail closed
    prop = svc.prepare("帮我回测这个策略", workflow_id="H04")
    assert prop["status"] == "needs_confirmation"
    ex1 = svc.execute(run_id=prop["run_id"], confirm_token=prop["confirm_token"], confirmed=False, grant=None)
    ex2 = svc.execute(run_id=prop["run_id"], confirm_token=prop["confirm_token"], confirmed=True, grant=None)
    assert ex1.get("status") != "completed" and ex2.get("status") != "completed" and calls == []

    # R3 (V05 external publish) never auto-executes even when caller passes confirmed=True
    r3 = run_text_command("发布视频", workflow_id="V05", confirmed=True, interactive=False, service=svc)
    assert r3.get("status") != "completed" and calls == []
