#!/usr/bin/env python3
"""Reproducible synthetic ASR evaluation for Workbench Voice backends.

Generates macOS TTS audio from tests/fixtures/voice_asr_corpus.json, runs the
selected local transcription backend (Hex CLI or Voxt CLI), computes character
error rate (CER) after normalizing whitespace/punctuation/case, and optionally
compares a recorded Apple Speech baseline stored in the corpus.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CORPUS = ROOT / "tests" / "fixtures" / "voice_asr_corpus.json"
DEFAULT_REPORT = ROOT / "docs" / "语音识别评测报告.md"
DEFAULT_VOXT_REPORT = ROOT / "docs" / "语音识别评测报告-voxt-qwen3-asr-1.7b.md"
PUNCT = set(" \t\r\n,，.。、；;:：!！?？\"'“”‘’()（）[]【】《》<>-—_/\\|")


def normalize(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch not in PUNCT)


def edit_distance(a: str, b: str) -> int:
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def cer(expected: str, actual: str) -> float:
    e, a = normalize(expected), normalize(actual)
    if not e:
        return 0.0 if not a else 1.0
    return edit_distance(e, a) / len(e)


def find_hex() -> str | None:
    for candidate in (
        os.environ.get("WORKBENCH_VOICE_HEX_BIN", ""),
        shutil.which("hex") or "",
        "/Applications/Hex.app/Contents/MacOS/hex",
        str(Path.home() / ".local" / "bin" / "hex"),
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def find_voxt() -> str | None:
    for candidate in (
        os.environ.get("WORKBENCH_VOICE_VOXT_BIN", ""),
        "/Applications/Voxt.app/Contents/MacOS/Voxt",
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def synthesize(text: str, rate: int, out: Path) -> None:
    subprocess.run(
        ["say", "-v", "Tingting", "-r", str(rate), "-o", str(out), text],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def transcribe_hex(hex_bin: str, audio: Path, model: str = "") -> tuple[str, float]:
    start = time.monotonic()
    args = [hex_bin, "transcribe", str(audio), "--language", "zh"]
    if model:
        args += ["--model", model]
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    elapsed = time.monotonic() - start
    if proc.returncode != 0:
        return f"[error: {proc.stderr.strip()}]", elapsed
    return proc.stdout.strip(), elapsed


def transcribe_voxt(voxt_bin: str, audio: Path, lang: str = "zh") -> tuple[str, float]:
    start = time.monotonic()
    args = [voxt_bin, "transcribe", str(audio), "--format", "txt"]
    if lang:
        args += ["--lang", lang]
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    elapsed = time.monotonic() - start
    if proc.returncode != 0:
        return f"[error: exit {proc.returncode}: {proc.stderr.strip()}]", elapsed
    return proc.stdout.strip(), elapsed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate local ASR engines against synthetic corpus")
    ap.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    ap.add_argument("--report", default="")
    ap.add_argument("--engine", choices=["hex", "voxt"], default="hex")
    ap.add_argument("--hex-bin", default="")
    ap.add_argument("--voxt-bin", default="")
    ap.add_argument("--model", default="", help="Hex model id (default: selected model)")
    ap.add_argument("--lang", default="zh", help="Language hint for Voxt (default: zh)")
    ap.add_argument("--keep-audio", action="store_true")
    args = ap.parse_args(argv)

    corpus = json.loads(Path(args.corpus).read_text(encoding="utf-8"))
    if args.engine == "hex":
        engine_bin = args.hex_bin or find_hex()
        if not engine_bin:
            print("error: hex CLI not found", flush=True)
            return 2
        engine_label = "Hex"
        model_label = args.model or "selected"
        report_default = DEFAULT_REPORT
        run_one = lambda audio: transcribe_hex(engine_bin, audio, args.model)
        invocation = "`hex transcribe --language zh`"
    else:
        engine_bin = args.voxt_bin or find_voxt()
        if not engine_bin:
            print("error: Voxt CLI not found", flush=True)
            return 2
        engine_label = "Voxt"
        model_label = "Transcribe 当前选择的语音模型"
        report_default = DEFAULT_VOXT_REPORT
        run_one = lambda audio: transcribe_voxt(engine_bin, audio, args.lang)
        invocation = f"`Voxt transcribe --format txt --lang {args.lang}`"

    workdir = Path(tempfile.mkdtemp(prefix="wb-asr-eval-"))
    rows = []
    try:
        for case in corpus["cases"]:
            audio = workdir / f"{case['id']}.aiff"
            synthesize(case["text"], int(case.get("rate", 200)), audio)
            actual, elapsed = run_one(audio)
            error = cer(case["expected"], actual)
            apple = case.get("apple_baseline")
            apple_error = cer(case["expected"], apple) if apple is not None else None
            rows.append({
                "id": case["id"],
                "tags": case.get("tags", []),
                "expected": case["expected"],
                "output": actual,
                "cer": round(error, 4),
                "elapsed_s": round(elapsed, 2),
                "apple_baseline": apple,
                "apple_cer": round(apple_error, 4) if apple_error is not None else None,
            })
    finally:
        if args.keep_audio:
            print(f"audio_dir={workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)

    lines = [
        f"# 语音识别评测报告（{engine_label}）",
        "",
        f"- 语料：`{Path(args.corpus)}`",
        f"- 引擎：{engine_label} CLI (`{engine_bin}`)，模型：{model_label}",
        f"- 方法：macOS `say` 合成中文/中英混合测试音频，{invocation}；CER 去除空白与标点后按字符编辑距离计算。",
        "- Apple Speech 列为历史实测基线（同一文本、合成音频条件下），仅用于方向性对比。",
        "",
        f"| 用例 | Expected | {engine_label} 输出 | {engine_label} CER | {engine_label} 耗时 | Apple 基线 | Apple CER |",
        "|---|---|---|---:|---:|---|---:|",
    ]
    for row in rows:
        apple_out = row["apple_baseline"] or "-"
        apple_cer = "-" if row["apple_cer"] is None else f"{row['apple_cer']:.3f}"
        lines.append(
            f"| {row['id']} | {row['expected']} | {row['output']} | "
            f"{row['cer']:.3f} | {row['elapsed_s']:.2f}s | {apple_out} | {apple_cer} |"
        )
    avg = sum(r["cer"] for r in rows) / max(1, len(rows))
    apple_rows = [r for r in rows if r["apple_cer"] is not None]
    lines += ["", f"- {engine_label} 平均 CER：**{avg:.3f}**"]
    if apple_rows:
        avg_apple = sum(r["apple_cer"] for r in apple_rows) / len(apple_rows)
        lines.append(f"- Apple 基线平均 CER（{len(apple_rows)} 条）：**{avg_apple:.3f}**")
    lines.append("")
    report_path = Path(args.report or report_default)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"report={report_path}")
    print(f"avg_cer={avg:.3f}")
    if apple_rows:
        print(f"apple_avg_cer={sum(r['apple_cer'] for r in apple_rows)/len(apple_rows):.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
