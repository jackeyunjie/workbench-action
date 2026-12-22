# AISI 私董会平台 · 会议能力 M0 设计文档

日期：2026-12-22
状态：用户批准专项推进（用户指令「需要」，针对「下一步专门推进 AISI 会议能力」提议；不含 git commit/push 授权）

## 1. 现状事实（本机已核实）

- AISI 真实项目：`<AISI仓库目录>`（独立 git 仓库，单初始提交 `c097227`，另有软著 V1.0 材料）。
  - 纯 Python 3.10+ 标准库（`sqlite3` + `http.server`），Web 端口 8612。
  - 关键设计约束：会议状态机 `preparing → ongoing → closed → reviewed`；**正式纪要由系统从台账（轮次/发言/结论/行动项）自动生成，不手填**；行动项只标逾期不删除；发言类型固定五种（`观点 / 灵感闪念 / 风险拍砖 / 数据对账 / 总结`），行动项优先级 `高/中/低`。
  - 表结构关键列：`seats(id, code, name, seat_type, role, ...)`，`meetings(id, code, title, theme, status, chair_seat_id, ...)`，`speeches(seat_id, kind, content, ...)`，`action_items(owner_seat_id, due_date, priority, status, ...)`，`minutes(meeting_id UNIQUE, content)`。
  - 真实库 `data/aisi_board.db` 为生产数据；软著鉴别材料基于 V1.0 代码快照。
- 说话人分离推理器：Voxt 自带原生 MLX 服务二进制 `/Applications/Voxt.app/Contents/Resources/omni/bin/moss_transcribe_diarize_server`（链接同目录 `libmlx.dylib`，无 Python 环境依赖）。
  - **实施修正记录（实测后更新，已替换初稿候选模型）**：初稿曾取内嵌通用目录中的 `vanch007/mlx-MOSS-Transcribe-Diarize-8bit`，实测该权重项的 `apps` 标记为 `["audiosmith","dicta"]`（非 Voxtnew 自身配置），在本 C++ 二进制上触发张量/数组检查异常（`St16invalid_argument`）导致转写 500。随后按 Voxt 官方 `Voxt/internal/omni/models.go` 中 `ASRMoss` 的 `Spec` 核实：Voxtnew 指定权重为 **`OpenMOSS-Team/MOSS-Transcribe-Diarize` 原版权重**，钉死 revision **`704aa4a9c304e8520be88901e0d1960158ef5b15`**（`model-00000-of-00001.safetensors` 为 1,817,113,576 字节）。已下载到独立私有目录 `~/.local/share/aisi-meetings/models/moss-native-pinned/`（设为代码默认模型目录），实测一次通过。
  - 启动参数（与 Voxt `launchArgs` 对齐）：`--model-path <目录>`、`--model-kind moss_transcribe_diarize`、`--model-name <一致名>`、`--host 127.0.0.1`、`--port <空闲端口>`、`--startup-timeout-s`（Voxt 另传 `--draft-bits 8` 用于草稿模型，本 M0 不使用草稿模型已稳定跑通）。
  - **HTTP 协议（按 Voxt `final.go` 官方客户端源码核实）**：`POST /v1/audio/transcriptions` 使用 **multipart**（`file` 字段放 16 kHz 单声道 PCM16 WAV；表单字段 `model`、`stream=true`、`response_format=json`、`stop_at_end_of_text=true`、`stop_on_token_loop=true`、`include_generation_metadata=true`；默认不发 `prompt` 以使用服务端内置分离 prompt、`max_new_tokens` 可省略用服务端预算）；响应为 **SSE**，逐行读取 `transcript.text.done` 事件（含 `text` 与结构化 `segments[{start,end,speaker,text}]` 及 `generation_metadata.finish_reason`），收到 `type=error` 或未见 done 即判失败。
  - Voxt 官方产品注释明确：MOSS 对系统音频的说话人分离是**会后整段识别**（会后约一分钟出结果），不是逐字实时流式说话人分离。本设计如实遵循这一技术事实，不宣传「MOSS 实时逐字分离」。

## 2. CYAD 四镜与判决

| 镜 | 判断 | 理由 |
|---|---|---|
| C 长期主义 | ✅ | 会议原始音频、带引用分段、说话人绑定与审计事件独立成库长期沉淀；推理服务可替换（MOSS 或其它兼容引擎） |
| Y 用户思维 | ✅ | 私董会关心「谁说的（能改成人/席位）、结论与拍砖有没有原话依据、下一步谁负责何时交、失败了能不能重跑、会后能不能搜」 |
| A AI 原生 | ✅ | 本地模型做转写与说话人分离；确定性规则/用户自选 LLM 出候选稿；人负责确认角色映射与是否入正式台账；云端 LLM 显式可见标记 |
| D 大道至简 | ✅ | 直接复用 Voxt 自带 `moss_transcribe_diarize_server` 与 ffmpeg；不改 `aisi-board` 任何现有文件、不碰生产 `aisi_board.db` 一个字节 |

