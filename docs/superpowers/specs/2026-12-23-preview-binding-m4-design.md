# M4 纯函数预览预绑定、防漂移闸与进度可观测设计（2026-12-23）

## 1. 问题定义
多步计划此前只允许「确认前已知」的参数绑定：文案指代继承、V03→V04 的 `run_id` 定名 WAV 复用（`speech_run_id`）、M02 预分配 `meeting_id` 继承。对于跨域场景「已转写会议 → 生成摘要 → 把摘要配音/做成口播」，下游 V03/V04 的 `text` 依赖上游 M03 的产出。若允许执行时动态填参，用户确认时的 `input_hash` 就无法预先计算与展示——违背「确认即承诺」。若拒绝一切跨步动态数据，又限制了纯函数步骤的组合能力。

## 2. 核心原理：纯函数可预算性
`build_deterministic_summary(segments, speaker_names)` 已核对源码（`summary.py`）：输出 `summary_text` 只由分段条数、说话人标签/显示名、字符长度与固定关键词匹配结果决定，**不含任何时钟、随机或模型采样**。因此在会议已 `ready` 且内容不变的前提下，确认前预算的 `summary_text` 与执行时 M03 产出的 `summary_text` **逐字节相同**。

## 3. 预览器与拒绝条件
- `plan.py` 新增 `_compute_m03_offline_preview(input_dict)`：仅当 `workflow_id == "M03"`、`llm_url` 为空、`meeting_id` 非空、`MeetingStore()`（默认 root 遵循 `AISI_MEETINGS_HOME` 环境变量，与默认 `MeetingWorkflowExecutor(store_root=None)` 一致）能读到该会议且 `status == "ready"` 时返回 `{"kind": "meeting_offline_summary", "summary_text": 全文, "summary_text_sha256": ..., "source_meeting_id": mid}`，否则返回 `None`。
- M03 步骤在 `service.prepare` 冻结其自身 `input` 后立即计算 `preview` 附到内部步骤记录（只存于 `0600` 计划 JSON 文件，账本 `voice_plan_proposed` 只新增 `preview_sha256s` 哈希列表）。
- 下游步骤若命中 `_SUMMARY_ANAPHORA_RE`（`这个摘要|这段摘要|该摘要|这份摘要|刚才的摘要|上面的摘要|这段结论|刚才的总结|这段总结|摘要配音|摘要成片`）且模板含 `text`：
  - 存在最近的前序预览步骤 → `overrides["text"] = 预览全文`，`override_sources={"text": "plan_preview"}`（`VoiceWorkflowService.prepare` 新增可选 `override_sources` 参数控制 `parsed_params` 的 `source` 显示），并写中文 binding（带 `preview_text_sha256`）。
  - 没有可预览的前序步骤 → 清理本计划已建的全部临时 pending（`_drop_remaining_pendings`），返回 `{"status":"error", "code":"ERR_PLAN_PREVIEW_UNAVAILABLE", "failed_step_index": i}`，不生成计划文件。
- 用户 `step_param_overrides` 优先级最高：显式覆盖 `text` 时同时移除对应 `override_sources` 与 `bindings` 中指向 `text` 的条目，避免确认卡误标为预览绑定。预览文案随后作为下游普通输入参与下游 `input_hash` 计算，因此 `_expected_plan_hash` 天然覆盖预览内容。

## 4. 执行防漂移闸
- `MeetingWorkflowExecutor._m03` 执行摘要后把全文写入 `<store.root>/summaries/<mid>-<run_id>.summary.txt`（`O_CREAT|O_TRUNC` 0600 + `chmod 0600`，目录 0700），`detail` 只含 `summary_text_sha256`、`summary_chars`、`summary_file`（移除原 `summary_text` 字段，摘要正文从此不进证据账本 `finished` 事件）。
- `plan.py` `execute_plan` 在某步 `res.status == "completed"` 且回读通过后，若该步 `s.get("preview")` 含 `summary_text_sha256`，则比对 `detail["summary_text_sha256"]`：不一致时不加入 `completed_out`（不计入可信完成），先记进度 `failed` 并记独立账本事件 `voice_plan_preview_drift`（只记 expected/actual 哈希），随后调用 `_finish_aborted` 以 `code="ERR_PLAN_PREVIEW_DRIFT"` 中止、清理后续全部 pending。真实库单测通过「确认后 UPDATE segments 修改转写文本」验证 V03 完全未被调用。

