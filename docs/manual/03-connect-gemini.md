# 三、账号与接入：正向控本机 + 反向省额委派

公网通道打通后，在控制台切到 **「账号与接入」** 页签，只需要配置一次，就能让同一个 Gemini 账号同时支持 **正向控本机** 与 **反向省额委派**。

---

## 1. 为什么同一个账号能同时做「正向」和「反向」？

因为两条路共用的是**你在 Gemini Web 里添加的那同一个 `@WinControl` MCP**，差别只是谁在发消息：

- **正向控本机**：**你自己**在 Gemini 网页里发 `@WinControl 帮我看看电脑……` → Gemini 通过 MCP 操控本机。
- **反向省额委派**：**Antigravity / Codex / Claude** 遇到重活，通过专用浏览器自动在**同一个 Gemini 账号**里发消息并带上 `@WinControl` → Gemini 依然通过这个 MCP 自己翻代码、改文件、跑测试，完工后把精简报告还给本地 AI。

### 什么是 `gemini.google.com/devmode`（完整模式 vs 简化模式）？
- **⚡ 完整模式（推荐）**：账号已在 Gemini Developer Mode 绑定了 `@WinControl` 且公网隧道在线。此时 Gemini 网页端**长出了手脚**，可以直接调用本机 24 个工具读写代码、跑命令验证。
- **📦 简化打包模式（兜底降级）**：如果未开 DevMode 或隧道断开，WinControl 会自动把相关文件脱敏打包发给普通 Gemini 网页版并把结果贴回硬盘，同时**明确告知你已降级与修复建议**（绝不静默降级）。

---

## 2. 添加并绑定你的 Gemini 账号（仅需 2 分钟）

1. 在 **「账号与接入」→「① 我的 Gemini 账号」** 点击右上角蓝色的 **`+ 添加账号`**。
2. 填写最核心的 3 项并保存：
   - **账号备注名**：起个你一眼认识的名字，例如 `deancyla`、`主号`。
   - **浏览器方式**：强烈推荐选 **「独立专用浏览器（推荐，不干扰日常上网）」**。
   - **应用名（不含 @）**：保持默认的 `WinControl` 即可。
3. 点击账号卡片上的绿色 **`启动并登录`**，会弹出一个干净的专用 Chrome 窗口，登录你的 Google 账号（登录状态会永久保留，以后不用重登）。
4. 点击蓝色的 **`绑定 MCP`**（会自动打开 `gemini.google.com/devmode` 并把该账号的专属 MCP URL 复制到剪贴板）：
   - 在 Gemini Developer Mode 页面点 **Add Custom MCP App**，协议选 **Streamable HTTP**；
   - 名称填 **`WinControl`**，URL 直接 `Ctrl+V` 粘贴并保存（认证选 **None**，高强度密钥已安全嵌在 HTTPS 路径里）。
5. 保存成功后，回到 WinControl 点该账号的 **`编辑`**，勾选 **「此账号已在 Gemini 网页端开启 Developer Mode 并绑定了 WinControl」** 并保存。
6. 此时卡片会显示 **`● 反向委派：浏览器已连上 · ⚡ 完整模式`**，顶栏绿色胶囊同步显示 **`账号: 1 就绪 · 0 执行中`**！

> **如果已有匿名老连接怎么办？**
> 当某个使用旧公共 URL 的网页连入电脑时，账号区底部会自动动态浮现一条 **「⚠️ 未认领公网连接」** 提示条，点右侧 **`归入「你的账号名」`** 即可一键合并到同一张账号卡下；没有未认领连接时该提示条自动收起不占空间。

### 选择默认委派策略（Chat Neon High vs Task，免重启秒生效）
在 **「① 我的 Gemini 账号」** 卡片底部，你可以直接选择全局默认的 **「默认委派策略」**（无需重启服务或客户端，Antigravity / Codex 下次触发立即沿用；点击单个账号的「编辑」还可单独覆写该账号策略）：

