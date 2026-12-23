# SPEC · VAD 自动停顿断句与安全场景 Modes（2026-12-24）

> 触发来源：用户把上一轮 CYAD 缓做的「VAD 自动停顿断句」与不直接照搬的「LLM 按场景改写全文」明确「设为新目标继续」，授权重编伴侣一次并推进安全版本落地。

## 1. 目标与边界

1. **VAD 自动停顿断句（免按 F8 收尾）**：用户按一次 `F8` 开始说话后，说完停顿达到阈值（默认 `1.2s`）自动完成本轮，走原有 `stopRecording → 转写 → 日常听写粘贴 / 指挥命令发桥` 管线；`F8` 手动提前停止保留可用。
2. **安全场景 Modes**：内置 `raw` / `dictation` / `message` / `code` / `email` / `prompt` 场景规则，支持按前台 App `bundle_id` 自动路由与可选本地 LLM 润色；润色默认关闭、仅限本机 loopback、带确定性防漂移硬闸，失败/超时/篡改立即回退纯规则版。
3. **永不改变的红线**：
   - 不自动按回车提交（No auto-submit）；听写模式才自动粘贴到光标，指挥命令只发本地 Unix socket。
   - 语音只是不可信草稿；指挥链路仍必须 `prepare → 用户确认 → R2 精确 WorkflowGrant → execute → 独立回读`；**R2 确认与授权永不跳过，R3/R4 永不自动执行**。
   - 不把原始语音写入证据账本；`--vad-e2e-wav` 测试入口绝不读写用户剪贴板。
   - 不引入云端 LLM 全文改写外发；可选 LLM 仅允许 `127.0.0.1` / `localhost` / `::1`。

## 2. VAD 状态机设计（Swift `VoiceVADConfig` / `VoiceActivityDetector`）

### 2.1 参数与默认值（`clamped()` 范围）

| 参数 | 默认值 | 可调范围 | 环境变量覆盖 | JSON override 键（`--vad-simulate`） |
|---|---|---|---|---|
| `silenceS` | 1.2s | 0.5–5.0 | `WORKBENCH_VOICE_VAD_SILENCE_S` | `silenceS` |
| `leadingSilenceS` | 20.0s | 2.0–60.0 | `WORKBENCH_VOICE_VAD_LEADING_SILENCE_S` | `leadingSilenceS` |
| `maxDurationS` | 120.0s | 2.0–600.0 | `WORKBENCH_VOICE_VAD_MAX_DURATION_S` | `maxDurationS` |
| `minSpeechS` | 0.25s | 0.05–2.0 | `WORKBENCH_VOICE_VAD_MIN_SPEECH_S` | `minSpeechS` |
| `thresholdDb` | -45.0 dBFS | -80.0 至 -15.0 | `WORKBENCH_VOICE_VAD_THRESHOLD_DB` | `thresholdDb` |

总开关：
- 默认开启；环境变量 `WORKBENCH_VOICE_VAD=0/off/false` 强制关闭；
- 菜单栏「自动停顿收尾（VAD，免按 F8）」可切换并持久化到 `UserDefaults` 键 `workbenchVoiceVADEnabled`（环境变量优先于持久化值）；仅非录音状态可切换。

### 2.2 能量与底噪算法

- `pcmRMSDb(buffer)` 支持 float32 与 int16、交错与非交错、多声道 PCM，计算全样本均方根并转 dBFS（下限钳制 `-120 dBFS` 防 log(0)）。
- 底噪估计采用**慢升快降包络**（初值 `-60 dBFS`）：低于当前底噪的帧快速跟随（`0.8/0.2` 指数滑动），高于底噪的帧每秒最多抬升 `1.5 dB`。这样 0.6 秒说话声几乎不抬高底噪，而持续环境底噪能被缓慢跟踪。
- 有效语音门限：`activeThreshold = max(thresholdDb, noiseFloorDb + 10.0 dB)`（至少高于底噪 10 dB 且不低于 `-45 dBFS`）。

