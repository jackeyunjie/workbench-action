# 语音/工作台本地能力扩展到视频生成领域 · 设计文档

日期：2026-12-22
状态：已按 CYAD 与 auto 模式裁决实施（用户指令：「继续推进目标，本地使用扩展到视频生成的领域」）

## 1. 意图与为什么

阶段 C 目标是把「语音不只是听写，还能经授权驱动工作流」扩展到量化以外的领域。用户本地日常在做的另一件高频事是视频创作（LTX 画面、中文旁白、口播短片），并且明确反馈过现有语音链路「太长、要在 Kimi Code 里来回确认、像复制粘贴一样麻烦」。

本轮把**本地视频生成**作为第一个非量化领域包 `video-v1` 接入 Workbench Action / Workbench Voice，同时提供**不打开 Kimi Code 的本地直达入口**。

## 2. CYAD 四镜与判决

| 镜 | 判断 | 理由 |
|---|---|---|
| C · 长期主义 | ✅ | 视频能力做成可独立版本化的 `video-v1` 工作流包，复用 R0–R4、确认令牌、`input_hash`、R2 Grant 与脱敏证据账本；模型与引擎是可替换供应端 |
| Y · 用户思维 | ✅ | 用户要的是「说完就出片、少点几次、不复制粘贴」；本地一句话命令和本地语音守护 + macOS 原生确认弹窗直达产物 |
| A · AI 原生 | ✅ | 参数抽取与权限判断确定性执行，本地生成模型（LTX-2.5、Qwen3-TTS）只做创作渲染，人保留确认权 |
| D · 大道至简 | ✅ | 直接调用本机已运行且已验证的 Phosphene（`127.0.0.1:8930`）与系统 FFmpeg；不重编 Workbench Voice.app（避免 Ad Hoc 签名变化导致辅助功能授权失效） |

**一行判决：做「Phosphene + FFmpeg 本地视频工作流包 + 本地直达入口」；缓接剪映云端 Agent 与 ComfyUI；不自研视频模型。**

## 3. 备选方案与取舍（Approaches）

1. **方案 A（选定）：Phosphene loopback HTTP + 本地 FFmpeg/FFprobe，挂接为多工作流包 `video-v1`**
   - 优点：Phosphene 正在本机运行，LTX-2.5 与 Qwen3-TTS 模型已安装且当天有真实出片记录；有官方 `API.md` 契约；全本地、离线可出片、边际 API 成本 ¥0；FFprobe 可做真正独立的媒体回读。
   - 代价：LTX 文生视频是分钟级任务（实测约 2–5 分钟/3 秒），MCP 调用需把 `toolTimeoutMs` 提到 900000（≤ 测试上限 1,000,000）；同步等待期间调用方会阻塞，因此同时提供本地 CLI 与守护进程入口。
2. **方案 B（暂缓）：剪映 jianying-hub MCP**
   - 本机 MCP 连接器已配置，但剪映客户端未安装（`/Applications` 与用户应用目录均无）；且剪映 Agent 制作走云端任务、消耗剪映积分并上传任务要求/素材，不属于「纯本地生成」。
   - 重启触发信号：剪映客户端安装并登录、用户明确要求云端剪辑/模板生态，且接受积分与素材上云规则后，作为独立 R2/R3 连接器另立工作流包评审。
3. **方案 C（暂缓）：ComfyUI（`/Volumes/My PSSD/ComfyUI.sparseimage`）**
   - 当前是未挂载的 sparseimage 镜像，模型与自定义节点未盘点，服务未在 `8188` 运行。
   - 重启触发信号：用户指定以 ComfyUI 为主力视频后端并完成镜像挂载、模型盘点与样片基准测试。

## 4. 目标 / 非目标 / 反目标

- **目标**
  - `V01` 本地视频引擎体检（R1，只读）
  - `V02` 本地文生视频（LTX-2.5，R2，本地 MP4 产物）
  - `V03` 本地旁白配音（Qwen3-TTS 预设音色，R2，本地 WAV 产物）
  - `V04` 本地口播字幕成片（TTS + FFmpeg + Pillow 字幕叠加，R2，本地 MP4 产物，含音轨）
  - `V05` 发布视频到外部平台（R3，`manual_takeover`，永不自动提交）
  - 多工作流包目录：Hermass `H01–H10` 与视频 `V01–V05` 可同时被同一个 `VoiceWorkflowService`、同一组 MCP 工具匹配执行；显式传 `manifest_path` 时仍只加载单包（完全向后兼容）。
  - 本地直达入口：
    - `workbench-voice run "..." [--workflow V02] [--yes]`（终端打印固定确认卡，显式确认后自动签 R2 Grant、执行、回读）
    - `workbench-voice daemon`（持续消费本地语音桥草稿，弹 macOS 原生确认框，默认按钮为「取消」，确认后执行并发系统通知；无需打开 Kimi Code）
