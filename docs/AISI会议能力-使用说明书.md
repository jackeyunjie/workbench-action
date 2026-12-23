# AISI 私董会平台 · 会议能力使用说明书（M0 核心 + M1 确认写入桥）

更新日期：2026-12-22
所属产品：`workbench-action`（子包 `src/workbench_action/meeting/` 与命令 `workbench-meeting`）

![AISI 会议能力关系图](AISI会议能力-关系图.png)

## 1. 这套能力是什么

为 AISI 私董会系统补上「会议语音进来之后」的能力：把会议录音/录像文件（`ingest`）或现场设备声音（`record`）转成**带时间戳、带说话人标签（S01、S02…）的文字**，把说话人标签**绑定到 AISI 真实席位或具体人名**（可改派纠正），生成**每条都带原文引用分段编号**的候选结论/风险/行动项（默认离线规则或本地 Ollama `qwen3:8b`），支持**历史搜索、失败保留录音并重试（Retry）、导出 Markdown / JSONL / AISI 候选归档包**；需要入账时，用 `review` 导出人工审核单逐项确认，再用 `commit-aisi --confirm` 通过 **AISI 官方领域函数**写入台账并由 AISI 生成正式纪要。

全程**本地运行**（本机模型转写与分离、本地默认摘要），录音与数据只存在你电脑上的私有目录。

## 2. 最重要的边界：与 AISI V1.0 正式台账的关系（先读这段）

本机 AISI 私董会系统（`aisi-board` 仓库：默认自动在 `~/aisi-board`、`~/Documents` 下最多 4 层查找含 `app/domain.py` 的目录，也可用环境变量 `AISI_BOARD_REPO` 或 `AISI_BOARD_DB` 指定）有几条核心设计约束：

1. **正式纪要由系统从台账生成，不手填**：正式 `minutes` 表的内容来自确认后的轮次、发言、结论和行动项台账。
2. **状态机**：会议按 `筹备 → 进行 → 结束 → 复盘` 推进；行动项逾期只标红不删除。
3. **既有生产数据与软著 V1.0 口径**：AISI 有真实数据库 `data/aisi_board.db` 和 V1.0 软著源码快照。

本模块提供**默认只读/候选包**与**显式确认后写入**两条路径：

- **默认路径（只读 + 独立私有库 + 候选包）**：`ingest`、`map-speaker`、`summarize`、`export`、`review` 都不修改 AISI 数据库。只读桥用 SQLite `mode=ro` + `PRAGMA query_only=ON` 读 `seats` / `meetings`，方便按 `seat_code` 绑席位。`minutes-candidate.md` 明确标「非 AISI 正式纪要」，归档包内候选全部 `confirmed=false`。
- **确认式写入桥（`commit-aisi`，仅你显式确认后执行）**：
  - 先运行 `review` 导出 `review.json`，由你人工核对并把 `human_reviewed` 改为 `true`、需要写入的条目 `confirmed` 改为 `true`（核对 `seat_id`、行动项 `due_date` 为合法 `YYYY-MM-DD`）。
  - 执行 `commit-aisi` 时必须显式加 `--confirm`，否则直接拒绝（`ERR_COMMIT_CONFIRM_REQUIRED`）。
  - **默认 `--aisi-db` 指向 AISI 默认生产库路径**：只想核对/演练时请用 `--aisi-db /tmp/副本.db` 指向临时副本。只有你自己显式对生产库运行带 `--confirm` 的 `commit-aisi` 才会写生产台账。
  - **只走 AISI 官方领域层**：动态加载 `aisi-board` 仓库的 `app.domain` 与 `app.repos`（用 `AISI_BOARD_REPO` 环境变量或 `--aisi-repo` 指定代码仓库位置；它**不依赖** `--aisi-db` 所在目录，数据库放临时目录也能正常加载官方领域代码），调用 `create_meeting / start_meeting / advance_round / close_meeting / add_speech / add_action / add_candidate` 与出勤登记（`repos.set_attendance`，与 AISI 网页表单同一层）；**绝不直接写 `minutes` 或 `conclusions` 表**。
  - **结论与纪要的边界**：确认的「结论候选」只进入 AISI 投票候选池（`domain.add_candidate`），正式结论仍需在 AISI 投票/裁定产生；正式纪要由 AISI 官方 `domain.generate_minutes` 从台账生成。
  - **事务、幂等与独立回读**：整单包在一个 `BEGIN IMMEDIATE ... commit()` 里，任一步被 AISI 领域规则拒绝（如筹备中禁发言、轮次超上限）整单 `rollback()` 零残留；同一会议对同一目标库提交相同内容按 `commit_hash` 幂等返回 `already_committed`（不重复写），内容变了而未开 `allow_supplement` 报 `ERR_COMMIT_CONFLICT`；提交后另开全新 `mode=ro` 只读连接用 `repos.get_*` 独立回读。加载 AISI `app` 模块后会在 `finally` 中恢复 `sys.modules` 快照，不污染宿主进程。
- **免改 JSON 的网页入口**：运行 `review-web` 打开本地浏览器审核确认台，可直接下拉选席位、勾选发言/行动/候选并点击提交（底层复用同一个 `commit_review_to_aisi`，双确认闸门不变）。
- **已实测生产零污染**：M0 全流程与 M1/M2 全部验收中，所有真实写入都只在生产库的临时副本上执行，生产 `aisi_board.db` 的 SHA-256 与 `data/` 目录文件列表前后完全不变，`aisi-board` 仓库 `git status` 干净。

## 3. 本机模型与运行环境（已实装就绪）

- **推理器**：直接调用 Voxt 自带的原生 MLX 服务二进制 `/Applications/Voxt.app/Contents/Resources/omni/bin/moss_transcribe_diarize_server`（不启停 Voxt 自身进程，不修改 Voxt 设置）。环境变量 `AISI_MOSS_SERVER_BIN` 可覆盖路径。
- **权重**：`OpenMOSS-Team/MOSS-Transcribe-Diarize` 原版权重，严格采用 Voxt `models.go` 钉死的 revision `704aa4a9c304e8520be88901e0d1960158ef5b15`，存放在 `~/.local/share/aisi-meetings/models/moss-native-pinned/`（`model-00000-of-00001.safetensors` 为 1,817,113,576 字节）。
  - **踩坑说明**：Voxt 内嵌模型目录里还有一条 `vanch007/mlx-MOSS-Transcribe-Diarize-8bit`，但它的 `apps` 标记是 `["audiosmith", "dicta"]`（别的应用目录）。实测这个 8bit 第三方量化权重在本二进制上会直接报转写失败；换成上述 Voxt `ASRMoss` Spec 指定的 `OpenMOSS-Team` 原版钉死 revision 权重后一次通过。**请勿换成 `vanch007` 8bit 目录**（`AISI_MOSS_MODEL_DIR` 请保持默认或指向同版原生权重目录）。