### 2.3 状态转移规则

1. **前导阶段（`speechDetected == false`）**：
   - 有效语音帧累计 `candidateAccumS`；相邻有声帧间隔 `≤0.15s` 允许连续累计（防爆破音微停顿拆碎字句），间隔 `>0.15s` 清零重新累计。
   - 累计 `≥ minSpeechS`（默认 0.25s）→ 进入语音态并返回 `speechStarted`（菜单栏变为「说话中… 停顿自动收尾」）。极短咳嗽/碰桌声（<0.25s）不会进入语音态。
   - `t >= leadingSilenceS`（默认 20s）仍未检测到语音 → `finished=true`，返回 `leadingTimeout`：外层**取消本轮**（不转写、不粘贴、不发桥），菜单提示「未检测到语音·已自动取消（输入：<当前设备名>）」。这条专门防止当前默认输入是 BlackHole 虚拟声卡无声时用户误以为在录麦克风。
2. **语音阶段（`speechDetected == true`）**：
   - 每次有效语音帧刷新 `lastSpeechVoiceT`；说话中短暂换气（如 0.4s）只要 `< silenceS`（默认 1.2s）绝不触发停机。
   - `t - lastSpeechVoiceT >= silenceS` → `finished=true`，返回 `autoStop(reason="silence_timeout")`，触发原有 `stopRecording()`。
   - `t >= maxDurationS`（默认 120s）→ 返回 `autoStop(reason="max_duration")`（防忘记停止）。
3. **幂等与线程安全**：`finished` 与外层 `vadFinished` 双闸保证一次录音只发一次停机事件；tap 回调内同步计算 RMS 与状态机（`NSLock` 保护 `vadDetector`），只把值类型 `VADAction` 派发到主线程，不跨线程捕获音频 buffer 指针。Hex 后端与 Apple Speech 后端两路 tap 都接入同一 `feedVAD`。

### 2.4 Esc 录音期取消（对齐 Skydive Esc 习惯）

- 仅在录音期间通过 Carbon `RegisterEventHotKey(kVK_Escape, 0, id=2, ...)` 临时注册 Esc；`stopRecording` / `cancelRecording` / `cancelRecognitionResources` / `applicationWillTerminate` 一律调用 `unregisterEscHotKey()` 注销，平时**绝不抢占用户正常 Esc**。
- 与 F8 共用一个 Carbon handler：通过 `GetEventParameter(event, kEventParamDirectObject, typeEventHotKeyID, ...)` 读取 `EventHotKeyID.id`：`id == 2` 调 `cancelRecordingFromEscape()`（取消本轮，不转写、不粘贴、不发桥，状态提示「已取消 (Esc，未转写未发送)」），其余调 `toggleRecording()`。
- Esc 取消独立于 VAD 开关：即使关掉 VAD 自动收尾，录音中按 Esc 仍然可取消本轮。

## 3. 输入设备可见性与权限/签名稳定性

### 3.1 菜单栏新增项

- 「自动停顿收尾（VAD，免按 F8）」（勾选项，持久化）
- 「当前输入：<设备名>」（实时只读显示 CoreAudio 默认输入设备名）
- 「打开声音输入设置…」（一键打开系统声音输入面板）

### 3.2 本地稳定自签名证书（一次授权、长期重编不再丢权限）

- `scripts/build-voice-companion.sh`：
  - 未设 `WORKBENCH_VOICE_SIGN_IDENTITY`：保持 Ad Hoc（`codesign --force --sign - --timestamp=none`）。
  - 设为含 `"Developer ID"` 的正式分发身份：`--options runtime --timestamp`（随后可用 `xcrun notarytool submit` 公证）。
  - 设为其它本地稳定自签名证书（本机实测使用钥匙串已有的 `SnapFlow Local CodeSign`）：`codesign --force --timestamp=none --sign <identity>`，不联网请求 Apple 时间戳服务，避免离线/超时构建失败。