- **非目标**
  - 不做声音克隆（绝不代设 `voice_consent=true`，只用预设音色）
  - 不接剪映/ComfyUI/云端视频 API；不改 Hermass 内核；不改 Swift 伴侣源码、不重新编译 App
  - 不做自动发布/自动上传外部平台（R3 硬边界）
- **反目标（即使技术跑通也算失败）**
  - 绕过确认或 R2 Grant 直接执行生成任务
  - 用「Phosphene 返回 done」冒充独立验证（必须对最终交付文件跑 `ffprobe` 校验流/宽高/时长并算 SHA-256）
  - 把原始语音草稿或完整提示词写入证据账本
  - 为了拍视频而重新编译 Workbench Voice 导致用户辅助功能授权再次失效

## 5. 架构与关键契约

### 5.1 多工作流包目录

- `workflows/hermass/v1/manifest.json`（`workflow_id = hermass-v1`）保持不动。
- 新增 `workflows/video/v1/manifest.json`（`workflow_id = video-v1`，`connector_version = 0.1.0`）。
- `WorkflowCatalog` 支持单路径 `manifest_path`（兼容旧行为）与多路径 `manifest_paths` / 环境变量 `WORKBENCH_ACTION_MANIFESTS`（冒号分隔）/ 默认加载 `hermass` 与 `video` 两个包（文件存在才加载；`WORKBENCH_ACTION_MANIFEST` 单包覆盖仍优先于多包默认）。
- 每个 `RegisteredWorkflow` 记录所属包的 `workflow_key`、`connector_version`、`manifest_digest`；`_persist_pending` 与 `_proposal_from_payload` 按各自包校验。
- 路由别名仍走 `aliases` + manifest 可选 `patterns` / `negative_patterns`（正则编译失败在加载时报 `ValueError`；任一 pattern 命中且无 negative 命中加 5 分，不改变 H01–H10 计分）。

### 5.2 参数抽取（`param_extraction.py`）

仅当 `workflow.workflow_key == "video-v1"` 走视频抽取分支（避免与其他包同号工作流混淆）：

- `V02`：`prompt`（剥离触发词、时长、画幅、画质短语后剩余文本；为空回默认并给 warning）、`duration_s`（整数 2–7 秒，支持中文数字；非法回默认 + warning）、`ratio`（`16:9`/`9:16`/`1:1`，支持「横屏/竖屏/方屏」「9比16」）、`quality`（`quick`/`balanced`；「快速/高清」仅在带「画质/质量/模式/档」或独立英文 `quick`/`balanced` 时识别，避免吃掉提示词里的「快速奔跑」）。
- `V03`：`text`（旁白文案，剥离触发前缀与引号/冒号）、`voice`（9 个预设音色白名单：`ryan, aiden, serena, vivian, uncle_fu, dylan, eric, ono_anna, sohee`；支持「大叔→uncle_fu、女声→serena、男声→dylan」）、`style`（8 种预设语气白名单）。提到「克隆声音」只记 warning，不改变预设音色模式。
- `V04`：`text`、`voice`、`style` 同 V03，`ratio` 默认 `9:16`（支持 `16:9`、`1:1`）。

### 5.3 执行器与独立回读（`video_executor.py`）

- `VideoWorkflowExecutor` 只接受 `127.0.0.1` / `localhost` / `::1` 的 Phosphene 地址（默认 `http://127.0.0.1:8930`，环境变量 `WORKBENCH_VIDEO_PHOSPHENE_URL` 可改但必须 loopback，否则抛 `VideoWorkflowError(code="ERR_VIDEO_NON_LOOPBACK")`）。
- 多包执行入口 `MultiPackExecutor` 按 `workflow.workflow_key` 分发：`hermass-v1` → `HermassWorkflowExecutor`，`video-v1` → `VideoWorkflowExecutor`，其他包拒绝。
- 产物目录默认 `~/.local/state/workbench-voice/artifacts/video/`（`0700`），任务映射 `video-jobs.json`（`0600`、原子写），键为 `run_id`。
- **幂等防重**：
  - `V02` 提交 `/queue/add` 后立即把 `job_id` 写入本地 store；同一 `run_id` 再次进入执行器时若已有 `job_id` 则只续查不重复提交。`preset_label` 设为 `wbv-<run_id>` 便于在 Phosphene 队列中辨认。
  - `V03`/`V04` 配音使用 `speech_title = wbv-<run_id>`；超时或重入时先查 `/status` 历史里同 `speech_title` 且 `status == done` 的记录复用产物，避免重复生成。
  - 服务层本身已有 `.executing` 排他锁与一次性消费，不自动重试副作用。
