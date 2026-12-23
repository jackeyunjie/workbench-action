# Workbench Action 向 Skydive 升华 · M2 设计说明（2026-12-23）

## 1. 目标与 CYAD
- 目标：在不自研实时基础模型、不盲目模拟键鼠的前提下，向 Skydive 的「一句话连续办完一串事、低交互摩擦、做完即知结果」体验升华，并在授权、回读和业务台账正确性上超越。
- 四面镜与 7 天动作见 `docs/语音输入-长期目标与路线图.md` 第 3.6 节（3 件动作已于当日全部当场完成）。

## 2. 多步语音计划（`src/workbench_action/voice/plan.py`）
- `split_plan_clauses(text)`：逐字符状态机跟踪中文弯引号、直角引号、ASCII 单双引号与圆括号深度；仅在引号/括号外按 `；;。\n` 与顺序词（然后再/再帮我/接下来/然后用/然后/接着/随后/最后/之后等）切分。
- 边界：`2 <= steps <= 6`；`<2` 返回 `status="single_step"` 引导走单步；`>6` 返回 `ERR_PLAN_TOO_MANY_STEPS`。
- 工作流匹配：默认逐段 `match_workflow`，也支持显式 `workflow_ids`（数量须与段数一致）。任一 段 `no_match`/`ambiguous` 或 `risk>=R3` → 整份计划不生成，并 `_drop_pending` 清理本次已提前创建的临时待确认提案，不写计划文件。
- 文案指代继承：第 `i` 段若目标工作流输入含 `text` 且命中指代词正则（「这段文案/这个文案/刚才的文案」等），由最近的前序含 `text` 步骤继承值，经 `VoiceWorkflowService.prepare(..., param_overrides=...)` 覆盖（白名单键校验 + 来源标 `plan_inherited`），随后照常计算 `input_hash` 并持久化 `pending`。这解决了抽取器把「这段文案做成口播成片」残余短语误当文案的问题。
- `plan_hash`：对 `plan_id`、`voice_text_sha256`、按序步骤 `(run_id, workflow_key, connector_version, input_hash)` 做规范化 JSON SHA-256。加载计划时重算校验（`ERR_PLAN_INTEGRITY`）。
- `approve_plan(plan_id, confirm_token, approved=True, ttl_s=900)`：校验 `approved is True`、`hmac.compare_digest`、未过期、各步 `describe_pending` 仍有效 → 状态置 `approved` 并落盘（`0600`），记账本 `voice_plan_approved`；不执行任何动作，也不向外返回 grants。
- `execute_plan(plan_id, confirm_token, confirmed=True)`：
  - 要求 `status == "approved"`（`pending` 返回 `awaiting_grant` / `ERR_PLAN_GRANT_REQUIRED`，不消费计划）；用 `O_CREAT|O_EXCL` 锁文件防并发双跑。
  - 每步临执行前：若 R2 则调 `service.approve` 现场签发精确绑定该步 `run_id`/`input_hash` 的 Grant（默认 900s），再调原 `service.execute(confirmed=True, grant=...)`。
  - 成功判据：`res.status == "completed"` 且 `res.readback.verified is True`。任一步失败 → `_finish_aborted`：清理后续全部 pending（使其无法被单独执行）、记 `voice_plan_aborted`、返回 `completed_steps / failed_step / skipped_steps`。
  - 全部成功 → `status="completed"` 持久化并记 `voice_plan_finished`；任何后续执行尝试返回 `ERR_PLAN_CONSUMED`。
  - 账本只记 `plan_hash`、哈希、计数与 run_id，不记原始语音草稿文本。

## 3. AISI 审核确认网页（`src/workbench_action/meeting/review_web.py`）
- 纯标准库 `ThreadingHTTPServer` 绑 `127.0.0.1`；随机 `session_token`（URL query 或表单字段携带，`compare_digest` 校验）；`Host` 仅允许 `127.0.0.1:<port>`/`localhost:<port>` 防 DNS 重绑定；`Content-Length` 上限 2MB；响应 `no-store`、`nosniff`、`Referrer-Policy: no-referrer`；内联 CSS/HTML 零外部依赖。
- 表单字段→审核单映射在服务端完成：`segment_indices` 与 `meeting_id` 永远取自服务端刚生成的 `base_review`（不可被 POST 篡改），浏览器只提交 `confirmed`、`seat_id`、`kind`、`content`、`round_no`、`title`、`due_date`、`priority`、`rationale`、`proposed_by` 与目标开关。
- 双勾选闸：`human_reviewed` + `confirm_target_db`（后者每次提交强制重新勾选，不随表单回显勾上）。缺 `confirm_target_db` 在调用 commit 前直接拒绝（`ERR_TARGET_DB_NOT_CONFIRMED`）。
- 失败路径：`AisiCommitError` → 返回 200 错误页（红框错误码+可读消息+回滚说明），用用户刚提交的表单值重新渲染表单（保留输入）；事务内失败由 `commit_review_to_aisi` 保证整单回滚。
- 成功路径：返回带 `data-result="completed"` 的结果卡，附新只读 sqlite 连接查出的 AISI 官方 `minutes` 预览。
- 生命周期：`/shutdown`（带 token）起独立线程调 `stop()`，避免在请求线程内阻塞 `httpd.shutdown()`；`workbench-meeting review-web` 主线程 join 服务线程，服务停后自动 `stop()` 清理并输出 `{"status": "stopped"}` 退出；另有默认 1800s 生命周期定时器兜底。