- 实测 DR 由 Ad Hoc 的一次性 `cdhash H"..."` 变为稳定绑定证书根：
  `identifier "pro.workbench.voice.companion" and certificate root = H"f06e18d882b772f9938a3eae4d48295344d0f838"`。
- 本机 2026-12-24 实测从 Ad Hoc 切到该稳定证书后：`accessibility_trusted = true`、`microphone_status = "authorized"`，**本次连人工重授权都未触发**；以后继续用该证书重编，DR 不变，权限持续稳定。

### 3.3 权限自检与恢复工具

- `WorkbenchVoice --check-permissions`（非 GUI，立即退出，不弹任何授权框）输出 JSON：`accessibility_trusted`、`microphone_status`、`speech_status`、`default_input_device_name`、`default_input_device_uid`、`input_is_virtual`。
- `WorkbenchVoice --request-permissions [--accessibility]`：以 App 自身身份触发系统麦克风/语音识别/辅助功能授权请求，主 RunLoop 正常运转等待回调（最长 60s），输出最终 JSON 后退出。
- `scripts/restore-voice-permissions.sh`：用于未来未用稳定证书（如误用 Ad Hoc）重编导致辅助功能失效时恢复：
  - 若已信任则直接输出 JSON 退出 0；
  - 否则优雅停伴侣 → `tccutil reset Accessibility pro.workbench.voice.companion` 清理旧 cdhash 失效记录（不直接改 TCC 数据库）→ 打开系统设置辅助功能面板 → `--request-permissions` 弹系统授权请求 → 重启伴侣 → 可选 `--wait <秒>` 轮询等待用户勾选；未勾选则明确打印 `action_required` 并退出码 3（绝不伪造权限通过）。

## 4. 安全场景 Modes（`src/workbench_action/voice/modes.py`）

### 4.1 内置场景规则（纯本地、零网络、不擅自丢弃正文）

| Mode | 规则摘要 |
|---|---|
| `raw` | 仅去除首尾空白，不做撤销/改口/标点/大小写处理 |
| `dictation` | 复用改口/口头禅清理 + 口语标点（`逗号/句号/问号/换行/新段落` 等）+ 日期 ISO 规范化 + 基础科技词与热词大小写；文案场景下「重来」不吞正文（记 `self_discard_ignored_for_copy`） |
| `message` | `dictation` 基础上：去句首无逗号 `嗯/呃/额`、去句首后接人称/时间的填充「那个/这个」（保留「那个文件」指代）、压缩多余空格、单行短消息去末尾句号（问号/感叹号/多行保留） |
| `code` | 先做词组格式转换（`snake case user name`→`user_name`、`camel case user name`→`userName`、`kebab case`→`my-file-name`、「`user 下划线 name`」→`user_name`、「`config 点 py`」→`config.py` 扩展名白名单），再走清理与科技词/热词大小写；避免被前置字面量 `snake_case` 替换抢占 |
| `email` | `dictation` 基础上：末尾无标点时补中文句号 `。`（已有 `？`/`！` 等不重复补） |
| `prompt` | `dictation` 基础上应用代码标识符布局（snake/camel/kebab/下划线），不强改句末标点，严格保留数字与参数 |

### 4.2 按 App 自动路由与 `bundle_id` 桥透传