**一行判决：做「独立私有会议存储 + 本地 MOSS 说话人分离 + 说话人↔AISI 席位映射与纠正 + 带真实引用片段的候选纪要/行动项 + 只读 AISI 桥与候选归档包导出 + 历史搜索/MD/JSONL/Retry」；缓做原生双轨实时录音与实时流式字幕 UI；绝不直接改写 AISI 正式纪要表。**

## 3. 范围与非目标

- **本轮交付（M0）**
  1. 音频导入：任意 ffmpeg 可读音频/视频（wav/m4a/mp3/caf/mp4…）→ 统一转码 `16kHz 单声道 PCM16 WAV` 存私有资产目录，校验 WAV 头、时长、SHA-256。
  2. 本地 MOSS 转写与说话人分离：按需拉起本机 `moss_transcribe_diarize_server`（仅 `127.0.0.1`、自动分配空闲端口、健康检查），输出分段（`idx, start_s, end_s, speaker_label, text`）；进程生命周期自管理（CLI 默认用完关闭自己启动的服务，`--keep-server` 可保留；绝不杀 Voxt 进程）。
  3. 说话人角色映射与人工纠正：`S01` ↔ AISI 席位（按 `seat_code` 从只读桥查 `seat_id`/名称/角色）或自定义姓名；默认未绑定时显示「说话人 S01」，不猜测真人姓名；修改映射立即反映到展示与导出，并记审计事件。
  4. 摘要/结论/风险/行动项候选（强制引用）：默认确定性抽取（离线、零 LLM 费用），每条候选带真实存在的 `segment_indices`；另支持用户自选 OpenAI 兼容 LLM（`--llm-url`、`--llm-model`），LLM 返回的无效引用一律剔除并计数 `rejected_citations`；非 loopback URL 标记 `cloud_llm_used=True` 并在输出显著提示「本次摘要交由外部服务处理」。不自动编造 `due_date` ISO 日期，只保留原文期限线索 `due_hint` 供人确认。
  5. 失败保留录音与 Retry：转写失败时会议记录标记 `failed` + 错误码，`audio_path` 与原始 WAV 保留，`retry` 复用原音频重跑并累加 `retry_count`、记录失败历史事件。
  6. 历史搜索与导出：`list --query` 搜索标题/摘要/转写正文，`--status` 过滤；导出 Markdown（含 `[#idx]` 引用与 `[mm:ss]` 时间戳）、JSONL（分段明细）、AISI 候选归档包（含 `会议纪要候选稿.md` 明确标注非正式纪要、`aisi-import-candidates.json` 按 AISI 五种发言分类与 `pending/中` 口径组织候选、manifest 含文件与音频完整性哈希核对）。
  7. AISI 只读集成：`sqlite3.connect("file:...?mode=ro", uri=True)` 只读查询席位与会议；单元测试与真实库实测均断言「前后 DB 文件 SHA-256 不变、目录文件列表不变」。不修改 `aisi-board` 仓库内任何现有文件，不新建未授权文件到该仓库（集成代码全部放在 `workbench-action` 包内）。
  8. 私有权限：根目录 `0700`、SQLite 与导出文件 `0600`；默认全部本机处理，无自动外发。

- **本轮非目标（诚实记入路线图待办）**
  - 不做原生双轨（麦克风+系统音频）实时录音器；提供文件导入与 ffmpeg 定时录音参数（若终端麦克风权限未授予会如实报错，不影响文件导入主链路）。重启信号：用户在私董会实际场景提出「不依赖飞书/腾讯会议导出、直接录线上会议」需求，再做一个独立签名的 Swift 采集小工具（单独二进制，不动 Workbench Voice App）。
  - 不做实时流式字幕 UI（MOSS 说话人分离本身是会后路线；实时字幕若要上，另用 Qwen3-ASR 流式做预览、会后 MOSS 校准说话人——作为下一阶段方案评估）。
  - 不直接写 AISI `speeches`/`action_items`/`minutes` 表（保持 V1.0「纪要由系统从台账生成」与软著代码口径；后续如需半自动录入，走 AISI 自有领域函数与显式确认流程单独评审）。

## 4. 存储与模块结构（全部位于 workbench-action）

- `src/workbench_action/meeting/audio_utils.py`：ffmpeg 转码与 WAV 校验、`wave` 切片、多段音频拼接（用于双音色真实测试语料合成）、SHA-256。
- `src/workbench_action/meeting/moss.py`：`MOSS_SERVER_BIN` 默认 Voxt 内置二进制；`Segment` dataclass；`parse_moss_segments` / `parse_moss_response`；`MossDiarizer`（进程管理 + HTTP 调用 + `httpx.MockTransport` 可测）。
- `src/workbench_action/meeting/store.py`：独立 SQLite（默认 `~/.local/share/aisi-meetings/meetings.db`，env `AISI_MEETINGS_HOME` 可改）；表 `meetings / segments / speaker_map / items / events`；生命周期状态 `imported → transcribing → ready` 或 `failed`；`transcribe_meeting` / `retry_transcription` / `set_speaker_mapping` / `save_summary` / `list_meetings` / `get_meeting_bundle`。
- `src/workbench_action/meeting/summary.py`：`build_deterministic_summary` 与 `build_llm_summary`（严格 JSON 抽取 + 引用索引白名单过滤 + `cloud_llm_used` 判定）。
- `src/workbench_action/meeting/aisi_bridge.py`：`AisiReadOnlyBridge` + `export_aisi_archive_bundle`（候选稿 Markdown + `aisi-import-candidates.json` + `manifest.json`，使用 AISI `SPEECH_KINDS` 五种枚举与行动项 `pending/中` 默认值，`confirmed: false` 标明未经人确认）。
- `src/workbench_action/meeting/cli.py`：`workbench-meeting` 命令（`status / ingest / retry / show / list / speakers / map-speaker / summarize / export / aisi-seats`）。

