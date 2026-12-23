# meeting-v1（M01–M04）会议语音工作流包设计（2026-12-23）

## 1. 定位
继 `hermass-v1`（H01–H10）和 `video-v1`（V01–V05）之后的第三个可插拔领域工作流包，接入同一 `VoiceWorkflowService`（prepare/approve/execute、R0–R4、证据账本）与 `VoicePlanService`（多步预冻结、失败即停、单次消费）。默认 catalog 19 个工作流；环境变量 `WORKBENCH_ACTION_MANIFEST` / `WORKBENCH_ACTION_MANIFESTS` 仍可覆盖默认列表。编号匹配 `_workflow_id_pattern` 本身通用，无需修改即支持 `M01`/`M零一`/`M二`。

## 2. 包内工作流与安全边界
- `M01` `MEETING_SEARCH`（R1）：`MeetingStore.list_meetings` + 独立 `mode=ro` 连接逐行核对 `title/status` 并验证每个返回项确为关键词真实命中（title/summary/segments 包含关键词），允许真实空结果（`count=0` 且 `verified=true`）。`detail.results` 含会议标题（供用户直接阅读，会进本地 0600 账本 `detail`，说明书已明示）。
- `M02` `MEETING_INGEST`（R2）：校验文件存在、后缀白名单（wav/m4a/mp3/mp4/mov/caf/flac/ogg/aiff/m4v）、非空；调 `MeetingStore.create_from_audio(..., meeting_id=可选预分配 ID)`。`store.create_from_audio` 新增可选 `meeting_id`：严格 `^mtg-[0-9a-f]{12}$`、查重不冲突，且在转码前完成校验（非法输入零文件副作用）。MOSS 转写后用新只读连接核对 `status=ready`、`COUNT(segments)>0` 且与分段数一致、`sha256(wav)==audio_sha256`；转写失败时 `readback.verified=false`（原 WAV 保留，计划触发 fail-stop 不执行后续步）。
- `M03` `MEETING_SUMMARIZE`（R2）：默认 `build_deterministic_summary`；若传 `llm_url` 先用 `_is_loopback_url` 强制 loopback，否则抛 `ERR_MEETING_NON_LOOPBACK_LLM`（语音参数无法把会议内容外发云端）。独立只读连接核对 `summary_text` 精确相等、`items` 行数等于返回候选数、每行 `segment_indices` 为非空整数数组。AISI 库完全不被触碰。
- `M04` `MEETING_OPEN_REVIEW`（R2）：目标 AISI 库用 `aisi_db` 参数或默认 AISI 路径（仅传给 `review-web` 做目标展示与席位下拉；M04 自身绝不写 AISI）。复用逻辑：读取 `store_root/review_sessions/<meeting_id>.json`（0600），若记录的 PID 存活（先对内存跟踪的 Popen 调 `poll()` 回收 zombie 防误判）且 HTTP GET `url` 返回 200 含「审核确认」则复用；否则 `Popen([python, -m workbench_action.meeting.cli, (--store-home root)?, review-web, ...], start_new_session=True, close_fds=True, stdout=log_fd, stderr=STDOUT)` 拉起独立分离进程，并在 env 中设置 `PYTHONPATH` 指向当前 `workbench_action` 所在 `src` 根保证子进程可 import 同版代码。
  - 日志读取：兼容多行 pretty JSON 与单行 JSON（`_print_json` 同时已把 `review-web` 的 `serving/stopped` 两行改为单行紧凑 JSON 行协议）；解析失败异常与日志尾部统一 `_redact_tokens` 把 `token=...` 替换为 `token=[REDACTED]`。
  - `detail` 只返回 `review_base_url`（无 query）与 `review_url_file`（0600 记录文件路径）等元数据；完整带 `token=` URL 只存于 0600 `review_url_file` 与 `review-web` 自身进程 stdout，**绝不进入 `detail` / 证据账本**。回读用 `httpx.Client(trust_env=False)` 新开 GET 校验 200、`审核确认`、`human_reviewed` 与 `meeting_id` 均在 HTML 中。`open_browser`（默认 true）通过 `open` 用系统默认浏览器打开。

## 3. 参数抽取与多步预绑定
- `param_extraction.py` 新增 `_extract_meeting_params` 并由 `extract_workflow_params` 按 `workflow_key == "meeting-v1"` 分流：
  - `M01`：指令前缀剥离 + 后缀（相关的会议/会议记录/会议等）剥离得到 `query`；支持「失败的会议」映射 `status=failed`。
  - `M02`：引号路径 / 绝对或 `~/` 路径正则 / 「桌面上的 xx.m4a」「下载文件夹的 xx.m4a」目录词展开（展开时写 `param_warnings` 提醒核对完整绝对路径）。缺失路径不加误导性 warning（交给 `step_param_overrides` 填充或执行期 `ERR_MEETING_AUDIO_INVALID` 明确拒绝）。
  - `M03`/`M04`：显式 `mtg-[0-9a-f]{12}` 提取 `meeting_id`（小写规范化）；M04 `parsed_params` 明示 `open_browser` 是否自动开浏览器。
- `plan.py`：M02 步骤自动在 `overrides` 预生成 `mtg-` + `secrets.token_hex(6)` 作为 `meeting_id`；后续 M03/M04 若 clause 未显式含 `mtg-` ID 则继承最近前序步骤的非空 `meeting_id` 并写中文 `bindings`（「会议继承自第 N 步」）。新增可选参数 `step_param_overrides: list[Mapping]`（长度必须等于步数，否则 `ERR_PLAN_WORKFLOW_IDS_MISMATCH`），合并优先级：用户显式覆盖 > 计划继承；被用户覆盖的 `to_param` 会从 `bindings` 剔除以保持展示诚实。

## 4. 验证结果
- 9 条新增测试全过；全量 **429 passed, 1 skipped in 86.80s**；`package_core` 隔离项仍为原 5 份文档。
- 托管插件目录（非删除式同步 `src/workflows/kimi-plugin`）在隔离环境实测默认 catalog 19 个、M04 匹配正常。
- 真实 MOSS + 默认浏览器端到端：M02→M03→M04 在 36.16s 双音色合成样本上 **3.789s** 全部完成并回读通过；M01「查一下渠道成本相关的会议」**4ms** 命中；账本零 token；AISI 生产库 SHA-256 不变、`git status` 干净、MOSS 服务自停无残留。