- Swift 伴侣「指挥命令」模式 `completeTranscript` 发布桥时调用 `VoiceBridge.publish(text: normalized, bundleID: bundleId)`，把按热键时的前台 App `bundleIdentifier` 写入 JSON `"bundle_id"`。
- Python `VoiceBroker`：`publish` 接受可选 `bundle_id`（正则 `^[A-Za-z0-9._-]{1,128}$` 校验，非法拒绝 `invalid_request`），`listen` 返回草稿时若有则附带 `bundle_id`；旧客户端不带 `bundle_id` 完全向后兼容。
- MCP `listen_for_voice`：**顶层 `text` 保持命令清理结果不变**，额外返回可选 `scene` 字段 `{mode, bundle_id, text, changed}`（按场景规则生成的文案预览）。SKILL 明确要求：`scene` 只供参考或用户明确说「整理成文案」时使用，**绝不用 `scene.text` 静默替换命令或跳过确认**。
- 路由优先级：显式 `mode != "auto"` > `~/.config/workbench-voice/modes.json` 的 `apps.<bundle_id>`（大小写不敏感）> 内置默认映射（微信/企微/飞书/钉钉/Telegram→`message`，VS Code/Cursor/Xcode/终端→`code` 及 `com.jetbrains.*`→`code`，Apple Mail/Outlook→`email`）> `modes.json` 的 `default_mode`（默认 `dictation`）。

### 4.3 可选本地 LLM 润色与防漂移硬闸（默认关闭）

- 启用方式：`apply_scene(..., llm=True, llm_url=..., llm_model=...)` 或 CLI `workbench-voice scene "<文本>" --mode ... --llm [--llm-url ...] [--llm-model qwen3:8b]`。
- **Loopback SSRF 硬闸**：`llm_url` 的 scheme 必须为 `http/https`，`hostname` 必须在 `{"127.0.0.1", "localhost", "::1"}` 内；否则在发起任何网络连接前直接返回 `polish={"requested": true, "applied": false, "fallback": true, "reason": "non_loopback_url_rejected"}`，输出规则版。
- **双协议客户端**（自动按 URL path 是否含 `/api` 判定）：
  - **Ollama 原生 `/api/chat`**（默认 `http://127.0.0.1:11434/api`）：body `{"stream": false, "think": false, "options": {"temperature": 0, "num_predict": 600}}`，读取 `message.content`。实测 `think:false` 在原生接口生效（无 `reasoning` 字段，热态约 0.7–0.8s）。
  - **OpenAI 兼容 `/chat/completions`**（当 URL 为 `.../v1` 时）：body 顶层 `temperature: 0`、`max_tokens: 1200`、`think: false`，读取 `choices[0].message.content`。
