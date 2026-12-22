"""Standalone, escaped and dependency-free HTML for AISI decision follow-up."""

from __future__ import annotations

from html import escape
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Iterable, Mapping


STATUS_LABELS = {
    "preparing": "筹备中", "deliberating": "讨论中", "awaiting_decision": "待裁定",
    "follow_up": "行动跟进", "reviewed": "已复盘",
}
ACTION_LABELS = {
    "overdue": "已逾期", "due_soon": "3 天内到期", "date_invalid": "日期异常",
    "not_due": "未到期", "done": "已完成",
}


def _e(value: Any) -> str:
    return escape("" if value is None else str(value), quote=True)


def _minutes(case: Mapping[str, Any]) -> str:
    return "".join(
        f'<details><summary>查看 AISI 正式纪要</summary><div class="minutes">{_e(artifact["content"])}</div></details>'
        for artifact in case.get("artifacts", [])
        if artifact.get("kind") == "official_minutes"
    )


def _case_card(case: Mapping[str, Any], show_decision: bool = False) -> str:
    decision = case.get("decision") if show_decision else None
    decision_html = ""
    if decision:
        decision_html = (
            f'<p><strong>正式决议：</strong>{_e(decision["content"])}</p>'
            f'<p class="meta">方式：{_e(decision["method"])} · 时间：{_e(decision["decided_at"])}</p>'
        )
    warnings = case.get("data_warnings", [])
    warning_html = ""
    if warnings:
        warning_html = '<ul class="warnings">' + "".join(f"<li>{_e(item)}</li>" for item in warnings) + "</ul>"
    chair = case.get("chair") or {}
    actions = list(case.get("actions", []))
    open_actions = [action for action in actions if action.get("follow_up") != "done"]
    count_text = f"未完成 {len(open_actions)} 条 / 共 {len(actions)} 条" if case.get("status") == "follow_up" else f"行动项 {len(actions)} 条"
    open_action_html = ""
    if case.get("status") == "follow_up" and not show_decision and open_actions:
        open_action_html = '<ul class="case-actions">' + "".join(
            f'<li><strong>{_e(action["title"])}</strong> · {_e((action.get("owner") or {}).get("name", "责任席缺失"))}'
            f' · {_e(action["due_date"])} · {_e(ACTION_LABELS.get(action["follow_up"], action["follow_up"]))}</li>'
            for action in open_actions
        ) + "</ul>"
    return (
        f'<article class="card"><h3>{_e(case["title"])}</h3>'
        f'<p class="meta">{_e(STATUS_LABELS.get(case.get("status"), case.get("status")))} · '
        f'{_e(case.get("theme", ""))} · {_e(case.get("scheduled_at", ""))}</p>'
        f'<p class="meta">主席：{_e(chair.get("name", "未指定"))} · {_e(count_text)}</p>'
        f'{open_action_html}{decision_html}{warning_html}{_minutes(case)}</article>'
    )


def _cards(cases: list[Mapping[str, Any]], empty: str, show_decision: bool = False) -> str:
    if not cases:
        return f'<p class="empty">暂无{empty}</p>'
    return '<div class="cards">' + "".join(_case_card(case, show_decision) for case in cases) + "</div>"


def _action_rows(cases: list[Mapping[str, Any]]) -> str:
    rows: list[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]] = []
    for case in cases:
        for action in case.get("actions", []):
            if action.get("follow_up") != "done":
                rows.append((case, action, action.get("owner") or {}))
    rank = {"overdue": 0, "due_soon": 1, "date_invalid": 2, "not_due": 3}
    rows.sort(key=lambda item: (
        rank.get(item[1].get("follow_up"), 4), item[1].get("due_date", ""), item[1]["action_id"],
    ))
    if not rows:
        return '<p class="empty">暂无待对账行动</p>'
    body = "".join(
        f'<tr class="{_e(action["follow_up"])}"><th scope="row">{_e(action["title"])}'
        f'<span class="badge">{_e(ACTION_LABELS.get(action["follow_up"], action["follow_up"]))}</span></th>'
        f'<td>{_e(owner.get("name", "责任席缺失"))}</td><td>{_e(action["due_date"])}</td>'
        f'<td>{_e(action["status"])}</td><td>{_e(case["title"])}</td></tr>'
        for case, action, owner in rows
    )
    return (
        '<div class="table-wrapper" tabindex="0" role="region" aria-label="行动项对账表">'
        '<table><caption>逾期、近日到期与异常日期优先</caption><thead><tr>'
        '<th scope="col">行动</th><th scope="col">责任席</th><th scope="col">截止日</th>'
        '<th scope="col">状态</th><th scope="col">会议</th></tr></thead>'
        f'<tbody>{body}</tbody></table></div>'
    )