## 5. 实时进度与无 token 查询
- `execute_plan` 开始时初始化 `rec["progress"]`（每步 `index/workflow_id/title/state/started_at_wall/finished_at_wall/duration_s`）与 `current_step_index`；每步开始、完成、失败、授权失败、漂移中止均调 `_persist_plan`（`0600` 原子替换）落盘；`_finish_aborted` 将后续步骤进度标 `skipped` 并写 `completed_count`。
- `get_plan_status(plan_id=None, limit=10)`：指定 ID 校验 `_PLAN_ID_RE`，返回 `_status_view`（`status/plan_id/plan_hash/step_count/current_step_index/completed_count/created_at/expires_at_wall/completed_at/aborted_at_step/progress`），严格剔除 `confirm_token`；不传 `plan_id` 时按创建时间倒序返回最近 `limit` 份。CLI `workbench-voice plan-status [--plan-id ...] [--limit N] [--json]` 支持纯文本与 JSON 两种输出。

## 6. 端到端顺带修复的两个 V04 真实缺陷
1. **长音频音画超采（`-shortest` 不准）**：22.23s WAV 合成 MP4 音频流 22.23s、视频流 23.0667s（692 帧），超出原 `duration_ok <= 0.5` 容差被回读拦截。原因是 `-loop 1` 图片输入默认 25fps 与 `color` 30fps 不同步，且 `-shortest` 在滤镜图与编码队列预取时多写帧。修复：overlay 输入加 `-framerate 30`（在 `-loop 1` 后、`-i` 前），filter 改为 `[0:v][2:v]overlay=0:0:format=auto,trim=duration=<d>,setpts=PTS-STARTPTS,fps=30[v]`，输出以 `-t <d>` 替代 `-shortest`，并把 `duration_ok` 容差收紧至 `<= 0.2s`。12s WAV 测试断言 `abs(mp4_duration - audio_duration) <= 0.1`；真实 22.23s 音频实测成片 `22.2333s`（差 0.0033s）。
2. **字幕底框溢出与孤括号**：原 `_render_overlay_png` 以固定 `box_y=0.56*height` 向下排布、`lines[:10]` 静默截断，导致 9 行文字时 `box_y+box_h`（约 1326px）超出 1280px 画布，末行底部被裁，并出现 `）` 独占一行。新增 `_overlay_layout(width, height, text)`：宽度 `0.92*width`、左右内边距 `0.05*width` 时计算 `max_text_w`，闭标点集合不参与强制换行（避行首孤括号），字号从 `max(28, 0.052*width)` 起循环减 2（下限 20）直到 `bottom_safe(0.92*height) - box_h >= top_safe(0.24*height)` 且行宽适配，底部锚定 `box_y = bottom_safe - box_h`，对称 `pad_y` 保证末行底部严格在框内。测试含像素级断言「底部 6% 区域 alpha 最大值 = 0」与全部行首非闭标点检查。

## 7. 验证汇总
- 新增测试 7 条（M4 核心 5 条 + 长音频同步 1 条 + 字幕布局/像素 1 条），全量 **436 passed, 1 skipped in 90.00s**。
- 托管插件目录已同步 `src/workflows/kimi-plugin` 并实测 M4 预览绑定与类方法存在。
- 真实 Phosphene `M03→V03→V04`（真实 MOSS 预先转写的 36.16s 双音色会议）全链 **13.572s** 完成：三重文案哈希一致、`phosphene_job_id` 相同（TTS 一次）、音画差 0.0033s、回读全 verified、`plan-status` CLI 3/3 完成且无 token、账本不含预览正文。
