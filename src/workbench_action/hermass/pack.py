"""H09/H10 template comparison and report export, plus signed distribution.

H09 runs the real template ids through the same frozen data window, cost
and execution caliber as H06/H07, then requests the comparison report; an
unknown or unsupported template yields status ``unsupported`` and is never
replaced with another template. H10 fetches a run report and persists it
locally with an atomic write plus a SHA-256 recomputable from the bytes on
disk; it never shares the report externally. The trace id is restricted
to a single safe path component before it ever touches a request URL or a
filesystem path.

Manifest signing is canonical and deterministic: the manifest is parsed
and re-serialized as stable JSON, hashed with SHA-256 and authenticated
with HMAC-SHA256. Verification re-validates the manifest structure
(schema version 1, workflow ``hermass-v1``, matching connector version,
exactly H01–H10 with risk, entry, input and expected evidence), requires
a NOTICE next to the manifest or in an ancestor directory, and rejects
any signature envelope that is not HMAC-SHA256. All comparisons use
``hmac.compare_digest``.

``package_core`` copies a strict path allowlist (source, tests, docs,
scripts, the workflow pack, dependency metadata, README, LICENSE, NOTICE)
and quarantines any candidate whose name or contents match sensitive
patterns — including the current ``WORKBENCH_ACTION_SIGNING_KEY`` value.
Symlinks and any file that resolves outside the source tree are
quarantined as well. The output directory is never packaged, even when it
lives inside the source tree.
"""

import hashlib
import hmac
import json
import os
import re
import shutil
from urllib.parse import urlencode
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

import httpx

from .client import (
    CONNECTOR_VERSION,
    WORKFLOW_ID,
    HermassError,
    HermassForbiddenError,
    HermassHttpError,
    HermassIncompleteResponseError,
    HermassTimeoutError,
    canonical_json_hash,
)
from .evidence import write_json_atomic
from .research import (
    DATA_SOURCE,
    DEFAULT_END_DATE,
    DEFAULT_START_DATE,
    INITIAL_CASH,
    DataVersionUnavailable,
    _is_real_data_version,
)

SUPPORTED_TEMPLATE_IDS = ("ma", "state_volume")
TEMPLATE_RUN_PAGE_PATH = "/strategy-lab/templates/{template_id}/run"
COMPARE_REPORT_PATH = "/strategy-lab/templates/compare/report"
RUN_REPORT_PATH = "/api/strategy-lab/runs/{trace_id}/report"
TEMPLATE_ERROR_MARKERS = ("未找到模板", "初始化失败", "一键运行初始化失败")
_TRACE_INPUT_RE = re.compile(
    r'name="trace_id"[^>]*value="([^"]+)"', re.DOTALL)

HMAC_SHA256 = "HMAC-SHA256"
SIGNING_KEY_ENV = "WORKBENCH_ACTION_SIGNING_KEY"
TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

REQUIRED_WORKFLOW_IDS = tuple(f"H{i:02d}" for i in range(1, 11))
TRACE_REQUIRED_WORKFLOW_IDS = tuple(f"H{i:02d}" for i in range(4, 11))

PACKAGE_SOURCE_ROOT = Path(__file__).resolve().parents[3]
ALLOWLIST_DIRS = ("src", "tests", "docs", "scripts", "workflows",
                  "kimi-plugin", "native")
ALLOWLIST_FILES = (
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "LICENSE",
    "NOTICE",
    "AGENTS.md",
    "vendor.lock.json",
    "kimi.plugin.json",
    ".gitignore",
)
REQUIRED_PACKAGE_ENTRIES = ("src", "tests", "pyproject.toml", "README.md",
                            "LICENSE", "NOTICE")
SKIP_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache",
                            ".mypy_cache", ".DS_Store"})
# Acceptance evidence trees are runtime output of the local acceptance
# runs; like observations and run logs they never enter the public core.
EXCLUDE_REL_DIRS = ("docs/evidence",)
SKIP_SUFFIXES = (".pyc", ".pyo", ".log")
SENSITIVE_NAME_MARKERS = ("credential", "secret", "private_key", "id_rsa",
                          "id_ed25519")
