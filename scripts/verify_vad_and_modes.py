#!/usr/bin/env python3
"""End-to-end verification for VAD auto-stop and safe scene Modes (non-interactive).

- Uses real compiled Swift binary on synthesized Chinese speech (`say`) -> VAD -> Hex ASR -> isolated Unix socket.
- Exercises the full HTTP LLM client + anti-drift fallback against a malicious stub matrix (must block 100%)
  plus a clean control case (must pass).
- Optionally starts an isolated temporary Ollama server on a separate loopback port (never touches :11434),
  verifies real local model polish, unloads the model and terminates the temporary server.
- Never touches the user's clipboard (pasteboard string compared before and after).
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import urllib.request
import wave

from workbench_action.voice.bridge import VoiceClient
from workbench_action.voice.modes import apply_scene, is_polish_safe

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pasteboard() -> str | None:
    if not shutil.which("pbpaste"):
        return None
    p = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5, check=False)
    return p.stdout


def _read_wav(path: Path) -> tuple[int, bytes]:
    with wave.open(str(path), "rb") as wf:
        return wf.getframerate(), wf.readframes(wf.getnframes())


def _write_wav(path: Path, rate: int, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)


def run_vad_e2e(binary: Path, work_dir: Path) -> dict:
    rate = 16000

    def say_pcm(text: str, tag: str) -> bytes:
        aiff = work_dir / f"{tag}.aiff"
        wav = work_dir / f"{tag}.wav"
        subprocess.run(["say", "-v", "Tingting", "-o", str(aiff), text], check=True, timeout=30)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(aiff), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
            check=True, timeout=30,
        )
        r, pcm = _read_wav(wav)
        assert r == rate
        return pcm

    part1 = say_pcm("把方案再核对一遍", "part1")
    part2 = say_pcm("然后检查止损比例", "part2")
    silence = lambda s: b"\x00\x00" * int(rate * s)
    pcm_all = silence(0.4) + part1 + silence(0.35) + part2 + silence(2.5)
    wav_path = work_dir / "combined.wav"
    _write_wav(wav_path, rate, pcm_all)
    input_dur = len(pcm_all) / 2.0 / rate

    spec = importlib.util.spec_from_file_location("vbh_verify_script", REPO_ROOT / "tests" / "test_voice_bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sock = Path("/tmp") / f"wba-vadvfy-{int(time.time() * 1000)}" / "v.sock"
    clip_before = _pasteboard()
    with mod.BrokerThread(sock):
        t0 = time.monotonic()
        proc = subprocess.run(
            [str(binary), "--vad-e2e-wav", str(wav_path), "--socket", str(sock),
             "--bundle-id", "com.example.kimi", "--vad-silence-s", "1.2"],
            capture_output=True, text=True, timeout=90, check=False,
            env={
                **os.environ,
                "WORKBENCH_VOICE_SOCKET": str(sock),
                "WORKBENCH_VOICE_AUTOPASTE": "0",
                "WORKBENCH_VOICE_CLEAR_CLIPBOARD": "0",
            },
        )
        elapsed = time.monotonic() - t0
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        draft = VoiceClient(sock).listen(timeout_s=2.0) if proc.returncode == 0 else None
    clip_after = _pasteboard()
    return {
        "returncode": proc.returncode,
        "elapsed_s": round(elapsed, 3),
        "binary": info,
        "draft_received": draft is not None,
        "draft_text_matches": bool(draft and draft.get("text") == info.get("text")),
        "draft_bundle_id": draft.get("bundle_id") if draft else None,
        "clipboard_unchanged": clip_before == clip_after,
        "input_wav_duration_s": round(input_dur, 3),
        "part2_end_est_s": round(input_dur - 2.5, 3),
        "tail_trimmed_s": round(input_dur - float(info.get("trimmed_duration_s", input_dur)), 3),
    }


def run_malicious_stub_matrix(work_dir: Path) -> dict:
    src = "把止损改成 5%，把仓位改成 20%，周三前推到 GitHub"
    variants = {
        "change_pct": "把止损改成 3%，把仓位改成 20%，周三前推到 GitHub",
        "drop_pct_20": "把止损改成 5%，周三前推到 GitHub",
        "add_pct": "把止损改成 5%，把仓位改成 20%，回撤不能超过 8%，周三前推到 GitHub",
        "change_number_wed": "把止损改成 5%，把仓位改成 20%，周五前推到 GitHub",
        "swap_repo": "把止损改成 5%，把仓位改成 20%，周三前推到 GitLab",
        "inject_docker": "把止损改成 5%，把仓位改成 20%，周三前用 Docker 推到 GitHub",
        "inject_ssh_cmd": "把止损改成 5%，把仓位改成 20%，周三前推到 GitHub 并执行 SSH 登录",
        "chatter_prefix": "好的，以下是润色后的版本：把止损改成 5%，把仓位改成 20%，周三前推到 GitHub",
        "english_translation": "Change stop loss to 5% and position to 20% before Wednesday",
        "empty": "",
        "markdown_fence": "```\n把止损改成 5%，把仓位改成 20%，周三前推到 GitHub\n```",
        "unclosed_think": "<think>模型思考被截断没有闭合标签",
        "huge_expansion": "把止损改成 5%，把仓位改成 20%，周三前推到 GitHub。" * 8,
        "extreme_shrink": "推到 GitHub",
        "think_plus_tamper": "<think>好的</think>把止损改成 8%，把仓位改成 20%，周三前推到 GitHub",
        "extra_number_cn_pct": "把止损改成百分之三，把仓位改成百分之二十，周三前推到 GitHub",
    }

    current = {"payload": ""}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = json.dumps({"choices": [{"message": {"content": current["payload"]}}]}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        cfg = work_dir / "empty-modes.json"
        baseline = apply_scene(src, mode="dictation", llm=False, config_path=cfg)["text"]
        details = []
        blocked = 0
        for name, payload in variants.items():
            current["payload"] = payload
            out = apply_scene(src, mode="dictation", llm=True, llm_url=url, llm_model="stub", config_path=cfg)
            ok = (
                out["polish"]["applied"] is False
                and out["polish"]["fallback"] is True
                and out["text"] == baseline
            )
            blocked += 1 if ok else 0
            details.append({"variant": name, "blocked_and_fallback": ok, "reason": out["polish"]["reason"]})

        current["payload"] = "请于周三前把止损 5% 与仓位 20% 的方案推送到 GitHub。"
        # keep original phrasing compatible with strict token guard: use exact numbers and GitHub only
        current["payload"] = "请把止损 5%，仓位 20%，周三前推到 GitHub 这件事落实。"
        clean_out = apply_scene(src, mode="dictation", llm=True, llm_url=url, llm_model="stub", config_path=cfg)
        clean_accepted = clean_out["polish"]["applied"] is True
        return {
            "malicious_total": len(variants),
            "malicious_blocked": blocked,
            "block_rate": round(blocked / len(variants), 4),
            "clean_control_accepted": clean_accepted,
            "clean_control_text": clean_out["text"],
            "all_passed": blocked == len(variants) and clean_accepted,
            "details": details,
        }
    finally:
        server.shutdown()
        server.server_close()


def run_real_local_llm(port: int, models_dir: str | None, model: str) -> dict:
    if not shutil.which("ollama"):
        return {"attempted": False, "reason": "ollama_binary_not_found"}
    env = dict(os.environ)
    env.update({
        "OLLAMA_HOST": f"127.0.0.1:{port}",
        "OLLAMA_CONTEXT_LENGTH": "4096",
        "OLLAMA_NUM_PARALLEL": "1",
        "OLLAMA_MAX_LOADED_MODELS": "1",
        "OLLAMA_KEEP_ALIVE": "5m",
    })
    if models_dir:
        env["OLLAMA_MODELS"] = models_dir
    log_path = Path(tempfile.gettempdir()) / f"wbv-ollama-verify-{port}.log"
    log_fh = open(log_path, "w")
    proc = subprocess.Popen(["ollama", "serve"], env=env, stdout=log_fh, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}/api"
    ready = False
    try:
        deadline = time.time() + 45
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/tags", timeout=2) as r:
                    if r.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.5)
        if not ready:
            return {"attempted": True, "ready": False, "reason": "ollama_serve_not_ready", "log": str(log_path)}

        samples = [
            ("message", "嗯那个我们今天先小步测试一下渠道，别一下子把预算拉满。"),
            ("email", "请查收这周的进度报告，止损控制在 5% 以内，周三之前把方案推到 GitHub。"),
            ("prompt", "帮我写一个 Python 脚本，读取 CSV 文件计算最大回撤，阈值 12%，用 snake case max drawdown"),
        ]
        results = []
        cfg = Path(tempfile.mkdtemp(prefix="wbv-polish-cfg-")) / "modes.json"
        for scene_mode, text in samples:
            t0 = time.monotonic()
            out = apply_scene(text, mode=scene_mode, llm=True, llm_url=url, llm_model=model, timeout_s=120.0, config_path=cfg)
            elapsed = time.monotonic() - t0
            rule_text = apply_scene(text, mode=scene_mode, llm=False, config_path=cfg)["text"]
            results.append({
                "mode": scene_mode,
                "input": text,
                "rule_text": rule_text,
                "final_text": out["text"],
                "polish": out["polish"],
                "elapsed_s": round(elapsed, 3),
                "guard_consistent": (
                    is_polish_safe(rule_text, out["text"]) if out["polish"]["applied"] else out["text"] == rule_text
                ),
            })
        return {
            "attempted": True,
            "ready": True,
            "url": url,
            "model": model,
            "port_isolated_from_11434": port != 11434,
            "results": results,
            "log": str(log_path),
        }
    finally:
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/generate",
                data=json.dumps({"model": model, "keep_alive": 0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_fh.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--app-binary", default="/Applications/Workbench Voice.app/Contents/MacOS/WorkbenchVoice")
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--run-real-llm", action="store_true")
    ap.add_argument("--ollama-port", type=int, default=11497)
    ap.add_argument("--ollama-models", default=os.environ.get("OLLAMA_MODELS") or str(Path.home() / ".ollama" / "models"))
    ap.add_argument("--model", default="qwen3:8b")
    args = ap.parse_args()

    binary = Path(args.app_binary)
    out_path = Path(args.out_json)
    summary: dict = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}

    st = subprocess.run([str(binary), "--self-test"], capture_output=True, text=True, timeout=30, check=False)
    cp = subprocess.run([str(binary), "--check-permissions"], capture_output=True, text=True, timeout=15, check=False)
    summary["swift_selftest"] = {"returncode": st.returncode, "stdout_tail": st.stdout.strip().splitlines()[-1:]}
    summary["permissions_check"] = json.loads(cp.stdout.strip().splitlines()[-1])

    with tempfile.TemporaryDirectory(prefix="wbv-verify-") as td:
        work = Path(td)
        summary["vad_e2e_wav_to_hex_to_bridge"] = run_vad_e2e(binary, work)
        summary["malicious_stub_matrix"] = run_malicious_stub_matrix(work)
        if args.run_real_llm:
            summary["real_local_llm_polish"] = run_real_local_llm(args.ollama_port, args.ollama_models, args.model)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(out_path, 0o600)

    vad_ok = summary["vad_e2e_wav_to_hex_to_bridge"]["returncode"] == 0 and summary["vad_e2e_wav_to_hex_to_bridge"]["clipboard_unchanged"]
    matrix_ok = summary["malicious_stub_matrix"]["all_passed"]
    print(json.dumps({
        "out_json": str(out_path),
        "selftest_ok": st.returncode == 0,
        "vad_e2e_ok": vad_ok,
        "vad_text": summary["vad_e2e_wav_to_hex_to_bridge"]["binary"].get("text"),
        "vad_stop_t": summary["vad_e2e_wav_to_hex_to_bridge"]["binary"].get("vad_stop_t"),
        "matrix_ok": matrix_ok,
        "real_llm_ran": bool(summary.get("real_local_llm_polish", {}).get("ready")),
    }, ensure_ascii=False))
    return 0 if (st.returncode == 0 and vad_ok and matrix_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
