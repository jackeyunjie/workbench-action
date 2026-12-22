"""Loopback-only browser UI for reviewing and committing AISI meeting candidates.

Removes manual JSON editing: renders speaker-seat dropdowns, speech kind/content,
action owner/due date/priority and vote candidates, then calls
`commit_review_to_aisi(..., confirm=True)` only when BOTH `human_reviewed` and
`confirm_target_db` are checked. Server-side base review supplies authoritative
`segment_indices` and `meeting_id`; client form only supplies reviewed fields.
Security: binds 127.0.0.1 only, random session token on every request, strict
Host header check (DNS rebinding defense), body size cap, 0600 saved drafts.
"""

from __future__ import annotations

import hmac
import html
import json
import re
import sqlite3
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping

from .aisi_bridge import AisiBridgeError, AisiReadOnlyBridge, default_aisi_db_path
from .aisi_commit import (
    AisiCommitError,
    _atomic_write_json,
    build_review_sheet,
    commit_review_to_aisi,
)
from .store import MeetingStore

_SPEECH_KINDS = ("观点", "灵感闪念", "风险拍砖", "数据对账", "总结")
_PRIORITIES = ("高", "中", "低")
_MAX_BODY = 2_000_000


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _first(form: Mapping[str, list[str]], key: str, default: str = "") -> str:
    vals = form.get(key)
    if not vals:
        return default
    return str(vals[0])


