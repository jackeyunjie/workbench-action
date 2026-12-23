---
name: listen
description: 等待蓝牙耳机/EasyInput 触发的一轮本地语音草稿，匹配已注册工作流（Hermass H01–H10、本地视频 V01–V05、AISI 会议 M01–M04）并在明确确认后执行
---

使用 `workbench-action-voice:voice-input` Skill。

1. 提醒用户把菜单栏 Workbench Voice 切到「模式：指挥命令」（日常听写模式不会向桥发送草稿）；然后检查 `voice_bridge_status`。若本地守护进程 `workbench-voice daemon` 正在运行，先提醒它与 `listen_for_voice` 会竞争同一桥队列，二选一。
2. 调用 `listen_for_voice`，传入 `{"timeout_s": 120}`。
3. 若返回 `status="discarded"`：用户说了「重来/算了」，草稿已撤销丢弃（无 `text`），不要匹配或执行，提示用户直接重说并可重新 `listen_for_voice`。若 `status="ok"`，只把返回的 `text`（已过本地改口/口头禅/大小写清理）当作草稿：
   - **单步任务**：调用 `prepare_voice_workflow` 做确定性匹配（支持 Hermass H01–H10、本地视频 V01–V05 与 AISI 会议 M01–M04；用户明确指定编号时可传 `workflow_id`，M04 只打开浏览器审核页不写 AISI）；按返回的 `confirmation` 固定格式展示标题、动作与规范化参数（含 `parsed_params` 来源与 `param_warnings`）、风险说明、需要确认什么、确认问题，并附 `run_id` 与 `input_hash`。
   - **多步连续任务（2–6 步，含「然后/接着/；」等顺序词）**：调用 `prepare_voice_plan(text, draft_id)`。它会在确认前锁定每一步的参数与哈希（含「用这段文案」指代继承），并用一张多步卡片展示全部步骤、`plan_id`、`plan_hash`；若计划内含 R3/R4（如发布到抖音）会被整单拒绝，绝不自动执行。
4. 只有用户明确确认后：
   - 单步：R2（含 V02 文生视频、V03 旁白配音、V04 口播字幕成片）先调用 `approve_voice_workflow` 签发与当前方案精确绑定的短期 `WorkflowGrant`，再调用 `execute_voice_workflow` 并传入 `run_id`、`confirm_token`、`confirmed=true`（R2 带上 `grant`）；R3/R4（含 V05 对外发布）禁止自动执行，不得自动提交任何副作用。
   - 多步：先 `approve_voice_plan(plan_id, confirm_token, approved=true)`，再 `execute_voice_plan(plan_id, confirm_token, confirmed=true)`。遇 `aborted` 必须如实说明已完成、失败与已取消的步骤，绝不虚报或自动重跑。
5. V02 文生视频是分钟级本地渲染（通常约 2–6 分钟），同步等待属正常，不要中途重复提交；完成后向用户报告 `readback.verified` 与 `detail.artifact_path`。
6. 若超时或桥不可用，明确报告并未产生转写，不重试无限循环。
