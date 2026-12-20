"""Isolated local stand-in for the Hermass web/API surface.

Serves real HTTP on 127.0.0.1 with a thread; no Hermass source is touched.
Since Task 5 the contract mirrors the REAL isolated Hermass service
(recorded fixtures under tests/fixtures/hermass_real/), not the earlier
assumed one:

- page routes GET /strategy-lab/templates and GET /strategy-lab/start return
  content only with a valid session cookie; otherwise a 303 to the login
  page without issuing any cookie;
- POST /onboarding/login (and only that path) validates the invite form and
  issues the session cookie with a 303 redirect;
- POST /api/strategy-lab/conversation/sessions accepts only
  mode="deterministic" and records any assisted/model attempt; the session
  view uses ``session_id`` and is ``needs_clarification`` until the message
  carries a position size (``仓位``), exactly like the deterministic kernel;
- POST .../turns and .../compile follow the real bundle shape
  (``{"session": {...}, "dsl": ..., "validation": {...}}``);
- POST /api/strategy-lab/validate answers the real envelope
  ``{"trace_id", "success", "validation": {...}, "red_line_result": {...}}``
  and triggers the real RL_EXIT_MUST_HAVE_STOP_LOSS rule when the DSL exit
  has no protective stop;
- POST /api/strategy-lab/preview answers
  ``{"trace_id", "success", "preview": {"overall": {...}}}`` and never
  carries a data version;
- POST /api/strategy-lab/backtest answers
  ``{"trace_id", "success", "backtest": {...}}`` with metrics and a real
  data version; an unknown version is a 404 with the real
  ``BT_DATA_VERSION_NOT_FOUND`` detail; the body must use
  ``initial_capital`` and must not contain broker state (both asserted);
- GET /api/strategy-lab/runs/{trace_id}/evidence answers the real timeline
  envelope ``{"trace_id", "success", "evidence": {"summary", "entries"}}``;
- the template one-click route POST /strategy-lab/templates/{id}/run
  defaults to the REAL current service behavior (legacy ids 500 with the
  committed route/API drift, AlgoCloud ids render an initialization-failure
  page) so tests exercise the honest unsupported path; setting
  ``template_route_working = True`` models a healthy service for the
  completed-path tests;
- POST /strategy-lab/templates/compare/report expects the repeated-key form
  and renders an HTML report mentioning the selected template ids;
- GET /api/strategy-lab/runs/{trace_id}/report returns the persisted report.

Error injection (fail_with / hang) lets tests exercise the connector's
stable error mapping and timeout path. Behaviour flags let tests prove that
a status-only or foreign-trace answer is never proof of success.
"""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SCHEMA_VERSION = "strategy_dsl_v2"
SESSION_COOKIE = "hermass_session"
LOGIN_PATH = "/onboarding/login"
TEMPLATES_PATH = "/strategy-lab/templates"
START_PATH = "/strategy-lab/start"
SESSIONS_PATH = "/api/strategy-lab/conversation/sessions"
VALIDATE_PATH = "/api/strategy-lab/validate"
PREVIEW_PATH = "/api/strategy-lab/preview"
BACKTEST_PATH = "/api/strategy-lab/backtest"
RUNS_PATH = "/api/strategy-lab/runs"
COMPARE_REPORT_PATH = "/strategy-lab/templates/compare/report"
KNOWN_TEMPLATES = ("ma", "state_volume")
TEMPLATE_RUN_PAGE_PREFIX = "/strategy-lab/templates"
TEMPLATE_NAMES = {
    "ma": "短线均线金叉",
    "state_volume": "状态量能共振",
    "momentum_6m": "6个月动量策略",
}
AVAILABLE_DATA_VERSION = "data-p116-foundation-2024-v1"
STOP_RULE = "RL_EXIT_MUST_HAVE_STOP_LOSS"
PREVIEW_HITS = 140505


