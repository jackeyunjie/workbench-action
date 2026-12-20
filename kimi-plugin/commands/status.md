---
name: status
description: 检查 Workbench Voice 插件、本地语音桥和伴侣是否已激活
---

检查 Workbench Voice 的激活状态：

1. 若工具表里没有 `voice_bridge_status`，先用 `select_tools` 加载；加载失败说明插件 MCP 未激活或当前会话未 `/reload`。
2. 调用 `voice_bridge_status`：
   - 返回 `status: ok`：插件 MCP 与本地语音桥已激活，报告 `service`、`version`、`pending`。
   - 返回 `bridge_unavailable`：插件已加载但本地语音桥未启动，提示运行 `uv run workbench-voice start`。
   - 返回 `error`：报告错误码，不要编造状态。
3. 说明菜单栏出现 `Voice 就绪 F8` 表示 Workbench Voice 伴侣正在监听 F8。
4. 不要执行任何录音或副作用；只报告状态。