- **LTX 文生视频参数**：
  - `mode=t2v, engine=ltx, frame_rate=24, frames=duration_s*24+1`（2–7 秒整数均满足 `frames % 8 == 1`），`enhance=false, accel=off, upscale=off, temporal_mode=native, seed=42`。
  - 请求画布（64 的倍数）：`16:9` → `1024×576`，`9:16` → `576×1024`，`1:1` → `576×576`；`quality` 传 `quick`（默认）或 `balanced`。
  - 生成完成后用本地 FFmpeg 等比缩放加黑边（`force_original_aspect_ratio=decrease` + `pad`）归一化到精确交付尺寸（`16:9` → `1024×576`，`9:16` → `576×1024`，`1:1` → `640×640`），`libx264` + `yuv420p`、音轨转 `aac`（无音轨则不映射音轨），原子落盘 `<run_id>.mp4`。
  - 独立回读：`ffprobe` 实测最终 MP4 含视频流、`width/height` 精确等于交付尺寸、`abs(duration - duration_s) <= 0.35` 秒、文件大小 > 1024 字节，并计算 SHA-256。任一项不满足返回 `readback.verified=False`（服务记 `ERR_READBACK_FAILED`，不重试）。
- **配音（V03）**：调用官方 JSON 接口 `POST /speech/generate`，固定 `voice_consent` 不发送（只用 preset），`language="chinese"`，`wait=true`。产物复制为 `<run_id>.wav`，`ffprobe` 验证有音轨、时长 > 0 且与 `audio_seconds` 偏差 ≤ 1.5 秒，算 SHA-256。
- **口播成片（V04）**：先取 V03 配音 WAV，再用 Pillow（项目已有依赖）以系统字体（优先 `/System/Library/Fonts/Hiragino Sans GB.ttc`，备选 `STHeiti Medium.ttc` / `Arial Unicode.ttf`）绘制标题与自动换行字幕 PNG 卡片，FFmpeg 合成纯色深底 + 字幕层 + 配音轨为 MP4（`9:16` → `720×1280`，`16:9` → `1280×720`，`1:1` → `960×960`），`-shortest` 对齐音频长度。`ffprobe` 验证音视频双流、精确宽高、时长与音频时长偏差 ≤ 0.5 秒，算 SHA-256。
- 证据账本 `detail` 只写路径、哈希、尺寸、时长、job_id 等，不写完整提示词或旁白原文（`prompt_sha256` / `text_sha256` 代替）；原始提示词只保存在本地产物 sidecar `<run_id>.json`（`0600`）。

### 5.4 本地直达与守护确认（`local_runner.py` + `cli.py`）

- `run_text_command(text, workflow_id=None, confirmed=False, confirm_fn=None, interactive=None)`：
  - 调 `service.prepare(text, draft_id=..., workflow_id=workflow_id)`；`no_match` / `ambiguous` / `manual_takeover` / `forbidden` 原样返回并附可读 message。
  - 未确认时：优先 `confirmed=True`，其次 `confirm_fn(proposal)`，再其次交互式终端询问（默认 N）；三者都没有则返回 `awaiting_confirmation`，不执行。
  - 确认后：R2 先 `service.approve(...)` 取精确绑定的 `grant`，再 `service.execute(..., confirmed=True, grant=grant)`；R1 直接 `service.execute(..., confirmed=True)`。
- `VoiceCommandDaemon`：
  - `process_draft(draft)`：对桥草稿 `prepare` → R2/R1 调 `confirm_fn`（默认 `macos_dialog_confirm`，`osascript` 弹窗展示确认卡与参数警告，按钮「确认执行/取消」，默认按钮「取消」，120 秒无操作视为取消）→ 用户点击确认才 `approve` + `execute` → `notify_fn` 发系统通知（完成时附产物路径，R3 明确提示人工接管）。
  - `run_forever` 循环 `VoiceClient().listen()`；桥暂不可用时退避重试，不空转。
  - 与 Kimi Code 插件的 `listen_for_voice` **不要同时消费同一桥队列**（单草稿单次消费，会被先监听者取走）；文档写明二选一。