- **协议**：客户端向 `http://127.0.0.1:<随机空闲端口>/v1/audio/transcriptions` 发送 multipart（字段 `file` 为 16 kHz 单声道 PCM16 WAV，附 `model`、`stream=true`、`response_format=json`、`stop_at_end_of_text=true`、`stop_on_token_loop=true`、`include_generation_metadata=true`），按 SSE 逐行读取 `transcript.text.done` 事件里的结构化 `segments`（`start/end/speaker/text`）与 `generation_metadata`（`finish_reason`）。`max_new_tokens` 默认省略、使用服务端默认预算（已实测正常 `finish_reason="stop"`）；`prompt` 默认不传，使用服务端内置分离 prompt。
- **进程生命周期**：CLI 每次需要转写时自动拉起自己的本地 MOSS 服务，完成后自动关闭自己启动的进程（只关闭自己启动的 PID，绝不动 Voxt 或其它服务）。加 `--keep-server` 可保留服务供连续使用；也可用 `--moss-url http://127.0.0.1:<端口>` 复用已在运行的 MOSS 服务（传入外部 URL 时强制只允许 loopback 地址）。
- **音频要求**：客户端接收任意 ffmpeg 能解码的音视频（wav/m4a/mp3/caf/mp4/mov…），先用 ffmpeg 统一转为 **16 kHz 单声道 PCM16 WAV** 存进私有目录，并用 `wave` 模块校验采样率/声道/位深/帧数与 SHA-256。

## 4. 存储位置与权限

| 位置 | 内容 | 权限 |
|---|---|---|
| `~/.local/share/aisi-meetings/`（默认根目录） | 会议私有资产根目录（可用环境变量 `AISI_MEETINGS_HOME` 或全局参数 `--store-home` 改） | 目录 `0700` |
| `~/.local/share/aisi-meetings/meetings.db` | 独立 SQLite（表：`meetings`（含 `aisi_commit_json` 提交记录，旧库自动迁移补列）、`segments / speaker_map / items / events`） | 文件 `0600` |
| `~/.local/share/aisi-meetings/audio/<meeting_id>.wav` | 归一化后的会议原音频（Retry 的依据，永不因失败删除） | 私有目录内 |
| `~/.local/share/aisi-meetings/recordings/`（或 `--out-dir`） | `record` 命令录制的 WAV 原文件 | `0600` |
| `~/.local/share/aisi-meetings/models/` | 本地模型权重目录 | `0700` |

## 5. 命令怎么用最顺手（CLI 完整手册）

进入 `workbench-action/` 产品目录执行 `uv run workbench-meeting <子命令>`（或装好后的 `workbench-meeting`）：

### 5.1 体检与查看 AISI 席位编号

```bash
# 检查 MOSS 二进制与默认权重是否就位（只读）
uv run workbench-meeting status

# 只读列出 AISI 真实席位（查 seat_code 用，不会写库）
uv run workbench-meeting aisi-seats
uv run workbench-meeting aisi-seats --active-only   # 只看在席席位
```

本机实测读出的席位示例（共 10 个）：`H-CHAIR`（主席 · human）、`H-TRADE`（实战操盘手）、`H-COACH`（方法论教练）、`AI-RISK`（刹车 · 风控官 · ai）、`AI-RES`（知微 · 研究员）、`AI-JUD`（衡正 · 裁判）等。默认数据库路径取 `自动发现的 AISI 仓库目录/data/aisi_board.db`（或用环境变量 `AISI_BOARD_DB` / 参数 `--aisi-db` 指定）。

### 5.2 导入音频并自动转写、说话人分离、摘要

```bash
uv run workbench-meeting ingest /path/to/会议录音.m4a \
  --title "四季度渠道议题私董会" \
  --aisi-meeting-id 3        # 可选：关联 AISI 里已有的会议数字 ID（只存在我们自己的记录里，不写 AISI 表）
```

返回 JSON：`meeting_id`（形如 `mtg-xxxxxxxxxxxx`）、`status`（成功为 `"ready"`，失败为 `"failed"`）、`segment_count`（分段数）、`speakers`（识别出的标签如 `["S01","S02"]`）、`items`（带引用的候选条目）等。

### 5.3 说话人映射席位与人工纠正

先看这场会识别出了哪些说话人：

```bash
uv run workbench-meeting speakers --meeting mtg-xxxxxxxxxxxx
uv run workbench-meeting show --meeting mtg-xxxxxxxxxxxx
```

把 `S01` 绑定到 AISI 席位（比如主席 `H-CHAIR`）：

```bash
uv run workbench-meeting map-speaker --meeting mtg-xxxxxxxxxxxx --label S01 --seat-code H-CHAIR
# 绑定后自动显示为「主席席位（主席）」，展示与导出立即使用新名字
```

如果后来发现 `S01` 其实不是主席，直接再执行一次改成正确席位即可（**人工改派**）：

```bash
uv run workbench-meeting map-speaker --meeting mtg-xxxxxxxxxxxx --label S01 --seat-code H-TRADE
```

绑外部嘉宾或临时人员（不对应 AISI 已有席位）用自定义姓名：

```bash
uv run workbench-meeting map-speaker --meeting mtg-xxxxxxxxxxxx --label S02 --name "外部嘉宾林总"
```

注意：默认未绑定时显示「说话人 S01」，**系统绝不猜测真人姓名**；传不存在的 `--seat-code` 会报 `ERR_AISI_SEAT_NOT_FOUND` 且不写入。每次绑定和改派都会记入审计表 `events`。

### 5.4 生成/重生成摘要与候选行动项（引用强制校验）