STYLE = """
:root{color-scheme:light;--ink:#17233c;--muted:#657089;--line:#dce2ee;--paper:#f4f6fb;--card:#fff;--accent:#3559c7;--danger:#a43b38}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font-family:ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;line-height:1.55}
header,main,footer{max-width:1180px;margin:auto;padding:24px}header{padding-top:40px}h1{margin:0 0 8px;font-size:clamp(1.8rem,4vw,2.7rem)}h2{margin:32px 0 14px;font-size:1.25rem}h3{margin:0 0 8px;font-size:1.05rem}.meta,.empty,footer{color:var(--muted)}.notice{padding:12px 16px;border-left:4px solid var(--accent);background:#eaf0ff}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:14px}.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;overflow-wrap:anywhere}.card p{margin:8px 0}.warnings{color:var(--danger);padding-inline-start:20px}details{margin-top:12px}summary{cursor:pointer;color:var(--accent);font-weight:650}.minutes{white-space:pre-wrap;border-top:1px solid var(--line);margin-top:10px;padding-top:10px;max-height:28rem;overflow:auto}.table-wrapper{overflow:auto;max-inline-size:100%;container-type:inline-size;background:var(--card);border:1px solid var(--line);border-radius:14px}table{width:100%;border-collapse:collapse;--label-2:"责任席";--label-3:"截止日";--label-4:"状态";--label-5:"会议"}caption{text-align:left;padding:14px;color:var(--muted)}th,td{text-align:left;padding:12px;border-top:1px solid var(--line);vertical-align:top}thead th{border-top:0;color:var(--muted);font-size:.85rem}tbody th{min-width:220px}.badge{display:inline-block;margin-left:8px;padding:2px 7px;border-radius:99px;background:#eef1f8;font-size:.75rem}.overdue .badge{background:#f9dfdd;color:var(--danger)}.date_invalid .badge{background:#fff0c7}@container (width < 650px){caption{display:block}table,thead,tbody,tr,th,td{display:block}thead{display:none}tr{margin:12px;border:1px solid var(--line);border-radius:10px}tbody th{min-width:0;background:#f0f3fa}td:nth-child(2)::before{content:var(--label-2) ": ";font-weight:650}td:nth-child(3)::before{content:var(--label-3) ": ";font-weight:650}td:nth-child(4)::before{content:var(--label-4) ": ";font-weight:650}td:nth-child(5)::before{content:var(--label-5) ": ";font-weight:650}}@media(prefers-reduced-motion:no-preference){summary{transition:color .15s}}
"""


def render_decision_dashboard(projection: Mapping[str, Any]) -> str:
    cases = list(projection.get("cases", []))
    pending = [case for case in cases if case.get("status") in {"awaiting_decision", "deliberating"}]
    follow_up = [case for case in cases if case.get("status") == "follow_up"]
    decided = sorted(
        [case for case in cases if case.get("decision")],
        key=lambda case: (case["decision"].get("decided_at", ""), case["case_id"]), reverse=True,
    )
    return f'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>AISI 幕僚长复盘</title><style>{STYLE}</style></head><body>
<header><h1>AISI 幕僚长复盘</h1><p class="meta">基准日期：{_e(projection.get("as_of_date"))} · 生成时间：{_e(projection.get("generated_at"))}</p>
<p class="notice">只读投影 · 正式状态以 AISI 台账为准 · 候选内容不会自动成为正式决议</p></header>
<main><section aria-labelledby="pending-title"><h2 id="pending-title">今日待裁定</h2>{_cards(pending, "待裁定会议")}</section>
<section aria-labelledby="actions-title"><h2 id="actions-title">行动对账</h2>{_action_rows(cases)}</section>
<section aria-labelledby="review-title"><h2 id="review-title">下一场必须复盘</h2>{_cards(follow_up, "待复盘会议")}</section>
<section aria-labelledby="decisions-title"><h2 id="decisions-title">最近正式决议</h2>{_cards(decided, "正式决议", show_decision=True)}</section></main>
<footer>AISI × AI 幕僚长 · 本页离线生成，不包含修改、投票或发布操作。</footer></body></html>'''


def _private_temp(path: Path, content: str) -> str:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return tmp


def _restore_target(path: Path, original: bytes | None) -> None:
    if original is None:
        if path.is_file():
            path.unlink()
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".restore")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(original)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_dashboard_outputs(
    projection: Mapping[str, Any],
    html_path: Path,
    json_path: Path,
    protected_paths: Iterable[Path] = (),
) -> None:
    if html_path.resolve() == json_path.resolve():
        raise ValueError("HTML and JSON output paths must differ")
    if html_path.is_file() and json_path.is_file() and os.path.samefile(html_path, json_path):
        raise ValueError("HTML and JSON output paths must differ")
    for protected in protected_paths:
        protected = Path(protected)
        for output in (html_path, json_path):
            if output.resolve() == protected.resolve():
                raise ValueError(f"output must not overwrite protected source: {protected}")
            if output.is_file() and protected.is_file() and os.path.samefile(output, protected):
                raise ValueError(f"output must not overwrite protected source: {protected}")
    html_content = render_decision_dashboard(projection)
    json_content = json.dumps(projection, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    targets = [(html_path, html_content), (json_path, json_content)]
    for path, _ in targets:
        if not path.parent.exists():
            path.parent.mkdir(parents=True, mode=0o700)
            os.chmod(path.parent, 0o700)
        if path.exists() and not path.is_file():
            raise OSError(f"output target is not a regular file: {path}")

    originals = [path.read_bytes() if path.is_file() else None for path, _ in targets]
    temporary: list[str] = []
    replaced: list[Path] = []
    try:
        for path, content in targets:
            temporary.append(_private_temp(path, content))
        for (path, _), tmp in zip(targets, temporary):
            os.replace(tmp, path)
            replaced.append(path)
            if len(replaced) == 1 and html_path.is_file() and json_path.is_file() and os.path.samefile(html_path, json_path):
                raise ValueError("HTML and JSON outputs resolve to the same file")
        temporary.clear()
    except BaseException as exc:
        restore_errors = []
        for path, original in reversed(list(zip(replaced, originals))):
            try:
                _restore_target(path, original)
            except OSError as restore_error:
                restore_errors.append(f"{path}: {restore_error}")
        for restore_error in restore_errors:
            exc.add_note(f"rollback incomplete: {restore_error}")
        raise
    finally:
        for tmp in temporary:
            try:
                os.unlink(tmp)
            except OSError:
                pass
