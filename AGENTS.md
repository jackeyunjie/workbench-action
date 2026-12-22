# AGENTS.md · workbench-action 执行内核

> 本目录是 Workbench Action M0 + Execution Kernel 的产品代码目录，挂在 M0 产品仓库 `feature/workbench-action-m0` 分支上（控制器裁定：不设嵌套 git 仓库，保证完整 diff 可评审）。

## Global Constraints（原样记录自 `docs/superpowers/plans/2026-12-17-workbench-action-m0-execution-kernel.md`）

- 首发仅为 macOS + Chrome + Hermass/AI 幕僚长两个工作台 + SPEC 第 10 节的 20 个候选工作流。
- 执行顺序固定为公开/本地 API → MCP/CLI → DOM → Accessibility/UIA → 目标应用裁剪后的视觉键鼠 → `unsupported`/人工接管。
- R3（发送、发布、删除、支付、凭据、真实交易和止损/止盈）首版禁止自动执行；R4（验证码、会员墙、安全限制、未授权数据）始终拒绝。
- 密码、Token、邀请凭据、支付信息和完整敏感屏幕内容不得进入产品日志。
- 默认只捕获目标应用；调试屏幕帧默认不落盘，云端模型按任务显式启用。
- 每次副作用必须绑定 `run_id` 与输入哈希；页面变化、窗口缩略图、锁屏和坐标空间变化必须停止而非盲试。
- 按钮点击不等于成功；H01 必须独立看到 `https://quant.supertrader.world/onboarding/login?next=/strategy-lab/templates` 或已登录模板列表。
- 本地模型与 dry-run 当前新增 API 费用为 ¥0；M0 总预算上限为 2 周、≤¥500。
- 本地 git commit 需用户明确点头；任何 push 都需要另行批准。计划中的 commit 步骤只有获得该项批准后才执行。
- 产品实现不得修改 Hermass 或 AI 幕僚长的业务内核、真实项目、真实客户数据和生产服务。

## Commit / Push 审批纪律

- 本地 commit 必须先获得用户明确点头；本任务的 commit 已获批准。
- 任何 push 都需要另行批准；本仓库不配置远程。
- 不执行 `git init`（本目录不是独立 git 仓库，是 M0 产品仓库的一部分）。
