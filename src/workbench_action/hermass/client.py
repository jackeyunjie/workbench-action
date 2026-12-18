"""Hermass HTTP connector for H01–H10.

Uses ``httpx.Client`` with a same-origin cookie jar and a fixed timeout.
H04 always compiles through the deterministic conversation mode — an
assisted/model path is never called. A ``done`` status without a DSL,
validation, metrics or evidence payload is an incomplete response, never
proof of success. Research calls require a real data version and block on
preview red lines. H09 runs only the supported template ids and never
substitutes an unknown one; H10 persists run reports locally and never
shares them. Errors map to stable machine codes and never carry
response bodies.
"""

import hashlib
import http.cookiejar
import json
from typing import Any, Mapping

import httpx

from ..errors import WorkbenchActionError
from .models import CompiledStrategy, NavigationResult, ValidationResult

WORKFLOW_ID = "hermass-v1"
CONNECTOR_VERSION = "0.1.0"

LOGIN_PATH = "/onboarding/login"
TEMPLATES_PATH = "/strategy-lab/templates"
START_PATH = "/strategy-lab/start"
SESSIONS_PATH = "/api/strategy-lab/conversation/sessions"
VALIDATE_PATH = "/api/strategy-lab/validate"


class HermassError(WorkbenchActionError):
    code = "ERR_HERMASS"


class HermassForbiddenError(HermassError):
    code = "ERR_HERMASS_FORBIDDEN"


class HermassUnprocessableError(HermassError):
    code = "ERR_HERMASS_UNPROCESSABLE"


class HermassUpstreamError(HermassError):
    code = "ERR_HERMASS_UPSTREAM"


class HermassTimeoutError(HermassError):
    code = "ERR_HERMASS_TIMEOUT"


class HermassHttpError(HermassError):
    code = "ERR_HERMASS_HTTP"


class HermassIncompleteResponseError(HermassError):
    code = "ERR_HERMASS_INCOMPLETE"


class HermassValidationFailedError(HermassError):
    code = "ERR_HERMASS_VALIDATION_FAILED"

    def __init__(self, triggered_rules):
        self.triggered_rules = tuple(str(rule) for rule in triggered_rules)
        super().__init__(",".join(self.triggered_rules))


class HermassUnsupportedError(HermassError):
    """A capability the real service does not provide was requested."""

    code = "ERR_HERMASS_UNSUPPORTED"


def canonical_json_hash(value: Any) -> str:
    """SHA-256 of the stable JSON serialization (sorted keys, compact)."""

    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# Imported here (after the error classes above) because research/evidence
# extend the connector through mixins while reusing those error types.
from .evidence import HermassEvidence          # noqa: E402
from .research import HermassResearch          # noqa: E402
from .pack import HermassPack                  # noqa: E402


