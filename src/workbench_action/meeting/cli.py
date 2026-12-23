"""CLI for local AISI meeting audio ingestion, diarization, cited summary, and export."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

from .aisi_bridge import (
    AisiBridgeError,
    AisiReadOnlyBridge,
    bind_speaker_to_seat_code,
    default_aisi_db_path,
    export_aisi_archive_bundle,
)
from .aisi_commit import AisiCommitError, commit_review_to_aisi, write_review_sheet
from .audio_utils import AudioProcessError
from .decision_dashboard import write_dashboard_outputs
from .decision_projection import project_from_aisi
from .moss import DEFAULT_MOSS_BIN, MeetingTranscribeError, MossDiarizer
from .recorder import RecordError, list_input_devices, record_audio_clip
from .store import MeetingStore
from .summary import MeetingSummaryError, build_deterministic_summary, build_llm_summary


def _store(args: argparse.Namespace) -> MeetingStore:
    return MeetingStore(root_dir=Path(args.store_home).expanduser() if args.store_home else None)


def _diarizer(args: argparse.Namespace) -> MossDiarizer:
    url = getattr(args, "moss_url", None)
    if url:
        return MossDiarizer(base_url=url)
    return MossDiarizer()


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_status(args: argparse.Namespace) -> int:
    model_dir = Path(
        args.model_dir
        or os.environ.get("AISI_MOSS_MODEL_DIR")
        or (Path.home() / ".local/share/aisi-meetings/models/moss-native-pinned")
    ).expanduser()
    bin_path = Path(args.server_bin or os.environ.get("AISI_MOSS_SERVER_BIN") or DEFAULT_MOSS_BIN)
    weights = list(model_dir.glob("*.safetensors"))
    info = {
        "server_bin": str(bin_path),
        "server_bin_ok": bin_path.is_file(),
        "model_dir": str(model_dir),
        "model_weights_ok": bool(weights),
        "weights_files": [w.name for w in weights],
        "default_aisi_db": str(default_aisi_db_path()),
        "default_aisi_db_exists": default_aisi_db_path().is_file(),
    }
    info["ready"] = bool(info["server_bin_ok"] and info["model_weights_ok"])
    _print_json(info)
    return 0 if info["ready"] else 1


def cmd_ingest(args: argparse.Namespace) -> int:
    store = _store(args)
    diarizer = _diarizer(args)
    try:
        m = store.create_from_audio(
            args.audio, args.title or Path(args.audio).stem,
            aisi_meeting_id=args.aisi_meeting_id,
        )
        bundle = store.transcribe_meeting(m["meeting_id"], diarizer)
        status = bundle["meeting"]["status"] if bundle else "failed"
        summary_out = {
            "meeting_id": m["meeting_id"],
            "status": status,
            "audio_path": bundle["meeting"]["audio_path"] if bundle else m["audio_path"],
            "audio_sha256": m["audio_sha256"],
            "last_error": bundle["meeting"]["last_error"] if bundle else "unknown",
            "segment_count": len(bundle["segments"]) if bundle else 0,
            "speakers": sorted({s["speaker_label"] for s in bundle["segments"]}) if bundle else [],
            "items_count": len(bundle["items"]) if bundle else 0,
            "items": bundle["items"] if bundle else [],
        }
        _print_json(summary_out)
        return 0 if status == "ready" else 1
    except (AudioProcessError, AisiBridgeError) as exc:
        _print_json({"status": "error", "code": exc.code, "message": str(exc)})
        return 1
    finally:
        if not args.keep_server:
            diarizer.close()
        store.close()


def cmd_retry(args: argparse.Namespace) -> int:
    store = _store(args)
    diarizer = _diarizer(args)
    try:
        bundle = store.retry_transcription(args.meeting, diarizer)
        st = bundle["meeting"]["status"]
        _print_json({
            "meeting_id": args.meeting, "status": st,
            "retry_count": bundle["meeting"]["retry_count"],
            "last_error": bundle["meeting"]["last_error"],
            "audio_path": bundle["meeting"]["audio_path"],
            "segment_count": len(bundle["segments"]),
        })
        return 0 if st == "ready" else 1
    finally:
        if not args.keep_server:
            diarizer.close()
        store.close()


def cmd_show(args: argparse.Namespace) -> int:
    store = _store(args)
    try:
        bundle = store.get_meeting_bundle(args.meeting)
        if bundle is None:
            _print_json({"status": "error", "code": "meeting_not_found"})
            return 1
        if args.segments_only:
            _print_json(bundle["segments"])
        else:
            _print_json(bundle)
        return 0
    finally:
        store.close()


def cmd_list(args: argparse.Namespace) -> int:
    store = _store(args)
    try:
        rows = store.list_meetings(query=args.query, status=args.status, limit=args.limit)
        _print_json([
            {
                "meeting_id": r["meeting_id"], "title": r["title"], "status": r["status"],
                "duration_s": r["duration_s"], "aisi_meeting_id": r["aisi_meeting_id"],
                "retry_count": r["retry_count"], "last_error": r["last_error"],
            }
            for r in rows
        ])
        return 0
    finally:
        store.close()


def cmd_speakers(args: argparse.Namespace) -> int:
    store = _store(args)
    try:
        bundle = store.get_meeting_bundle(args.meeting)
        if bundle is None:
            _print_json({"status": "error", "code": "meeting_not_found"})
            return 1
        labels = sorted({s["speaker_label"] for s in bundle["segments"]})
        mapped = {m["speaker_label"]: m for m in bundle["speaker_mappings"]}
        _print_json([
            mapped.get(l, {
                "speaker_label": l, "seat_id": None, "seat_code": "",
                "display_name": f"说话人 {l}", "confirmed": False,
            })
            for l in labels
        ])
        return 0
    finally:
        store.close()


def cmd_map_speaker(args: argparse.Namespace) -> int:
    store = _store(args)
    try:
        if args.seat_code:
            bridge = AisiReadOnlyBridge(args.aisi_db)
            out = bind_speaker_to_seat_code(store, args.meeting, args.label, args.seat_code, bridge)
        elif args.name:
            out = store.set_speaker_mapping(args.meeting, args.label, display_name=args.name, confirmed=True)
        else:
            _print_json({"status": "error", "code": "missing_target", "message": "pass --seat-code or --name"})
            return 2
        _print_json(out)
        return 0
    except (AisiBridgeError, ValueError) as exc:
        _print_json({"status": "error", "code": getattr(exc, "code", type(exc).__name__), "message": str(exc)})
        return 1
    finally:
        store.close()


def cmd_summarize(args: argparse.Namespace) -> int:
    store = _store(args)
    try:
        bundle = store.get_meeting_bundle(args.meeting)
        if bundle is None:
            _print_json({"status": "error", "code": "meeting_not_found"})
            return 1
        if args.llm_url:
            key = os.environ.get(args.llm_api_key_env) if args.llm_api_key_env else None
            summ = build_llm_summary(
                bundle["segments"],
                base_url=args.llm_url,
                model=args.llm_model or "local-model",
                api_key=key,
                timeout_s=args.llm_timeout,
                speaker_names=bundle["speaker_names"],
            )
        else:
            summ = build_deterministic_summary(bundle["segments"], bundle["speaker_names"])
        saved = store.save_summary(
            args.meeting, summ["summary_text"], summ["items"],
            model_label=summ["model_label"], source=summ["source"],
            cloud_llm_used=summ["cloud_llm_used"], rejected_citations=summ["rejected_citations"],
        )
        if summ["cloud_llm_used"]:
            print("提示：本次摘要使用了非 loopback 的外部 LLM 服务，转写内容已发送至该服务（已在账本标记 cloud_llm_used=true）。", file=sys.stderr)
        _print_json({
            "meeting_id": args.meeting,
            "model_label": summ["model_label"],
            "cloud_llm_used": summ["cloud_llm_used"],
            "rejected_citations": saved["rejected_citations"],
            "summary_text": summ["summary_text"],
            "items": saved["items"],
        })
        return 0
    except MeetingSummaryError as exc:
        _print_json({"status": "error", "code": exc.code, "message": str(exc)})
        return 1
    finally:
        store.close()


def cmd_export(args: argparse.Namespace) -> int:
    store = _store(args)
    try:
        bundle = store.get_meeting_bundle(args.meeting)
        if bundle is None:
            _print_json({"status": "error", "code": "meeting_not_found"})
            return 1
        out_dir = Path(args.out).expanduser() if args.out else store.root_dir / "exports" / args.meeting
        result: dict[str, str] = {}
        if args.format in ("md", "all"):
            result["markdown"] = str(store.export_markdown(args.meeting, out_dir))
        if args.format in ("jsonl", "all"):
            result["jsonl"] = str(store.export_jsonl(args.meeting, out_dir))
        if args.format in ("archive", "all"):
            pkg = export_aisi_archive_bundle(store, args.meeting, out_dir=out_dir)
            result["aisi_archive_dir"] = str(pkg)
        _print_json(result)
        return 0
    finally:
        store.close()


def cmd_aisi_seats(args: argparse.Namespace) -> int:
    try:
        bridge = AisiReadOnlyBridge(args.aisi_db)
        seats = bridge.list_seats(active_only=args.active_only)
        _print_json(seats)
        return 0
    except AisiBridgeError as exc:
        _print_json({"status": "error", "code": exc.code, "message": str(exc)})
        return 1


def cmd_decision_dashboard(args: argparse.Namespace) -> int:
    html_path = Path(args.out).expanduser()
    json_path = Path(args.json_out).expanduser()
    try:
        source_db = AisiReadOnlyBridge(args.aisi_db).db_path
        projection = project_from_aisi(source_db, args.as_of)
        write_dashboard_outputs(projection, html_path, json_path, protected_paths=[source_db])
        _print_json({
            "status": "completed", "read_only": True, "html_path": str(html_path),
            "json_path": str(json_path), "case_count": len(projection["cases"]),
        })
        return 0
    except (AisiBridgeError, ValueError, OSError, sqlite3.Error) as exc:
        _print_json({
            "status": "error", "code": getattr(exc, "code", "ERR_DECISION_DASHBOARD"),
            "message": str(exc),
        })
        return 1


def cmd_review_web(args: argparse.Namespace) -> int:
    from .review_web import ReviewWebApp, ReviewWebServer

    store = _store(args)
    try:
        if store.get_meeting_bundle(args.meeting) is None:
            _print_json({"status": "error", "code": "meeting_not_found", "meeting_id": args.meeting})
            return 1
        store_root = store.root_dir
    finally:
        store.close()

    aisi_db = args.aisi_db or str(default_aisi_db_path())
    try:
        app = ReviewWebApp(
            store_root=store_root, meeting_id=args.meeting,
            aisi_db_path=aisi_db, aisi_repo_path=args.aisi_repo or None,
        )
        srv = ReviewWebServer(app, port=int(args.port), max_lifetime_s=float(args.timeout_s))
    except KeyError as exc:
        _print_json({"status": "error", "code": "meeting_not_found", "message": str(exc)})
        return 1
    srv.start()
    print(json.dumps({
        "status": "serving",
        "url": srv.url,
        "meeting_id": args.meeting,
        "target_aisi_db": str(aisi_db),
        "pid": os.getpid(),
        "max_lifetime_s": float(args.timeout_s),
    }, ensure_ascii=False), flush=True)
    if not args.no_open:
        import webbrowser

        webbrowser.open(srv.url)
    try:
        assert srv.thread is not None
        srv.thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    print(json.dumps({"status": "stopped", "meeting_id": args.meeting}, ensure_ascii=False), flush=True)
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    store = _store(args)
    bridge = None
    try:
        bundle = store.get_meeting_bundle(args.meeting)
        if bundle is None:
            _print_json({"status": "error", "code": "meeting_not_found"})
            return 1
        try:
            bridge = AisiReadOnlyBridge(args.aisi_db or None)
        except AisiBridgeError:
            bridge = None
        out_path = Path(args.out).expanduser() if args.out else (store.root_dir / f"review-{args.meeting}.json")
        p = write_review_sheet(store, args.meeting, out_path, bridge=bridge)
        payload = json.loads(p.read_text("utf-8"))
        _print_json({
            "review_path": str(p),
            "meeting_id": args.meeting,
            "human_reviewed": payload["human_reviewed"],
            "counts": {
                "speeches": len(payload["speeches"]),
                "actions": len(payload["actions"]),
                "candidates": len(payload["candidates"]),
            },
            "next_step": (
                "请人工编辑该 JSON：核对/勾选 speaker_mappings.seat_id、条目 confirmed=true、"
                "行动项 due_date(YYYY-MM-DD)，把 human_reviewed 改为 true 后运行 "
                "commit-aisi --meeting <id> --review-file <path> --confirm"
            ),
        })
        return 0
    finally:
        store.close()


def cmd_commit_aisi(args: argparse.Namespace) -> int:
    store = _store(args)
    try:
        rf = Path(args.review_file).expanduser()
        try:
            review = json.loads(rf.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            _print_json({"status": "error", "code": "ERR_REVIEW_FILE_INVALID", "message": f"{rf.name}: {exc}"})
            return 1
        try:
            result = commit_review_to_aisi(
                store, args.meeting, review,
                aisi_db_path=args.aisi_db or None,
                aisi_repo_path=args.aisi_repo or None,
                confirm=bool(args.confirm),
            )
        except AisiCommitError as exc:
            _print_json({"status": "error", "code": exc.code, "message": str(exc)})
            return 1
        except KeyError:
            _print_json({"status": "error", "code": "meeting_not_found", "meeting_id": args.meeting})
            return 1
        _print_json(result)
        return 0
    finally:
        store.close()


def cmd_record(args: argparse.Namespace) -> int:
    if args.device_list:
        try:
            _print_json(list_input_devices(args.ffmpeg_bin or None))
            return 0
        except RecordError as exc:
            _print_json({"status": "error", "code": exc.code, "message": str(exc)})
            return 1

    store = _store(args)
    diarizer = None
    try:
        if args.out_wav:
            out_wav = Path(args.out_wav).expanduser()
        else:
            out_dir = Path(args.out_dir).expanduser() if args.out_dir else (store.root_dir / "recordings")
            out_wav = out_dir / f"rec-{int(time.time())}.wav"
        try:
            rec_info = record_audio_clip(
                seconds=args.seconds, device=args.device, out_wav=out_wav,
                ffmpeg_bin=args.ffmpeg_bin or None,
            )
        except RecordError as exc:
            _print_json({"status": "error", "code": exc.code, "message": str(exc)})
            return 1

        if args.no_transcribe:
            _print_json({"status": "recorded", **rec_info, "transcribed": False})
            return 0

        m = store.create_from_audio(
            rec_info["wav_path"],
            args.title or f"现场录音 {time.strftime('%Y-%m-%d %H:%M')}",
            aisi_meeting_id=args.aisi_meeting_id,
            source_kind="record",
        )
        diarizer = _diarizer(args)
        bundle = store.transcribe_meeting(m["meeting_id"], diarizer)
        mstatus = bundle["meeting"]["status"] if bundle else "failed"
        _print_json({
            "status": "completed" if mstatus == "ready" else "transcribe_failed",
            "meeting_status": mstatus,
            "meeting_id": m["meeting_id"],
            **rec_info,
            "transcribed": mstatus == "ready",
            "last_error": bundle["meeting"]["last_error"] if bundle else "unknown",
            "segment_count": len(bundle["segments"]) if bundle else 0,
            "speakers": sorted({s["speaker_label"] for s in bundle["segments"]}) if bundle else [],
        })
        return 0 if mstatus == "ready" else 1
    except AudioProcessError as exc:
        _print_json({"status": "error", "code": exc.code, "message": str(exc)})
        return 1
    finally:
        if diarizer is not None and not args.keep_server:
            diarizer.close()
        store.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="workbench-meeting")
    p.add_argument("--store-home", default="", help="override meeting store root directory")
    sub = p.add_subparsers(dest="command", required=True)

    st = sub.add_parser("status", help="check MOSS binary and local model weights (read-only)")
    st.add_argument("--server-bin", default="")
    st.add_argument("--model-dir", default="")
    st.set_defaults(func=cmd_status)

    ing = sub.add_parser("ingest", help="import audio/video file, transcribe with MOSS speaker diarization, summarize")
    ing.add_argument("audio")
    ing.add_argument("--title", default="")
    ing.add_argument("--aisi-meeting-id", type=int, default=None)
    ing.add_argument("--moss-url", default="", help="use an already running loopback MOSS server URL")
    ing.add_argument("--keep-server", action="store_true", help="leave auto-started MOSS server running after exit")
    ing.set_defaults(func=cmd_ingest)

    rt = sub.add_parser("retry", help="retry transcription on stored audio after failure")
    rt.add_argument("--meeting", required=True)
    rt.add_argument("--moss-url", default="")
    rt.add_argument("--keep-server", action="store_true")
    rt.set_defaults(func=cmd_retry)

    sh = sub.add_parser("show", help="show meeting bundle or segments")
    sh.add_argument("--meeting", required=True)
    sh.add_argument("--segments-only", action="store_true")
    sh.set_defaults(func=cmd_show)

    ls = sub.add_parser("list", help="search meetings by title, summary, or transcript text")
    ls.add_argument("--query", default="")
    ls.add_argument("--status", default="")
    ls.add_argument("--limit", type=int, default=50)
    ls.set_defaults(func=cmd_list)

    sp = sub.add_parser("speakers", help="list detected speakers and mappings")
    sp.add_argument("--meeting", required=True)
    sp.set_defaults(func=cmd_speakers)

    ms = sub.add_parser("map-speaker", help="bind speaker label to an AISI seat code or a human name")
    ms.add_argument("--meeting", required=True)
    ms.add_argument("--label", required=True)
    ms.add_argument("--seat-code", default="")
    ms.add_argument("--name", default="")
    ms.add_argument("--aisi-db", default="", help="AISI sqlite path (opened strictly read-only)")
    ms.set_defaults(func=cmd_map_speaker)

    sm = sub.add_parser("summarize", help="regenerate cited summary (deterministic by default, or user-chosen LLM)")
    sm.add_argument("--meeting", required=True)
    sm.add_argument("--llm-url", default="")
    sm.add_argument("--llm-model", default="")
    sm.add_argument("--llm-api-key-env", default="")
    sm.add_argument("--llm-timeout", type=float, default=600.0)
    sm.set_defaults(func=cmd_summarize)

    ex = sub.add_parser("export", help="export Markdown, JSONL, or AISI candidate archive bundle")
    ex.add_argument("--meeting", required=True)
    ex.add_argument("--out", default="")
    ex.add_argument("--format", choices=["md", "jsonl", "archive", "all"], default="all")
    ex.set_defaults(func=cmd_export)

    as_ = sub.add_parser("aisi-seats", help="list AISI seats read-only (never modifies AISI db)")
    as_.add_argument("--aisi-db", default="", help="AISI sqlite path; defaults to AISI_BOARD_DB or local project path")
    as_.add_argument("--active-only", action="store_true")
    as_.set_defaults(func=cmd_aisi_seats)

    rv = sub.add_parser("review", help="export a human review sheet JSON for AISI domain commit")
    rv.add_argument("--meeting", required=True)
    rv.add_argument("--out", default="")
    rv.add_argument("--aisi-db", default="")
    rv.set_defaults(func=cmd_review)

    rw = sub.add_parser("review-web", help="open local browser review page for AISI commit (loopback + token protected)")
    rw.add_argument("--meeting", required=True)
    rw.add_argument("--aisi-db", default="")
    rw.add_argument("--aisi-repo", default="")
    rw.add_argument("--port", type=int, default=0, help="loopback port, 0 = auto free port")
    rw.add_argument("--no-open", action="store_true", help="do not auto-open default browser")
    rw.add_argument("--timeout-s", type=float, default=1800.0, help="auto-shutdown lifetime in seconds (0 = no timer)")
    rw.set_defaults(func=cmd_review_web)

    ca = sub.add_parser("commit-aisi", help="commit a human-confirmed review sheet into AISI via official domain functions")
    ca.add_argument("--meeting", required=True)
    ca.add_argument("--review-file", required=True)
    ca.add_argument("--aisi-db", default="")
    ca.add_argument("--aisi-repo", default="")
    ca.add_argument("--confirm", action="store_true", help="explicit confirmation required to write into AISI")
    ca.set_defaults(func=cmd_commit_aisi)

    dd = sub.add_parser("decision-dashboard", help="project official AISI decisions/actions read-only into JSON and standalone HTML")
    dd.add_argument("--aisi-db", default="", help="AISI sqlite path; opened strictly read-only")
    dd.add_argument("--as-of", default=date.today().isoformat(), help="real calendar date used for due/overdue calculations")
    dd.add_argument("--out", required=True, help="output standalone HTML path")
    dd.add_argument("--json-out", required=True, help="output decision-cases JSON path")
    dd.set_defaults(func=cmd_decision_dashboard)

    rec = sub.add_parser("record", help="record audio from mic/loopback device via ffmpeg, optionally transcribe immediately")
    rec.add_argument("--seconds", type=float, default=30.0, help="recording length in seconds (1-7200)")
    rec.add_argument("--device", default="0", help="avfoundation audio device index or name (see --device-list)")
    rec.add_argument("--device-list", action="store_true", help="list avfoundation audio/video devices and exit")
    rec.add_argument("--title", default="")
    rec.add_argument("--out-dir", default="")
    rec.add_argument("--out-wav", default="", help="explicit output WAV path (overrides --out-dir naming)")
    rec.add_argument("--no-transcribe", action="store_true", help="only save the recording, do not transcribe")
    rec.add_argument("--aisi-meeting-id", type=int, default=None)
    rec.add_argument("--moss-url", default="")
    rec.add_argument("--keep-server", action="store_true")
    rec.add_argument("--ffmpeg-bin", default="")
    rec.set_defaults(func=cmd_record)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Resolve optional empty defaults for aisi-db / moss-url cleanly.
    if hasattr(args, "aisi_db") and not args.aisi_db:
        args.aisi_db = str(default_aisi_db_path())
    if hasattr(args, "moss_url") and not args.moss_url:
        args.moss_url = None
    if args.store_home == "":
        args.store_home = None
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