def build_dsl(message, include_stop=True):
    """Real strategy_dsl_v2 DSL derived from the frozen sample dialogue."""

    match = re.search(r"止损(\d+(?:\.\d+)?)%", message or "")
    position = re.search(r"仓位(\d+(?:\.\d+)?)%", message or "")
    dsl = {
        "schema_version": SCHEMA_VERSION,
        "strategy_id": "sample_ma_5_20_stop_8",
        "name": "MA Crossover Draft",
        "entry": [
            {"condition_type": "ma_golden_cross",
             "params": {"fast_period": 5, "slow_period": 20},
             "logic": "and", "weight": 1.0},
        ],
        "filters": [],
        "exit": [
            {"condition_type": "price_cross_ma",
             "params": {"timeframe": "D1", "ma_period": 10,
                        "direction": "below"},
             "logic": "and", "weight": 1.0},
        ],
        "risk": {
            "risk_per_trade": 0.02,
            "max_position_pct": (float(position.group(1)) / 100.0
                                 if position else 0.2),
            "stop_loss_required": True,
        },
        "execution": {"mode": "paper", "human_confirm_required": True},
        "provenance": {"created_by": "draft_ir_compiler",
                       "source_line": "source_to_strategy"},
    }
    if include_stop:
        dsl["exit"].append(
            {"condition_type": "stop_loss_pct",
             "params": {"value": (float(match.group(1)) / 100.0
                                  if match else 0.08)},
             "logic": "or", "weight": 1.0})
    return dsl


def _has_stop(dsl):
    protective = {"stop_loss_pct", "peak_drawdown_stop", "atr_trailing_stop"}
    return any(
        isinstance(cond, dict) and cond.get("condition_type") in protective
        for cond in (dsl.get("exit") or [])
    )


