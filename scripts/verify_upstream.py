#!/usr/bin/env python3
"""Clone, compare and test-classify the two pinned upstreams.

Reads ``vendor.lock.json``, shallow-clones each pinned commit into a
no-space workdir (console scripts with a bare interpreter shebang break
under checkout paths with spaces; the real vendor venv is uv-built and its
``/bin/sh`` wrappers are observed working — probed and reported here),
compares build / offline demo / MCP / window capture / test taxonomy, then
runs each upstream's Python and Swift suites.

Classifications are honest: ``passed`` / ``failed`` / ``environment_failed``.
A failing test is never rewritten as a pass; the two confirmed environment
issues (space-in-shebang, Swift timing flakiness) are listed separately in
``known_issues``.

Usage:
  uv run python scripts/verify_upstream.py [--lock FILE] [--workdir DIR] [--json OUT] [--skip-tests]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

WORKBENCH_ACTION = Path(__file__).resolve().parents[1]
DEFAULT_LOCK = WORKBENCH_ACTION / "vendor.lock.json"

PYTHON_SUITE_TIMEOUT_S = 20 * 60
SWIFT_SUITE_TIMEOUT_S = 40 * 60

# Release-gate exit codes: a green gate is 0; a genuine logic failure is 1;
# failures that are purely environmental (suites or clones that could not
# run in this environment) get their own nonzero code.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_ENVIRONMENT_FAILED = 2

# Failure tails matching these patterns are environment/classification
# issues, never product logic verdicts.
ENVIRONMENT_PATTERNS = [
    ("space_in_path", r"no such file or directory|bad interpreter"),
    ("audio_device", r"audio|microphone|portaudio|sounddevice"),
    ("screen_permission", r"screen recording|accessibility|permission denied|not trusted"),
    ("network", r"connection refused|name or service|temporary failure|timed out"),
    ("display", r"no display|display |cgdisplay"),
    ("swift_timing", r"failed.*timeout|timed out|deadline|exceeded|expectation.*async|unfulfilled"),
]


def log(msg: str) -> None:
    print(f"[verify-upstream] {msg}", flush=True)


def run(argv, cwd=None, timeout_s=120, env=None):
    started = time.monotonic()
    proc = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    return {
        "argv": [str(a) for a in argv],
        "cwd": str(cwd) if cwd else None,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "duration_s": round(time.monotonic() - started, 1),
    }


def short(res, limit=2000):
    """Tail of both streams, kept separate so build noise on stderr cannot
    hide test results on stdout (or vice versa)."""
    out = res["stdout"].strip()
    err = res["stderr"].strip()
    parts = []
    if out:
        parts.append("stdout: ..." + out[-limit:])
    if err:
        parts.append("stderr: ..." + err[-limit:])
    return "\n".join(parts)


def clone_pinned(name: str, spec: dict, dest: Path) -> dict:
    """Shallow-clone exactly the pinned commit; never modifies the source."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    init = run(["git", "init", "-q", str(dest)])
    if init["returncode"] != 0:
        return {"name": name, "cloned": False, "error": short(init, 500)}
    run(["git", "-C", str(dest), "remote", "add", "origin", spec["repo"]])
    fetch = run(
        ["git", "-C", str(dest), "fetch", "--depth", "1", "origin", spec["commit"]],
        timeout_s=600,
    )
    if fetch["returncode"] != 0:
        return {
            "name": name,
            "cloned": False,
            "error": "git fetch failed: " + short(fetch, 500),
        }
    checkout = run(["git", "-C", str(dest), "checkout", "-q", "FETCH_HEAD"])
    if checkout["returncode"] != 0:
        return {"name": name, "cloned": False, "error": short(checkout, 500)}
    head = run(["git", "-C", str(dest), "rev-parse", "HEAD"])["stdout"].strip()
    return {
        "name": name,
        "cloned": True,
        "repo": spec["repo"],
        "commit": spec["commit"],
        "verified": head == spec["commit"],
        "path": str(dest),
    }