- **防漂移硬闸 `is_polish_safe(before, after)`**（全部满足才放行）：
  1. 非空、不含 `<think>`/`</think>`、不含 markdown 代码围栏 ` ``` `；
  2. 不匹配解释/前言开头正则（`好的/以下是/这是/改写后/润色后/修改后/Here is` 等）；
  3. **关键数字多重集 `Counter` 完全相等**：一次性正则从左到右不重叠提取 `[字母+数字编号（如 V03，前缀大写数字归一）]`、`[数字+%/％]`、`[百分之中文数字]`、`[裸阿拉伯数字]`，外加 **中文数字+量词**（`元/块/步/个/次/条/天/日/号/周/年/月/小时/分钟/成` 等）与 **中文星期**（`周/星期 + 一二三四五六日天` 归一 1–7，`周日/周天` 同值）——因此 `5%→3%`、删 `20%`、`V03→V05`、`周三→周五`、改「百分之三」全部拦截；
  4. **ASCII 标识符多重集 `Counter` 完全相等**（小写化比较，允许 `github→GitHub` 大小写规范化；任何新增英文工具/库/命令词或替换 `GitHub→GitLab` 均判漂移）；
  5. 长度比在 `[0.5×, 1.8×]` 之间（防极端缩水或长篇扩写）。
- 客户端预处理：先剥离配对的 `<think>...</think>` 块；若存在未闭合 `<think>` 直接判 `unclosed_think_block` 回退。
- **回退语义**：超时（`llm_timeout`）、网络/HTTP/JSON 异常（`llm_error:<类型>`）、未闭合思考块或防漂移校验失败（`drift_guard_rejected`）→ 一律返回纯规则版 `rule_text`，`polish.applied=false, fallback=true` 并给出 `reason`；返回同时包含 `rule_text` 方便对照。

## 5. CLI 与测试入口汇总

- 日常 CLI：
  - `workbench-voice scene [text] [--stdin] [--mode auto|...] [--app <bundle_id>] [--config <modes.json>] [--llm] [--llm-url ...] [--llm-model ...] [--timeout ...] [--json]`（默认只打印文本，不碰剪贴板）
  - `workbench-voice publish --text "..." [--bundle-id <id>]`（支持模拟/发送带 App 上下文的桥草稿）
- Swift 非 GUI 入口（在 `NSApplication.run()` 前拦截并 `exit`，绝不常驻菜单栏）：
  - `--self-test`（含 VAD 状态机自检）
  - `--check-permissions` / `--request-permissions [--accessibility]`
  - `--vad-simulate`（stdin 读 `{config, frames:[[t, rmsDb],...]}`，stdout 输出 `{events, speech_detected, final_t}`，遇到 `auto_stop`/`leading_timeout` 停止消费后续帧，模拟真实停录）
  - `--vad-e2e-wav <wav> [--socket <sock>] [--bundle-id <id>] [--vad-silence-s <s>]`：用 `AVAudioFile` 读 WAV 逐 1024 帧喂**同一个** `VoiceActivityDetector`（能量计算同为 `pcmRMSDb`），触发 `auto_stop` 前把帧写入临时 CAF 并截断后续静音，随后调与正式流程共用的 `HexTranscriber.transcribe`（含失败重试一次），再把文本经 `VoiceBridge.publish` 发指定隔离 socket；全程不碰剪贴板。
- 复现验收脚本：`scripts/verify_vad_and_modes.py`（汇总 JSON 0600 落盘；`--run-real-llm` 在独立 loopback 端口起临时 Ollama、压缩上下文到 4096 防大 KV cache，验收后卸载模型并终止临时进程，绝不碰默认 11434）。

## 6. 已验证证据（2026-12-24 本机实测）

- 全量测试：**`470 passed, 1 skipped in 99.78s`**（`uv run pytest -q`）。
- 真实 Swift 二进制 `--vad-e2e-wav` + 隔离 Broker：输入 0.4s 静音 + 合成语音「把方案再核对一遍」+ 0.35s 静音 + 合成语音「然后检查止损比例」+ 2.5s 尾静音，VAD 未在 0.35s 换气截断，在 `vad_stop_t = 5.632s` 自动停（`reason="silence_timeout"`），真实 Hex Qwen3-ASR 输出 **「把方案再核对一遍，然后检查止损比例。」**，隔离桥收到同文本与 `bundle_id="com.example.kimi"`，测试前后 `pbpaste` 剪贴板内容完全一致。
- 恶意 stub 篡改矩阵（走完整 HTTP `urlopen` → 解析 → 防漂移 → 回退）：16 种恶意变体 **16/16 拦截回退**（`block_rate = 1.0`），合规对照样本正常放行（`clean_control_accepted = true`）。
- 真实本地 `qwen3:8b`（临时隔离 Ollama `127.0.0.1:11497/api`，原生 `think:false`）：3 条样本（message/email/prompt）全部 `applied=true` 且通过防漂移一致性校验；热态两条分别 **0.726s / 0.788s**（首条含冷启动 4.548s）；验收后模型卸载、临时进程退出、端口 11497 关闭、默认 11434 零改动。
- R2/R3 边界测试：`H04`（R2）未确认或 `confirm_fn=False` 均返回 `awaiting_confirmation` 且副作用执行器零调用；无 Grant / `confirmed=False` 直调 `execute` 拒绝执行；`V05`（R3）即使 `confirmed=True` 也返回非 `completed` 且零执行。
- 部署：`/Applications/Workbench Voice.app` 已用 `SnapFlow Local CodeSign` 签名重装并通过 LaunchAgent 重启运行；`--check-permissions` 实测 `accessibility_trusted=true`、`microphone_status="authorized"`。
