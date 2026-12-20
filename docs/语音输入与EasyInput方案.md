# Workbench 语音输入与 EasyInput 统筹方案

状态：用户已批准按本方案执行  
范围：macOS 第一阶段，不修改 EasyInput 既有固件和 QCA 链路

## 目标

在 Kimi Code 中提供一条可控的语音工作流入口：

1. 蓝牙耳机或系统默认麦克风负责拾音；
2. macOS 语音伴侣转写，不自动提交；
3. 用户确认后把文字粘贴进 Kimi Code 输入框，或通过插件 MCP 工具取回本轮语音草稿；
4. Kimi Code 再调用 Workbench Action 的连接器、授权和独立验证；
5. EasyInput 作为物理控制台，用可配置全局热键开始/停止录音，旋钮和 LED 后续承载模式与状态。

## 已确认的硬件事实

- EasyInput V2.0 / PCB `AI Keyboard V2.1` 是同一电气基线。
- 板上有板载 I2S 麦克风（GPIO9/10/11）、扬声器（GPIO14/13/15）、S1–S8、旋转编码器和 5 颗 WS2812。
- 当前已交付链路把开发板作为 USB/蓝牙 HID 键盘入口，听写由 EasyInput App 处理；它不是即插即用的 USB 麦克风。
- EasyInput 硬件可作为物理触发器，但其现有按钮是否需要改为发送全局快捷键，需在固件/App 映射层完成后做实板验收。
- 蓝牙耳机由 macOS 管理为独立音频输入设备，与 EasyInput HID 控制器可以同时连接。

## 产品边界

- 第一阶段不使用连续音视频实时模型，不修改 Kimi Code 宿主；
- Kimi Code 官方插件只能加载 Skill、命令、MCP、Hooks 等，不能直接访问麦克风或向输入框注入文字；
- 语音文本属于不可信输入：识别错误、环境杂音或误触不能直接当成 R2 授权；
- R3/R4 继续禁止自动执行，R2 授权必须由既定 Workbench 授权链生成；
- 原始音频不持久化，默认只将经过识别和确认的文字交给 Kimi Code；
- 伴侣应用只把识别结果复制到剪贴板并显示可确认状态，不自动按回车，也不自动粘贴；
- 本地语音桥只允许当前系统用户访问，草稿一次性消费并设置过期时间。

## 实现结构

- `src/workbench_action/voice/`：本地 Unix Socket 语音桥、一次性草稿、MCP 工具与 CLI；
- `kimi-plugin/`：Kimi Code 插件清单、语音工作流 Skill、命令和 MCP 启动器；
- `native/macos/`：原生 macOS 伴侣源码，负责全局热键、默认输入设备录音、Apple Speech 转写和写入剪贴板/本地桥；
- `scripts/build-voice-companion.sh`：生成带隐私权限说明的 `Workbench Voice.app`；
- 测试只验证桥协议、权限边界、MCP 工具和插件合同；真实麦克风、Apple Speech 权限、EasyInput 和蓝牙耳机必须在目标 Mac 上做人工验收。

## 使用路径

### A. 语音填入 Kimi Code 输入框

1. 设置蓝牙耳机为 macOS 输入设备；
2. 启动本地语音桥和 Workbench Voice 伴侣；
3. 按全局热键开始说话，再按一次结束；
4. 识别结果进入剪贴板并在菜单栏给出状态；
5. 在 Kimi Code 输入框中粘贴、编辑并自行按 Enter。

### B. Kimi Code 插件直接取回本轮语音

1. 安装并授权 Kimi Code 插件 `workbench-action-voice`；
2. 输入 `/workbench-action-voice:listen`；
3. Agent 调用 `mcp__voice__listen_for_voice` 等待语音伴侣发布结果；
4. 返回的文字只作为用户请求草稿，涉及 R2 时仍先展示计划和证据要求，涉及 R3/R4 时拒绝自动执行。

### C. EasyInput 控制台

1. 先使用任何可发送快捷键的键盘验证伴侣；
2. 在 EasyInput 固件/配套 App 中把 S1 映射为录音热键 `Control+Option+Space`；
3. 将蓝牙耳机设为默认输入，EasyInput 仅发送触发事件；
4. 后续再演进 S1/S2/滚轮与 LED 状态协议；当前不假设出厂键位就是可编程快捷键。

## 风险与回退

- Apple Speech 在设备支持且用户启用时可本机识别，否则可能使用系统在线识别；敏感场景必须先确认系统语音隐私设置或替换本地识别器。
- 蓝牙耳机开启麦克风后通常切换为通话带宽，适合命令转写，不等同于高保真音频采集。
- 若热键冲突，使用菜单栏“取消/切换热键”或通过 `WORKBENCH_VOICE_HOTKEY` 调整（文档给出已验证组合）。
- 语音桥超时、草稿过期、重复消费或不安全目录权限均失败关闭。
- 现有 EasyInput/QCA 链路保持原样；Kimi Code 与 QCA 应通过人工模式选择，避免一次语音触发两套执行。

## 验收

- 本地桥：权限、过期、一次性消费、超时、过大请求、无副作用的 MCP 调用均有自动化测试；
- 插件：manifest、Skill、命令和启动脚本路径正确，安全检查通过；
- 原生伴侣：Swift 编译生成 `.app`，`--self-test` 通过；真实麦克风/语音权限另做人工验收；
- 说明书必须明确写出“已自动化验证”和“需要真机权限/硬件验证”的边界。