## 5. 真实端到端验收计划（不造假数据）

1. 用本机 Phosphene Qwen3-TTS 两个不同音色（`serena` 女声、`uncle_fu` 男声）合成一段 4 轮私董会对话（风控讨论主题，含明确风险词与行动期限词），用 ffmpeg/拼接成一条带已知说话人顺序的会议 WAV（ground-truth 已知哪几句属于哪个声音）。
2. 用真实 `moss_transcribe_diarize_server` + `vanch007/mlx-MOSS-Transcribe-Diarize-8bit` 对该 WAV 做转写与说话人分离：
   - 记录分段数、说话人标签数、转写耗时；
   - 按 ground-truth 文本对齐评估两个不同说话人是否被分到**不同**标签（报告真实准确率/一致率，不达标也如实写，不修饰）；
   - 跑通 store 入库、`map-speaker` 绑定真实 AISI 席位 code（只读读取真实 `aisi_board.db`，前后 SHA-256 断言不变）、`summarize` 引用校验、`export` MD/JSONL/AISI 候选包，并目检生成的 Markdown。
3. 真实模拟一次转写失败（错误音频/关闭服务导致失败）验证原始 WAV 保留与 `retry` 成功。
4. 全量 pytest 回归 + `package_core` 白名单检查 + `outputs/index.html` 刷新。

---

## 附录 · M1 确认式写入与真实本地 LLM 补充（2026-12-22 晚）

### CYAD 四镜
- **C 长期主义**：写台账必须复用 AISI 官方 `domain` 状态机与函数，把「确认后再入账、纪要从台账生成」的长期规则固化进代码，而非图快直写表。
- **Y 用户思维**：用户真正省时间的是「核对一张清单后一键入账」，同时绝不希望 AI 误写正式会议或替董事会伪造投票结论。
- **A AI 原生**：本地 `qwen3:8b` 只负责产出带引用的候选摘要，机械的状态流转、日期格式校验、事务与回读全部交给确定性代码。
- **D 大道至简**：不改动 `aisi-board` 仓库、不嵌软著源码快照、不改 Workbench Voice App；以独立 Python 模块动态加载 AISI `app.domain`/`app.repos`，录音复用已装的 `ffmpeg`。
- **一行判决**：做确认式写入桥（双闸门+单事务+幂等+独立回读）、本地 Ollama 摘要与 ffmpeg 录音 `record`；缓原生双轨混录与实时字幕 UI。

### 关键裁决（auto 模式自行裁定并记录）
1. AISI 代码仓库路径与目标数据库路径解耦：默认从规范 AISI 仓库根（或 `AISI_BOARD_REPO` / `--aisi-repo`）加载 `app.domain`，因此 `--aisi-db` 指向 `/tmp` 临时副本时依然调用同一套官方领域代码。
2. 结论候选只调 `domain.add_candidate` 进投票池；`conclusions` 表只能由 AISI 自身计票产生，本桥永不写；`minutes` 只由 `domain.generate_minutes` 生成。
3. 事务边界：`domain.py` 与 `repos.py` 内部均不 `commit()`（已核对源码），外层设 `isolation_level=None` 后 `BEGIN IMMEDIATE`，成功 `conn.commit()`，异常且未提交时 `conn.rollback()`。写入后用全新 `mode=ro` 连接独立回读，未通过则抛 `ERR_COMMIT_READBACK_FAILED` 并记事件。
4. `commit_hash` 绑定规范化 `review` JSON 与目标库绝对路径，存入本模块私有库 `meetings.aisi_commit_json`（`_ensure_column` 自动迁移旧库）；同库同哈希直接回读并返回 `already_committed`，不同哈希默认拒绝（`allow_supplement=true` 才允许追加补录）。
5. 录音 `record` 不改系统默认输出、不重编 Swift 伴侣 App（避免丢失已授予的辅助功能权限）；以实测暴露的「BlackHole 底噪被 MOSS 误识为 `I`」作为文档案例，强化人工审核必要性。
6. 本轮验收生产 `aisi_board.db` 零写入（所有写入仅在 `cp` 出的临时副本执行）；真实 `qwen3:8b` 摘要跑完后卸载模型并关闭临时 `ollama serve`。未做 git commit / push。
