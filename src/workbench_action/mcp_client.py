"""Safe MCP execution client for the Open Skydive vendor tools.

Vendor payloads are parsed only in this file. `act` authorizes against
LocalPolicy and verifies the expected capture geometry before making a
single openskydive_act call; actions are never replayed automatically.
"""

import asyncio
import base64
import io
import json
import time
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import ImageContent, TextContent
from PIL import Image

from .actions import Action
from .errors import (
    ActionValidationError,
    FrameGeometryChangedError,
    StaleTargetError,
    WorkbenchActionError,
)
from .policy import LocalPolicy
from .ui_guard import HumanActivityMonitor, UIActionGuard, region_mad

TOOL_OBSERVE = "openskydive_observe"
TOOL_RUN_TASK = "openskydive_run_task"
TOOL_TASK_STATUS = "openskydive_task_status"
TOOL_TASKS = "openskydive_tasks"
TOOL_ACT = "openskydive_act"
TOOL_POINT = "openskydive_point"
TOOL_DECIDE = "openskydive_decide"
TOOL_STOP = "openskydive_stop"
TOOL_SET_MODE = "openskydive_set_mode"

_STALE_MARKERS = ("invalid command batch", "stale_target")
_ACTIVE_STATES = frozenset({"active", "queued"})


@dataclass(frozen=True)
class Observation:
    seq: int
    mode: str
    width: int
    height: int
    jpeg: bytes | None


@dataclass(frozen=True)
class TaskResult:
    task_id: int
    state: str
    notes: list[str]
    latency_ms: int