| 控制台档位 | 实际执行模式 | 适合场景 |
| :--- | :--- | :--- |
| **智能平衡（推荐）** | 日常 MCP 走 **`Chat · 4 Neon (High)`**；带附件 / 打包降级 / `--isolate` 改码自动走 **`Task · 4 Neon`** | **绝大多数日常开发与系统体检**（深度拉满、响应快、保 Antigravity 5 分钟缓存、省稀缺 Task 配额；偶发 90s 假死或短拒答还会自动单次冷重置升级自愈） |
| **深度对话锁定** | 始终 **`Chat · 4 Neon (High)`** | Task 额度紧张、希望严守不主动消耗 Task 配额时 |
| **全量多步任务** | 始终 **`Task · 4 Neon`**（Task 满额或不可用时仅冷却 Task 通道并透明回退 `Chat · Neon High`） | 复杂多步自主规划与重度长链路工程 |
| **极速省额** | 始终 **`Chat · 4 Neon (Low)`** | 高频轻量巡检、追求最快回复 |

> **如何临时覆盖单次任务的模式？**
> 平时在 Antigravity / Codex 里直接说 `/wincontrol ...` 即可，会自动遵循你在控制台选好的默认档位；如果某一次想临时换档，只需口头说 *“用 Task 模式委派给 Gemini 做……”* 或 *“用 Neon Medium 帮我看看……”* 即可单次覆盖，不会改动你的全局设置。

---

## 3. 一键接入本地 AI 工具（Antigravity / Codex / Claude / TRAE / Cursor）

在 **「账号与接入」→「② 本地 AI 工具接入」** 中，你可以直接决定让哪些本地 AI 拥有把重活派给 Gemini 的能力。

### 两种接入模式利弊对照

| 模式 | 怎么操作 | 优点 | 注意事项 |
| :--- | :--- | :--- | :--- |
| **全局开关（推荐）** | 直接拨开 `Antigravity` / `Codex CLI` / `Claude Code` / `TRAE CN` 右侧的 **「全局」开关** | **点一次全电脑所有项目通用**，不用选文件夹；四端均写入官方原生按需 `SKILL.md`（Antigravity `~/.gemini/config/skills/wincontrol/`、Codex `$CODEX_HOME/skills/wincontrol/` 附 `agents/openai.yaml`、Claude `~/.claude/skills/wincontrol/`、TRAE `~/.trae-cn/skills/wincontrol/` 或国际版 `~/.trae/skills/wincontrol/`），几乎 0 常驻 Token，**绝不碰全局 `GEMINI.md`、`config.toml` 或 TRAE 内部状态** | 开启后点击右侧 **「验证」** 复制自检口令（`/wincontrol 自检` 或 `$wincontrol 自检`）即可在客户端实机点亮「● 已验证」绿灯；随时可关总开关秒停，或关「全局」开关无痕清理 |
| **单项目隔离** | 点击某一行右侧的 **`+ 单项目`**（或右上角 **`+ Cursor / 其他（单项目）`**）并选择指定代码仓库目录 | **只在你选中的那一个项目生效**，不影响其他项目，适合先在单个仓库试点或提交给团队共享（TRAE 单项目写入 `<项目>/.trae/skills/wincontrol/SKILL.md`） | 换新项目需重新接入一次；Cursor 仅支持单项目模式 |

### 如何在 Antigravity / Codex / Claude / TRAE 中调用与验证？
**显式斜杠/口语必触发 + 重度任务按需加载：**
- **一步实机自检（推荐首次安装后执行）**：在控制台点击对应行右侧 **「验证」** 自动复制自检口令，到客户端新开对话粘贴发送：
  - Antigravity / Claude Code / TRAE：`/wincontrol 自检`（TRAE Agent 窗口或 IDE 窗口均可，也可口头说“用 wincontrol 技能自检”；若 TRAE 处于手动审批权限模式，首次执行 `wincontrol.bat` 按弹窗放行即可）
  - Codex CLI / Desktop：`$wincontrol 自检`（若本机开启了 Windows `unelevated` 沙箱，首次调用工作区外 `wincontrol.bat` 弹窗点一次允许即可）
  - 跑通后会执行只读命令 `wincontrol ping`，控制台对应行自动翻绿显示 **「● 已验证 · 刚刚」**。