SENSITIVE_NAME_SUFFIXES = (".pem", ".key")
SENSITIVE_PATTERNS = (
    re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    # Absolute local-account paths leak machine layout into a public
    # package; acceptance artifacts must carry relative paths instead.
    re.compile(r"/Users/[A-Za-z0-9._-]+/"),
    re.compile(r"/home/[A-Za-z0-9._-]+/"),
)
SCAN_SIZE_LIMIT = 5 * 1024 * 1024


class PackError(HermassError):
    """Signed-pack, manifest or packaging failure with a stable code."""

    code = "ERR_HERMASS_PACK"


@dataclass(frozen=True)
class TemplateRunResult:
    """One template execution inside an H09 comparison."""

    template_id: str
    status: str  # "completed" | "unsupported"
    trace_id: str | None
    data_version: str | None
    metrics: Mapping[str, Any] | None
    raw: Mapping[str, Any] | None
    reason: str | None = None


@dataclass(frozen=True)
class ComparisonResult:
    """H09 comparison bound to the exact template traces that ran."""

    template_ids: tuple[str, ...]
    status: str  # "completed" | "unsupported"
    runs: tuple[TemplateRunResult, ...]
    trace_ids: Mapping[str, str]
    report: Mapping[str, Any] | None
    report_hash: str | None


@dataclass(frozen=True)
class ReportArtifact:
    """Durable local artifact written by H10."""

    path: Path
    sha256: str


@dataclass(frozen=True)
class SignatureResult:
    """HMAC-SHA256 signature over the canonical manifest bytes."""

    algorithm: str
    manifest_path: Path
    manifest_sha256: str
    signature: str
    signature_path: Path


@dataclass(frozen=True)
class PackageResult:
    """Public-core package manifest: copied files plus quarantined paths."""

    root: Path
    files: tuple[Path, ...]
    quarantined: tuple[Path, ...]

    def contains(self, patterns: Iterable[str]) -> bool:
        needles = tuple(str(pattern).strip("/") for pattern in patterns)
        for rel in self.files:
            text = rel.as_posix()
            for needle in needles:
                if needle and (needle in rel.parts or needle in text):
                    return True
        return False

    def contains_secret_patterns(self) -> bool:
        env_key = os.environ.get(SIGNING_KEY_ENV, "")
        for rel in self.files:
            if _scan_file(self.root / rel, env_key):
                return True
        return False