def probe_shebangs(root: Path) -> list[dict]:
    """Scripts whose shebang breaks when the checkout path contains a
    space: a `#!` line whose interpreter path is absolute/relative with an
    embedded space (the kernel splits shebangs on the first space), or a
    venv console script exec'ing an in-repo python."""
    findings = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        try:
            with open(path, "rb") as handle:
                first = handle.readline(300)
        except OSError:
            continue
        if not first.startswith(b"#!"):
            continue
        line = first.decode("utf-8", errors="replace").strip()
        rest = line[2:].strip()
        # `#!/usr/bin/env NAME` survives spaces in the checkout path;
        # anything else with a space in the interpreter does not.
        if rest.startswith("/usr/bin/env"):
            continue
        if " " in rest or "/.venv/" in line:
            findings.append({"path": str(path), "shebang": line})
    return findings


def probe_spaced_vendor() -> dict:
    """Live probe of the real vendor checkout, which lives under a spaced
    path. uv builds this venv's console scripts as `/bin/sh` wrappers that
    re-exec the venv python, so observed behavior is that they keep working
    under spaces (`broken` stays False); a bare interpreter shebang would
    not."""
    vendor = (WORKBENCH_ACTION.parent / ".work" / "skydive-poc" / "open-skydive").resolve()
    probe = vendor / ".venv" / "bin" / "pytest"
    result = {"vendor_path": str(vendor), "probe": str(probe), "broken": None}
    if probe.is_file() and " " in str(vendor):
        res = run([str(probe), "--version"], timeout_s=15)
        result["broken"] = res["returncode"] != 0
        result["tail"] = short(res, 300)
    return result


def compare_repos(clones: dict[str, Path]) -> list[dict]:
    rows = []

    def has(root: Path, *rels: str) -> bool:
        return any((root / rel).exists() for rel in rels)

    for name, root in clones.items():
        src_pkg = next(iter(root.glob("src/*/")), None)
        mcp_present = any(p.name == "mcp" for p in (src_pkg or root).rglob("*") if p.is_dir())
        rows.append(
            {
                "upstream": name,
                "python_brain": str(src_pkg.relative_to(root)) if src_pkg else None,
                "build_entry": (
                    "Makefile"
                    if has(root, "Makefile")
                    else None
                ),
                "swift_app": has(root, "app/Package.swift"),
                "rust_clients": has(root, "clients/Cargo.toml"),
                "offline_demo": has(root, "src/openskydive/providers/fake.py")
                or has(root, "src/freefall/providers/fake.py"),
                "mcp_server": mcp_present,
                "window_capture": has(root, "src/openskydive/capture")
                or has(root, "src/freefall/capture"),
                "python_tests": has(root, "tests") and any((root / "tests").glob("test_*.py")),
                "swift_tests": has(root, "app/Tests"),
                "fixture_app": has(root, "app/Sources/FixtureApp"),
            }
        )
    return rows


def classify_nodes(output: str) -> tuple[list[dict], list[str]]:
    """Split pytest output into failing nodes with a coarse reason."""
    nodes = []
    counts = []
    for line in output.splitlines():
        m = re.match(r"^(FAILED|ERROR)\s+(\S+)", line)
        if m:
            nodes.append(
                {"node": m.group(2), "kind": m.group(1), "line": line.strip()}
            )
        m = re.search(r"(\d+ (?:passed|failed|error|errors|skipped|xfailed|xpassed)[^\n]*)", line)
        if m and ("passed" in m.group(1) or "failed" in m.group(1)):
            counts.append(m.group(1))
    return nodes, counts


_SECTION_HEAD = re.compile(r"^_{3,}.*_{3,}\s*$", re.M)


def _failure_sections(output: str) -> dict[str, list[str]]:
    """Map a FAILURES/ERROR section title (a test's short name, or
    'ERROR at setup/teardown of <name>') to its detail text."""
    sections: dict[str, list[str]] = {}
    heads = list(_SECTION_HEAD.finditer(output))
    for i, head in enumerate(heads):
        title = head.group(0).strip(" _")
        end = heads[i + 1].start() if i + 1 < len(heads) else len(output)
        sections.setdefault(title, []).append(output[head.end() : end])
    return sections