- **明确指令调用（100% 必触发）**：新开对话直接输入：
  - *“**/wincontrol** 帮我审查 `src/` 下的代码问题”*（Codex 用 **`$wincontrol`**）
  - *“用 **wincontrol / winworkmcp** 给电脑做一次全局体检”*
  - *“**省额委派**给 Gemini 做：梳理这个项目的完整架构”*
- **反绕过保护**：内置铁律严禁模型本地 `import server` 或写脚本冒充网关，所有委派强制走本机 `wincontrol.bat` 网关并如实回报 `task_id` 与 `execution_mode`。

### 如何随时关闭或彻底回滚？（免重启客户端）
- **1 秒临时停用（免重启任何客户端）**：去 **「总览与控制」** 关掉 **「省额委派模式」** 总开关。本地网关会立即返回 `403 (delegate_disabled)`，本地 AI 收到后会立刻静默回归本地执行，无需重启 Antigravity / Codex。
- **彻底无痕回滚**：去 **「账号与接入」** 关掉对应工具的 **「全局」开关**（或点单项目条目右侧的 **「移除」**）：
  - 全局模式：安全删除 WinControl 托管的 `skills/wincontrol/SKILL.md`（及 Codex `agents/openai.yaml`）与空目录，并自动剥离早期旧版 `AGENTS.md` / `CLAUDE.md` 标记块，绝不动你原本写的其他规则；
  - 单项目模式：仅删除独立规则文件或精准剥离 `WINCONTROL-DELEGATE` 标记块。

---

## 4. 一键测试全链路是否打通

1. 切回 **「总览与控制」**，确认 **「省额委派模式」** 开关已打开。
2. 点击右侧绿色的 **`▶ 发测试任务`**。
3. 观察下方 **「实时活动流」**：看到 `[反向 · ⚡ 完整模式]` 从「执行中」变为「已完成」，就代表整套双工引擎已经 100% 跑通！

---

## 五、管理与安装 Gemini Web 原生 Skills（v0.3.5 新特性）

在 **「账号与接入」** 页面顶部点击 **`Web Skills`**，或直接点击任意账号卡片上的 **`Skills`** 按钮，即可打开独立管理窗口：

1. **查看与备份账号已有 Skills**：
   - 点击 **`🔄 同步账号 Skills`** 实时拉取该账号在 Gemini Web `/customize/skills` 中已安装的全部 Skill（同步后自动缓存，切页零延迟）。
   - 支持 **`查看内容`**（纯只读预览全文）、**`导出 ZIP`**（官方无损导出）、**`存为预设`**（沉淀到本机自定义预设库，方便一键克隆给其他账号）、**`克隆到他号`** 与 **`删除`**。
2. **一键安装 WinControl 内置 10 套预设 Skill（双 `.md` 零污染架构）**：
   - 切换到 **「预设 Skill 库」**，内置 **`win-ops`**（核心必装）及 9 套 Antigravity 工作流（`plan`、`goal`、`swarm`、`boost`、`review`、`grill-me`、`learn`、`handoff`、`watch`）。
   - **默认开启同名保护（跳过同名）**：若账号里已有同名 Skill（例如其他环境定制版），默认不会覆盖；可按需切换为 **`覆盖替换 (Replace)`** 或 **`加 win- 前缀另存共存`**（如 `win-plan`）。
   - **纯 Web 零污染**：9 套工作流仅在会话挂载了 `@WinControl` 时自动加载伴随文件 `wincontrol.md`，普通纯网页对话零干扰。
3. **命令行同样完整支持**：
   ```powershell
   wincontrol skills list --account deancyla --refresh
   wincontrol skills presets
   wincontrol skills install --account deancyla --preset win-ops --on-conflict skip
   ```
