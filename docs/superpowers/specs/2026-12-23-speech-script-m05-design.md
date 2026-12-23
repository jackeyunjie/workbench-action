# M05 纯函数会议口播稿生成与预览绑定设计（2026-12-23）

## 1. 问题
`M03` 的 `build_deterministic_summary` 输出统计报表口径（「发言概览：共 5 段发言…约 69 字」「候选提取：行动项 N 条」），适合留档核对，直接给 TTS 当口播稿不像人话。若改用 LLM 写口播稿，则无法在确认前预算全文冻结进 `input_hash`（与 M4 冲突），且增加时延与外部依赖。

## 2. 纯函数生成器 `meeting/speech_script.py`
`build_speech_script(segments, speaker_names=None, max_chars=260) -> dict`：无 LLM、无时钟、无随机，输出含 `script_text`/`char_count`/`max_chars`/`text_sha256`/`script_sha256`（同值）/`model_label="deterministic-speech-script-v1"`。
- 内部调用 `build_deterministic_summary` 获取候选 `items`（复用已测关键词候选逻辑），但**只基于 `segments` 与 `speaker_names` 现算**，不读可变 `items` 表，保证纯函数只依赖不可变输入（除非 `segments` 变化，否则哈希不变）。
- 主题 `_clean_topic`：正则提取 `议题是/为/围绕` 后短语；否则跳过纯问候自报家门（`_GREETING_ONLY_RE`）后取首句首分句前 24 字。
- 结论过滤：剔除匹配 `(?:不急着|不急|先不|暂不|不要|别).{0,4}拍板` 的否定拍板句与含 `议题是/议题为` 的议题陈述句（修复首版把「…我们先看数据再讨论，不急着拍板」误当结论导致两条「结论很明确」的问题，有独立单测断言 `结论很明确` 恰好 1 次且不含 `议题是`/`拍板`），并对清洗后文本去重。清洗前缀 `结论先定为/结论是` 与尾部 `，大家对…有没有共识` 疑问尾。
- 风险清洗：去掉 `我是…，` 自报家门、`我拍砖的风险是/风险是` 前缀。
- 行动清洗：去掉 `下一步/接下来` 虚头，保留动作、期限（如 `下周三前`）与原文信息。
- 组装顺序：`开场（priority 0）→ 结论1（1）→ 行动1（2）→ 风险（3）→ 结论2（4）→ 行动2（5）` 作为**丢弃优先级**；展示顺序按 `order_idx`（开场→结论→风险→行动）用 `\n` 连接（字幕分段清晰、TTS 自然换气停顿）。超出 `max_chars`（限制在 80–1200）时先按 drop_priority 从低到高剔除可选项（保底保留开场），再对长句在逗号/顿号处收缩，最终硬上限 `budget` 字符。实测样本输出 113 字四段（远低于默认 260）。

## 3. M05 工作流与安全/回读
- 清单 `meeting-v1` 新增 `M05`（`MEETING_SPEECH_SCRIPT`，R2，`input={meeting_id, max_chars:260}`）。默认 catalog 从 19 变为 **20**（已同步更新两处 19→20 断言）。`M03` `negative_patterns` 增加 `口播稿/口播文案/讲稿`，避免 M03 抢 M05；M05 `negative_patterns` 含 `口播成片/字幕成片/做成视频`，保证「把口播文案做成口播成片」仍路由 V04（已有测试验证）。
- 参数抽取 `_extract_meeting_params` 新增 `M05` 分支：`meeting_id`（`mtg-…`）与 `max_chars`（语音 `150字` 等数字正则，限制 80–800，`source="voice"`）。
- 执行器 `_m05`：读私有库 `ready` 会议（不存在/未就绪分别报 `ERR_MEETING_NOT_FOUND`/`ERR_MEETING_NOT_READY`），生成口播稿写 `store.root/scripts/<mid>-<run_id>.script.txt`（`0600`），**关闭 store 后**从磁盘重新读取文件计算 SHA-256、与生成哈希比对并验证 `0600` 权限与最小长度作为独立磁盘回读。`detail` 含 `script_file`、`script_sha256`、通用 `text_sha256`、`char_count` 等，**不含脚本正文**（账本零原文）。M03 `detail` 同步补通用键 `text_sha256`（与 `summary_text_sha256` 同值）便于统一防漂移比较。

## 4. 预览预绑定泛化（`plan.py`）
- 新增 `_compute_step_preview(workflow_id, input_dict)` 统一分派 M03（离线摘要）与 M05（口播稿 `kind="meeting_speech_script"`），两者 preview 均含通用键 `text` 与 `text_sha256`（M03 同时保留旧 `summary_text`/`summary_text_sha256` 键兼容既有调用）。
- 统一预览库根解析 `_preview_store_root()`：`self.meeting_store_root`（构造参数）> `AISI_MEETINGS_HOME` 环境变量 > 执行器 `store_root`（含 `MultiPackExecutor._meeting_executor.store_root` 鸭子类型）> `MeetingStore` 默认。修复了执行器显式传 `store_root` 时预览只看环境变量导致读错库的隐患（单测捕获）。
- 触发正则：`_SUMMARY_ANAPHORA_RE` 或新增 `_SCRIPT_ANAPHORA_RE`（这段口播稿/口播稿配音/讲稿等）→ 取最近前序 `preview` 步骤绑定 `text`（`source="plan_preview"`，binding label 按 kind 区分「离线口播稿预览 / 离线摘要预览」）；若找不到可预览前序仍报 `ERR_PLAN_PREVIEW_UNAVAILABLE`。`_ANAPHORA_RE`（「这段文案」）分支增强：当前序步骤无 `input.text` 但有 `preview` 时也继承预览 `text` 并标 `plan_preview`。
- 防漂移闸统一用 `pv.get("text_sha256") or pv.get("summary_text_sha256")` 对比 `detail.get("text_sha256") or detail.get("summary_text_sha256")`，M03 与 M05 改稿后均触发 `ERR_PLAN_PREVIEW_DRIFT` 中止下游（M05 改分段测试断言 V03 调用数不变）。

## 5. 字幕微排版补充
`_overlay_layout` 新增段落内孤字控制：在每个段落内部对相邻行检查 `len(lines[k]) < 3 and len(lines[k-1]) >= 6`，从上一行末尾移 1 个非标点非空白字符到下一行开头，不跨 `\n` 段落挪动字符。`今天重点聊线上课程渠道扩张这件事。` 的换行由「…这件 / 事。」变为「…这 / 件事。」（有专项单测）。

## 6. 验证汇总
- 新增 7 条测试（`test_speech_script_m05.py` 6 条 + 孤字排版 1 条），全量 **443 passed, 1 skipped in 91.04s**；`package_core` 隔离仍 5 份。
- 托管插件非删除式同步 `src/workflows/kimi-plugin` 并在隔离环境实测 catalog=20、`生成会议口播稿` 路由 M05、M05 预览绑定成功。
- 真实 Phosphene `M05→V03→V04`（真实 MOSS 预先转写 36.16s 样本）最终全链 **14.812s** 完成：113 字口播稿三重哈希一致、同 `phosphene_job_id`、音画 21.51s=21.51s、三步回读全 verified、账本零脚本正文、`plan-status` 3/3。抽帧目检字幕完整美观。