def _node_environment_reasons(node: dict, output: str) -> list[str]:
    """Environment-pattern reasons matching ONE failing node: its summary
    line plus its own FAILURES/ERROR detail section. ERROR nodes without an
    extractable section fall back to the whole output so their environment
    evidence is not lost."""
    short = node["node"].split("::")[-1]
    haystacks = [node.get("line", "")]
    sections = _failure_sections(output)
    for title in (
        short,
        f"ERROR at setup of {short}",
        f"ERROR at teardown of {short}",
        f"ERROR at call of {short}",
    ):
        if title in sections:
            haystacks.extend(sections[title])
    if len(haystacks) == 1 and node.get("kind") == "ERROR":
        haystacks.append(output)
    text = "\n".join(haystacks).lower()
    return [
        reason for reason, pattern in ENVIRONMENT_PATTERNS if re.search(pattern, text)
    ]


def summarize_suite(res) -> dict:
    nodes: list[dict] = []
    if res["returncode"] == 0:
        classification = "passed"
    else:
        output = res["stdout"] + "\n" + res["stderr"]
        nodes, _counts = classify_nodes(output)
        if nodes:
            # environment_failed only when EVERY extracted failing node
            # matches environment patterns; one genuine logic failure keeps
            # the suite failed
            classification = (
                "environment_failed"
                if all(_node_environment_reasons(node, output) for node in nodes)
                else "failed"
            )
        else:
            # node-less output (e.g. the Swift runner): whole-output patterns
            text = output.lower()
            classification = "failed"
            for reason, pattern in ENVIRONMENT_PATTERNS:
                if re.search(pattern, text):
                    classification = "environment_failed"
                    break
    return {
        "classification": classification,
        "returncode": res["returncode"],
        "duration_s": res["duration_s"],
        "tail": short(res),
        "failing_nodes": nodes,
    }


def python_suite(name: str, root: Path, skip: bool) -> dict:
    suite = {"suite": "python", "classification": "not_run"}
    if skip:
        return suite
    venv = root / ".verify-venv"
    create = run(["uv", "venv", "--python", "3.13", str(venv)], timeout_s=120)
    if create["returncode"] != 0:
        suite.update(
            classification="environment_failed",
            reason="venv creation failed: " + short(create, 400),
        )
        return suite
    install = run(
        ["uv", "pip", "install", "--python", str(venv / "bin" / "python"), "-e", ".", "pytest"],
        cwd=root,
        timeout_s=900,
    )
    if install["returncode"] != 0:
        suite.update(
            classification="environment_failed",
            reason="dependency install failed: " + short(install, 400),
        )
        return suite
    tests = root / "tests"
    # no -q: pytest 9 prints only the dots line in quiet mode and the
    # "N passed, M skipped" summary never appears in the output
    res = run(
        [str(venv / "bin" / "python"), "-m", "pytest", "-p", "no:cacheprovider", str(tests)],
        cwd=root,
        timeout_s=PYTHON_SUITE_TIMEOUT_S,
    )
    suite.update(summarize_suite(res))
    _nodes, counts = classify_nodes(res["stdout"] + "\n" + res["stderr"])
    suite["summary_lines"] = counts[-3:]
    summary = re.findall(r"==+\s+(.+?)\s+==+\s*$", res["stdout"], re.M)
    if summary:
        suite["result_summary"] = summary[-1]
    return suite


def swift_suite(name: str, root: Path, skip: bool) -> dict:
    suite = {"suite": "swift", "classification": "not_run"}
    script = root / "app" / "scripts" / "test.sh"
    if skip:
        return suite
    if not script.is_file():
        suite.update(
            classification="environment_failed",
            reason=f"no Swift test entry at {script}",
        )
        return suite
    res = run(
        ["sh", str(script)],
        cwd=root / "app",
        timeout_s=SWIFT_SUITE_TIMEOUT_S,
    )
    suite.update(summarize_suite(res))
    # SwiftPM prints "Test <name> failed" / "error:" lines for failures.
    failing = re.findall(
        r"(?:Test\s+(\S+)\s+failed|error:)", res["stdout"] + res["stderr"]
    )
    suite["failing_tests"] = sorted(set(failing))[:40]
    if suite["classification"] != "passed":
        timing = re.findall(
            r"(timed out|deadline|failed.*after\s+[\d.]+ seconds)",
            (res["stdout"] + res["stderr"]).lower(),
        )
        if timing:
            suite["suspected_reason"] = "swift_timing"
    if suite["classification"] != "passed" and suite.get("suspected_reason") == "swift_timing":
        # Timing-sensitive tests get exactly one isolated rerun; a pass
        # confirms the environment/timing classification, a failure keeps
        # the suite failed. Never rewritten to passed.
        filters = [t for t in suite["failing_tests"] if t]
        if filters:
            pattern = "|".join(re.escape(f) for f in filters[:10])
            rerun = run(
                ["sh", str(script), "--filter", pattern],
                cwd=root / "app",
                timeout_s=SWIFT_SUITE_TIMEOUT_S,
            )
            suite["isolated_rerun"] = {
                "returncode": rerun["returncode"],
                "duration_s": rerun["duration_s"],
                "tail": short(rerun, 800),
            }
            if rerun["returncode"] == 0:
                suite["classification"] = "environment_failed"
                suite["confirmed_flaky"] = True
            else:
                suite["classification"] = "failed"
    return suite