```bash
# 默认：确定性规则摘要（离线、零 LLM 费用、不编人名/日期）
uv run workbench-meeting summarize --meeting mtg-xxxxxxxxxxxx

# 自选模型：任何 OpenAI 兼容 /chat/completions 接口（例如本地 Ollama）
# 若本机 Ollama 未在跑，先在另一个终端启动：
#   OLLAMA_MODELS="<你的模型目录>" OLLAMA_HOST="127.0.0.1:11434" ollama serve
uv run workbench-meeting summarize --meeting mtg-xxxxxxxxxxxx \
  --llm-url http://127.0.0.1:11434/v1 --llm-model qwen3:8b --llm-timeout 600

# 若指定非本机（非 loopback）外部模型，会显著提示且账本记录 cloud_llm_used=true：
uv run workbench-meeting summarize --meeting mtg-xxxxxxxxxxxx \
  --llm-url https://your-llm-endpoint/v1 --llm-model your-model --llm-api-key-env MY_LLM_API_KEY
```

引用纪律（两种模式一致）：
- 每条候选 `items` 必须带 `segment_indices`（整数分段编号列表）；无效分段号会被剔除并计入 `rejected_citations`，剔除后没有任何有效引用的条目会被整条丢弃。
- 行动项只保留原文的期限说法 `due_hint`（如「下周三」「月底前」），**绝不自动编造 `YYYY-MM-DD` 截止日**；归档包里会标 `needs_due_date: true` 提醒你录入 AISI 前填具体日期。
- 默认确定性模式只写本地；外部 LLM 模式下 `cloud_llm_used=true` 会写进 `meetings` 表并在 stderr 打印「转写内容已发送至外部服务」提示（`api_key` 只从环境变量读取，不写入账本）。
- 模型返回若带 `<think>...</think>` 思考块会先自动剥离再提取 JSON（支持 ```json 围栏与首尾大括号），避免思考过程里的花括号干扰解析；`--llm-timeout` 默认 `600` 秒（适应带思考过程模型首次加载）。每次 `summarize` 会把该场会议的 `summary` 与候选 `items` 更新为本次生成结果（如需回到离线候选可不带 `--llm-url` 再跑一次）。

### 5.5 失败保留录音与 Retry、历史搜索

### 5.5 失败保留录音与 Retry、历史搜索

```bash
# 某场转写失败（status=failed）后，修好服务/模型直接对原录音重试：
uv run workbench-meeting retry --meeting mtg-xxxxxxxxxxxx