### 5.5 Kimi Code 插件兼容

- `mcp_server.py` 默认执行器改为 `MultiPackExecutor`，`prepare_voice_workflow(text, draft_id=None, workflow_id=None)` 增加可选 `workflow_id`（显式指定时跳过模糊匹配，仍走完整确认/R2/回读链）。
- `kimi.plugin.json` 的 `mcpServers.voice.toolTimeoutMs` 调到 `900000`（满足测试 `<= 1_000_000`）。
- 更新 `SKILL.md` 与 `listen.md`：说明可匹配 `H01–H10` 与本地视频 `V01–V05`，视频生成耗时分钟级属正常，R3 发布仍只给人工指引。
- 代码同步到 `~/.kimi-code/plugins/managed/workbench-action-voice/`（仅 `src/`、`workflows/`、`kimi-plugin/`、`pyproject.toml`、`kimi.plugin.json`，不碰 Swift App）。当前会话已驻留的 MCP 进程需重启 Kimi Code 或重连后加载新工具 schema；用隔离子进程 MCP stdio 实测验证。

## 6. 安全与隐私核对清单

- 只连 loopback Phosphene；文件路径均由 `run_id`（正则校验 `[A-Za-z0-9_-]{4,80}`）派生，无路径穿越。
- 不设置 `voice_consent`、不支持声音克隆；R3 在 `prepare` 阶段即返回 `manual_takeover`。
- 账本 `0600`、目录 `0700`、原子写沿用现有实现；sidecar `0600`。
- 原生确认弹窗 AppleScript 字符串做 `\` 与 `"` 转义，且弹窗内容不含密码/Token 类敏感字段（确认卡只含工作流标题、参数与风险）。

## 7. 最近 7 天具体动作（按 AGENTS.md #7，≤5 件）

1. **2026-12-22（今天，当场执行）**：完成 `video-v1` manifest、多包目录、视频参数抽取、`VideoWorkflowExecutor`（LTX/TTS/FFmpeg 口播）、`MultiPackExecutor` 与单元/集成测试全绿。产出：`workflows/video/v1/manifest.json`、`src/workbench_action/voice/video_executor.py`、`tests/test_voice_video.py`、全量 pytest 通过记录。
2. **2026-12-22（今天，当场执行）**：打通本地直达入口（CLI `prepare`/`run`/`video-status`/`daemon`）与 Kimi 插件多包支持（`toolTimeoutMs=900000`），同步到已安装插件目录并用 MCP stdio 实测 V 包 prepare/execute。产出：更新后的 `cli.py`、`local_runner.py`、`mcp_server.py` 与 MCP stdio 实测结果。
3. **2026-12-22（今天，当场执行）**：本机真实端到端跑通 V01 体检、V03 真实中文配音、V04 真实口播成片、V02 真实 LTX 3 秒文生视频，全部拿到 `ffprobe` + SHA-256 独立回读；交付使用说明书、关系图 PNG/SVG、路线图回写与 `outputs/index.html` 总入口。产出：`docs/视频生成领域扩展-使用说明书.md`、`docs/视频生成领域扩展-关系图.png/.svg`、真实样片文件。
4. **截止 2026-12-26（3 个不同自然日试用后回填）**：收集 ≥10 条真实视频语音指令的路由命中/误匹配样本（`mismatches` 账本），补齐高频误说法别名，并统计 V02/V03/V04 的 P50/P95 端到端耗时写回说明书。产出：别名补丁与实测耗时表（不改动安全门禁）。
5. **截止 2026-12-29**：评估是否把「本地文生图封面（Phosphene 图片接口）→ 口播成片」串成 `video-v1` 的 `V06`（R2，单工作流内完成封面+配音+字幕成片），先出 3 条样片做盲测对比再决定是否合入。产出：评估记录（未达标则不合并）。

## 8. 留给实现者按本机事实落定的小事（我方裁决）

- 字体选择按机器上实际存在的 `Hiragino Sans GB.ttc` / `STHeiti Medium.ttc` 顺序回退。
- LTX 请求画幅用 64 倍数目标比例尺寸，若模型内部 snap 改变实际像素，统一由 FFmpeg 归一化到声明的交付尺寸后再做 `ffprobe` 校验（保证「声明即所得」）。
- V02 超时默认 900 秒、V03/V04 默认 600 秒；超时返回明确错误码且不自动重试，已提交的 Phosphene 任务保留 `job_id` 供事后核查，不盲目杀引擎进程。
