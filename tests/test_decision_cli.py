from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from test_decision_projection import make_db, digest
from workbench_action.meeting.cli import main
from workbench_action.meeting.decision_dashboard import render_decision_dashboard, write_dashboard_outputs


def test_decision_dashboard_cli_creates_matching_private_outputs(tmp_path, capsys):
    db = tmp_path / "aisi.db"
    make_db(db).close()
    html_path = tmp_path / "private" / "dashboard.html"
    json_path = tmp_path / "private" / "cases.json"

    code = main([
        "decision-dashboard", "--aisi-db", str(db), "--as-of", "2026-12-23",
        "--out", str(html_path), "--json-out", str(json_path),
    ])

    assert code == 0
    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    assert receipt["status"] == "completed" and receipt["read_only"] is True
    assert receipt["html_path"] == str(html_path) and receipt["json_path"] == str(json_path)
    assert receipt["case_count"] == 5
    assert captured.err == ""
    projection = json.loads(json_path.read_text("utf-8"))
    assert projection["schema_version"] == "aisi.chief-of-staff/v1"
    assert html_path.read_text("utf-8") == render_decision_dashboard(projection)
    assert stat.S_IMODE(html_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(json_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(html_path.parent.stat().st_mode) == 0o700


def test_decision_dashboard_rejects_bad_as_of_without_outputs(tmp_path, capsys):
    db = tmp_path / "aisi.db"
    make_db(db).close()
    html_path = tmp_path / "dashboard.html"
    json_path = tmp_path / "cases.json"
    code = main([
        "decision-dashboard", "--aisi-db", str(db), "--as-of", "2026-02-30",
        "--out", str(html_path), "--json-out", str(json_path),
    ])
    captured = capsys.readouterr()
    assert code == 1
    assert json.loads(captured.out)["status"] == "error"
    assert "Traceback" not in captured.out + captured.err
    assert not html_path.exists() and not json_path.exists()


def test_decision_dashboard_missing_db_does_not_create_it_or_outputs(tmp_path, capsys):
    db = tmp_path / "missing" / "aisi.db"
    html_path = tmp_path / "dashboard.html"
    json_path = tmp_path / "cases.json"
    code = main([
        "decision-dashboard", "--aisi-db", str(db), "--as-of", "2026-12-23",
        "--out", str(html_path), "--json-out", str(json_path),
    ])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert not db.exists() and not html_path.exists() and not json_path.exists()


def test_decision_dashboard_target_directory_leaves_no_partial_json(tmp_path, capsys):
    db = tmp_path / "aisi.db"
    make_db(db).close()
    html_path = tmp_path / "dashboard.html"
    html_path.mkdir()
    json_path = tmp_path / "cases.json"
    code = main([
        "decision-dashboard", "--aisi-db", str(db), "--as-of", "2026-12-23",
        "--out", str(html_path), "--json-out", str(json_path),
    ])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert html_path.is_dir() and not json_path.exists()


def test_cli_refuses_to_overwrite_source_database(tmp_path, capsys):
    db = tmp_path / "aisi.db"
    make_db(db).close()
    before = digest(db)
    json_path = tmp_path / "cases.json"
    code = main([
        "decision-dashboard", "--aisi-db", str(db), "--as-of", "2026-12-23",
        "--out", str(db), "--json-out", str(json_path),
    ])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert digest(db) == before and not json_path.exists()


def test_cli_wraps_non_sqlite_and_missing_schema_errors(tmp_path, capsys):
    db = tmp_path / "fake.db"
    db.write_text("not sqlite", encoding="utf-8")
    for suffix in ["html", "json"]:
        code = main([
            "decision-dashboard", "--aisi-db", str(db), "--as-of", "2026-12-23",
            "--out", str(tmp_path / f"bad.{suffix}"), "--json-out", str(tmp_path / "cases.json"),
        ])
        assert code == 1
        assert json.loads(capsys.readouterr().out)["status"] == "error"

    db.unlink()
    make_db(db).close()
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE reviews")
    conn.commit()
    conn.close()
    code = main([
        "decision-dashboard", "--aisi-db", str(db), "--as-of", "2026-12-23",
        "--out", str(tmp_path / "missing.html"), "--json-out", str(tmp_path / "missing.json"),
    ])
    captured = capsys.readouterr()
    assert code == 1 and json.loads(captured.out)["status"] == "error"
    assert "Traceback" not in captured.out + captured.err


def test_cli_wraps_sqlite_lock_errors(tmp_path, capsys, monkeypatch):
    db = tmp_path / "aisi.db"
    make_db(db).close()

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("workbench_action.meeting.cli.project_from_aisi", locked)
    code = main([
        "decision-dashboard", "--aisi-db", str(db), "--as-of", "2026-12-23",
        "--out", str(tmp_path / "locked.html"), "--json-out", str(tmp_path / "locked.json"),
    ])
    captured = capsys.readouterr()
    assert code == 1 and json.loads(captured.out)["status"] == "error"
    assert "Traceback" not in captured.out + captured.err


def test_output_aliases_are_rejected_before_writing(tmp_path, capsys):
    db = tmp_path / "aisi.db"
    make_db(db).close()
    (tmp_path / "sub").mkdir()
    html = tmp_path / "sub" / ".." / "same.out"
    json_path = tmp_path / "same.out"
    code = main([
        "decision-dashboard", "--aisi-db", str(db), "--as-of", "2026-12-23",
        "--out", str(html), "--json-out", str(json_path),
    ])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert not json_path.exists()


def test_second_replace_failure_restores_both_original_files(tmp_path, monkeypatch):
    projection = {"as_of_date": "2026-12-23", "generated_at": "now", "cases": []}
    html = tmp_path / "dashboard.html"
    json_path = tmp_path / "cases.json"
    html.write_bytes(b"OLD_HTML")
    json_path.write_bytes(b"OLD_JSON")
    real_replace = os.replace

    def fail_second(source, destination):
        if Path(destination) == json_path:
            raise PermissionError("injected second replace failure")
        return real_replace(source, destination)

    monkeypatch.setattr("workbench_action.meeting.decision_dashboard.os.replace", fail_second)
    with pytest.raises(PermissionError, match="injected"):
        write_dashboard_outputs(projection, html, json_path)
    assert html.read_bytes() == b"OLD_HTML"
    assert json_path.read_bytes() == b"OLD_JSON"
    assert not list(tmp_path.glob("*.tmp"))


def test_post_replace_chmod_failure_never_leaves_mixed_outputs(tmp_path, monkeypatch):
    projection = {"as_of_date": "2026-12-23", "generated_at": "now", "cases": []}
    html = tmp_path / "dashboard.html"
    json_path = tmp_path / "cases.json"
    html.write_bytes(b"OLD_HTML")
    json_path.write_bytes(b"OLD_JSON")

    def fail_chmod(*args, **kwargs):
        raise PermissionError("injected chmod failure")

    monkeypatch.setattr("workbench_action.meeting.decision_dashboard.os.chmod", fail_chmod)
    try:
        write_dashboard_outputs(projection, html, json_path)
    except PermissionError:
        pass
    old_pair = (b"OLD_HTML", b"OLD_JSON")
    new_pair = (
        render_decision_dashboard(projection).encode(),
        (json.dumps(projection, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(),
    )
    assert (html.read_bytes(), json_path.read_bytes()) in (old_pair, new_pair)
    if html.read_bytes() == b"OLD_HTML":
        assert json_path.read_bytes() == b"OLD_JSON"
    else:
        assert json.loads(json_path.read_text())["as_of_date"] == "2026-12-23"
