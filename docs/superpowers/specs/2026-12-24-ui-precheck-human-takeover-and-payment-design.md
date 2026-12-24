# SPEC · UI 动作前目标预检、人类接管保护与人民币金额准入规范（2026-12-24）

> 背景：源码级拆解 MIT 开源竞品 Hover（`hcompai/hover`，commit `647c808`）后，用户拍板「按这 3 件执行」：吸收 Hover 的本地护栏长处，补齐中文风险词表、人民币与中文支付识别短板，同时绝不改变 R0–R4 确定性硬授权边界（R3/R4 永不自动执行）。

## 1. 接线位置与红线

- **唯一真实 UI 派发闸口**：`src/workbench_action/mcp_client.py` 的 `McpExecutionClient.act`。所有命令行批次（`click x y`、`press return` 等）最终通过它发往 `openskydive_act`。预检与人类接管保护直接接在 `act` 内、在 `TOOL_ACT` 调用之前。
- **不变的硬授权**：
  - 第一关仍是 `LocalPolicy.authorize`：R3/R4 永远抛 `PermissionError`；R2 必须有有效 `workflow_grant`。
  - **支付/交易硬拦截词表是独立第二道硬闸**：命中后**即使调用方传了 `workflow_grant=True` 也拒绝**（抛 `PermissionError`，code 为 `ERR_UI_PAYMENT_OR_TRADE_BLOCK`），防止已授权 R2 工作流在页面变化后误点「确认支付/下单/提现/买卖」按钮。该硬闸**无关闭开关**。
  - 错误消息只含稳定机器 code，不含屏幕截图、OCR 正文或表单内容；OCR 临时图片存放在 `0700` 目录（文件 `0600`）并在 `finally` 立即删除。

## 2. 动作前目标预检 `src/workbench_action/ui_guard.py`

### 2.1 词表规则 `match_risky_phrases(text)`

返回 `(payment_trade_hits, risky_action_hits)`：
- `payment_trade_hits`（硬拦截，对应 R3 支付/交易/下单）：
  - 中文子串：`确认支付`、`立即支付`、`立即下单`、`提交订单`、`微信支付`、`支付宝`、`确认转账`、`提现`、`确认买入`、`买入`、`确认卖出`、`卖出`、`平仓`、`清仓`、`开通免密支付` 等；
  - 英文词边界正则：`pay now`、`place order`、`submit order`、`buy now`、`confirm payment`、`apple pay`、`send money` 等（词边界防 `sender` 误匹配 `send`）。
- `risky_action_hits`（软闸门，要求有效 Grant）：
  - 中文：发送、发布、删除、清空、卸载、注销、退出登录、修改密码、确认授权、分享、拨号等；**先剔除「删除线」**防止富文本编辑器按钮误伤；
  - 英文词边界：`send`、`delete`、`publish`、`share`、`unsubscribe`、`log out` 等。
- 标签来源合并：`target_labels` 参数 + `action.lines` 中 `--label`（支持双/单引号与裸值）提取 + 开启 OCR 时识别出的按钮文字。`press return` 在命中支付标签时同样被拦截。

### 2.2 局部像素防漂移 `region_mad`

- 参考 Hover `FrameDiff.change` 但用 Python Pillow 零新依赖实现：两张帧尺寸不同直接抛 `FrameGeometryChangedError`；裁剪目标区域 `target_box` 转灰度并缩放至 `32×32`（消除抗锯齿/光标微闪），计算像素绝对差的均值（MAD，0–255 灰度级）。
- 当传入 `reference_jpeg` 与 `target_box` 时：比对现场帧（显式 `current_jpeg` 或实时 `observe()` 的帧），若 `MAD > max_mad`（默认 `12.0`）抛 `StaleTargetError`（上层 stale 处理直接接管，绝不盲点）。

### 2.3 本地 Vision 裁剪 OCR（中文简体 + 英文）

- Swift 小助手源码：`native/macos/ui_precheck_helper.swift`（仅链接 `AppKit`、`Vision`）。
  - 运行 `ui_precheck_helper ocr <png>` 使用 `VNRecognizeTextRequest`（`recognitionLanguages = ["zh-Hans", "en-US"]`、`usesLanguageCorrection = false`、`.accurate`），内部 `DispatchSemaphore` 设 **2.0 秒硬超时**（超时退出码 3 输出空 JSON，绝不无限卡死点击链路）。
- Python `ensure_ocr_helper()` 按需用 `swiftc` 编译到 `/tmp/wba-ui-guard-<uid>/`（目录 `0700`），以源码 SHA-256 作为缓存版本标记（哈希一致直接复用，变化先编临时文件再原子 `os.replace`）。非 macOS 或无 `swiftc` 返回 `None`。
- `ocr_image_texts` 返回识别文本数组或 `None`；`McpExecutionClient.act` 仅当 `enable_ocr=True` 且提供 `target_box` 时调用，裁剪区域放大 2 倍后用 OCR，识别为空/不可用时按已给出的显式标签规则放行（不虚报做过 OCR）。

## 3. 人类接管只读保护 `HumanActivityMonitor`

- **数据源**：ctypes 直读 IOKit `IOHIDSystem` 的 `HIDIdleTime`（`kCFNumberSInt64Type`，纳秒转秒），所有 CF/mach 对象在 `finally` 释放。
  - 优点：**只统计真实物理键盘鼠标输入，软件合成的 AI 鼠标事件不会刷新它**；无需辅助功能权限、不弹窗、不用 `CGEventTap`、零第三方依赖。
  - 本机实测连续采样：间隔 0.15s 时数值单调递增（详见验收 JSON `io_kit_hid_idle_samples_s`）。