class FakeHermassApi:
    INVITE_TOKEN = "wba-test-only"

    def __init__(self, host="127.0.0.1", port=0):
        self.request_log = []            # [(method, path)]
        self.session_create_bodies = []  # parsed JSON bodies of session POSTs
        self.set_cookie_paths = []       # paths that issued Set-Cookie
        self.assisted_model_calls = []   # any assisted/model endpoint hits
        self.failures = {}               # path -> status code to return
        self.hangs = set()               # path suffixes that sleep before reply
        self.compile_done_only = False   # compile answers a done-only bundle
        self.compile_drops_stop = False  # compiled DSL lacks the stop exit
        self.validate_done_only = False  # validate answers {"status": "done"}
        self.preview_overall_failed = False  # preview overall_status=failed
        self.preview_overall_partial = True  # partial unless flag above
        self.backtest_done_only = False  # backtest answers status-only body
        self.backtest_wrong_trace = False  # backtest replies a foreign trace
        self.backtest_data_version = AVAILABLE_DATA_VERSION
        self.evidence_without_trades = False  # evidence omits trade entries
        self.preview_bodies = []         # parsed JSON bodies of preview POSTs
        self.backtest_bodies = []        # parsed JSON bodies of backtest POSTs
        self.compare_bodies = []         # raw form bodies of compare POSTs
        self.template_route_working = False  # real service: route is broken
        self.template_run_omits_trace = False   # page has no trace input
        self.compare_omits_mentions = False     # page omits template mentions
        self.report_done_only = False    # run report answers {"status": "done"}
        self.report_wrong_trace = False  # run report replies a foreign trace
        self.run_evidence = {}           # trace_id -> summary + entries
        self.template_runs = {}          # trace_id -> template run record
        self.sessions = {}
        self._cookies = set()
        self._seq = 0
        self._host = host
        self._port = port
        self._server = None
        self._thread = None

    @property
    def base_url(self):
        return f"http://{self._host}:{self._server.server_address[1]}"

    def fail_with(self, path, status):
        self.failures[path] = status

    def hang(self, path):
        self.hangs.add(path)

    def start(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def do_GET(self):
                api._handle(self, "GET")

            def do_POST(self):
                api._handle(self, "POST")

        self._server = ThreadingHTTPServer((self._host, self._port), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    # -- routing ---------------------------------------------------------

    def _handle(self, handler, method):
        parsed = urlparse(handler.path)
        path = parsed.path
        self.request_log.append((method, path))
        for suffix, status in self.failures.items():
            if path.endswith(suffix):
                self._reply(handler, status, {"detail": "injected failure"})
                return
        if any(path.endswith(suffix) for suffix in self.hangs):
            time.sleep(3)
        if "assisted" in path or path.startswith("/api/models"):
            self.assisted_model_calls.append(path)
            self._reply(handler, 404, {"detail": "assisted mode unavailable"})
            return
        if method == "GET":
            self._handle_get(handler, path)
        else:
            self._handle_post(handler, path, parsed)

    def _handle_get(self, handler, path):
        if path in (TEMPLATES_PATH, START_PATH):
            if not self._authenticated(handler):
                self._redirect_login(handler, path)
                return
            if path == TEMPLATES_PATH:
                body = ("<html><body><h1>策略模板库</h1>"
                        "<ul><li>ma</li><li>state_volume</li></ul>"
                        "</body></html>")
            else:
                body = ("<html><body><h1>开始使用 Hermass</h1>"
                        "<ol><li>第一步：打开模板库</li></ol>"
                        "</body></html>")
            self._reply(handler, 200, body,
                        content_type="text/html; charset=utf-8")
            return
        if path.startswith(RUNS_PATH + "/") and path.endswith("/evidence"):
            if not self._authenticated(handler):
                self._reply(handler, 401, {"detail": "authentication required"})
                return
            self._evidence(handler, path)
            return
        if path.startswith(RUNS_PATH + "/") and path.endswith("/report"):
            if not self._authenticated(handler):
                self._reply(handler, 401, {"detail": "authentication required"})
                return
            self._run_report(handler, path)
            return
        self._reply(handler, 404, {"detail": "not found"})

    def _handle_post(self, handler, path, parsed):
        if path == LOGIN_PATH:
            self._login(handler, parsed)
            return
        if not self._authenticated(handler):
            self._reply(handler, 401, {"detail": "authentication required"})
            return
        if path == SESSIONS_PATH:
            self._create_session(handler)
            return
        if path.startswith(SESSIONS_PATH + "/") and path.endswith("/compile"):
            self._compile(handler, path)
            return
        if path.startswith(SESSIONS_PATH + "/") and path.endswith("/turns"):
            self._turn(handler, path)
            return
        if path == VALIDATE_PATH:
            self._validate(handler)
            return
        if path == PREVIEW_PATH:
            self._preview(handler)
            return
        if path == BACKTEST_PATH:
            self._backtest(handler)
            return
        if path.startswith(TEMPLATE_RUN_PAGE_PREFIX + "/") \
                and path.endswith("/run"):
            self._run_template_page(handler, path)
            return
        if path == COMPARE_REPORT_PATH:
            self._compare_report(handler)
            return
        self._reply(handler, 404, {"detail": "not found"})

    # -- endpoint behaviors ----------------------------------------------

    def _login(self, handler, parsed):
        form = parse_qs(parsed.query)
        length = int(handler.headers.get("Content-Length") or 0)
        if length:
            form = parse_qs(handler.rfile.read(length).decode("utf-8"))
        value = lambda key: (form.get(key) or [None])[0]
        invite = value("invite_token")
        nxt = value("next") or "/"
        if invite != self.INVITE_TOKEN:
            self._reply(handler, 403, {"detail": "invalid invite token"})
            return
        if value("login_mode") != "token" or value("agree_disclaimer") != "on" \
                or not nxt.startswith("/") or nxt.startswith("//"):
            self._reply(handler, 422, {"detail": "invalid login form"})
            return
        self._seq += 1
        token = f"fake-session-{self._seq}"
        self._cookies.add(token)
        self.set_cookie_paths.append(LOGIN_PATH)
        handler.send_response(303)
        handler.send_header("Location", nxt)
        handler.send_header("Set-Cookie", f"{SESSION_COOKIE}={token}; Path=/")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    def _create_session(self, handler):
        body = self._read_json(handler)
        self.session_create_bodies.append(body)
        if body.get("mode") != "deterministic":
            self.assisted_model_calls.append(SESSIONS_PATH)
            self._reply(handler, 422, {"detail": "only deterministic mode is available"})
            return
        self._seq += 1
        message = body.get("message") or ""
        complete = bool(re.search(r"仓位\s*\d+", message))
        session = {
            "session_id": f"conv-{self._seq:04d}",
            "root_trace_id": f"conv-trace-{self._seq:04d}",
            "actor_id": "pilot:tester",
            "status": "draft_ready" if complete else "needs_clarification",
            "mode": "deterministic",
            "intake_type": "idea",
            "revision": 1,
            "missing_fields": [] if complete else ["max_position_pct"],
            "slots": {},
            "turns": [{"role": "user", "content": message}],
        }
        self.sessions[session["session_id"]] = session
        self._reply(handler, 200, {"session": session})

    def _turn(self, handler, path):
        session_id = path[len(SESSIONS_PATH) + 1:-len("/turns")]
        session = self.sessions.get(session_id)
        if session is None:
            self._reply(handler, 404, {"detail": "unknown session"})
            return
        body = self._read_json(handler)
        if body.get("expected_revision") != session["revision"]:
            self._reply(handler, 409, {"detail": "revision_conflict"})
            return
        session = dict(session)
        session["revision"] += 1
        session["status"] = "draft_ready"
        session["missing_fields"] = []
        session["turns"] = [*session["turns"],
                            {"role": "user", "content": body.get("message")}]
        self.sessions[session_id] = session
        self._reply(handler, 200, {"session": session})

    def _compile(self, handler, path):
        session_id = path[len(SESSIONS_PATH) + 1:-len("/compile")]
        session = self.sessions.get(session_id)
        if session is None:
            self._reply(handler, 404, {"detail": "unknown session"})
            return
        body = self._read_json(handler)
        if body.get("expected_revision") != session["revision"]:
            self._reply(handler, 409, {"detail": "revision_conflict"})
            return
        if self.compile_done_only:
            self._reply(handler, 200, {"status": "done"})
            return
        message = " ".join(
            turn.get("content", "") for turn in session["turns"])
        dsl = build_dsl(message, include_stop=not self.compile_drops_stop)
        bundle = {
            "session": session,
            "source_card": {},
            "draft": {},
            "dsl": dsl,
            "validation": {"passed": True, "errors": [], "warnings": []},
            "red_line": {"passed": True, "triggered_rules": []},
            "builder_compatible": True,
        }
        self._reply(handler, 200, bundle)

    def _validate(self, handler):
        body = self._read_json(handler)
        if self.validate_done_only:
            self._reply(handler, 200, {"status": "done"})
            return
        dsl = body.get("dsl") or {}
        triggered = []
        if dsl.get("schema_version") != SCHEMA_VERSION:
            triggered.append("schema_version_required")
        if not _has_stop(dsl):
            triggered.append(STOP_RULE)
        validation = {
            "trace_id": body.get("trace_id") or "",
            "passed": not triggered,
            "level": "error" if triggered else "ok",
            "errors": [
                {"level": "red_line", "code": code,
                 "message": code, "path": "exit", "detail": {},
                 "suggestion": ""}
                for code in triggered
            ],
            "warnings": [],
            "red_line_result": {"passed": not triggered,
                                "triggered_rules": triggered},
        }
        self._reply(handler, 200, {
            "trace_id": body.get("trace_id") or "",
            "success": not triggered,
            "validation": validation,
            "red_line_result": validation["red_line_result"],
        })

    def _preview(self, handler):
        body = self._read_json(handler)
        self.preview_bodies.append(body)
        dsl = body.get("dsl") or {}
        if not _has_stop(dsl):
            red_line = {"passed": False, "triggered_rules": [STOP_RULE]}
            self._reply(handler, 403, {
                "trace_id": body.get("trace_id") or "",
                "success": False,
                "errors": [f"Red line violation: {STOP_RULE}"],
                "red_line_result": red_line,
            })
            return
        if body.get("data_source") != "duckdb":
            self._reply(handler, 422, {"detail": "unsupported data_source"})
            return
        status = "failed" if self.preview_overall_failed \
            else ("partial" if self.preview_overall_partial else "success")
        self._reply(handler, 200, {
            "trace_id": body.get("trace_id") or "",
            "success": status != "failed",
            "preview": {
                "trace_id": body.get("trace_id") or "",
                "dsl_version": SCHEMA_VERSION,
                "input_hash": "preview-input-hash",
                "overall": {
                    "overall_status": status,
                    "total_sections": 2,
                    "sections_with_context_required": 1,
                    "total_estimated_hits": 0 if status == "failed"
                    else PREVIEW_HITS,
                    "errors": [] if status != "failed" else ["preview failed"],
                    "warnings": [],
                },
                "sections": [],
                "errors": [],
            },
        })

    def _backtest(self, handler):
        body = self._read_json(handler)
        self.backtest_bodies.append(body)
        if "initial_capital" not in body or "initial_cash" in body:
            self._reply(handler, 422, {"detail": {
                "code": "invalid_contract",
                "message": "initial_capital is required"}})
            return
        for forbidden in ("existing_positions", "broker_snapshot"):
            if forbidden in body:
                self._reply(handler, 422, {"detail": {
                    "code": "invalid_contract",
                    "message": f"{forbidden} is forbidden"}})
                return
        version = body.get("data_version")
        if version is not None and version != self.backtest_data_version:
            self._reply(handler, 404, {"detail": {
                "trace_id": body.get("trace_id") or "",
                "success": False,
                "errors": [
                    f"BT_DATA_VERSION_NOT_FOUND: {version} is not "
                    f"available in canonical_bars_d1"],
            }})
            return
        trace_id = body.get("trace_id")
        if self.backtest_done_only:
            self._reply(handler, 200, {
                "trace_id": trace_id, "success": True,
                "backtest": {"status": "done"},
            })
            return
        version = version or self.backtest_data_version
        reply_trace = "trace-forged" if self.backtest_wrong_trace else trace_id
        self.run_evidence[trace_id] = {
            "summary": {
                "audit_record_count": 2,
                "has_backtest": True,
                "trade_count": 0 if self.evidence_without_trades else 2,
                "trade_event_count": 0 if self.evidence_without_trades else 2,
                "timeline_count": 5,
                "truncated": False,
            },
            "entries": [
                {"kind": "audit", "timestamp": "2024-03-31T09:30:00+08:00",
                 "title": "Audit: log_backtest",
                 "payload": {"trace_id": trace_id}},
                {"kind": "backtest", "timestamp": "2024-03-31T09:31:00+08:00",
                 "title": "Backtest: success",
                 "payload": {"trace_id": trace_id, "status": "success"}},
            ] + ([] if self.evidence_without_trades else [
                {"kind": "trade", "timestamp": "2024-01-15T10:00:00+08:00",
                 "title": "Trade t1: 000001.SZ",
                 "payload": {"trace_id": trace_id, "symbol": "000001.SZ"}},
                {"kind": "trade_event",
                 "timestamp": "2024-01-15T10:00:01+08:00",
                 "title": "entry evidence: 000001.SZ",
                 "payload": {"trace_id": trace_id}},
            ]),
        }
        self._reply(handler, 200, {
            "trace_id": reply_trace,
            "success": True,
            "backtest": {
                "trace_id": reply_trace,
                "status": "success",
                "mode": "light_real_v1",
                "metrics": {
                    "total_return": 0.0504,
                    "trade_count": 0 if self.evidence_without_trades else 2,
                    "total_trades": 0 if self.evidence_without_trades else 2,
                    "win_rate": 0.5,
                },
                "trade_count": 0 if self.evidence_without_trades else 2,
                "trades": [],
                "risk_flags": [],
                "state_breakdown": {},
                "data_version": version,
                "data_meta": {},
                "elapsed_seconds": 0.5,
                "errors": [],
                "daily_curve": [],
                "daily_curve_total_count": 0,
                "trades_truncated": False,
            },
        })

    def _evidence(self, handler, path):
        trace_id = path[len(RUNS_PATH) + 1:-len("/evidence")]
        record = self.run_evidence.get(trace_id)
        if record is None:
            self._reply(handler, 404, {"detail": "not found"})
            return
        self._reply(handler, 200, {
            "trace_id": trace_id,
            "success": True,
            "evidence": record,
        })

    def _run_template_page(self, handler, path):
        template_id = path[len(TEMPLATE_RUN_PAGE_PREFIX) + 1:-len("/run")]
        if not self.template_route_working:
            if template_id in KNOWN_TEMPLATES:
                # Real service: committed route/API drift -> bare 500.
                self._reply(handler, 500, "Internal Server Error")
                return
            html = ("<html><body><p>模板一键运行初始化失败: 'dict' object has "
                    "no attribute 'natural_language'</p></body></html>")
            self._reply(handler, 200, html,
                        content_type="text/html; charset=utf-8")
            return
        if template_id not in KNOWN_TEMPLATES:
            html = (f"<html><body><p>未找到模板: {template_id}</p>"
                    "</body></html>")
            self._reply(handler, 200, html,
                        content_type="text/html; charset=utf-8")
            return
        if self.template_run_omits_trace:
            html = ("<html><body><p>模板一键运行完成</p></body></html>")
            self._reply(handler, 200, html,
                        content_type="text/html; charset=utf-8")
            return
        self._seq += 1
        trace_id = f"trace-tpl-{self._seq:04d}"
        self.template_runs[trace_id] = {
            "trace_id": trace_id,
            "template_id": template_id,
            "data_version": AVAILABLE_DATA_VERSION,
            "metrics": {
                "total_return": 1.5 if template_id == "ma" else 3.4,
                "trade_count": 2 if template_id == "ma" else 5,
            },
        }
        html = (f'<html><body><input type="text" id="trace_id" '
                f'name="trace_id" value="{trace_id}" required>'
                f"<p>模板一键运行完成</p></body></html>")
        self._reply(handler, 200, html,
                    content_type="text/html; charset=utf-8")

    def _compare_report(self, handler):
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length).decode("utf-8") if length else ""
        self.compare_bodies.append(raw)
        form = parse_qs(raw)
        template_ids = form.get("selected_template_ids") or []
        reportable = [
            template_id for template_id in template_ids
            if any(run["template_id"] == template_id
                   for run in self.template_runs.values())
        ]
        if len(reportable) < 2:
            html = ("<html><body><p>请至少选择 2 个已完成且有核心指标的模板"
                    "生成对比报告。</p></body></html>")
            self._reply(handler, 200, html,
                        content_type="text/html; charset=utf-8")
            return
        mentions = reportable if not self.compare_omits_mentions else []
        items = "".join(
            f"<p>{TEMPLATE_NAMES.get(tid, tid)}</p><table>{tid}</table>"
            for tid in mentions)
        html = f"<html><body><h2>模板对比报告</h2>{items}</body></html>"
        self._reply(handler, 200, html,
                    content_type="text/html; charset=utf-8")

    def _run_report(self, handler, path):
        trace_id = path[len(RUNS_PATH) + 1:-len("/report")]
        record = self.template_runs.get(trace_id)
        if record is None:
            evidence = self.run_evidence.get(trace_id)
            summary = evidence.get("summary") if isinstance(evidence, dict) else None
            if isinstance(summary, dict) and summary.get("has_backtest"):
                record = {
                    "trace_id": trace_id,
                    "template_id": "backtest",
                    "data_version": self.backtest_data_version,
                    "metrics": {
                        "trade_count": summary.get("trade_count", 0),
                        "total_trades": summary.get("trade_count", 0),
                    },
                }
        if record is None:
            self._reply(handler, 404, {"detail": "not found"})
            return
        if self.report_done_only:
            self._reply(handler, 200, {"status": "done", "trace_id": trace_id})
            return
        reply_trace = "trace-forged" if self.report_wrong_trace else trace_id
        self._reply(handler, 200, {
            "trace_id": reply_trace,
            "success": True,
            "report": {
                "trace_id": reply_trace,
                "template_id": record["template_id"],
                "data_version": record["data_version"],
                "status": "success",
                "metrics": record["metrics"],
                "data_meta": {},
                "daily_curve": [],
            },
        })

    # -- helpers ----------------------------------------------------------

    def _authenticated(self, handler):
        cookie = handler.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE and value in self._cookies:
                return True
        return False

    def _redirect_login(self, handler, next_path):
        handler.send_response(303)
        handler.send_header("Location", f"{LOGIN_PATH}?next={next_path}")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    def _read_json(self, handler):
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def _reply(self, handler, status, payload, content_type="application/json"):
        if isinstance(payload, str):
            body = payload.encode("utf-8")
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", content_type)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