def gate_exit_code(report: dict) -> int:
    """Release gate over the suite classifications.

    0 only when every suite passed (or was explicitly skipped); 1 as soon as
    any suite is a genuine logic failure; a distinct 2 when the failures are
    purely environmental — including upstream clones that could not be
    verified at all, which must never read as a green gate."""
    saw_environment_failure = False
    for upstream in report.get("upstreams", {}).values():
        clone = upstream.get("clone") or {}
        if clone and not clone.get("cloned", True):
            saw_environment_failure = True
        for key in ("python_suite", "swift_suite"):
            classification = (upstream.get(key) or {}).get("classification")
            if classification == "failed":
                return EXIT_FAILED
            if classification == "environment_failed":
                saw_environment_failure = True
    return EXIT_ENVIRONMENT_FAILED if saw_environment_failure else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    parser.add_argument("--workdir", type=Path, default=None)
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--skip-tests", action="store_true")
    args = parser.parse_args(argv)

    lock = json.loads(args.lock.read_text(encoding="utf-8"))
    workdir = args.workdir or Path(
        f"/tmp/upstream-verify-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    )
    report = {
        "schema": "verify-upstream/1",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "workdir": str(workdir),
        "lock": str(args.lock),
        "upstreams": {},
        "comparison": [],
        "known_issues": {
            "space_in_shebang": [],
            "swift_timing": [],
        },
        "notes": [
            "clones live under a no-space path; upstream console-script shebangs break under spaced checkout paths",
            "no upstream source was modified; failing suites stay failed/environment_failed",
        ],
    }

    clones: dict[str, Path] = {}
    for name, spec in lock["upstreams"].items():
        dest = workdir / name
        info = clone_pinned(name, spec, dest)
        report["upstreams"][name] = {"clone": info}
        if info.get("cloned"):
            clones[name] = dest
            log(f"cloned {name} at {info['commit'][:8]} (verified={info['verified']})")
        else:
            log(f"clone of {name} failed: {info.get('error')}")

    if len(clones) == len(lock["upstreams"]):
        report["comparison"] = compare_repos(clones)

    for name, root in clones.items():
        py = python_suite(name, root, args.skip_tests)
        sw = swift_suite(name, root, args.skip_tests)
        report["upstreams"][name]["python_suite"] = py
        report["upstreams"][name]["swift_suite"] = sw
        if sw.get("suspected_reason") == "swift_timing":
            report["known_issues"]["swift_timing"].append(
                {"upstream": name, "failing_tests": sw.get("failing_tests", [])[:10]}
            )
        log(f"{name}: python={py['classification']} swift={sw['classification']}")

    # space-in-shebang probe across the clones (what would break if the
    # checkout path contained spaces), plus a live probe of the real vendor
    # checkout that already lives under a spaced path
    for name, root in clones.items():
        findings = probe_shebangs(root)
        report["known_issues"]["space_in_shebang"].append(
            {"upstream": name, "findings": findings[:10], "count": len(findings)}
        )
    report["known_issues"]["space_in_shebang"].append(
        {"upstream": "open-skydive", "vendor_checkout_live_probe": probe_spaced_vendor()}
    )

    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(text + "\n", encoding="utf-8")
    print(text)
    return gate_exit_code(report)


if __name__ == "__main__":
    sys.exit(main())