@asynccontextmanager
async def stdio_session(
    command: str,
    args: Sequence[str] = (),
    policy: LocalPolicy | None = None,
    env: dict[str, str] | None = None,
    poll_interval_s: float = 1.0,
):
    """Connect to a vendor MCP server over stdio and yield a ready client."""
    params = StdioServerParameters(command=command, args=list(args), env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield McpExecutionClient(session, policy, poll_interval_s=poll_interval_s)


class McpExecutionClient:
    """Fail-closed wrapper around the nine openskydive MCP tools."""

    def __init__(
        self,
        session: ClientSession,
        policy: LocalPolicy | None = None,
        *,
        poll_interval_s: float = 1.0,
        ui_guard: Any = None,
        human_activity: Any = None,
    ):
        self._session = session
        self._policy = policy if policy is not None else LocalPolicy()
        self._poll_interval_s = poll_interval_s
        self._ui_guard = ui_guard if ui_guard is not None else UIActionGuard()
        self._human_activity = human_activity if human_activity is not None else HumanActivityMonitor()

    async def observe(self) -> Observation:
        result = await self._session.call_tool(TOOL_OBSERVE, {})
        _raise_for_error(result)
        meta = _first_json(result)
        if not isinstance(meta, Mapping) or "seq" not in meta or "mode" not in meta:
            raise WorkbenchActionError("vendor observe payload missing fields")
        jpeg = _first_jpeg(result)
        width, height = _jpeg_size(jpeg) if jpeg is not None else (0, 0)
        return Observation(
            seq=int(meta["seq"]),
            mode=str(meta["mode"]),
            width=width,
            height=height,
            jpeg=jpeg,
        )

    async def dry_run(self, text: str, timeout_s: float = 180) -> TaskResult:
        if not str(text).strip():
            raise ActionValidationError("dry-run text is empty")
        started = time.monotonic()
        result = await self._session.call_tool(
            TOOL_RUN_TASK, {"text": str(text), "mode": "dry-run"}
        )
        _raise_for_error(result)
        status = _first_json(result)
        task_id = int(status["task_id"])
        deadline = started + float(timeout_s)
        while True:
            state = str(status.get("state", ""))
            notes = [str(note) for note in status.get("notes") or []]
            latency_ms = int((time.monotonic() - started) * 1000)
            if state not in _ACTIVE_STATES:
                return TaskResult(
                    task_id=task_id, state=state, notes=notes, latency_ms=latency_ms
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(f"dry-run task {task_id} exceeded {timeout_s}s")
            await asyncio.sleep(self._poll_interval_s)
            poll = await self._session.call_tool(TOOL_TASK_STATUS, {"id": task_id})
            _raise_for_error(poll)
            status = _first_json(poll)

    async def act(
        self,
        action: Action,
        workflow_grant: bool = False,
        expected_frame: tuple[int, int] | None = None,
        *,
        target_labels: Sequence[str] = (),
        target_box: tuple[int, int, int, int] | None = None,
        reference_jpeg: bytes | None = None,
        current_jpeg: bytes | None = None,
        enable_ocr: bool = False,
        human_guard: bool | None = None,
        human_idle_threshold_s: float = 0.6,
        human_max_wait_s: float = 2.0,
        human_poll_interval_s: float = 0.1,
    ) -> list[str]:
        if not self._policy.authorize(action, workflow_grant=workflow_grant):
            raise PermissionError(
                f"policy denied {action.risk.name}; human takeover required"
            )
        if not action.run_id or not action.input_hash:
            raise ActionValidationError("run_id and input_hash are required")

        import os

        use_human_guard = (
            human_guard if human_guard is not None
            else os.environ.get("WORKBENCH_HUMAN_GUARD", "") == "1"
        )
        if use_human_guard:
            await self._ui_guard.wait_for_human_idle(
                self._human_activity,
                idle_threshold_s=human_idle_threshold_s,
                max_wait_s=human_max_wait_s,
                poll_interval_s=human_poll_interval_s,
            )

        verdict = self._ui_guard.check_labels(
            action.lines, target_labels, workflow_grant=workflow_grant
        )
        if not verdict.allowed:
            raise PermissionError(verdict.code)

        if target_box is not None and (reference_jpeg is not None or enable_ocr):
            if current_jpeg is not None:
                cur_bytes: bytes | None = current_jpeg
            else:
                obs = await self.observe()
                cur_bytes = obs.jpeg
            if cur_bytes is None:
                raise StaleTargetError("missing_current_frame_for_precheck")
            if reference_jpeg is not None:
                mad = region_mad(reference_jpeg, cur_bytes, target_box)
                if mad > self._ui_guard.max_mad:
                    raise StaleTargetError("ui_target_pixel_drift")
            if enable_ocr:
                crop_png = self._ui_guard.crop_png_for_ocr(cur_bytes, target_box)
                ocr_texts = self._ui_guard.ocr_texts(crop_png)
                if ocr_texts:
                    ocr_verdict = self._ui_guard.check_ocr_texts(
                        ocr_texts, workflow_grant=workflow_grant
                    )
                    if not ocr_verdict.allowed:
                        raise PermissionError(ocr_verdict.code)

        if expected_frame is not None:
            observed = await self.observe()
            actual = (observed.width, observed.height)
            expected = (int(expected_frame[0]), int(expected_frame[1]))
            if actual != expected:
                raise FrameGeometryChangedError(
                    f"expected {expected}, observed {actual}"
                )
        result = await self._session.call_tool(TOOL_ACT, {"lines": list(action.lines)})
        return _act_lines(result)

    async def stop(self) -> None:
        await self._session.call_tool(TOOL_STOP, {})

    async def set_mode(self, mode: str) -> str:
        """Select a vendor input mode while idle; returns the mode the
        vendor confirmed (never the mode that was merely requested)."""
        if not str(mode).strip():
            raise ActionValidationError("mode is empty")
        result = await self._session.call_tool(TOOL_SET_MODE, {"mode": str(mode)})
        _raise_for_error(result)
        payload = _first_json(result)
        if not isinstance(payload, Mapping) or "mode" not in payload:
            raise WorkbenchActionError("vendor set_mode payload missing mode")
        return str(payload["mode"])


def _texts(result: Any) -> list[str]:
    blocks = getattr(result, "content", None) or []
    return [block.text for block in blocks if isinstance(block, TextContent)]


def _first_json(result: Any) -> Any:
    for text in _texts(result):
        try:
            return json.loads(text)
        except ValueError:
            continue
    raise WorkbenchActionError("vendor payload was not JSON")


def _first_jpeg(result: Any) -> bytes | None:
    blocks = getattr(result, "content", None) or []
    for block in blocks:
        if isinstance(block, ImageContent) and block.mimeType == "image/jpeg":
            return base64.b64decode(block.data)
    return None


def _jpeg_size(jpeg: bytes) -> tuple[int, int]:
    try:
        with Image.open(io.BytesIO(jpeg)) as image:
            return image.size
    except Exception:
        raise WorkbenchActionError("vendor frame was not a decodable JPEG") from None


def _raise_for_error(result: Any) -> None:
    if not getattr(result, "isError", False):
        return
    text = "\n".join(_texts(result))
    if any(marker in text for marker in _STALE_MARKERS):
        raise StaleTargetError("vendor rejected the command batch as stale")
    raise WorkbenchActionError("vendor call failed")


def _act_lines(result: Any) -> list[str]:
    _raise_for_error(result)
    texts = _texts(result)
    if not texts:
        raise WorkbenchActionError("vendor act payload was empty")
    # The real Open Skydive MCP server returns list[str] ack lines, which
    # FastMCP flattens into one TextContent per line; older/other vendors may
    # return one JSON-encoded list instead. Accept both.
    try:
        payload = json.loads(texts[0])
    except ValueError:
        payload = None
    if isinstance(payload, list):
        if all(isinstance(line, str) for line in payload):
            return payload
        raise WorkbenchActionError("vendor act payload was not a line list")
    lines = [text.strip() for text in texts if text.strip()]
    if not lines:
        raise WorkbenchActionError("vendor act payload was not a line list")
    return lines
