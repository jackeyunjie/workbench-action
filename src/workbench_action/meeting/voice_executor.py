"""Executor for the meeting-v1 voice workflow pack (M01-M04).

- Never writes into AISI `aisi_board.db`. All meeting assets live in the private
  MeetingStore root; M04 only launches the local review-web loopback UI and opens
  it in the default browser, leaving the two human checkboxes untouched.
- M03 LLM summaries are loopback-only (refuse non-loopback URLs so meeting text
  cannot be exfiltrated by a spoken llm_url parameter).
- Full review URL with session token is written ONLY to a 0600 session record
  file (`review_url_file`), never returned in `detail` (which enters the evidence
  ledger) and never included in exception messages.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx

from workbench_action.meeting.aisi_bridge import default_aisi_db_path
from workbench_action.meeting.audio_utils import sha256_file
from workbench_action.meeting.moss import MossDiarizer
from workbench_action.meeting.speech_script import build_speech_script
from workbench_action.meeting.store import MeetingStore
from workbench_action.meeting.summary import (
    _is_loopback_url,
    build_deterministic_summary,
    build_llm_summary,
)


class MeetingWorkflowError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


_AUDIO_EXTS = (".wav", ".m4a", ".mp3", ".mp4", ".mov", ".caf", ".flac", ".ogg", ".aiff", ".m4v")


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dict(payload), f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _default_open_browser(url: str) -> bool:
    try:
        p = subprocess.run(["open", url], capture_output=True, text=True, timeout=15, check=False)
        return p.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _redact_tokens(text: str) -> str:
    s = re.sub(r"token=[A-Za-z0-9_\-]+", "token=[REDACTED]", text or "")
    return s[-300:]


class MeetingWorkflowExecutor:
    def __init__(
        self,
        *,
        store_root: Path | str | None = None,
        diarizer_factory: Callable[[], Any] | None = None,
        open_browser_fn: Callable[[str], bool] | None = None,
        default_aisi_db: Path | str | None = None,
        python_bin: str | None = None,
        server_startup_timeout_s: float = 10.0,
    ):
        self.store_root = Path(store_root).expanduser() if store_root else None
        self._diarizer_factory = diarizer_factory or (lambda: MossDiarizer())
        self._open_browser = open_browser_fn or _default_open_browser
        self.default_aisi_db = Path(default_aisi_db).expanduser() if default_aisi_db else default_aisi_db_path()
        self.python_bin = python_bin or sys.executable
        self.server_startup_timeout_s = float(server_startup_timeout_s)
        self._children: dict[int, subprocess.Popen] = {}
        self._mexec_dir = Path(__file__).resolve()

    def _open_store(self) -> MeetingStore:
        return MeetingStore(root_dir=self.store_root)

    def __call__(self, workflow, run_id: str, input_hash: str) -> Mapping[str, Any]:
        entry = workflow.entry
        if entry == "MEETING_SEARCH":
            return self._m01(workflow)
        if entry == "MEETING_INGEST":
            return self._m02(workflow)
        if entry == "MEETING_SUMMARIZE":
            return self._m03(workflow, run_id)
        if entry == "MEETING_OPEN_REVIEW":
            return self._m04(workflow, run_id)
        if entry == "MEETING_SPEECH_SCRIPT":
            return self._m05(workflow, run_id)
        raise MeetingWorkflowError("ERR_MEETING_UNSUPPORTED_ENTRY", str(entry))

    def _m01(self, workflow) -> Mapping[str, Any]:
        inputs = workflow.workflow_input
        query = str(inputs.get("query") or "").strip()
        status = str(inputs.get("status") or "").strip()
        limit = max(1, min(100, int(inputs.get("limit") or 10)))
        store = self._open_store()
        try:
            rows = store.list_meetings(query=query or None, status=status or None, limit=limit)
            db_path = store.db_path
        finally:
            store.close()

        results = [
            {
                "meeting_id": r["meeting_id"], "title": r["title"], "status": r["status"],
                "duration_s": r["duration_s"], "retry_count": r["retry_count"],
            }
            for r in rows
        ]
        q_lower = query.lower()
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        ok_all = True
        try:
            for item in results:
                row = conn.execute(
                    "SELECT title, status FROM meetings WHERE meeting_id=?", (item["meeting_id"],)
                ).fetchone()
                if row is None or row["title"] != item["title"] or row["status"] != item["status"]:
                    ok_all = False
                    break
                if status and row["status"] != status:
                    ok_all = False
                    break
                if q_lower:
                    texts = [row["title"]]
                    srow = conn.execute(
                        "SELECT summary_text FROM meetings WHERE meeting_id=?", (item["meeting_id"],)
                    ).fetchone()
                    if srow:
                        texts.append(srow["summary_text"] or "")
                    for seg in conn.execute(
                        "SELECT text FROM segments WHERE meeting_id=?", (item["meeting_id"],)
                    ).fetchall():
                        texts.append(seg["text"] or "")
                    if not any(q_lower in t.lower() for t in texts):
                        ok_all = False
                        break
        finally:
            conn.close()

        return {
            "detail": {
                "count": len(results), "query": query, "status_filter": status, "results": results,
            },
            "readback": {
                "verified": ok_all,
                "independent": True,
                "method": "fresh read-only sqlite connection row & query-match check",
                "results_checked": len(results),
            },
        }

    def _m02(self, workflow) -> Mapping[str, Any]:
        inputs = workflow.workflow_input
        audio_raw = str(inputs.get("audio_path") or "").strip()
        if not audio_raw:
            raise MeetingWorkflowError("ERR_MEETING_AUDIO_INVALID", "audio_path is required")
        audio_path = Path(audio_raw).expanduser()
        if not audio_path.is_file() or audio_path.suffix.lower() not in _AUDIO_EXTS or audio_path.stat().st_size <= 0:
            raise MeetingWorkflowError("ERR_MEETING_AUDIO_INVALID", f"not a readable supported audio/video file: {audio_path.name}")
        title = str(inputs.get("title") or "").strip() or audio_path.stem
        mid_in = str(inputs.get("meeting_id") or "").strip() or None

        store = self._open_store()
        diarizer = None
        try:
            try:
                m = store.create_from_audio(audio_path, title, meeting_id=mid_in, source_kind="voice")
            except ValueError as exc:
                raise MeetingWorkflowError("ERR_MEETING_INVALID_MEETING_ID", str(exc)) from exc
            mid = m["meeting_id"]
            diarizer = self._diarizer_factory()
            bundle = store.transcribe_meeting(mid, diarizer)
            db_path = store.db_path
            mstatus = bundle["meeting"]["status"]
            last_err = bundle["meeting"].get("last_error") or ""
        finally:
            if diarizer is not None and callable(getattr(diarizer, "close", None)):
                try:
                    diarizer.close()
                except Exception:  # noqa: BLE001
                    pass
            store.close()

        seg_count = 0
        wav_ok = False
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        try:
            row = conn.execute(
                "SELECT status, audio_path, audio_sha256 FROM meetings WHERE meeting_id=?", (mid,)
            ).fetchone()
            cnt = conn.execute("SELECT COUNT(*) AS n FROM segments WHERE meeting_id=?", (mid,)).fetchone()["n"]
            seg_count = int(cnt)
            if mstatus == "ready" and row and row["status"] == "ready" and seg_count > 0:
                wav_p = Path(row["audio_path"])
                if wav_p.is_file() and sha256_file(wav_p) == row["audio_sha256"]:
                    wav_ok = True
        finally:
            conn.close()

        speakers = sorted({s["speaker_label"] for s in (bundle.get("segments") or [])}) if mstatus == "ready" else []
        verified = bool(mstatus == "ready" and wav_ok and seg_count > 0)
        return {
            "detail": {
                "meeting_id": mid,
                "status": mstatus,
                "segment_count": seg_count,
                "speakers": speakers,
                "audio_path": str(audio_path),
                "last_error": last_err,
            },
            "readback": {
                "verified": verified,
                "independent": True,
                "method": "fresh read-only sqlite status/segment count + stored WAV sha256",
                "segment_count_verified": seg_count,
                "wav_sha256_verified": wav_ok,
            },
        }

    def _m03(self, workflow, run_id: str) -> Mapping[str, Any]:
        import hashlib

        inputs = workflow.workflow_input
        mid = str(inputs.get("meeting_id") or "").strip()
        if not mid:
            raise MeetingWorkflowError("ERR_MEETING_ID_REQUIRED", "meeting_id is required")
        llm_url = str(inputs.get("llm_url") or "").strip()
        llm_model = str(inputs.get("llm_model") or "").strip()
        if llm_url and not _is_loopback_url(llm_url):
            raise MeetingWorkflowError("ERR_MEETING_NON_LOOPBACK_LLM", "voice meeting summary allows loopback LLM only")

        store = self._open_store()
        try:
            bundle = store.get_meeting_bundle(mid)
            if bundle is None:
                raise MeetingWorkflowError("ERR_MEETING_NOT_FOUND", mid)
            if bundle["meeting"]["status"] != "ready":
                raise MeetingWorkflowError("ERR_MEETING_NOT_READY", f"status={bundle['meeting']['status']}")
            if llm_url:
                summ = build_llm_summary(
                    bundle["segments"], base_url=llm_url, model=llm_model or "local-model",
                    timeout_s=300.0, speaker_names=bundle["speaker_names"],
                )
            else:
                summ = build_deterministic_summary(bundle["segments"], bundle["speaker_names"])
            saved = store.save_summary(
                mid, summ["summary_text"], summ["items"],
                model_label=summ["model_label"], source=summ["source"],
                cloud_llm_used=summ["cloud_llm_used"], rejected_citations=summ["rejected_citations"],
            )
            db_path = store.db_path
        finally:
            store.close()

        items = saved["items"]
        summary_text = summ["summary_text"]
        summ_dir = Path(store.root_dir) / "summaries"
        summ_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(summ_dir, 0o700)
        summary_path = summ_dir / f"{mid}-{run_id}.summary.txt"
        fd = os.open(str(summary_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(summary_text)
        os.chmod(summary_path, 0o600)
        summary_sha = hashlib.sha256(summary_text.encode("utf-8")).hexdigest()
        verified = False
        items_verified = 0
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        try:
            mrow = conn.execute(
                "SELECT summary_text, cloud_llm_used FROM meetings WHERE meeting_id=?", (mid,)
            ).fetchone()
            irows = conn.execute("SELECT segment_indices FROM items WHERE meeting_id=?", (mid,)).fetchall()
            items_verified = len(irows)
            idx_ok = True
            for r in irows:
                try:
                    idxs = json.loads(r["segment_indices"])
                except ValueError:
                    idx_ok = False
                    break
                if not isinstance(idxs, list) or not idxs or not all(isinstance(x, int) for x in idxs):
                    idx_ok = False
                    break
            verified = bool(mrow and mrow["summary_text"] == summary_text and items_verified == len(items) and idx_ok)
        finally:
            conn.close()

        return {
            "detail": {
                "meeting_id": mid,
                "model_label": summ["model_label"],
                "cloud_llm_used": summ["cloud_llm_used"],
                "rejected_citations": saved["rejected_citations"],
                "item_count": len(items),
                "summary_text_sha256": summary_sha,
                "text_sha256": summary_sha,
                "summary_chars": len(summary_text),
                "summary_file": str(summary_path),
                "note": "摘要正文存于 0600 私有文件 summary_file（不入证据账本），候选仅存私有库，未写入 AISI；可用 M04 打开审核确认网页人工确认。",
            },
            "readback": {
                "verified": verified,
                "independent": True,
                "method": "fresh read-only sqlite summary_text and cited items count check",
                "items_verified": items_verified,
            },
        }

    def _m05(self, workflow, run_id: str) -> Mapping[str, Any]:
        inputs = workflow.workflow_input
        mid = str(inputs.get("meeting_id") or "").strip()
        if not mid:
            raise MeetingWorkflowError("ERR_MEETING_ID_REQUIRED", "meeting_id is required")
        try:
            max_chars = int(inputs.get("max_chars") or 260)
        except (TypeError, ValueError):
            max_chars = 260

        store = self._open_store()
        try:
            bundle = store.get_meeting_bundle(mid)
            if bundle is None:
                raise MeetingWorkflowError("ERR_MEETING_NOT_FOUND", mid)
            if bundle["meeting"]["status"] != "ready":
                raise MeetingWorkflowError("ERR_MEETING_NOT_READY", f"status={bundle['meeting']['status']}")
            out = build_speech_script(
                bundle["segments"], speaker_names=bundle["speaker_names"], max_chars=max_chars,
            )
            root = Path(store.root_dir)
        finally:
            store.close()

        sdir = root / "scripts"
        sdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(sdir, 0o700)
        script_path = sdir / f"{mid}-{run_id}.script.txt"
        fd = os.open(str(script_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(out["script_text"])
        os.chmod(script_path, 0o600)

        import stat as _stat
        re_text = script_path.read_text("utf-8")
        import hashlib as _hashlib
        re_sha = _hashlib.sha256(re_text.encode("utf-8")).hexdigest()
        verified = bool(
            re_text == out["script_text"]
            and re_sha == out["text_sha256"]
            and len(re_text) >= 10
            and _stat.S_IMODE(script_path.stat().st_mode) == 0o600
        )
        return {
            "detail": {
                "meeting_id": mid,
                "script_file": str(script_path),
                "script_sha256": out["script_sha256"],
                "text_sha256": out["text_sha256"],
                "char_count": out["char_count"],
                "max_chars": out["max_chars"],
                "model_label": out["model_label"],
                "note": "纯函数离线口播稿正文存于 0600 私有文件 script_file（不入账本），未调用 LLM，未写 AISI；可直接交 V03/V04 配音成片。",
            },
            "readback": {
                "verified": verified,
                "independent": True,
                "method": "fresh disk read + sha256 and 0600 mode check of speech script",
                "recomputed_sha256": re_sha,
            },
        }

    def _m04(self, workflow, run_id: str) -> Mapping[str, Any]:
        inputs = workflow.workflow_input
        mid = str(inputs.get("meeting_id") or "").strip()
        if not mid:
            raise MeetingWorkflowError("ERR_MEETING_ID_REQUIRED", "meeting_id is required")
        aisi_db_arg = str(inputs.get("aisi_db") or "").strip()
        aisi_db = Path(aisi_db_arg).expanduser() if aisi_db_arg else Path(self.default_aisi_db)
        if not aisi_db.is_file():
            raise MeetingWorkflowError("ERR_AISI_DB_NOT_FOUND", str(aisi_db))
        open_browser = inputs.get("open_browser", True) is not False
        timeout_s = max(60.0, min(7200.0, float(inputs.get("timeout_s") or 1800.0)))

        store = self._open_store()
        try:
            if store.get_meeting(mid) is None:
                raise MeetingWorkflowError("ERR_MEETING_NOT_FOUND", mid)
            root = store.root_dir
        finally:
            store.close()

        sess_dir = root / "review_sessions"
        sess_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(sess_dir, 0o700)
        rec_path = sess_dir / f"{mid}.json"
        log_path = sess_dir / f"{mid}.server.log"

        url = ""
        reused = False
        pid = 0
        port = 0

        if rec_path.is_file():
            try:
                old = json.loads(rec_path.read_text("utf-8"))
                old_pid = int(old.get("pid") or 0)
                old_url = str(old.get("url") or "")
                if old_pid in self._children:
                    self._children[old_pid].poll()  # reap zombie before os.kill(pid, 0)
                alive = old_pid > 0
                if alive:
                    try:
                        os.kill(old_pid, 0)
                    except OSError:
                        alive = False
                if alive and old_url.startswith("http://127.0.0.1:"):
                    with httpx.Client(trust_env=False, timeout=3.0) as client:
                        r = client.get(old_url)
                        if r.status_code == 200 and "审核确认" in r.text:
                            url, pid, reused = old_url, old_pid, True
                            port = int(old.get("port") or old_url.split(":")[2].split("/")[0])
            except Exception:  # noqa: BLE001 - reuse probe failure falls through to fresh start
                reused = False

        if not reused:
            cmd = [
                self.python_bin, "-m", "workbench_action.meeting.cli",
            ]
            if self.store_root is not None:
                cmd += ["--store-home", str(root)]
            cmd += [
                "review-web", "--meeting", mid, "--port", "0", "--no-open",
                "--timeout-s", str(int(timeout_s)), "--aisi-db", str(aisi_db.resolve()),
            ]
            import workbench_action
            src_root = str(Path(workbench_action.__file__).resolve().parent.parent)
            env = dict(os.environ)
            env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            env["AISI_BOARD_DB"] = str(aisi_db.resolve())

            fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                log_file = os.fdopen(fd, "w", encoding="utf-8")
                try:
                    proc = subprocess.Popen(
                        cmd, stdout=log_file, stderr=subprocess.STDOUT,
                        start_new_session=True, close_fds=True, env=env,
                    )
                finally:
                    log_file.close()
            except OSError as exc:
                raise MeetingWorkflowError("ERR_MEETING_REVIEW_SERVER_FAILED", f"spawn failed: {exc.strerror}") from exc
            self._children[proc.pid] = proc

            serving = None
            deadline = time.time() + self.server_startup_timeout_s
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    raw_log = log_path.read_text("utf-8", errors="replace")
                except OSError:
                    raw_log = ""
                try:
                    whole = json.loads(raw_log.strip())
                    candidates = [whole]
                except ValueError:
                    candidates = []
                    for line in raw_log.splitlines():
                        line = line.strip()
                        if not line.startswith("{"):
                            continue
                        try:
                            candidates.append(json.loads(line))
                        except ValueError:
                            continue
                for obj in candidates:
                    if obj.get("status") == "serving" and obj.get("url"):
                        serving = obj
                        break
                if serving:
                    break
                time.sleep(0.1)

            if not serving:
                try:
                    tail = _redact_tokens(log_path.read_text("utf-8", errors="replace"))
                except OSError:
                    tail = ""
                raise MeetingWorkflowError("ERR_MEETING_REVIEW_SERVER_FAILED", f"server did not become ready: {tail}")

            url = str(serving["url"])
            pid = int(serving.get("pid") or proc.pid)
            port = int(url.split(":")[2].split("/")[0])
            _atomic_json(rec_path, {
                "meeting_id": mid, "pid": pid, "port": port, "url": url,
                "started_at": time.time(), "timeout_s": timeout_s,
            })

        browser_open_ok = False
        if open_browser:
            try:
                browser_open_ok = bool(self._open_browser(url))
            except Exception:  # noqa: BLE001
                browser_open_ok = False

        with httpx.Client(trust_env=False, timeout=5.0) as client:
            r = client.get(url)
            html_ok = r.status_code == 200 and "审核确认" in r.text and "human_reviewed" in r.text and mid in r.text

        base_url = f"http://127.0.0.1:{port}"
        return {
            "detail": {
                "meeting_id": mid,
                "review_base_url": base_url,
                "review_url_file": str(rec_path),
                "pid": pid,
                "port": port,
                "reused_existing_session": reused,
                "browser_open_ok": browser_open_ok,
                "note": (
                    "完整带 token 的审核链接保存在 0600 私有文件 review_url_file 中（已尽量在默认浏览器打开），"
                    "未写入证据账本。网页内须人工勾选 human_reviewed 与 confirm_target_db 后才会写入 AISI；"
                    "点页面关闭按钮或服务超时后服务自动退出。"
                ),
            },
            "readback": {
                "verified": bool(html_ok),
                "independent": True,
                "method": "fresh loopback HTTP GET of review-web page (trust_env=False)",
                "http_status": int(r.status_code),
                "browser_open_ok": browser_open_ok,
                "reused_existing_session": reused,
            },
        }