# 历史列表与全文搜索（搜标题、摘要、转写正文），按状态过滤
uv run workbench-meeting list
uv run workbench-meeting list --query "渠道成本"
uv run workbench-meeting list --status failed
```

失败时记录 `last_error` 错误码、`status="failed"`，原 WAV 完整保留在私有目录；`retry` 在原音频上重跑（不会重复转码覆盖原始资产），成功后 `status="ready"`、`retry_count` 加 1、`last_error` 清空；`events` 表完整保留 `transcribe_failed` 与 `transcribe_succeeded` 两条审计事件及当时的音频哈希。

### 5.6 导出（Markdown / JSONL / AISI 候选归档包）

```bash
uv run workbench-meeting export --meeting mtg-xxxxxxxxxxxx --out ./导出目录 --format all
```

产物（文件权限均 `0600`）：
- `<meeting_id>-minutes-candidate.md`：带摘要、说话人映射表、候选行动/结论/风险（标 `[#编号]` 引用）和逐段转写（`[mm:ss–mm:ss]` 时间戳 + 映射后说话人名）。
- `<meeting_id>-segments.jsonl`：每行一个分段 JSON（含 `speaker_label` 与映射后的 `speaker_name`）。
- AISI 候选归档包（默认写入 `<out>/` 根下或 `<store>/exports/<meeting_id>/`）：
  - `minutes-candidate.md`：标题为「AISI 会议语音候选输入」的水印稿，明确写着「非 AISI 正式纪要」。
  - `aisi-import-candidates.json`：`speaker_mappings`、`speech_candidates`（按 AISI 五种发言类型归类，全部 `confirmed=false`）、`action_candidates`（`status="pending"`、`priority="中"`、`confirmed=false`、带 `owner_seat_id`/`needs_owner`、`due_hint`/`needs_due_date`）、`conclusion_candidates`。
  - `manifest.json`：记录源音频 SHA-256、`audio_integrity_verified`（实测音频文件哈希与入库时一致）及上述导出文件的逐个 SHA-256。

### 5.7 现场录音 `record`（录完自动转写入库，或只存音频）

```bash
# 1. 列出当前终端可见的音视频输入设备（avfoundation）
uv run workbench-meeting record --device-list

# 2. 从设备录 N 秒（1–7200），录完自动入库 + MOSS 说话人分离 + 候选摘要
uv run workbench-meeting record --seconds 60 --device 0 --title "现场私董会"

# 3. 只录音不转写，或指定输出 WAV 路径
uv run workbench-meeting record --seconds 30 --device 0 --no-transcribe --out-wav ./现场片段.wav
```

参数与行为说明：
- `--device`：avfoundation 音频设备编号或名称（默认 `"0"`，本机枚举为 `BlackHole 2ch`；也可传 `"BlackHole 2ch"`，带不带前导冒号 `:` 均可）。
- `--out-dir` / `--out-wav`：默认写到 `~/.local/share/aisi-meetings/recordings/rec-<时间戳>.wav`，文件权限 `0600`；随后 `create_from_audio` 会复制一份到 `audio/<meeting_id>.wav` 入库（`source_kind="record"`），转写仍走 `--moss-url` / `--keep-server`（同 `ingest`）。
- 失败返回 `RecordError`（如 `ERR_RECORD_FAILED`、`ERR_RECORD_TIMEOUT`、`ERR_RECORD_PARAM_INVALID`），消息里带中文排查提示；临时中间文件自动清理。
- **权限与系统声音边界（重要）**：软件**绝不自动切换系统默认音频输出**。本机当前终端枚举出的音频设备只有 `0: BlackHole 2ch` 与 `1: iFlyrecAudioDevice`（内置麦克风与蓝牙耳机麦未出现在该终端的 avfoundation 列表中，属于 macOS TCC 麦克风权限归属问题）。录人声：请在「系统设置 → 隐私与安全性 → 麦克风」给你运行命令的终端/App 授权后重开终端，再 `--device-list` 看是否出现内置麦。录系统声音（线上会议对方发言）：需要你把系统输出切到 BlackHole（或用支持回环路由的软件把声音送进 BlackHole），否则 BlackHole 里只有底噪/静音。`-t` 指定的是目标录制秒数，设备启动预热约 0.2s，实际落盘帧时长略短属正常现象。

### 5.8 人工审核单 `review` 与确认式写入 `commit-aisi`

```bash
# 第 1 步：导出审核单（只读 AISI 席位表辅助核对 code，不改 AISI 库；输出文件 0600）
uv run workbench-meeting review --meeting mtg-xxxxxxxxxxxx --out ./review.json

# 第 2 步：用任意编辑器打开 ./review.json 人工核对并修改（见下方字段说明）
#   - human_reviewed 改为 true
#   - 需要写入的条目 confirmed 改为 true，确认 seat_id / owner_seat_id / due_date 正确

# 第 3 步：先在 AISI 数据库的临时副本上演练（强烈推荐）
cp /path/to/aisi-board/data/aisi_board.db /tmp/aisi_copy.db   # 把路径换成你的 AISI 库（status 可查默认路径）
uv run workbench-meeting commit-aisi --meeting mtg-xxxxxxxxxxxx \
  --review-file ./review.json --aisi-db /tmp/aisi_copy.db --confirm

# 确认无误后，如要写正式生产库，去掉 --aisi-db（默认即生产库）并保留 --confirm：
uv run workbench-meeting commit-aisi --meeting mtg-xxxxxxxxxxxx \
  --review-file ./review.json --confirm
```

`review.json` 关键字段：

| 字段 | 说明 |
|---|---|
| `human_reviewed` | 默认 `false`；必须为 `true` 且命令带 `--confirm` 才会写入 |
| `target` | `mode`：`new_meeting`（新建 AISI 会议，默认 `start_meeting=true`、`close_meeting=true`、`generate_minutes=true`）或 `existing_meeting`（带 `aisi_meeting_id`；若原会 `preparing` 且有已确认发言/允许 start 会自动 `start_meeting`，默认 `close_meeting=false` 不打断你正在进行中的会议，`generate_minutes=true`） |
| `speaker_mappings` | 每个说话人标签映射的 `seat_id` / `seat_code` 与 `confirmed`；`write_attendance=true` 时按已确认映射登记出勤 `present` |
| `speeches` | 按连续同一说话人最多 6 段合并的分组发言；核对 `seat_id`、`kind`（`观点/灵感闪念/风险拍砖/数据对账/总结`）、`content`、`round_no`（`null` 用当前开放轮，或填 1–7 整数由 `advance_round` 推进）与 `confirmed` |
| `actions` | 来自当前候选 `items` 中的 `action`：核对 `title`、`owner_seat_id`、`due_date`（`YYYY-MM-DD`，由 `due_hint` 预填候选值，**提交前强制校验日期格式与真实日历有效性**）、`priority`（`高/中/低`）与 `confirmed` |
| `candidates` | 来自候选 `items` 中的 `conclusion`：写入 AISI 投票候选池（`domain.add_candidate`），核对 `title`、`rationale`、`proposed_by` 与 `confirmed` |
| `allow_supplement` | 默认 `false`：同一会议已写入过该目标库后，若修改了审核单内容想再补录，需显式改为 `true`（请自行确认不会重复录入） |

所有候选条目必须保留有效的 `segment_indices`（指向本场转写分段编号），伪造分段号会报 `ERR_REVIEW_CITATION_INVALID`。常见错误码：`ERR_COMMIT_CONFIRM_REQUIRED`（漏加 `--confirm`）、`ERR_REVIEW_NOT_CONFIRMED`（`human_reviewed` 非 true）、`ERR_REVIEW_SPEAKER_UNMAPPED`（已确认发言没绑有效席位）、`ERR_REVIEW_DUE_DATE_INVALID`（截止日不是合法日期）、`ERR_COMMIT_CONFLICT`（同库不同内容且未开 `allow_supplement`）、`ERR_AISI_DOMAIN_REJECTED`（AISI 领域规则拒绝，**整单已回滚**）、`ERR_COMMIT_READBACK_FAILED`（已提交但独立回读不一致，请人工检查）。

### 5.9 浏览器审核确认台 `review-web`（推荐：不用手改 JSON，2026-12-23 新增）

不想手工编辑 `review.json` 时，直接用本地网页审核确认台：

```bash
# 1. 日常演练：指向 AISI 数据库的临时副本（强烈建议先这样试）
cp /path/to/aisi-board/data/aisi_board.db /tmp/aisi_copy.db
uv run workbench-meeting review-web --meeting mtg-xxxxxxxxxxxx --aisi-db /tmp/aisi_copy.db

# 2. 确认无误、要写入正式生产库时（页面顶部会有醒目的「默认生产库路径」橙色提醒）：
uv run workbench-meeting review-web --meeting mtg-xxxxxxxxxxxx
# 不带 --aisi-db 即使用默认 AISI 库；命令默认自动用系统默认浏览器打开页面（不修改任何浏览器设置）
```

常用参数：
- `--port`：本机回环端口，默认 `0`（随机挑空闲端口，避免端口冲突）；`--no-open`：只打印 URL 不自动开浏览器；`--timeout-s`：服务最长存活秒数（默认 `1800` 秒，到期自动关闭并退出命令，避免遗忘的后台服务常驻）。

页面上做什么：
1. 顶部红/橙框显示**当前目标 AISI 数据库完整路径**；若是默认生产库路径会有显著橙色提示。
2. 用**下拉框**直接按「编号 · 姓名（角色）」选说话人席位、发言责任席、提议席，不用背 `seat_id` 数字。
3. 逐段勾选要写入的发言（可改发言类型、轮次、直接在文本框里修改识别错字）；勾选行动项（日期选择器填 `YYYY-MM-DD`、责任席、优先级）与结论投票候选。所有条目显示原文引用分段号（如 `#3`），服务端强制使用原始分段的引用编号，浏览器伪造不了引用。
4. **必须同时勾选两道确认闸**：① `human_reviewed`（我已逐项核对）② `confirm_target_db`（我已确认目标数据库路径，**每次提交都要重新勾**，防止顺手连点误写）；再点「确认并写入 AISI（等同 --confirm）」。
   - 缺任何一个勾选都拒绝写入，返回可读错误码（如 `ERR_TARGET_DB_NOT_CONFIRMED` / `ERR_REVIEW_NOT_CONFIRMED`），目标库字节不变。
   - 如果 AISI 领域校验或中途事务失败：**整单回滚**，页面顶部红框显示错误码与原因，并且**下方表单保留你刚才改过的内容不丢失**。
5. 也可以先点「保存草稿到本地（不写 AISI）」，草稿存为私有目录下的 `review-<meeting_id>-draft.json`（`0600`），页面提供下载链接。
6. 提交成功后页面直接显示：AISI 会议数字 ID、写入的发言/行动项/投票候选数量、独立只读回读 `verified=True`，以及 **AISI 官方 `generate_minutes` 生成的正式纪要全文预览**。
7. 用完后点页面底部（或结果卡片里的）「关闭本地审核服务」→ 确认弹窗点确定 → 后端停服且**终端命令自动结束退出**；也可在终端按 `Ctrl+C`。

安全与边界：
- 服务**只绑定 `127.0.0.1`**，启动时生成随机 `session_token`（所有 GET/POST 都校验）；严格校验 `Host` 头防 DNS 重绑定；限制请求体最大 2MB；所有响应带 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`；HTML 纯内联无外部 CDN。
- 刷新 GET 页面会重新加载初始审核单（`confirmed` 默认全不勾、`human_reviewed` 默认 false）；只有提交失败的错误页会带回当次表单输入，方便改完再交。

### 5.10 语音直接驱动会议：工作流包 `meeting-v1`（M01–M05，2026-12-23 新增）

会议能力已注册为语音内核的第三个可插拔工作流包 `workflows/meeting/v1/manifest.json`（默认 catalog 自动同时加载 Hermass `H01–H10`、视频 `V01–V05`、会议 `M01–M05`，共 **19 个工作流**）。编号支持阿拉伯/中文口语读法（`M01`、`M零一`、`M二`、`m零四`）。Kimi Code 的 `voice-input` 技能与本地 `workbench-voice` 共用同一组 `prepare / approve / execute` 与 `plan.py` 多步计划内核。

| 编号 | 名称与风险 | 你可以怎么说（示例） | 核心输入参数 | 独立回读与硬边界 |
|---|---|---|---|---|
| `M01` | 搜索历史会议（**R1** 只读） | 「查一下渠道成本相关的会议」「有哪些会议」 | `query`、`status`、`limit`（默认 10） | 新开只读 sqlite 连接逐条核对标题/状态，并核对每条确为关键词真实命中；返回 `count` 与 `results` |
| `M02` | 导入会议录音并转写（**R2**） | 「导入会议录音，路径是…」「把桌面上的私董会录音.m4a 转写」 | `audio_path`、`title`、`meeting_id`（计划模式自动预生成 `mtg-…`） | 调本地 MOSS 转写入私有库；新开只读连接核对 `status=ready`、分段行数与磁盘 WAV SHA-256 一致；失败保留原 WAV 可用 `retry` |
| `M03` | 生成会议摘要（**R2**） | 「生成会议摘要」「给 mtg-… 提炼会议结论」 | `meeting_id`、`llm_url`、`llm_model` | 默认离线确定性引用摘要；**`llm_url` 强制 loopback**，非本机地址报 `ERR_MEETING_NON_LOOPBACK_LLM` 拒绝防止会议内容外发。只写私有库 `items`，不写 AISI。摘要正文存 0600 私有文件（`detail.summary_file`），`detail` 与账本只记 `summary_text_sha256` 哈希不落正文 |
| `M04` | 打开会议审核确认网页（**R2**） | 「打开会议审核确认网页」 | `meeting_id`、`aisi_db`、`open_browser`（默认 true）、`timeout_s`（默认 1800） | 用 `subprocess.Popen`（`start_new_session=True`）拉起独立 `review-web` 子进程并自动用默认浏览器打开；新开 HTTP GET 回读页面 200 且含审核表单；同一会议已有存活审核服务则复用同 PID |

| `M05` | 生成会议口播稿（**R2**，纯函数离线） | 「生成会议口播稿」「把会议结论提炼成口播稿，控制在 150 字」 | `meeting_id`、`max_chars`（默认 260） | 纯函数四段式（开场点题→结论→风险→行动期限），过滤「不急着拍板」与纯问候自报家门，不用 LLM；正文写 0600 私有文件（`detail.script_file`），磁盘重读 SHA-256 独立回读，账本只记哈希 |

> **做短视频口播优先用 `M05` 而不是 `M03` 摘要**：`M03` 是「发言概览：共 N 段、约 X 字」的统计报表口径，适合留档核对；`M05` 是通顺口语短稿，直接拿来配音就是正常的人话节奏。

多步链式用法（推荐，一张总卡确认一次）：

> 语音说：「导入会议录音（路径…）；然后生成会议摘要；最后打开会议审核确认网页」——或在终端执行：
> `uv run workbench-voice run-plan "导入会议录音，路径是…；然后生成会议摘要；最后打开会议审核确认网页"`

- 计划准备阶段：M02 会先预生成唯一 `meeting_id`（如 `mtg-xxxxxxxxxxxx`）写进自己的 `input`；后续 M03、M04 若没显式说别的 `mtg-…` 就自动继承该 `meeting_id`（`bindings` 显示「会议继承自第 1 步」），全部在**确认前**冻结进各自 `input_hash`。
- `run-plan` 或 `daemon` 本地一次确认后按顺序跑完：转写 → 摘要 → **你的默认浏览器自动弹出这张会议的审核页**，你核对后勾选双闸提交才会写 AISI。
- **token 隐私隔离**：带 `token=` 的完整审核 URL 只写入私有 `0600` 会话记录文件（返回在 `detail.review_url_file`），`detail` 与证据账本 `evidence.jsonl` **只记录不含 token 的 `review_base_url`**；启动失败异常消息也会用正则把 `token=` 替换为 `[REDACTED]`。
- **诚实隐私口径**：`M01` 为了让你直接在对话里看到搜索结果，`detail.results` 包含命中的会议标题与状态，而 `service` 会把 `detail` 记入本地 `0600` 证据账本 `evidence.jsonl`（原始语音草稿本身只记 `voice_text_sha256` 不落原文）。会议标题与台账都属于本地私有数据，不会外发。
- **程序参数精调**：多步计划 `prepare_plan` 支持 `step_param_overrides=[{...}, {}, ...]`（长度须等于步数），显式传入的覆盖值优先于继承绑定，并从 `bindings` 移除被覆盖项避免误标「继承」。

**本机真实端到端验收（2026-12-23）**：
- 用 36.16s 合成双音色私董会样本，以真实 MOSS 模型跑 `M02 → M03 → M04` 计划（M04 目标库指向生产库的临时副本）：整链 **3.789s** 完成，三步独立回读全 `verified=true`，M02 分出 `S01/S02` 共 5 段，M03 生成引用候选，M04 `browser_open_ok=true` 自动在默认浏览器打开审核页（服务 30 分钟超时自退，或页面按钮即关），证据账本确认不含 token 与 `token=` 字样。
- 同库 `M01` 语音「查一下渠道成本相关的会议」解析出关键词「渠道成本」，**4ms** 命中 1 条且独立回读 `verified=true`。
- 全流程后生产 `aisi_board.db` SHA-256 未变、`aisi-board` 仓库 `git status` 干净；MOSS 临时服务随 M02 结束自动关闭无残留。

## 6. 私董会四步使用流程（推荐照着走一遍）

```bash
# 第 1 步：查 AISI 席位编号（只读）
uv run workbench-meeting aisi-seats --active-only

# 第 2 步：把会议录音导进来（拿到 meeting_id 和 S01/S02 标签）
uv run workbench-meeting ingest ~/Downloads/今晚私董会.m4a --title "周一私董会"

# 第 3 步：用 show 对照原话，把 S01/S02 分别绑到真实席位或人名（可反复改）
uv run workbench-meeting show --meeting mtg-xxxxxxxxxxxx
uv run workbench-meeting map-speaker --meeting mtg-xxxxxxxxxxxx --label S01 --seat-code H-CHAIR
uv run workbench-meeting map-speaker --meeting mtg-xxxxxxxxxxxx --label S02 --seat-code AI-RISK

# 第 4 步：导出候选包（在 ./会议导出/ 里看 minutes-candidate.md 核对引用，确认后再去 AISI 录入）
uv run workbench-meeting export --meeting mtg-xxxxxxxxxxxx --out ./会议导出
```

在 AISI 正式系统里录入时有两种方式任选：
- **手工方式**：到 AISI 会议页面按正常流程录入发言与行动项、投票出结论，由 AISI 生成正式纪要。
- **网页点选确认方式（最省事，推荐）**：按 5.9 节 `review-web` 在浏览器里下拉选席位、勾选确认后直接提交（底层同 5.8 写入桥，免改 JSON）。
- **命令行 JSON 方式**：按 5.8 节 `review` → 手工编辑确认 `review.json` → `commit-aisi --confirm`（建议先对 `--aisi-db` 临时副本跑一遍）。它会走 AISI 官方状态机把确认的发言、行动项与投票候选入账并生成 AISI 官方纪要；**投票出正式结论这一步仍然留给你在 AISI 里完成**。

## 7. 隐私与安全说明

- **默认全本地**：MOSS 转写和默认确定性摘要完全不联网；音频只存在你本机私有目录。
- **唯一可能外发的路径**：你显式在 `summarize` 里传了非 loopback 的 `--llm-url`（外部 LLM）。此时转写文本会发给该服务——程序会提前在 stderr 提示，结果中 `cloud_llm_used=true` 并落盘，导出候选稿里也会标明。内网/本机 `127.0.0.1` 服务算本地处理。
- **MOSS 服务只绑本机回环**：启动参数固定 `--host 127.0.0.1` 和系统分配的空闲端口；`--moss-url` 也强制要求 loopback 主机名。
- **权限与路径安全**：目录 `0700`、文件 `0600`；`meeting_id` 由服务端生成（`mtg-` + 随机十六进制）并做严格字符校验，无路径穿越；第三方 URL 中的凭据或密钥不写入日志。

## 8. 本机真实验收记录（2026-12-22）

### 8.1 说话人分离与转写精度（有已知 ground-truth 的定量测试）

- 测试语料：用本机 Phosphene Qwen3-TTS 两个不同音色（`serena` 女声、`uncle_fu` 男声）合成 4 轮私董会对话，每段间隔 0.8 秒静音拼接，总长 **36.16 秒**。已知角色顺序：女声 → 男声 → 女声 → 男声。内容含明确的开场议题、风险拍砖、结论共识、行动期限句。样本文件保存在交付目录 `双音色私董会测试样本.wav`（仅合成语音，不含任何真实个人隐私）。

| 指标 | 实测值 | 说明 |
|---|---|---|
| 模型直接转写+分离耗时 | **2.009 秒**（36.16 秒音频） | `finish_reason="stop"`，未触发 token 上限 |
| 字符错误率 CER | **0.0** | 去标点/空白后按字符 Levenshtein 编辑距离 ÷ 参考字数；输出文字逐字全对 |
| 说话人归属准确率（最佳标签映射字符加权） | **100%（1.0）** | 女声全部归 `S01`，男声全部归 `S02`，无串人 |
| 分段时间戳 | 5 段：`0.11–2.42`、`3.08–9.62`、`10.55–20.58`、`21.43–27.02`、`27.94–36.08` | 与 4 段真实发声时间窗（0–9.68、10.48–20.56、21.36–27.04、27.84–36.16）一一对应 |
| CLI `ingest` 端到端（含拉起模型服务、转写、入库、摘要、关服务） | **1.85 秒**（系统缓存热身后实测） | 无需 Kimi Code，一条命令完成 |

### 8.2 AISI 真实集成与安全核验

| 验证项 | 真实结果 |
|---|---|
| 只读席位读取 | 从真实 `aisi_board.db` 读出 10 个席位；`H-CHAIR`（主席）与 `AI-RISK`（刹车 · 风控官） |
| 绑定与人工改派 | `S01` 先误绑到 `AI-RES`（知微 · 研究员），再用 `map-speaker` 改派到 `H-CHAIR`（显示立即变为 「席位姓名（主席）」）；`S02` 绑 `AI-RISK`（显示 `刹车（风控官）`）；`--name` 自定义姓名路径也实测通过 |
| 全文搜索 | `--query 渠道成本` 命中该会议（经分段正文 LIKE 检索）；无关关键词返回空列表 `[]` |
| 失败保留录音与 Retry | 用已关闭的回环端口 `127.0.0.1:1` 制造真实连接失败：`status="failed"`、错误码落库、原 WAV 保留；随后真实 CLI `workbench-meeting retry`（自动拉起 MOSS，**1.69 秒**）恢复 `status="ready"`、`retry_count=1`、原音频 SHA-256 前后一致；`events` 同时保留 `transcribe_failed` 与 `transcribe_succeeded` |
| 导出候选包完整性 | `manifest.json` 中 `audio_integrity_verified=true`，列出文件的逐个 SHA-256 全部复核一致；发言分类经过两轮规则修正（避免「先看数据」被误判为数据对账、「不急着拍板」被误判为总结）并实测通过 |
| AISI 生产库与代码零改动 | 全流程前后 `aisi_board.db` SHA-256 完全相等，`data/` 目录文件列表完全相等（无新增 `-wal`/`-shm`），`aisi-board` 仓库 `git status --short` 为空 |
| LLM 摘要接口测试（Mock + 真实本地模型双重验证） | MockTransport 单测覆盖 JSON 解析、混合引用 `[3, 77]` 剔除 `77`、`rejected_citations` 计数、`cloud_llm_used` 与 `<think>` 剥离；**2026-12-22 真实 loopback Ollama `qwen3:8b` 实测出稿**：对会议 `mtg-b2184ee66554` 执行 `summarize --llm-url http://127.0.0.1:11434/v1 --llm-model qwen3:8b --llm-timeout 600`，返回码 0、总耗时 **25.104s**（含 CLI 启动），`cloud_llm_used=false`、`rejected_citations=0`；摘要原文：「会议围绕线上课程渠道扩张展开，主席提出先数据分析再决策，风控官警示渠道成本翻倍风险，最终共识采用小步测试策略，风控官负责跟进数据测算并设定下周三前完成」，提取 topic / risk / conclusion / action 共 4 条候选，引用分段 `[1][2][3][4]` 全部真实有效，行动项 `due_hint="下周三前"`。验收完已执行 `ollama stop qwen3:8b` 并关闭本次临时拉起的 `ollama serve`（11434 端口已确认关闭，未占用常驻内存）。云端 LLM 仍未实际外发任何会议文本 |
| 单元与回归测试 | 2026-12-23 全量 `uv run pytest -q`：**401 passed, 1 skipped in 78.18s (0:01:18)**（含并行工作新增的 13 条决策投影测试与本轮多步计划/审核网页新增测试）；`package_core` 隔离清单未新增任何文件（仍为原有 5 份旧文档） |

### 8.3 AISI 确认式写入桥与现场录音 `record` 实测（M1）

**确认式写入桥（只在生产库临时副本写入，生产库零改动）**：用上述 `qwen3:8b` 真实摘要产生的候选，对 `mtg-b2184ee66554` 跑真实 CLI 闭环 `review` →（自检脚本代填人工确认字段写入 `review.json`，真实使用由你手工编辑）→ `commit-aisi`：

| 验证项 | 真实结果 |
|---|---|
| 缺 `--confirm` 闸门 | CLI 返回码 `1`、`code="ERR_COMMIT_CONFIRM_REQUIRED"`，目标副本数据库文件 SHA-256 完全未变 |
| 首次确认写入（`--confirm`） | `status="completed"`，在临时副本新建 AISI 会议 `aisi_meeting_id=10`，经官方 `domain` 写入 **4 段发言**（S01→`H-CHAIR`/seat 7、S02→`AI-RISK`/seat 3）、**1 条行动项**（`status=pending`、责任席与 `due_date` 有效）、**1 条投票候选**；会议按官方状态机推进为 `closed` |
| 不伪造结论与官方纪要 | 独立只读核对 `repos.get_conclusion(conn, 10)` 为 **`None`**（结论进投票池、未伪造投票结果）；`minutes` 行存在且来自 `domain.generate_minutes`（含「自动生成」与行动项标题），预览见交付目录 `AISI官方生成纪要预览.md` |
| 提交后独立回读 | `readback.verified=true`、`independent=true`（全新 `mode=ro` 连接 + AISI `repos` 核对 4 发言 / 1 行动 / 1 候选 / 纪要全部通过） |
| 幂等重放 | 原封不动再跑一次同一命令：返回 `status="already_committed"`、`duplicate=true`、回读仍 `verified=true`，前后整库逻辑导出（`iterdump`）SHA-256 **完全相等**（零重复写入） |
| 中途失败整单回滚（单测在真实 AISI schema 库验证） | 两条确认发言中第二条 `round_no=99` 触发轮次/轮次范围拒绝：返回错误，整库 `iterdump` 逻辑哈希与事务前完全一致，被自动 `start_meeting` 的既有会议也回滚回 `preparing`、`rounds/speeches` 为空 |
| 生产库与仓库零改动复核 | 生产 `aisi_board.db` 前后 SHA-256 相等、`data/` 文件列表不变、`git -C aisi-board status --short` 为空 |

**`record` 现场录音实测**（详见交付目录 `录音record实测.json`）：

- `record --device-list` 实测返回音频 `[0] BlackHole 2ch`、`[1] iFlyrecAudioDevice`。
- 纯采集 `--seconds 2 --device 0 --no-transcribe`：返回码 0，耗时 2.78s（含 2s 录音），产出 16kHz 单声道 PCM16 WAV（实测有效帧时长 `1.8027s`，设备启动预热所致）、权限 `0600`、中间临时文件全部清理。
- 全链路 `--seconds 3 --device 0 --title "BlackHole采集链路自检"`（录完自动入库 + 自启自停 MOSS 转写）：全程 **5.158s**，`status="completed"`、`meeting_status="ready"`、`meeting_id="mtg-a6689010cded"`、`source_kind="record"`。
- **诚实提醒（底噪误转实证）**：本次测试未改动系统默认音频输出，BlackHole 内无真实语音流，MOSS 把录到的底噪转成了 1 段 `"I"`（`speaker="S01"`）。这恰好说明两点：① 录系统声音前必须确保声音已路由进 BlackHole；② 底噪也可能产生无意义转写词，因此 `review` 人工审核与 `confirmed` 勾选是硬闸门，不可跳过。麦克风人声直录当前受终端麦克风 TCC 权限限制未在本终端验证（需在系统设置给运行终端授权麦克风）。

## 9. 对照路线图 3.5：已完成 / 部分完成 / 缓做（不夸大）

| 路线图要求 | 本轮状态 | 说明与重启信号 |
|---|---|---|
| 会议录音：麦克风、系统音频、可同时录制 | **部分完成** | 已实现 `record`（ffmpeg avfoundation 单设备录音 → 16k WAV → 自动入库转写）并实测全链路通过；任意音视频文件导入仍支持。**原生麦克风+系统声同时混录的双轨录音器未做**；当前终端 avfoundation 只枚举出 BlackHole/iFlyrec 虚拟设备，麦克风直录需终端获麦克风权限。重启信号：用户明确需要「不依赖会议软件导出、同时录我方与对方声音」→ 单独做独立签名 Swift 双轨采集工具（不动 Workbench Voice App）。 |
| 实时字幕与边说边识别、停止后快速出完整转写 | **部分完成（会后快速出稿达成，实时字幕缓做）** | MOSS-Transcribe-Diarize 本身是**会后整段**说话人分离模型；本机实测 36 秒音频会后 **2 秒**出完整带说话人转写，`record` 录完自动转写也已跑通。实时流式字幕 UI 本轮未做。重启信号：实际会议试用证明「会后 2 秒」仍不满足需求，届时用 Qwen3-ASR 流式做实时预览、会后 MOSS 校准说话人。 |
| 说话人分离与角色映射（成员/董事/AI 席位/嘉宾），支持人工纠正 | **已完成并实测** | `S01/S02` 标签稳定分离；`map-speaker` 支持 `--seat-code`（绑定真实 AISI 席位）与 `--name`（嘉宾自定义名），支持改派纠正与审计记录；`review` 单也支持在 `speaker_mappings` 中逐项确认席位。 |
| 会议纪要/摘要/待办与关键结论，用户选择的模型并保留引用片段 | **已完成核心闭环并完成真实本地 LLM 验收** | 默认本地确定性引用抽取；自选模型已用真实本机 Ollama `qwen3:8b` 实测出稿（25.104s、引用驳回 0、`cloud_llm_used=false`），并自动剥离 `<think>` 块；外部云模型仍会显式标 `cloud_llm_used` 并 stderr 告警（未实测外发）。默认产出候选，确认后正式纪要由 AISI `domain.generate_minutes` 生成。 |
| 失败保留录音与 Retry；历史搜索、导出 Markdown/JSONL | **已完成并实测** | 真实断连失败 → 音频保留与哈希不变 → CLI `retry` 恢复；全文搜索与三类导出全部实测通过。 |
| 与 AISI 私董会平台打通：资产归档、权限隔离、证据边界与人工确认 | **已完成「只读候选包 + 人工审核单确认式写入桥」闭环** | 默认只读与 `confirmed=false` 候选导出不变；新增 `review` + `commit-aisi --confirm` 走 AISI 官方 `domain` 状态机与函数写入发言/行动项/投票候选并生成官方纪要（不直写 `minutes`/`conclusions`），具备双确认闸门、原子回滚、`commit_hash` 幂等、独立只读回读。已在生产库隔离副本验收，生产库零写入。软著 V1.0 代码快照未改动（新能力位于 `workbench-action` 外层模块，通过调用 AISI 公开领域函数集成）。 |
| 隐私：本地模型优先，云端逐项可见；原始录音与摘要默认本机保存不外发 | **已完成并实测** | 默认纯本地；云端 LLM 显式标记与告警；目录 `0700` 文件 `0600`；音频完整性 SHA-256 核对。 |
| 调研 Voxt 的 MOSS-Transcribe-Diarize、流式与 Retry、摘要交互，评估自建/集成路线 | **已完成** | 结论：集成 Voxt 自带原生推理二进制（只读调用、独立端口与进程管理）+ 官方钉死 `OpenMOSS-Team` 权重，不自研模型、不走 Voxt GUI 抓稿；详细踩坑（第三方 8bit 权重不适用）已写入本文第 3 节。 |

### 8.4 `review-web` 真实浏览器端到端验收（2026-12-23）

使用真实 CLI 启动服务：`workbench-meeting review-web --meeting mtg-b2184ee66554 --aisi-db /tmp/aisi-review-web-e2e-20261223/aisi_copy.db --no-open --timeout-s 600`（目标为生产库临时副本），在 Kimi 内置浏览器里实际打开与操作：

| 验证项 | 真实浏览器结果 |
|---|---|
| 页面与下拉框加载 | 标题 `AISI 会议审核确认台`；说话人映射下拉框自动带出已绑席位（`H-CHAIR`、`AI-RISK`）；行动项截止日已由 LLM `due_hint="下周三前"` 预填为 `2026-12-30`；默认写入项全部未勾选 |
| 不勾选任何确认框直接点「确认并写入 AISI」 | 页面红框返回 `错误码：ERR_TARGET_DB_NOT_CONFIRMED`，副本库与生产库 SHA-256 均未变化（均保持基线 `4f865a9d…`） |
| 浏览器实际勾选两道闸 + 4 段发言 + 行动项 + 候选，修改新会议标题 | 标题改为「渠道扩张私董会·浏览器审核实测」，点提交后页面显示「写入完成：首次写入完成」，AISI 会议数字 ID `10`（隔离副本内），写入 **4 发言 / 1 行动 / 1 投票候选**，`verified: True` |
| 官方纪要 | 页面直接展示 `# 会议纪要 · BD-20261222-01 渠道扩张私董会·浏览器审核实测`（含出席 2 席、分轮发言、行动项责任席刹车与期限 2026-12-30、页脚「于 2026-12-23 06:07 自动生成」）；`conclusions` 表仍为 0 行 |
| 浏览器点击「关闭本地审核服务」+ 确认弹窗 | 页面跳转「已关闭」，后端打印 `{"status": "stopped", ...}`，uv 包装进程与 Python 服务子进程均自行退出（后台任务退出码 0） |
| 生产库与仓库零改动复核 | 生产 `aisi_board.db` SHA-256 仍为 `4f865a9d1ac11d16…`（未变），`aisi-board` 仓库 `git status --short` 为空 |

截图证据与原始纪要见交付目录 `outputs/2026-12-23-Skydive升华-M2/`。