class HermassConnector(HermassResearch, HermassEvidence, HermassPack):
    """Connector covering navigation, compile, validation, research and
    template comparison/report export."""

    def __init__(self, base_url: str, cookie_jar=None, timeout_s: int = 60,
                 transport: httpx.BaseTransport | None = None):
        self._base_url = base_url.rstrip("/")
        self._transport = transport
        jar = cookie_jar if cookie_jar is not None \
            else http.cookiejar.CookieJar()
        self._client = httpx.Client(
            base_url=self._base_url,
            cookies=jar,
            timeout=timeout_s,
            follow_redirects=False,
            transport=transport,
        )

    # -- H01/H02 navigation ----------------------------------------------

    def open_templates(self) -> NavigationResult:
        return self._navigate(TEMPLATES_PATH)

    def open_getting_started(self) -> NavigationResult:
        return self._navigate(START_PATH)

    def probe_login_wall(self, path: str) -> NavigationResult:
        """Anonymous GET proving the login wall before any session exists.

        Uses a fresh cookie-free client so the wall verdict never depends on
        a previously established session.
        """

        client = httpx.Client(base_url=self._base_url, timeout=30,
                              follow_redirects=False,
                              transport=self._transport)
        try:
            response = client.get(path)
        except httpx.TimeoutException as exc:
            raise HermassTimeoutError("timeout") from exc
        except httpx.TransportError as exc:
            raise HermassHttpError("transport_error") from exc
        return self._navigation_result(path, response)

    def fetch_page(self, path: str) -> tuple[NavigationResult, str]:
        """Session-authenticated GET returning the navigation result and the
        rendered page text for copy verification."""

        response = self._request("GET", path)
        nav = self._navigation_result(path, response)
        return nav, response.text

    @staticmethod
    def _navigation_result(path: str,
                           response: httpx.Response) -> NavigationResult:
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location") or ""
            return NavigationResult(
                requested_path=path,
                url=location or path,
                status_code=response.status_code,
                reached=False,
                login_required=location.startswith(LOGIN_PATH),
            )
        return NavigationResult(
            requested_path=path,
            url=str(response.url),
            status_code=response.status_code,
            reached=response.status_code < 400,
            login_required=False,
        )

    def _navigate(self, path: str) -> NavigationResult:
        response = self._request("GET", path)
        return self._navigation_result(path, response)

    # -- invite login ------------------------------------------------------

    def login_with_invite(self, token: str, next_path: str = "/") \
            -> NavigationResult:
        response = self._request(
            "POST", LOGIN_PATH,
            data={
                "login_mode": "token",
                "invite_token": token,
                "agree_disclaimer": "on",
                "next": next_path,
            },
        )
        return NavigationResult(
            requested_path=LOGIN_PATH,
            url=response.headers.get("location") or str(response.url),
            status_code=response.status_code,
            reached=response.status_code < 400,
            login_required=False,
        )

    # -- H04 deterministic compile -----------------------------------------

    def compile_strategy(self, message: str) -> CompiledStrategy:
        session = self._create_deterministic_session(message)
        response = self._request(
            "POST",
            f"{SESSIONS_PATH}/{session['session_id']}/compile",
            json={"expected_revision": session["revision"]},
        )
        return self._compiled_from_payload(
            self._json(response), session["root_trace_id"])

    def start_deterministic_session(self, message: str) -> Mapping[str, Any]:
        """Create a deterministic conversation session (real contract:
        ``{"session": ConversationSessionView}`` with ``session_id``)."""

        return self._create_deterministic_session(message)

    def add_deterministic_turn(
            self, session_id: str, message: str,
            expected_revision: int) -> Mapping[str, Any]:
        response = self._request(
            "POST", f"{SESSIONS_PATH}/{session_id}/turns",
            json={"message": message, "expected_revision": expected_revision},
        )
        session = self._json(response).get("session")
        if not isinstance(session, dict) or not session.get("session_id"):
            raise HermassIncompleteResponseError("missing_session")
        return session

    def compile_deterministic_session(
            self, session_id: str, expected_revision: int) -> CompiledStrategy:
        response = self._request(
            "POST", f"{SESSIONS_PATH}/{session_id}/compile",
            json={"expected_revision": expected_revision},
        )
        payload = self._json(response)
        session = payload.get("session")
        root_trace = session.get("root_trace_id") \
            if isinstance(session, dict) else None
        return self._compiled_from_payload(payload, root_trace)

    @staticmethod
    def _compiled_from_payload(
            payload: Mapping[str, Any],
            root_trace: Any) -> CompiledStrategy:
        dsl = payload.get("dsl")
        if not isinstance(dsl, dict):
            # A bare {"status": "done"} is never proof of a compiled DSL.
            raise HermassIncompleteResponseError("missing_dsl")
        trace_id = payload.get("trace_id") or root_trace
        if trace_id is None:
            provenance = dsl.get("provenance")
            if isinstance(provenance, dict):
                trace_id = provenance.get("trace_id")
        if trace_id is None:
            raise HermassIncompleteResponseError("missing_trace")
        return CompiledStrategy(
            dsl=dsl,
            trace_id=str(trace_id),
            input_hash=canonical_json_hash(dsl),
            raw_validation=payload.get("validation"),
        )

    def _create_deterministic_session(self, message: str) -> Mapping[str, Any]:
        response = self._request(
            "POST", SESSIONS_PATH,
            json={"message": message, "mode": "deterministic"},
        )
        payload = self._json(response)
        session = payload.get("session")
        session_id = session.get("session_id") or session.get("id") \
            if isinstance(session, dict) else None
        if not isinstance(session, dict) or not session_id \
                or session.get("root_trace_id") is None \
                or session.get("revision") is None:
            raise HermassIncompleteResponseError("missing_session")
        if not session.get("session_id"):
            session = {**session, "session_id": session_id}
        return session

    # -- H05 validation -----------------------------------------------------

    def validate_dsl(self, dsl: dict, trace_id: str) -> ValidationResult:
        response = self._request(
            "POST", VALIDATE_PATH,
            json={"dsl": dict(dsl), "trace_id": trace_id},
        )
        payload = self._json(response)
        validation = payload.get("validation")
        red_line = payload.get("red_line_result")
        if isinstance(validation, dict) and "passed" in validation:
            triggered = red_line.get("triggered_rules") \
                if isinstance(red_line, dict) else []
            if triggered is None:
                triggered = []
            return ValidationResult(
                passed=bool(validation["passed"]),
                triggered_rules=tuple(str(rule) for rule in triggered),
                trace_id=str(payload.get("trace_id") or trace_id),
                raw=payload,
            )
        if "passed" not in payload or "triggered_rules" not in payload:
            raise HermassIncompleteResponseError("missing_validation")
        return ValidationResult(
            passed=bool(payload["passed"]),
            triggered_rules=tuple(str(rule)
                                  for rule in payload["triggered_rules"]),
            trace_id=str(payload.get("trace_id") or trace_id),
            raw=payload,
        )

    def create_and_validate_sample(self, message: str) -> CompiledStrategy:
        compiled = self.compile_strategy(message)
        validation = self.validate_dsl(compiled.dsl, trace_id=compiled.trace_id)
        if not validation.passed:
            raise HermassValidationFailedError(validation.triggered_rules)
        return CompiledStrategy(
            dsl=compiled.dsl,
            trace_id=compiled.trace_id,
            input_hash=compiled.input_hash,
            raw_validation=validation.raw,
        )

    # -- transport ----------------------------------------------------------

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise HermassTimeoutError("timeout") from exc
        except httpx.TransportError as exc:
            raise HermassHttpError("transport_error") from exc
        self._raise_for_status(response)
        return response

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        status = response.status_code
        if status < 400:
            return
        if status in (401, 403):
            raise HermassForbiddenError(f"status {status}")
        if status == 422:
            raise HermassUnprocessableError(f"status {status}")
        if status >= 500:
            raise HermassUpstreamError(f"status {status}")
        raise HermassHttpError(f"status {status}")

    @staticmethod
    def _json(response: httpx.Response) -> Mapping[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise HermassIncompleteResponseError("invalid_json") from exc
        if not isinstance(payload, dict):
            raise HermassIncompleteResponseError("invalid_json")
        return payload