- **执行策略 `UIActionGuard.wait_for_human_idle`**：
  - 若当前物理键鼠空闲 `≥ human_idle_threshold_s`（默认 `0.6s`）→ 零延迟立即放行；
  - 若人手正在活动（`idle < 0.6s`）→ 按 `human_poll_interval_s`（默认 `0.1s`）轮询推迟；
  - 若超过 `human_max_wait_s`（默认 `2.0s`）人手仍未停 → 抛 `HumanTakeoverActiveError`（`ERR_HUMAN_TAKEOVER_ACTIVE`）中止派发，`TOOL_ACT` 零调用；若期间停手则继续执行原已授权动作一次。
- **默认开关**：在 `McpExecutionClient.act` 中 `human_guard` 参数默认 `False`（未显式开启时读环境变量 `WORKBENCH_HUMAN_GUARD=1` 开启）。默认关闭确保 CI/自动化测试与无人值守回测 100% 确定，不会因操作员碰鼠标造成偶发测试失败；真实交互桌面执行时调用方传 `human_guard=True` 或设置环境变量开启。读不到 HID 数据时返回 `None` 不阻塞派发（不虚报保护生效）。

## 4. 人民币与中文金额类动作准入规范（可执行参考实现，R3 红线不变）

> 本节面向未来任何涉及金额、订单、报价、支付或结算的连接器的**准入评审标准**。当前版本 R3（支付、真实交易、止损/止盈）依然由 `PolicyEngine`/`LocalPolicy` 一律拒绝自动执行，`check_payment_order_consent` 只作为准入规范的可执行验证器与代码级测试夹具，不授权任何 R3 自动动作。

未来金额类动作若想申请更高风险等级评审，必须**同时**满足以下三条件（`check_payment_order_consent` 已实现并测试）：

1. **总价完全一致且唯一（`ERR_ORDER_TOTAL_MISMATCH`）**：
   - 金额规范化函数 `normalize_cny_amount` 支持 `¥` / `￥` / `RMB` / `人民币` / `元` 与千分位逗号（如 `¥1,299.00`），用 `Decimal` 精确比较，拒绝非正数（`¥0` 拒绝 `ERR_ORDER_TOTAL_MISSING`）。
   - 当前结算页提取出的总价候选集合去重后**必须恰好只有 1 个值且等于报价总额**——若隐藏运费使总价从 ¥1,299 变 ¥1,309 或有多个歧义总价，一律拒绝并要求重新报价确认。
2. **用户回复必须是「纯中文确认」（`ERR_ORDER_REPLY_NOT_PLAIN_YES`）**：
   - `is_plain_chinese_yes` 剥离空白与标点后，先排除含「不/别/取消/等等/先别/慢/但是」等否定犹豫词；
   - 整句只允许由确认词（好/好的/确认/确定/可以/同意/没问题/行/是的/是/嗯 等）加少量语气后缀与「谢谢/麻烦了/请下单/下单」结尾组成——像「好，顺便把地址改成北京」这种夹带新指令的一律不算确认。
3. **一次确认只管一单（`ERR_ORDER_CONSENT_REUSED`）**：`confirmation_id` 一旦消费立即记入已消费集合，重放同一 ID 一律拒绝。

## 5. 顺手修复：确认令牌首字符 `-` 导致 CLI 随机报错

- **根因**：`workflow_router.py` 与 `plan.py` 原用 `secrets.token_urlsafe(24)` 生成 `confirm_token`，字符集含 `-`，约 1/64（1.56%）概率首字符为 `-`。在 CLI 用空格分隔传 `--confirm-token <token>` 时，`argparse` 会把以 `-` 开头的 token 误判为命令行选项，报 `expected one argument` 退出码 2（全量测试偶发失败的真凶，已通过隔离复现与日志证实）。
- **修复**：两处统一改为 `"ct_" + secrets.token_urlsafe(24)`，字符集仍为 URL-safe（`[A-Za-z0-9_-]`），长度增加 3 字符（满足原有 `len >= 20` 断言），首字符恒为字母 `c`，从根上消除该 1.56% 故障。

## 6. 验证证据（2026-12-24 本机实测）

- 新增测试 `tests/test_ui_guard_and_payment_gate.py`（词表参数化、误伤防护、金额三条件 6 案例、像素 MAD、MCP `act` 拦截/放行接线、真实 Swift Vision 中文 OCR、真实 IOKit 空闲读取与模拟人手活跃/停手、token 防 `-` 前缀回归、CLI `ui-precheck`）全部通过。
- **全量测试**：`493 passed, 1 skipped in 103.88s (0:01:43)`（含 `tests/e2e/test_fixture_execution.py` 9 条真实端到端测试通过）。
  - 注：上一轮全量曾出现 `9 errors` 集中在 FixtureApp 启动 `client not ready within 30s`；查客户端日志为 `target app 'FixtureApp' has no capturable window`（WindowServer 窗口就绪时序偶发，发生在我们代码被调用前），单独重跑 `9 passed`，随后全量复跑通过。
- **真实验收 JSON**：`outputs/2026-12-24-UI预检与人类接管护栏/UI预检与护栏真实验收.json`：
  - 真实中文 Vision OCR：`「确认支付」`识别为 `['确认支付']` → `PermissionError` 拦截、`mcp_tool_act_calls = 0`；`「保存草稿」`与`「下一页」`均正常派发（调用数 1）。
  - 词表用例 14/14 通过；金额准入 6/6 通过；`PolicyEngine`/`LocalPolicy` 的 R3 拒绝断言为真。
- 托管插件 `~/.kimi-code/plugins/managed/workbench-action-voice/` 已同步 `src/`、`native/`、`workflows/`、`kimi-plugin/`，隔离环境验证 Swift 源码定位与真实 Vision OCR 识别 `立即支付` 成功；`package_core` 新模块/脚本/文档正常打包无新增隔离。
