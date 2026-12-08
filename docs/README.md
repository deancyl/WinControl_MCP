# WinControl_MCP 完整 Wiki 文档

欢迎来到 **WinControl_MCP (v0.2.14)** 官方文档中心。本站分为面向普通用户的 **「操作手册」**（内置于桌面端「操作手册」按钮，对应离线 [`manual.html`](manual.html)）与面向开发者的 **「技术 Wiki」**（对应离线 [`wiki.html`](wiki.html)）。

---

## 一、用户操作手册（新手从这里开始）

| 章节 | 说明 |
| :--- | :--- |
| **[一、认识界面与 3 分钟上手](manual/01-quick-start.md)** | 启动、托盘颜色、界面布局 |
| **[二、打通公网 (Cloudflare / Tailscale Funnel)](manual/02-tunnel-cloudflare-tailscale.md)** | 两种免费公网通道注册、Token/域名获取与配置保姆教程 |
| **[三、接入 Gemini 账号（单/多账号）](manual/03-connect-gemini.md)** | 专属账号 URL、Gemini 网页配置、老连接绑定账号 |
| **[四、安全开关与桌面遥控](manual/04-safety-and-controls.md)** | 权限选择、15 分钟租约、30s 弹窗审批与急停 |
| **[五、高频玩法与提示词模板](manual/05-daily-scenarios.md)** | 文档整理、脚本运行、ADB 手机调试与查账 |
| **[六、常见问题 10 秒排障](manual/06-faq.md)** | 一眼解决常见报错与状态灯异常 |

---

## 二、开发者技术 Wiki 目录

| 编号 | 章节 | 适用读者 |
| :---: | :--- | :--- |
| 01 | **[系统架构与数据流](architecture.md)** | 架构师、开发者、安全审计人员 |
| 02 | **[安装部署与 Gemini 接入指南](setup-and-gemini.md)** | 首次部署用户、新增 Gemini Task 配置人员 |
| 03 | **[安全模型与纵深防御](security-model.md)** | 所有用户（强烈建议部署前通读） |
| 04 | **[多客户端连接监控指南](multi-client-monitor.md)** | 同时挂载多个 Gemini Task / MCP 客户端的用户 |
| 05 | **[MCP 工具参考手册](tools-reference.md)** | 编写 Prompt、调试自动化流程、查阅参数边界 |
| 06 | **[日常运维、日志与排障 FAQ](operations-and-troubleshooting.md)** | 日常巡检、异常排查、升级与备份 |

---

## 推荐阅读路线

### 新手首次部署
1. 先看 **[安装部署与 Gemini 接入指南](setup-and-gemini.md)** 完成 `config.json`、Cloudflare Tunnel 与首次连接。
2. 再看 **[安全模型与纵深防御](security-model.md)**，了解默认的 **L1 + Remote OFF** 策略以及何时使用 15 分钟临时租约。

### 多 Gemini Task 并行协同
1. 阅读 **[多客户端连接监控指南](multi-client-monitor.md)**，理解「零配置 `/24` 自动区分」与「专属命名 URL `/s/<token>/c/<label>/mcp`」的区别与最佳实践。
2. 遇到多个 Task 同时触发提权审批时，注意弹窗内的 **来源客户端** 提示与 `audit.log` 中的 `[client_id]` 前缀。

### 排障与二次开发
1. 先查阅 **[日常运维、日志与排障 FAQ](operations-and-troubleshooting.md)** 定位常见问题（隧道 DNS 超时、权限拦截、Bot Fight Mode、日志轮转等）。
2. 参考 **[系统架构与数据流](architecture.md)** 与 **[MCP 工具参考手册](tools-reference.md)** 进行扩展开发，修改后务必运行 `.\.venv\Scripts\python.exe .\test_mcp_smoke.py` 验证 18 项回归用例全部 `[PASS]`。

---

## 版本演进里程碑

| 版本 | 核心变更 |
| :--- | :--- |
| **v0.2.14** | 修复 Windows 10/11 任务栏图标回退为 Python 默认图标的问题（显式 `AppUserModelID` + Win32 `WM_SETICON` `ICON_BIG`/`ICON_SMALL` + 顶部标题栏品牌 Logo）；将程序内置文档重构为面向普通用户的保姆级 **「操作手册」**（`docs/manual.html`，含 Cloudflare Tunnel 与 Tailscale Funnel 零域名免费注册配置全教程） |
| **v0.2.13** | 活跃连接全面重构为 **按 Gemini Web 账号分组** 视图：新增 `/s/<token>/a/<账号>/[t/<用途>/]mcp` 路由、老连接本地持久化「绑定账号」、全中文服务/动作大白话翻译、每个账号保留最近命令流水、默认隐藏本机测试连接且自检自动清理 |
| **v0.2.12** | 全链路回检加固：修复专属 URL 域名配置读取缺陷、为审计日志与 30s 审批弹窗补全来源客户端归因、增强 JSON-RPC/工具错误状态精确判定、优化后台轮询线程安全与隧道启动超时、新增内置离线 Wiki 与完整 `docs/` 文档体系 |
| **v0.2.11** | 多客户端 MCP 连接追踪器、本机隔离端点 `/_internal/clients`、原生 GUI **「活跃连接」** 监控面板、专属命名 URL `/s/<token>/c/<label>/mcp` 生成器与并发状态测试 |
| **v0.2.10** | 修复 `pythonw.exe` 无标准流日志崩溃、落地 5 MB 轮转脱敏服务日志（`server.log`）与 O(1) 尾部日志读取器 |
| **v0.2.8 – v0.2.9** | 新增 Android ADB 桥接（`win_adb`）、工作区图片裁剪读取（`win_read_image`）、`.zip` 流式安全诊断与 L2 命令参数硬防线 |
| **v0.2.7** | 引入 Cua 风格双轨桌面遥控：UIA 后台 Pattern 优先（不抢焦点）、`PrintWindow` 截图、`PostMessageW` 回退与操作意图审计 |
| **v0.2.6** | 开机阶段隧道 DNS SRV 就绪探测、指数退避重试与托盘 60s 限频自动自愈 |
| **v0.2.5** | 全新低耗原生 CustomTkinter 托盘控制台，取代早期独立 Web 控制台 |