def _seat_id_value(raw: str) -> Any:
    s = (raw or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d+", s):
        return int(s)
    return s


class ReviewWebApp:
    def __init__(
        self,
        *,
        store_root: Path | str,
        meeting_id: str,
        aisi_db_path: Path | str | None = None,
        aisi_repo_path: Path | str | None = None,
    ):
        self.store_root = Path(store_root).expanduser()
        self.meeting_id = meeting_id
        self.aisi_db_path = Path(aisi_db_path).expanduser() if aisi_db_path else default_aisi_db_path()
        self.aisi_repo_path = aisi_repo_path
        self.session_token = __import__("secrets").token_urlsafe(24)
        self.last_draft_path: Path | None = None
        store = self._open_store()
        try:
            if store.get_meeting_bundle(meeting_id) is None:
                raise KeyError(f"meeting not found: {meeting_id}")
        finally:
            store.close()

    def _open_store(self) -> MeetingStore:
        return MeetingStore(root_dir=self.store_root)

    def _base_review(self) -> tuple[dict[str, Any], list[dict[str, Any]], str, str]:
        store = self._open_store()
        bridge = None
        try:
            bundle = store.get_meeting_bundle(self.meeting_id)
            if bundle is None:
                raise KeyError(self.meeting_id)
            title = bundle["meeting"]["title"]
            audio_sha = bundle["meeting"]["audio_sha256"]
            try:
                bridge = AisiReadOnlyBridge(self.aisi_db_path)
            except AisiBridgeError:
                bridge = None
            review = build_review_sheet(store, self.meeting_id, bridge=bridge)
        finally:
            store.close()
        seats: list[dict[str, Any]] = []
        try:
            seats = AisiReadOnlyBridge(self.aisi_db_path).list_seats()
        except AisiBridgeError:
            seats = []
        return review, seats, title, audio_sha

    @staticmethod
    def _seat_options(seats: list[dict[str, Any]], selected: Any, empty_label: str) -> str:
        parts = [f'<option value="">{_esc(empty_label)}</option>']
        for s in seats:
            sid = int(s["id"])
            sel = " selected" if (isinstance(selected, int) and not isinstance(selected, bool) and selected == sid) else ""
            label = f"{s['code']} · {s['name']}（{s.get('role') or ''}）"
            parts.append(f'<option value="{sid}"{sel}>{_esc(label)}</option>')
        return "".join(parts)

    def review_from_form(
        self,
        form: Mapping[str, list[str]],
        base_review: Mapping[str, Any],
        seats: list[dict[str, Any]],
    ) -> dict[str, Any]:
        review = json.loads(json.dumps(base_review, ensure_ascii=False))
        code_by_id = {int(s["id"]): s["code"] for s in seats}
        full_form = _first(form, "full_form") == "1"

        review["human_reviewed"] = _first(form, "human_reviewed") == "1"
        review["allow_supplement"] = _first(form, "allow_supplement") == "1"
        if "write_attendance" in form or full_form:
            review["write_attendance"] = _first(form, "write_attendance") == "1"

        t = review.setdefault("target", {})
        if t.get("mode") == "new_meeting":
            t["title"] = _first(form, "target_title", str(t.get("title") or ""))[:200]
            t["theme"] = _first(form, "target_theme", str(t.get("theme") or ""))[:200]
        if "target_close_meeting" in form or full_form:
            t["close_meeting"] = _first(form, "target_close_meeting") == "1"
        if "target_generate_minutes" in form or full_form:
            t["generate_minutes"] = _first(form, "target_generate_minutes") == "1"

        for i, mp in enumerate(review.get("speaker_mappings") or []):
            mp["confirmed"] = _first(form, f"mp_confirmed_{i}") == "1"
            if f"mp_seat_{i}" in form:
                sid = _seat_id_value(_first(form, f"mp_seat_{i}"))
                mp["seat_id"] = sid
                if isinstance(sid, int):
                    mp["seat_code"] = code_by_id.get(sid, mp.get("seat_code"))

        for j, s in enumerate(review.get("speeches") or []):
            s["confirmed"] = _first(form, f"sp_confirmed_{j}") == "1"
            if f"sp_seat_{j}" in form:
                s["seat_id"] = _seat_id_value(_first(form, f"sp_seat_{j}"))
            if f"sp_kind_{j}" in form:
                s["kind"] = _first(form, f"sp_kind_{j}")
            if f"sp_content_{j}" in form:
                s["content"] = _first(form, f"sp_content_{j}")
            if f"sp_round_{j}" in form:
                raw_r = _first(form, f"sp_round_{j}").strip()
                if not raw_r:
                    s["round_no"] = None
                elif re.fullmatch(r"-?\d+", raw_r):
                    s["round_no"] = int(raw_r)
                else:
                    s["round_no"] = raw_r

        for k, a in enumerate(review.get("actions") or []):
            a["confirmed"] = _first(form, f"act_confirmed_{k}") == "1"
            if f"act_title_{k}" in form:
                a["title"] = _first(form, f"act_title_{k}")
            if f"act_owner_{k}" in form:
                a["owner_seat_id"] = _seat_id_value(_first(form, f"act_owner_{k}"))
            if f"act_due_{k}" in form:
                a["due_date"] = _first(form, f"act_due_{k}").strip()
            if f"act_priority_{k}" in form:
                a["priority"] = _first(form, f"act_priority_{k}")

        for m, c in enumerate(review.get("candidates") or []):
            c["confirmed"] = _first(form, f"cand_confirmed_{m}") == "1"
            if f"cand_title_{m}" in form:
                c["title"] = _first(form, f"cand_title_{m}")
            if f"cand_rationale_{m}" in form:
                c["rationale"] = _first(form, f"cand_rationale_{m}")
            if f"cand_proposed_{m}" in form:
                c["proposed_by"] = _seat_id_value(_first(form, f"cand_proposed_{m}"))

        return review

    def handle_submit(self, form: Mapping[str, list[str]]) -> tuple[int, str]:
        base_review, seats, title, audio_sha = self._base_review()
        review = self.review_from_form(form, base_review, seats)
        action = _first(form, "action", "save_draft")

        if action in ("save_draft", "export_json"):
            dest = self.store_root / f"review-{self.meeting_id}-draft.json"
            _atomic_write_json(dest, review)
            self.last_draft_path = dest
            return 200, self.render_page(
                review=review, seats=seats, meeting_title=title, audio_sha=audio_sha,
                notice=f"草稿已保存到本地私有文件（未写入 AISI）：{dest.name}（权限 0600）。",
                show_download=True,
            )

        if _first(form, "confirm_target_db") != "1":
            return 200, self.render_page(
                review=review, seats=seats, meeting_title=title, audio_sha=audio_sha,
                error={"code": "ERR_TARGET_DB_NOT_CONFIRMED",
                       "message": "未勾选「我已确认页面顶部所示的目标 AISI 数据库路径」。本次未写入任何数据，已保留你的全部表单输入。"},
            )

        store = self._open_store()
        try:
            result = commit_review_to_aisi(
                store, self.meeting_id, review,
                aisi_db_path=self.aisi_db_path,
                aisi_repo_path=self.aisi_repo_path,
                confirm=True,
            )
        except AisiCommitError as exc:
            return 200, self.render_page(
                review=review, seats=seats, meeting_title=title, audio_sha=audio_sha,
                error={"code": exc.code, "message": str(exc)},
                notice="本次未产生新增台账记录（事务内失败已自动整单回滚；参数校验失败则未开始写入），下方表单保留了你的修改。",
            )
        except KeyError:
            return 200, self.render_page(
                review=review, seats=seats, meeting_title=title, audio_sha=audio_sha,
                error={"code": "meeting_not_found", "message": self.meeting_id},
            )
        except Exception as exc:  # noqa: BLE001 - show readable failure, never stack trace
            return 200, self.render_page(
                review=review, seats=seats, meeting_title=title, audio_sha=audio_sha,
                error={"code": "ERR_REVIEW_WEB_COMMIT_FAILED", "message": str(exc)[:300]},
            )
        finally:
            store.close()

        minutes_text = ""
        try:
            c = sqlite3.connect(f"file:{self.aisi_db_path.resolve()}?mode=ro", uri=True, timeout=5.0)
            try:
                row = c.execute(
                    "SELECT content FROM minutes WHERE meeting_id=? ORDER BY rowid DESC LIMIT 1",
                    (int(result["aisi_meeting_id"]),),
                ).fetchone()
                minutes_text = str(row[0]) if row and row[0] else ""
            finally:
                c.close()
        except (sqlite3.Error, OSError, KeyError):
            minutes_text = ""
        return 200, self.render_page(
            review=review, seats=seats, meeting_title=title, audio_sha=audio_sha,
            result=result, minutes_text=minutes_text,
        )

    def render_page(
        self,
        review: Mapping[str, Any] | None = None,
        seats: list[dict[str, Any]] | None = None,
        meeting_title: str = "",
        audio_sha: str = "",
        error: Mapping[str, Any] | None = None,
        notice: str = "",
        result: Mapping[str, Any] | None = None,
        minutes_text: str = "",
        show_download: bool = False,
    ) -> str:
        if review is None or seats is None or not meeting_title:
            base_review, seats_new, title_new, sha_new = self._base_review()
            review = base_review if review is None else review
            seats = seats_new if seats is None else seats
            meeting_title = meeting_title or title_new
            audio_sha = audio_sha or sha_new

        target_aisi = self.aisi_db_path
        is_prod = False
        try:
            is_prod = target_aisi.resolve() == default_aisi_db_path().resolve()
        except OSError:
            pass

        t = review.get("target") or {}
        mp_html = []
        for i, mp in enumerate(review.get("speaker_mappings") or []):
            opts = self._seat_options(seats, mp.get("seat_id"), "（未绑定席位）")
            chk = " checked" if mp.get("confirmed") else ""
            mp_html.append(
                f"<tr><td><b>{_esc(mp.get('speaker_label'))}</b></td>"
                f"<td><select name='mp_seat_{i}'>{opts}</select></td>"
                f"<td><input type='checkbox' name='mp_confirmed_{i}' value='1'{chk}></td></tr>"
            )

        sp_html = []
        for j, s in enumerate(review.get("speeches") or []):
            chk = " checked" if s.get("confirmed") else ""
            opts = self._seat_options(seats, s.get("seat_id"), "跟随说话人映射")
            kind_opts = "".join(
                f"<option value='{_esc(k)}'{' selected' if s.get('kind') == k else ''}>{_esc(k)}</option>"
                for k in _SPEECH_KINDS
            )
            rn = "" if s.get("round_no") is None else str(s["round_no"])
            refs = ", ".join(f"#{int(i)}" for i in (s.get("segment_indices") or []))
            sp_html.append(
                f"<tr><td><input type='checkbox' name='sp_confirmed_{j}' value='1'{chk}></td>"
                f"<td>{_esc(s.get('speaker_label'))}<br><span class='muted'>{refs}</span></td>"
                f"<td><select name='sp_seat_{j}'>{opts}</select></td>"
                f"<td><select name='sp_kind_{j}'>{kind_opts}</select></td>"
                f"<td><input class='num' name='sp_round_{j}' value='{_esc(rn)}' placeholder='当前轮'></td>"
                f"<td><textarea name='sp_content_{j}' rows='3'>{_esc(s.get('content'))}</textarea></td></tr>"
            )

        act_html = []
        for k, a in enumerate(review.get("actions") or []):
            chk = " checked" if a.get("confirmed") else ""
            opts = self._seat_options(seats, a.get("owner_seat_id"), "（选择责任席）")
            p_opts = "".join(
                f"<option value='{_esc(p)}'{' selected' if a.get('priority') == p else ''}>{_esc(p)}</option>"
                for p in _PRIORITIES
            )
            refs = ", ".join(f"#{int(i)}" for i in (a.get("segment_indices") or []))
            act_html.append(
                f"<tr><td><input type='checkbox' name='act_confirmed_{k}' value='1'{chk}></td>"
                f"<td><input name='act_title_{k}' value='{_esc(a.get('title'))}' style='width:95%'><br><span class='muted'>{refs}</span></td>"
                f"<td><select name='act_owner_{k}'>{opts}</select></td>"
                f"<td><input type='date' name='act_due_{k}' value='{_esc(a.get('due_date') or '')}'></td>"
                f"<td><select name='act_priority_{k}'>{p_opts}</select></td></tr>"
            )
        if not act_html:
            act_html.append("<tr><td colspan='5' class='muted'>未抽取到候选行动项；如需新增请使用原 JSON/CLI 流程。</td></tr>")

        cand_html = []
        for m, c in enumerate(review.get("candidates") or []):
            chk = " checked" if c.get("confirmed") else ""
            opts = self._seat_options(seats, c.get("proposed_by"), "不指定提议人")
            refs = ", ".join(f"#{int(i)}" for i in (c.get("segment_indices") or []))
            cand_html.append(
                f"<tr><td><input type='checkbox' name='cand_confirmed_{m}' value='1'{chk}></td>"
                f"<td><input name='cand_title_{m}' value='{_esc(c.get('title'))}' style='width:95%'><br><span class='muted'>{refs}</span></td>"
                f"<td><textarea name='cand_rationale_{m}' rows='2'>{_esc(c.get('rationale'))}</textarea></td>"
                f"<td><select name='cand_proposed_{m}'>{opts}</select></td></tr>"
            )
        if not cand_html:
            cand_html.append("<tr><td colspan='4' class='muted'>未抽取到结论投票候选。</td></tr>")

        banner_html = ""
        if error:
            banner_html = (
                f"<div class='card err'><h2>未写入 / 提交被拒绝</h2>"
                f"<p><b>错误码：<code>{_esc(error.get('code'))}</code></b></p>"
                f"<p>{_esc(error.get('message'))}</p></div>"
            )
        if notice:
            dl = f" <a href='/download?token={_esc(self.session_token)}'>点击下载该 JSON 文件</a>" if show_download else ""
            banner_html += f"<div class='card ok'><p>{_esc(notice)}{dl}</p></div>"

        result_html = ""
        if result is not None:
            rc = result.get("written_counts") or {}
            rb = result.get("readback") or {}
            status_label = "幂等命中：这份方案此前已写入，未重复写入" if result.get("status") == "already_committed" else "首次写入完成"
            result_html = (
                f'<div class="card ok" data-result="{_esc(result.get("status"))}">'
                f"<h2>写入完成：{status_label}</h2><ul>"
                f"<li>AISI 会议数字 ID：<b>{_esc(result.get('aisi_meeting_id'))}</b>（{'新建会议' if result.get('created_aisi_meeting') else '既有会议'}）</li>"
                f"<li>写入数量：发言 {_esc(rc.get('speeches', 0))} 段、行动项 {_esc(rc.get('actions', 0))} 条、投票候选 {_esc(rc.get('candidates', 0))} 条</li>"
                f"<li>独立只读回读 verified：<b>{_esc(rb.get('verified'))}</b>（{ _esc(rb.get('method', '')) }）</li>"
                f"<li>正式纪要已由 AISI 官方 domain.generate_minutes 生成：{_esc(result.get('minutes_generated'))}；结论候选进入投票池，需在 AISI 投票/裁定后才成为正式结论。</li>"
                f"</ul><h3>AISI 官方生成纪要预览</h3><pre>{_esc(minutes_text or '（纪要内容未能回读到）')}</pre>"
                f"<form method='post' action='/shutdown' onsubmit='return confirm(\"关闭本地审核服务？\")'>"
                f"<input type='hidden' name='token' value='{_esc(self.session_token)}'>"
                f"<button type='submit'>关闭本地审核服务</button></form></div>"
            )

        target_extra = (
            f"<label>新会议标题 <input name='target_title' value='{_esc(t.get('title') or '')}' style='width:45%'></label> "
            f"<label>主题 <input name='target_theme' value='{_esc(t.get('theme') or '')}' style='width:35%'></label>"
            if t.get("mode") == "new_meeting"
            else f"<p>写入目标：AISI 既有会议 ID = <b>{_esc(t.get('aisi_meeting_id'))}</b>（若为筹备中且有已确认发言会自动开会，不会关闭你正在进行中的会议）</p>"
        )

        human_checked = " checked" if review.get("human_reviewed") is True else ""
        att_checked = " checked" if review.get("write_attendance", True) else ""
        close_checked = " checked" if t.get("close_meeting", False) else ""
        gen_checked = " checked" if t.get("generate_minutes", True) else ""
        sup_checked = " checked" if review.get("allow_supplement") else ""
        prod_warning = (
            "<p class='warn'><b>注意：当前目标是默认生产库路径！</b>提交后勾选条目会真实进入正式台账。"
            "只想演练请先关闭本服务，把命令的 <code>--aisi-db</code> 指向副本库后重开。</p>"
            if is_prod
            else "<p class='ok'>当前目标为指定的数据库路径（非默认生产库路径）。</p>"
        )

        return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>AISI 会议审核确认台</title>
<style>
body{{font-family:-apple-system,'PingFang SC',sans-serif;background:#f4f6fa;color:#14213d;margin:0;padding:24px;line-height:1.6}}
.wrap{{max-width:1280px;margin:0 auto}}
h1{{font-size:26px;margin:0 0 6px}} h2{{font-size:19px;margin-top:0}}
.card{{background:#fff;border-radius:12px;padding:18px 20px;margin-bottom:16px;box-shadow:0 2px 12px rgba(0,0,0,.05)}}
.ok{{border-left:5px solid #0f766e;background:#f0fdfa}} .err{{border-left:5px solid #dc2626;background:#fef2f2}}
.prod-banner{{border-left:5px solid #d97706;background:#fffbeb}}
.muted{{color:#64748b;font-size:12px}} .warn{{color:#b45309}}
table{{width:100%;border-collapse:collapse;font-size:14px}} th,td{{padding:8px;border-bottom:1px solid #eef1f6;text-align:left;vertical-align:top}}
th{{background:#f8fafc;color:#475569}}
input[type=text],input:not([type]),select,textarea,input[type=date]{{font:inherit;padding:6px 8px;border:1px solid #cbd5e1;border-radius:6px;box-sizing:border-box}}
textarea{{width:100%;resize:vertical}} input.num{{width:74px}}
button{{font:inherit;padding:10px 18px;border:0;border-radius:8px;cursor:pointer;margin-right:12px;font-weight:600}}
.btn-draft{{background:#e2e8f0;color:#0f172a}} .btn-commit{{background:#b91c1c;color:#fff}} .btn-shutdown{{background:#334155;color:#fff}}
pre{{background:#0f172a;color:#e2e8f0;padding:14px;border-radius:10px;white-space:pre-wrap;font-size:13px}}
label.gate{{display:block;font-size:15px;font-weight:600;margin:8px 0;padding:8px;background:#f8fafc;border-radius:8px}}
</style></head><body><div class="wrap">
<h1>AISI 私董会 · 会议审核确认台</h1>
<div class="muted">会议：<b>{_esc(meeting_title)}</b>（<code>{_esc(self.meeting_id)}</code>） · 本地 loopback 服务，刷新页面会重新加载初始审核单（提交失败时会保留当次表单输入）。</div>

<div class="card prod-banner" style="margin-top:14px">
  <b>目标 AISI 数据库：</b><code>{_esc(target_aisi)}</code>
  {prod_warning}
</div>
{banner_html}
{result_html}

<form method="post" action="/submit">
<input type="hidden" name="token" value="{_esc(self.session_token)}">
<input type="hidden" name="full_form" value="1">

<div class="card">
  <h2>两道人工确认闸（必须同时勾选才会写入 AISI）</h2>
  <label class="gate"><input type="checkbox" name="human_reviewed" value="1"{human_checked}> 我已逐项核对说话人席位、发言类型与内容、行动项责任席与截止日期、结论候选（human_reviewed）</label>
  <label class="gate"><input type="checkbox" name="confirm_target_db" value="1"> 我已确认上方红框所示的目标 AISI 数据库路径（每次提交都需重新勾选）</label>
</div>

<div class="card">
  <h2>1. 说话人 → AISI 席位映射（用于出勤与默认席位归属）</h2>
  <table><thead><tr><th>说话人标签</th><th>AISI 席位</th><th>确认出席</th></tr></thead><tbody>{''.join(mp_html)}</tbody></table>
</div>

<div class="card">
  <h2>2. 发言台账（勾选 confirmed 才写入；未勾选不写入）</h2>
  <table><thead><tr><th>写入</th><th>说话人 / 原文引用</th><th>席位</th><th>类型</th><th>轮次</th><th>内容（可直接修改）</th></tr></thead><tbody>{''.join(sp_html)}</tbody></table>
</div>

<div class="card">
  <h2>3. 行动项（截止日期须为真实存在的 YYYY-MM-DD）</h2>
  <table><thead><tr><th>写入</th><th>标题 / 原文引用</th><th>责任席</th><th>截止日</th><th>优先级</th></tr></thead><tbody>{''.join(act_html)}</tbody></table>
</div>

<div class="card">
  <h2>4. 结论候选（只进 AISI 投票池，不自动生成投票结论）</h2>
  <table><thead><tr><th>写入</th><th>候选标题 / 原文引用</th><th>依据说明</th><th>提议席</th></tr></thead><tbody>{''.join(cand_html)}</tbody></table>
</div>

<div class="card">
  <h2>5. 会议状态与纪要选项</h2>
  {target_extra}
  <div style="margin-top:10px">
    <label><input type="checkbox" name="target_close_meeting" value="1"{close_checked}> 完成后关闭会议（closed）</label> &nbsp;
    <label><input type="checkbox" name="target_generate_minutes" value="1"{gen_checked}> 由 AISI 官方生成正式纪要</label> &nbsp;
    <label><input type="checkbox" name="write_attendance" value="1"{att_checked}> 登记已确认说话人的出勤</label> &nbsp;
    <label><input type="checkbox" name="allow_supplement" value="1"{sup_checked}> 允许对已提交过的库追加不同内容（慎用）</label>
  </div>
</div>

<div class="card">
  <button class="btn-draft" type="submit" name="action" value="save_draft">保存草稿到本地（不写 AISI）</button>
  <button class="btn-commit" type="submit" name="action" value="commit_aisi">确认并写入 AISI（等同 --confirm）</button>
</div>
</form>

<div class="card">
  <form method="post" action="/shutdown" onsubmit="return confirm('确定关闭本地审核服务？未提交的修改不会保存。')">
    <input type="hidden" name="token" value="{_esc(self.session_token)}">
    <button class="btn-shutdown" type="submit">关闭本地审核服务并退出命令</button>
    <span class="muted">音频 SHA-256：{_esc(audio_sha[:16])}…（服务闲置到期也会自动退出）</span>
  </form>
</div>
</div></body></html>"""


class ReviewWebServer:
    def __init__(self, app: ReviewWebApp, port: int = 0, max_lifetime_s: float = 1800.0):
        self.app = app
        owner = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "WorkbenchReview/1.0"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _host_ok(self) -> bool:
                port = owner.httpd.server_address[1]
                host = (self.headers.get("Host") or "").strip().lower()
                return host in {f"127.0.0.1:{port}", f"localhost:{port}"}

            def _token_ok(self, provided: str) -> bool:
                return bool(provided) and hmac.compare_digest(provided, owner.app.session_token)

            def _respond(self, status: int, body: bytes, content_type: str, extra_headers: Mapping[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _html(self, status: int, text: str) -> None:
                self._respond(status, text.encode("utf-8"), "text/html; charset=utf-8")

            def _text(self, status: int, text: str) -> None:
                self._respond(status, text.encode("utf-8"), "text/plain; charset=utf-8")

            def do_GET(self) -> None:  # noqa: N802
                if not self._host_ok():
                    self._text(403, "Forbidden host")
                    return
                u = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(u.query)
                token = (qs.get("token") or [""])[0]
                if u.path == "/":
                    if not self._token_ok(token):
                        self._text(403, "无效或缺失审核令牌")
                        return
                    self._html(200, owner.app.render_page())
                elif u.path == "/download":
                    if not self._token_ok(token):
                        self._text(403, "无效或缺失审核令牌")
                        return
                    p = owner.app.last_draft_path
                    if not p or not p.is_file():
                        self._text(404, "尚未保存草稿")
                        return
                    self._respond(
                        200, p.read_bytes(), "application/json; charset=utf-8",
                        {"Content-Disposition": 'attachment; filename="review.json"'},
                    )
                else:
                    self._text(404, "Not found")

            def do_POST(self) -> None:  # noqa: N802
                if not self._host_ok():
                    self._text(403, "Forbidden host")
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._text(400, "Bad Content-Length")
                    return
                if length <= 0 or length > _MAX_BODY:
                    self._text(413, "Payload too large or empty")
                    return
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                form = urllib.parse.parse_qs(raw, keep_blank_values=True)
                token = (form.get("token") or [""])[0]
                if not self._token_ok(token):
                    self._text(403, "无效或缺失审核令牌")
                    return
                u = urllib.parse.urlsplit(self.path)
                if u.path == "/submit":
                    status, page = owner.app.handle_submit(form)
                    self._html(status, page)
                elif u.path == "/shutdown":
                    self._html(
                        200,
                        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>已关闭</title>"
                        "<body style='font-family:sans-serif;padding:40px'><h2>本地审核服务已安全关闭</h2>"
                        "<p>可以关闭此浏览器标签页，终端命令也会自动结束。</p></body></html>",
                    )
                    threading.Thread(target=owner.stop, daemon=True).start()
                else:
                    self._text(404, "Not found")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), Handler)
        self.httpd.daemon_threads = True
        self.port = int(self.httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.url = f"{self.base_url}/?token={self.app.session_token}"
        self.max_lifetime_s = float(max_lifetime_s)
        self.thread: threading.Thread | None = None
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._started = False
        self._closed = False

    def start(self) -> None:
        with self._lock:
            if self._started and not self._closed:
                return
            self.thread = threading.Thread(
                target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
            )
            self.thread.start()
            self._started = True
            if self.max_lifetime_s > 0:
                self._timer = threading.Timer(self.max_lifetime_s, self.stop)
                self._timer.daemon = True
                self._timer.start()

    def stop(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
            if self._started:
                try:
                    self.httpd.shutdown()
                except Exception:  # noqa: BLE001
                    pass
            self.httpd.server_close()
            th = self.thread
        if th is not None and th is not threading.current_thread():
            th.join(timeout=3.0)