## 4. 验证摘要
- 新增测试 13 条（`test_voice_plan.py` 8 条、`test_review_web.py` 3 条、自动发现 1 条、真实 stdio 多步双回测 1 条）；全量 `401 passed, 1 skipped`（另含并行工作新增的 13 条决策投影测试）。
- 真实 V03→V04 端到端：33.962s 连续完成、双 `ffprobe` 回读通过、重放 `ERR_PLAN_CONSUMED`。
- 真实 `review-web` CLI + Kimi 内置浏览器点选：隔离副本 AISI 会议 id=10 成功入账并生成官方纪要、双闸拒绝实测、浏览器关闭服务自退实测；生产库 SHA-256 零变化。

## 5. M2.1 产物接力与本地一次确认（2026-12-23 晚）

- 输出寻址事实：V03 `_ensure_speech` 落盘为 `<artifact_dir>/<run_id>.wav` 并写 `<run_id>.speech.json`（含 `run_id`/`text`/`voice`/`style`/`artifact_path`/`artifact_sha256`/`phosphene_job_id`）。`run_id` 在计划 prepare 阶段生成后即确定，因此后序 V04 的引用路径在确认前可精确绑定进 `input_hash`，无需运行时偷改输入。
- V04 参数 `speech_run_id`（默认 `""` 不改变单步行为）：非空时先 `_validate_run_id`（`_SAFE_RUN_ID` 拒绝一切路径分隔符），再由 `_reuse_speech_from_run_id` 校验 sidecar 字段、路径 resolve 一致、WAV SHA-256 与 sidecar 一致、`_sha256_text(sidecar.text) == _sha256_text(text)`、`voice`/`style` 一致，并跑 `_probe` + `_speech_readback_ok`；任一失败抛 `VideoWorkflowError("ERR_VIDEO_SPEECH_REF_INVALID")`（参数格式非法为 `ERR_VIDEO_INVALID_INPUT`）。`detail` 返回 `reused_speech_from_run_id`。
- `plan.py` 自动绑定：后序为 V04 时取最近的前序 V03，要求文案 `planned_text`（含已继承文案）与 `prev_text` 完全一致，且若后序显式指定了 `voice`/`style`（`parsed_params` source 以 `voice` 开头）则必须与 V03 相同；未显式指定则将 V03 的 `voice`/`style` 一并放入 `overrides`，保证执行期三重一致性校验天然满足。绑定写入 `overrides["speech_run_id"]` 与中文 `bindings` 标签（确认卡片 `summary_lines` 展示全部 bindings）。
- 本地入口：`local_runner.run_plan_command` 复用与 `run_text_command` 相同的确认语义（`confirmed` / `confirm_fn` / TTY `y`）；确认后 `_execute_plan_after_confirmation` 依次调 `approve_plan` 与 `execute_plan`。`VoiceCommandDaemon` 新增 `auto_plan=True`（环境变量 `WORKBENCH_VOICE_AUTO_PLAN=0` 可关）：`split_plan_clauses` 段数 ≥2 时走 `prepare_plan`；`needs_confirmation` 时把 plan dict 交给 `_confirm_fn`（原生 `macos_dialog_confirm` 直接读 `confirmation.title/action` 与 `param_warnings`，按钮默认「取消」，代码无需改动）；确认后与非多步共用同一 `_submit_job`（单 worker ThreadPoolExecutor），保证单步与多步任务严格串行不交叉；非 `needs_confirmation` 的多步识别结果一律整链返回并系统通知，**绝不回退单步执行第 1 段**。完成后只 reveal 最后一个非空 `artifact_path`（最终产物）。CLI 新增 `workbench-voice run-plan`（支持 `--workflows`、`--yes`、`--json`、`--stdin`）。
