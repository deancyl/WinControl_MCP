# WinControl_MCP

[![Version](https://img.shields.io/badge/version-v0.6.12-0284c7.svg)](docs/README.md)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0f172a.svg)](docs/setup-and-gemini.md)
[![Protocol](https://img.shields.io/badge/MCP-Streamable%20HTTP-22c55e.svg)](docs/architecture.md)

面向 **Gemini Web Task** 与本地 Coding Agent（**Antigravity / Codex / Claude Code / TRAE / WorkBuddy / Cursor**）的**统一双工 Windows 原生 MCP 引擎**：正向通过 `cloudflared` 加密隧道让 Gemini Web 直接操控本机开发与桌面运维（27 个工具）；反向通过 `wincontrol delegate`（纯 Python CDP 多账号池 + 显式降级打包模式）让本地 Agent 0-Token 等待把重活外包给 Gemini Web。

> **本地离线阅读**：在 WinControl 原生控制台右上角或系统托盘右键菜单点击 **「操作手册」**，即可离线打开面向新手的保姆级中文交互手册 [`docs/manual.html`](docs/manual.html)（含 Cloudflare Tunnel / Tailscale Funnel 注册与接入全流程）；开发者技术文档见 [`docs/README.md`](docs/README.md)。

---

## 核心能力一览

| 能力域 | 亮点说明 | 对应工具 |
| :--- | :--- | :--- |
| **工作区文件与检索** | 目录智能折叠、`ripgrep` 并发多查询（`text`/`regex`/`glob`/只读 `git`）、批量代码/Office/PDF 大纲、分页读取、`.zip` 诊断、多文件原子编辑（`dry_run` + diff + 快照回滚 + 内联验证）、受控 `win_fs` 回收站管理 | `win_list`, `win_search`, `win_outline`, `win_read`, `win_read_batch`, `win_edit`, `win_write`, `win_fs`, `win_checkpoints` |
| **命令与脚本托管** | UTF-8 强制编码、ANSI 清洗、密钥脱敏、并发多命令检查（`commands`）、框架感知日志压缩、事件驱动长等待（`wait_sec`）与单调字节游标 | `win_exec`, `win_run_python`, `win_task_status`, `win_sysinfo` |
| **系统协同与 Git** | Windows 剪贴板读写（`win_clipboard`）、只读本机探活与网页抓取（`win_fetch`）、完整三层门禁 Git 工作流（`win_git`）、服务/错误事件与 Toast 气泡提醒 | `win_git`, `win_clipboard`, `win_fetch`, `win_sysinfo`, `win_ui_act(notify)` |
| **双轨桌面遥控 (Remote)** | 默认关闭；`Observe` 只读、`Control` 租约连贯操作；**UIA 后台优先** + `PrintWindow` 截图 + **坐标级 WinRT 离线 OCR / 可选视觉代看** | `win_ui_inspect`, `win_ui_screen`, `win_ui_act` |
| **图像与安全传档** | 任意工作区图片裁剪压缩读取，**破解 Gemini Web 屏蔽图片块（默认离线 WinRT OCR，可选 Ollama/Gemini 视觉代看）**；HMAC 签名临时下载 | `win_read_image`, `win_create_transfer_url` |
| **Android ADB 桥接** | 只读态直接查看设备/`logcat`/`dumpsys`/UI 树/截屏；写入/控制操作受 L0–L3 与 `su` 防护门禁约束 | `win_adb` |
| **本地 Agent 省额委派 (v0.3.0)** | `wincontrol delegate / wait / doctor / install-rule`（优先适配 Antigravity & Codex），支持 **MCP 实时双工 + 无 DevMode 显式降级打包**、仓库外 `git worktree` 隔离、出网密钥脱敏、主浏览器 `/u/7` 槽位兼容与托盘 `Allow/Deny` 一键置顶联动 | `win_get_pending_task`, `win_report_task_done`, `wincontrol.bat`, `local_mcp_bridge.py` |
| **按账号实时监控** | 按 **Gemini Web 账号**分组展示在线状态、已使用的中文服务模块（手机调试/文件读写/命令脚本/桌面遥控）、正在执行的动作与最近命令流水；老连接支持一键「绑定账号」，新账号支持生成专属 URL | 原生控制台 **「活跃连接」** / **「委派与账号池」** 页签 |

---

## 系统架构全景

```mermaid
flowchart LR
    subgraph Cloud["云端客户端 (Gemini Web Tasks / MCP Clients)"]
        T1["Gemini Task #1<br/>/s/&lt;token&gt;/c/research/mcp"]
        T2["Gemini Task #2<br/>/s/&lt;token&gt;/c/android/mcp"]
        TN["更多 Task...<br/>/s/&lt;token&gt;/mcp"]
    end

    subgraph Edge["Cloudflare Zero Trust"]
        CF["HTTPS Edge + Tunnel"]
    end

    subgraph Host["本地 Windows 主机 (127.0.0.1)"]
        CFD["bin/cloudflared.exe<br/>HTTP/2 加密出站隧道"]
        SRV["server.py (8767)<br/>ASGI 鉴权 / 速率封禁 / 客户端追踪<br/>22 个 MCP Tools + 坐标OCR + 自动快照"]
        TRAY["tray_app.py (原生托盘 GUI)<br/>权限热切换 / 30s 审批弹窗<br/>活跃连接面板 / 实时日志"]
        CFG[("config.json<br/>.logs/ & audit.log")]
    end

    T1 & T2 & TN -->|HTTPS| CF
    CF <-->|出站隧道| CFD
    CFD -->|127.0.0.1:8767| SRV
    TRAY <-->|"本机回环 /_internal/clients<br/>(拒绝一切代理头)"| SRV
    TRAY <-->|热读写配置 & 审批文件| CFG
    SRV <-->|读取策略 & 写入日志| CFG
```

---

## 文档导航：操作手册 vs 技术 Wiki

### 面向所有用户（保姆级操作手册 · 内置于桌面客户端「操作手册」按钮）

| 章节 | 内容简介 |
| :--- | :--- |
| **[一、认识界面与 3 分钟上手](docs/manual/01-quick-start.md)** | 启动方式、托盘圆点颜色含义、4 个页签速览 |
| **[二、打通公网 (Cloudflare / Tailscale Funnel)](docs/manual/02-tunnel-cloudflare-tailscale.md)** | 有域名用 Cloudflare、零域名用 Tailscale Funnel 免费注册与配置全步骤 |
| **[三、接入 Gemini 账号（单/多账号）](docs/manual/03-connect-gemini.md)** | 生成账号专属 URL、Gemini 网页填写步骤、老连接「绑定账号」 |
| **[四、安全开关与桌面遥控](docs/manual/04-safety-and-controls.md)** | 日常黄金权限组合、30 秒审批弹窗怎么看、遥控急停与密钥轮换 |
| **[五、高频玩法与提示词模板](docs/manual/05-daily-scenarios.md)** | 读长文档/ZIP、跑脚本、ADB 调手机、桌面遥控直接抄作业 |
| **[六、常见问题 10 秒排障](docs/manual/06-faq.md)** | 红黄灯、连不上、Blocked 拦截与退出自启速查 |

### 面向开发者（技术 Wiki）

| 章节 | 内容简介 |
| :--- | :--- |
| **[Wiki 总目录](docs/README.md)** | 按角色划分的阅读路线图与完整文档索引 |
| **[01. 系统架构与数据流](docs/architecture.md)** | 组件分层、ASGI 鉴权与追踪链路、双进程无黑框托管模型、文件目录结构 |
| **[02. 安装部署与 Gemini 接入指南](docs/setup-and-gemini.md)** | 环境准备、Cloudflare Tunnel 配置、Gemini Web Task 接入步骤与专属 URL 命名 |
| **[03. 安全模型与纵深防御](docs/security-model.md)** | L0–L3 四档权限、L3 临时租约、L2 命令守卫、30s 桌面审批弹窗、脱敏与防爆破 |
| **[04. 多客户端连接监控指南](docs/multi-client-monitor.md)** | 三层身份识别机制、4 态状态机、多 Task 扩展策略与已知协议边界 |
| **[05. MCP 工具参考手册](docs/tools-reference.md)** | 全部 18 个工具的完整参数、权限要求与 Token 优化最佳实践 |
| **[06. 日常运维、日志与排障 FAQ](docs/operations-and-troubleshooting.md)** | 托盘控制台操作、日志轮转与过滤、隧道自愈机制与高频问题排查 |

---

## 5 分钟快速上手

1. **准备配置**：复制 [`config.example.json`](config.example.json) 为 `config.json`，填入：
   - `public_url`：你的 Cloudflare Tunnel 公网域名（如 `https://win-mcp.example.com`）
   - `bearer_token`：长随机密钥（也可启动控制台后在「连接与安全设置」点击 **轮换** 自动生成）
   - `cloudflare_tunnel_token`：Cloudflare Zero Trust 颁发的 Tunnel Token
   - `default_root` / `allowed_roots`：允许 AI 访问的本地目录白名单
2. **静默启动**：双击 [`launch-silent.vbs`](launch-silent.vbs)（无黑框同时启动 MCP 服务、隧道与常驻托盘），或双击 [`WinControl MCP 控制台.lnk`](WinControl%20MCP%20%E6%8E%A7%E5%88%B6%E5%8F%B0.lnk) 打开控制台。
3. **接入 Gemini Web Task**：
   - 单个接入：在「控制台与权限」点击 **复制 Gemini MCP URL**（格式 `https://<域名>/s/<token>/mcp`）。
   - 多账号/多 Task 接入（**推荐**）：在 **「活跃连接」** 页签点击 **+ 生成账号专属 URL**，输入 Gemini 账号名与可选用途（格式 `https://<域名>/s/<token>/a/<账号名>/mcp` 或 `.../a/<账号名>/t/<用途>/mcp`），同一账号下的多个任务会自动归类在同一账号卡片内。
   - 在 Gemini Web 中添加 MCP 连接时，直接粘贴该 URL（认证方式选无额外 Header，密钥已安全嵌入 HTTPS 路径并全链路日志脱敏）。
4. **验证运行**：运行 `.\status.ps1` 检查健康状态与进程，或运行 `.\.venv\Scripts\python.exe .\test_mcp_smoke.py` 执行 18 项端到端回归测试。

---

## 常用脚本速查

| 文件 | 作用 |
| :--- | :--- |
| `launch-silent.vbs` | 无黑框静默拉起 `server.py`、`cloudflared.exe` 与最小化托盘 `tray_app.py`（开机自启入口） |
| `open-admin.vbs` | 打开或唤醒原生桌面控制台窗口（单实例自动置顶） |
| `start-all.ps1` | 仅启动/恢复 `server.py` 与 `cloudflared.exe`（含 DNS SRV 就绪探测与退避重试） |
| `stop-all.ps1` | 停止 `server.py` 与 `cloudflared.exe`（传入 `-IncludeTray` 时同时关闭托盘） |
| `status.ps1` | 查询 `/health` 健康状态及 `server.py` / `tray_app.py` / `cloudflared.exe` 进程状态 |
| `install-autostart.ps1` | 注册当前用户登录时自动触发的 Windows 计划任务 `WinControl_MCP_Autostart` |
| `test_mcp_smoke.py` | 18 项全链路功能、安全边界与多客户端追踪自动化冒烟测试 |
| `scripts/build_wiki_html.py` | 将 `docs/*.md` 重新编译为单页离线可视化手册 `docs/wiki.html` |