class HermassPack:
    """H09/H10 methods mixed into ``HermassConnector``."""

    # -- H09 template comparison -------------------------------------------

    def run_template_comparison(
            self,
            template_ids: tuple[str, ...] = SUPPORTED_TEMPLATE_IDS,
            *,
            start_date: str = DEFAULT_START_DATE,
            end_date: str = DEFAULT_END_DATE) -> ComparisonResult:
        """Run the real template one-click route per template id, bind each
        completed run to its persisted report, and render the comparison
        page.

        The real service executes templates through the form route
        ``POST /strategy-lab/templates/{template_id}/run`` and renders the
        result as HTML; a template the service cannot run (unknown id,
        initialization failure, server error, no rendered trace, or no
        persisted real-data report) is recorded as ``unsupported`` and is
        never replaced with another template. When fewer than two templates
        complete, the comparison itself is honestly ``unsupported`` because
        the real compare report refuses to rank a single template.
        """

        ids = _normalize_template_ids(template_ids)
        runs = tuple(self._run_template_page(template_id, start_date, end_date)
                     for template_id in ids)
        completed = {run.template_id: run for run in runs
                     if run.status == "completed"}
        trace_ids = {template_id: run.trace_id
                     for template_id, run in completed.items()}
        if len(completed) < 2:
            return ComparisonResult(
                template_ids=ids,
                status="unsupported",
                runs=runs,
                trace_ids=trace_ids,
                report=None,
                report_hash=None,
            )
        # httpx cannot encode a repeated-key form from a list of tuples;
        # build the application/x-www-form-urlencoded body explicitly, the
        # same shape a browser submits for the multi-select compare form.
        body = urlencode(
            [("selected_template_ids", template_id) for template_id in ids])
        response = self._form_request(
            "POST", COMPARE_REPORT_PATH,
            content=body.encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        if response.status_code >= 400:
            raise HermassIncompleteResponseError("compare_failed")
        text = response.text
        mentions = [template_id for template_id in completed
                    if template_id in text]
        if len(mentions) != len(completed):
            raise HermassIncompleteResponseError("compare_missing_template")
        report = {
            "compare_status": response.status_code,
            "selected_template_ids": list(ids),
            "compare_mentions": mentions,
        }
        return ComparisonResult(
            template_ids=ids,
            status="completed",
            runs=runs,
            trace_ids=trace_ids,
            report=report,
            report_hash=canonical_json_hash(report),
        )

    def _run_template_page(self, template_id: str, start_date: str,
                           end_date: str) -> TemplateRunResult:
        unsupported = lambda reason, raw=None: TemplateRunResult(  # noqa: E731
            template_id=template_id,
            status="unsupported",
            trace_id=None,
            data_version=None,
            metrics=None,
            raw=raw or {"error": reason},
            reason=reason,
        )
        try:
            response = self._client.request(
                "POST",
                TEMPLATE_RUN_PAGE_PATH.format(template_id=template_id),
                data={"start_date": start_date, "end_date": end_date},
            )
        except httpx.TimeoutException as exc:
            raise HermassTimeoutError("timeout") from exc
        except httpx.TransportError as exc:
            raise HermassHttpError("transport_error") from exc
        if response.status_code in (401, 403):
            raise HermassForbiddenError(f"status {response.status_code}")
        if response.status_code >= 400:
            return unsupported(f"http_{response.status_code}")
        text = response.text
        for marker in TEMPLATE_ERROR_MARKERS:
            if marker in text:
                at = text.index(marker)
                snippet = text[at:at + 160]
                snippet = snippet.split("<")[0].strip() or marker
                return unsupported(snippet)
        match = _TRACE_INPUT_RE.search(text)
        if match is None:
            return unsupported("trace_not_rendered")
        trace_id = match.group(1)
        payload = self._json_request(
            "GET", RUN_REPORT_PATH.format(trace_id=trace_id))
        if str(payload.get("trace_id") or "") != trace_id:
            raise HermassIncompleteResponseError("trace_mismatch")
        report = payload.get("report")
        if not isinstance(report, Mapping) or not report:
            raise HermassIncompleteResponseError("missing_report")
        data_version = report.get("data_version")
        if not _is_real_data_version(data_version):
            raise DataVersionUnavailable("data_version_unavailable")
        metrics = report.get("metrics")
        if not isinstance(metrics, Mapping) or not metrics:
            raise HermassIncompleteResponseError("missing_metrics")
        return TemplateRunResult(
            template_id=template_id,
            status="completed",
            trace_id=trace_id,
            data_version=str(data_version),
            metrics=dict(metrics),
            raw={"report_status": payload.get("success"), "trace_id": trace_id},
            reason=None,
        )

    def _form_request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise HermassTimeoutError("timeout") from exc
        except httpx.TransportError as exc:
            raise HermassHttpError("transport_error") from exc
        return response

    # -- H10 report export ---------------------------------------------------

    def export_report(self, trace_id: str, out_dir: Path) -> ReportArtifact:
        cleaned = trace_id.strip() if isinstance(trace_id, str) else ""
        if not cleaned:
            raise PackError("missing_trace_id")
        if not TRACE_ID_PATTERN.fullmatch(cleaned):
            raise PackError("invalid_trace_id")
        payload = self._json_request(
            "GET", RUN_REPORT_PATH.format(trace_id=cleaned))
        if str(payload.get("trace_id") or "") != cleaned:
            raise HermassIncompleteResponseError("trace_mismatch")
        report = payload.get("report")
        if not isinstance(report, Mapping) or not report:
            raise HermassIncompleteResponseError("missing_report")
        artifact_path = Path(out_dir) / f"{cleaned}.report.json"
        digest = write_json_atomic(artifact_path, payload)
        return ReportArtifact(path=artifact_path, sha256=digest)


def _normalize_template_ids(template_ids) -> tuple[str, ...]:
    if isinstance(template_ids, str) \
            or not isinstance(template_ids, (tuple, list)):
        raise PackError("invalid_template_ids")
    ids = tuple(str(item).strip() for item in template_ids)
    if not ids or any(not item for item in ids) \
            or len(set(ids)) != len(ids):
        raise PackError("invalid_template_ids")
    return ids


# -- manifest signing -----------------------------------------------------------


def _canonical_manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def validate_manifest(manifest: Mapping[str, Any]) -> None:
    """Structural gate for a workflow pack; raises ``PackError``."""

    if not isinstance(manifest, Mapping):
        raise PackError("manifest_not_object")
    if manifest.get("schema_version") != 1:
        raise PackError("unsupported_schema_version")
    if manifest.get("workflow_id") != WORKFLOW_ID:
        raise PackError("workflow_id_mismatch")
    if manifest.get("connector_version") != CONNECTOR_VERSION:
        raise PackError("connector_version_mismatch")
    workflows = manifest.get("workflows")
    if not isinstance(workflows, list) or not workflows:
        raise PackError("empty_workflows")
    seen: list[str] = []
    for position, workflow in enumerate(workflows):
        if not isinstance(workflow, Mapping):
            raise PackError(f"workflow_invalid:{position}")
        workflow_id = workflow.get("id")
        if not isinstance(workflow_id, str) or not workflow_id:
            raise PackError("workflow_missing_id")
        seen.append(workflow_id)
        risk = workflow.get("risk")
        if not isinstance(risk, int) or isinstance(risk, bool) \
                or not 0 <= risk <= 4:
            raise PackError("workflow_invalid_risk")
        entry = workflow.get("entry")
        if not isinstance(entry, str) or not entry.strip():
            raise PackError("workflow_missing_entry")
        if not isinstance(workflow.get("input"), Mapping):
            raise PackError("workflow_missing_input")
        evidence = workflow.get("expected_evidence")
        if not isinstance(evidence, Mapping) or not evidence:
            raise PackError("workflow_missing_evidence")
    if len(set(seen)) != len(seen):
        raise PackError("duplicate_workflow_id")
    if set(seen) != set(REQUIRED_WORKFLOW_IDS):
        raise PackError("workflow_set_mismatch")
    by_id = {workflow["id"]: workflow for workflow in workflows}
    for workflow_id in TRACE_REQUIRED_WORKFLOW_IDS:
        trace_id = by_id[workflow_id]["expected_evidence"].get("trace_id")
        if not isinstance(trace_id, str) or not trace_id.strip():
            raise PackError("missing_trace_id")


def _load_manifest(path: Path) -> Mapping[str, Any]:
    try:
        manifest = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise PackError("manifest_not_object") from exc
    if not isinstance(manifest, Mapping):
        raise PackError("manifest_not_object")
    return manifest


def _load_signature_envelope(path: Path) -> Mapping[str, Any] | None:
    try:
        envelope = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(envelope, Mapping):
        return None
    return envelope


def _find_notice(manifest_path: Path) -> Path | None:
    start = Path(manifest_path).resolve().parent
    for directory in (start, *start.parents):
        candidate = directory / "NOTICE"
        if candidate.is_file():
            return candidate
    return None


def sign_manifest(path: Path, key: str) -> SignatureResult:
    """Sign a manifest with HMAC-SHA256 and write ``<path>.sig``.

    The manifest must already satisfy ``validate_manifest``; signing never
    invents a key and never writes the key anywhere.
    """

    if not isinstance(key, str) or not key:
        raise PackError("missing_signing_key")
    manifest_path = Path(path)
    manifest = _load_manifest(manifest_path)
    validate_manifest(manifest)
    canonical = _canonical_manifest_bytes(manifest)
    digest = hashlib.sha256(canonical).hexdigest()
    signature = hmac.new(key.encode("utf-8"), canonical,
                         hashlib.sha256).hexdigest()
    signature_path = Path(str(manifest_path) + ".sig")
    write_json_atomic(signature_path, {
        "algorithm": HMAC_SHA256,
        "manifest_sha256": digest,
        "signature": signature,
    })
    return SignatureResult(
        algorithm=HMAC_SHA256,
        manifest_path=manifest_path,
        manifest_sha256=digest,
        signature=signature,
        signature_path=signature_path,
    )


def verify_manifest(path: Path, signature_path: Path, key: str) -> bool:
    """Verify a signed manifest; every failure mode returns ``False``."""

    if not isinstance(key, str) or not key:
        return False
    manifest_path = Path(path)
    try:
        manifest = _load_manifest(manifest_path)
    except PackError:
        return False
    try:
        validate_manifest(manifest)
    except PackError:
        return False
    if _find_notice(manifest_path) is None:
        return False
    envelope = _load_signature_envelope(signature_path)
    if envelope is None:
        return False
    if envelope.get("algorithm") != HMAC_SHA256:
        return False
    envelope_digest = envelope.get("manifest_sha256")
    envelope_signature = envelope.get("signature")
    if not isinstance(envelope_digest, str) \
            or not isinstance(envelope_signature, str):
        return False
    canonical = _canonical_manifest_bytes(manifest)
    digest = hashlib.sha256(canonical).hexdigest()
    expected = hmac.new(key.encode("utf-8"), canonical,
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(envelope_digest, digest) \
        and hmac.compare_digest(envelope_signature, expected)


# -- public-core packaging --------------------------------------------------------


def _is_sensitive_name(name: str) -> bool:
    lowered = name.lower()
    if any(marker in lowered for marker in SENSITIVE_NAME_MARKERS):
        return True
    return lowered.endswith(SENSITIVE_NAME_SUFFIXES)


def _scan_file(path: Path, env_key: str) -> bool:
    try:
        data = Path(path).read_bytes()
    except OSError:
        return True
    if len(data) > SCAN_SIZE_LIMIT:
        return True
    text: str | None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is not None:
        for pattern in SENSITIVE_PATTERNS:
            if pattern.search(text):
                return True
        if env_key and env_key in text:
            return True
    else:
        for pattern in SENSITIVE_PATTERNS:
            if pattern.search(data.decode("latin-1")):
                return True
    return False


def package_core(out_dir: Path, src_root: Path | None = None) -> PackageResult:
    """Package the MIT-open public core into ``out_dir``.

    Only the strict allowlist is copied; sensitive files are quarantined,
    and the output directory is never treated as input — even when it is
    located inside the source tree.
    """

    source = Path(src_root).resolve() if src_root is not None \
        else PACKAGE_SOURCE_ROOT
    target = Path(out_dir).resolve()
    if not source.is_dir():
        raise PackError("source_root_missing")
    for entry in REQUIRED_PACKAGE_ENTRIES:
        if not (source / entry).exists():
            raise PackError(f"missing_required_entry:{entry}")
    if target.exists() and any(target.iterdir()):
        raise PackError("out_dir_not_empty")
    env_key = os.environ.get(SIGNING_KEY_ENV, "")
    candidates: list[Path] = []
    for name in ALLOWLIST_DIRS:
        root = source / name
        if root.is_dir():
            candidates.extend(sorted(path for path in root.rglob("*")
                                     if path.is_file()))
    for name in ALLOWLIST_FILES:
        path = source / name
        if path.is_file():
            candidates.append(path)
    files: list[Path] = []
    quarantined: list[Path] = []
    for path in sorted(candidates):
        rel = path.relative_to(source)
        if path.is_symlink():
            quarantined.append(rel)
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(source):
            quarantined.append(rel)
            continue
        if resolved == target or target in resolved.parents:
            continue
        if any(part in SKIP_DIR_NAMES for part in rel.parts):
            continue
        if path.suffix in SKIP_SUFFIXES:
            continue
        if any(rel.parts[:len(prefix.split("/"))] == tuple(prefix.split("/"))
               for prefix in EXCLUDE_REL_DIRS):
            continue
        if _is_sensitive_name(path.name):
            quarantined.append(rel)
            continue
        if _scan_file(path, env_key):
            quarantined.append(rel)
            continue
        destination = target / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        shutil.copymode(path, destination)
        files.append(rel)
    return PackageResult(root=target, files=tuple(files),
                         quarantined=tuple(quarantined))
