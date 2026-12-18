# AGENTS.md · Workbench Action 公开执行内核

> 本目录是独立的 MIT 公开仓库，主分支为 `main`，远程为 `git@github.com:jackeyunjie/workbench-action.git`。付费控制面、团队策略与云同步、签名工作流分发服务、企业工具、许可私钥、客户资料及运行证据不属于本公开核。

## Global Constraints

- 首发仅为 macOS + Chrome + Hermass/AI 幕僚长两个工作台及 SPEC 的 20 个候选工作流。
- 执行顺序固定为公开/本地 API → MCP/CLI → DOM → Accessibility/UIA → 目标应用裁剪后的视觉键鼠 → `unsupported`/人工接管。
- R3（发送、发布、删除、支付、凭据、真实交易和止损/止盈）首版禁止自动执行；R4（验证码、会员墙、安全限制、未授权数据）始终拒绝。
- 密码、Token、邀请凭据、支付信息和完整敏感屏幕内容不得进入产品日志。
- 默认只捕获目标应用；调试屏幕帧默认不落盘，云端模型按任务显式启用。
- 每次副作用必须绑定 `run_id` 与输入哈希；页面变化、窗口缩略图、锁屏和坐标空间变化必须停止而非盲试。
- 按钮点击不等于成功；H01 必须独立看到 `https://quant.supertrader.world/onboarding/login?next=/strategy-lab/templates` 或已登录模板列表。
- 本地模型与 dry-run 当前新增 API 费用为 ¥0；M0 总预算上限为 2 周、≤¥500。
- 产品实现不得修改 Hermass 或 AI 幕僚长的业务内核、真实项目、真实客户数据和生产服务。

## Commit / Push 审批纪律

- 本地 commit 必须先获得用户明确点头；初始公开发布及本次 commit/push 已获用户批准。
- 后续任何 push 都需要另行批准；推送使用 SSH 远程 `git@github.com:jackeyunjie/workbench-action.git`。
- 本目录已是独立 Git 仓库，不执行嵌套 `git init`。
