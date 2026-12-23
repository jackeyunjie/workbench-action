# 语音转写后清理管道与合作式计划停机设计（2026-12-24）

## 1. 设计原则
1. 不改 Swift 伴侣二进制、不触发辅助功能重授权；全部在 Python 层（桥消费端、本地 runner/daemon、计划引擎）实现。
2. 改口绝不误伤业务指令：区分「元语言口误标记」（`不对/错了/说错了/口误/scratch that`）与「业务修改动词」（`改成/换成`）。前者触发分句回退，后者原样保留给参数抽取器。
3. 宁丢弃不盲执：改口标记后没有新内容（如「生成配音，不对」）时，整轮标记 `discarded` 且不产生可执行草稿。
4. 账本零原文：清理元信息只含动作类型、计数、模式与 `raw_sha256`/`text_sha256` 哈希。
5. 停机不杀线程：合作式步间停机（cooperative cancellation），当前步骤自然完成落盘回读后，在下一步启动前停机。

## 2. `transcript_postprocess.py` 处理顺序与幂等性
处理顺序：`env/参数 mode 解析` → `整句撤销` → `前缀重来剥离` → `口误分句回退` → `口头禅清理` → `code 格式与词库大小写对齐`。
- `mode`：参数 `mode` > 环境变量 `WORKBENCH_VOICE_CLEANUP`（`0/off/false` 视为 `raw`）> `auto`。`auto` 命中代码提示词（`snake case/camel case/github/api/变量名/代码` 等）切 `code`，否则 `default`。
- `raw` 模式：仍执行撤销与口误回退（安全语义优先），跳过口头禅与大小写改写。
- 口误切分：按 `[，,]` 切分并 `strip`；命中标记则从 `out_parts` `pop()` 上一段。`removed>0` 且（`out_parts` 为空或末尾停在标记上 `trailing_marker`）→ `discarded=True, text=""`。拼接分隔符按文本含中文选 `，` 否则 `, `。
- 口头禅正则：句首/空白/逗号后的 `嗯+|呃+|额+`；`[，,]\s*那个(?=[，,])`；`(?:^|[，,])\s*就是说\s*[，,]?`，随后合并多逗号并 `strip(" ，,")`。不会触碰无逗号包裹的「那个文件」。
- 大小写规范化：读 `hotwords_path`（默认 `~/.config/workbench-voice/hotwords.txt`）每行满足 `[A-Za-z][A-Za-z0-9_.+\-]*`、长度 2–40、至少含一个大写字母的词，建立 `lower->规范词` 字典；按长度降序构造单个大交替正则，词边界 `(?<![A-Za-z0-9])` 与 `(?![A-Za-z0-9])`，`re.IGNORECASE` 单次 `sub` 替换（绝不循环二次扫描）。热词文件缺失时用最小兜底 `{github: GitHub, api: API}`。

## 3. 三端接入点
- **MCP `listen_for_voice`**（`mcp_server.py`）：桥取出草稿后立即 `clean_transcript`；`discarded` 时返回 `{"status":"discarded", "code":"ERR_VOICE_SELF_DISCARD", "draft_id":..., "message":..., "boundary": VOICE_BOUNDARY}`（**不含 `text` 键**）；正常时返回 `text=cleaned["text"]` 并附 `cleanup={applied, mode, actions:[动作类型]}`。
- **本地 `run_text_command` / `run_plan_command`**（`local_runner.py`）：prepare 前先清理；`discarded` 返回 `status="discarded"` 不进入 prepare/确认/执行。
- **本地 `VoiceCommandDaemon.process_draft`**：先检查停机口令 `_VOICE_STOP_COMMAND_RE`（精确整句 `停止剩余步骤|取消当前计划|停止当前计划|全部停下|取消剩余任务`）→ 收集 `_active_plan_ids` 与所有状态为 `executing` 的计划调用 `cancel_plan`（不调用 `_confirm_fn`，发通知，返回 `status="cancel_requested"`）；再处理 `cleaned0.discarded`（返回 `discarded` 且不弹窗）；其余用清洗后的 `text` 走原多步/单步逻辑。daemon 在 `_submit_job` 对 `kind="plan"` 的任务自动 `track_active_plan` 并在 worker `finally` 中 `untrack_active_plan`。

## 4. 合作式计划停机 `plan.py`
- 文件约定：`plans/<plan_id>.cancel`（`0600`）。并发纪律：**`execute_plan` 是唯一写 `<plan_id>.json` 的角色**；外部 `cancel_plan` 在执行中状态下只写 `.cancel` 旗标文件、不改 JSON，杜绝 read-modify-write 覆盖丢进度。
- `cancel_plan(plan_id)` 三分支：
  - 已终态（completed/aborted/cancelled/expired）：清理残留旗标，返回 `status="already_finished"`。
  - `executing`：写 `0600` `.cancel` 旗标，尝试记 `voice_plan_cancel_requested` 账本事件（吞掉重复事件异常），返回 `status="cancel_requested", cancel_requested=True`。
  - 未开始（`pending`/`approved`）：删除旗标、`_drop_remaining_pendings(steps, 0)` 清空全部待确认提案、状态改 `cancelled` 写 `progress` 全 `cancelled`、记 `voice_plan_cancelled`（`before_start=True`），返回 `status="cancelled", cancelled_before_start=True`（此后 `execute_plan` 因状态非 `approved` 返回 `ERR_PLAN_CONSUMED` 且零执行）。
- `execute_plan` 循环每步最开头调 `_check_cancel_before_step`：检测到 `.cancel` 旗标 → 清理当前及后续所有未开始步骤的 pending、把 `progress[idx:]` 标 `cancelled`、状态置 `aborted` 并记 `cancelled_by_user=True` 与 `completed_count`、落盘 JSON、记 `voice_plan_cancelled`（`code="ERR_PLAN_CANCELLED_BY_USER"`）、返回 `status="aborted", code="ERR_PLAN_CANCELLED_BY_USER", completed_steps/skipped_steps`。`execute_plan` 的 `finally` 负责清理 `.cancel` 旗标（计划单次消费，无重用冲突）。

## 5. 验证记录
- 新增 10 条测试（清理 7 条 + 停机 3 条），全量 **453 passed, 1 skipped in 97.84s**；`package_core` 隔离仍为 5 份旧文档。
- 真实 loopback 桥 `listen_for_voice` 实测：「嗯，生成 V零二，不对，生成 V零三」→「生成 V零三」并 `prepare` 匹配 `V03`；「重来」→ `discarded` 无 `text`；参数句原样保留。
- 真实跨进程停机实测：外部 `plan-status --json` 看到子进程第 1 步 `running` → 外部 CLI `plan-cancel` → 子进程返回 `aborted` / `ERR_PLAN_CANCELLED_BY_USER` / `completed_count=1` / `executed_workflows=["V01"]`。
- 托管插件目录非删除式同步并在隔离环境验证通过。
