"""In-memory stand-in for mcp.ClientSession recording Open Skydive calls."""

import base64
import io
import json

from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image


class FakeMcpSession:
    MODES = ("dry-run", "background", "drive", "guide")

    def __init__(self):
        self.frame_size = (1280, 755)
        self.seq = 7
        self.mode = "background"
        self.act_lines = ["ok: click 628 515"]
        self.act_error = None
        self.act_flattened = False
        self.act_calls = []
        self.stop_calls = 0
        self.task_id = 41
        self.task_status_plan = None
        self.status_calls = 0
        self.run_task_calls = []
        self.observe_error = None
        self.run_task_error = None
        self.status_error = None
        self.set_mode_calls = []

    def _jpeg_b64(self):
        buf = io.BytesIO()
        Image.new("RGB", self.frame_size, (20, 24, 28)).save(buf, format="JPEG")
        return base64.b64encode(buf.getvalue()).decode()

    async def call_tool(self, name, arguments=None):
        args = dict(arguments or {})
        if name == "openskydive_observe":
            if self.observe_error is not None:
                return CallToolResult(
                    isError=True, content=[TextContent(type="text", text=self.observe_error)]
                )
            meta = {"seq": self.seq, "label": "Listening", "mode": self.mode, "tasks": []}
            return CallToolResult(
                content=[
                    TextContent(type="text", text=json.dumps(meta)),
                    ImageContent(type="image", data=self._jpeg_b64(), mimeType="image/jpeg"),
                ]
            )
        if name == "openskydive_act":
            self.act_calls.append(args)
            if self.act_error is not None:
                return CallToolResult(
                    isError=True, content=[TextContent(type="text", text=self.act_error)]
                )
            if self.act_flattened:
                return CallToolResult(
                    content=[TextContent(type="text", text=line) for line in self.act_lines]
                )
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(self.act_lines))]
            )
        if name == "openskydive_run_task":
            self.run_task_calls.append(args)
            if self.run_task_error is not None:
                return CallToolResult(
                    isError=True, content=[TextContent(type="text", text=self.run_task_error)]
                )
            state = self.task_status_plan[0] if self.task_status_plan else "active"
            payload = {"task_id": self.task_id, "state": state, "notes": []}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])
        if name == "openskydive_task_status":
            self.status_calls += 1
            if self.status_error is not None:
                return CallToolResult(
                    isError=True, content=[TextContent(type="text", text=self.status_error)]
                )
            if self.task_status_plan:
                index = min(self.status_calls, len(self.task_status_plan) - 1)
                state = self.task_status_plan[index]
            else:
                state = "done"
            payload = {"task_id": self.task_id, "state": state, "notes": ["planned 1 step"]}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])
        if name == "openskydive_stop":
            self.stop_calls += 1
            return CallToolResult(content=[TextContent(type="text", text=json.dumps({"stopped": True}))])
        if name == "openskydive_set_mode":
            self.set_mode_calls.append(args)
            mode = args.get("mode")
            if mode not in self.MODES:
                return CallToolResult(
                    isError=True,
                    content=[TextContent(type="text", text="mode unavailable on this client")],
                )
            self.mode = mode
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps({"mode": self.mode}))]
            )
        raise AssertionError(f"unexpected tool call: {name}")
