# 06. 日常运维、日志与排障 FAQ

> [← 上一章：MCP 工具参考手册](tools-reference.md) · [返回总目录](README.md)

---

## 1. 原生托盘控制台功能速览

双击 `WinControl MCP 控制台.lnk` 或托盘图标打开主窗口，界面包含顶部服务动作栏、实时状态条与 **4 个核心页签**：

| 页签 | 核心能力 |
| :--- | :--- |
| **控制台与权限** | 切换 `L0–L3` 权限档位、开启/急停「L3 临时 15分」、切换桌面遥控 `Off/Observe/Control` 与「遥控 15分」、开关 30s 桌面审批弹窗、一键复制通用 MCP URL 与打开工作区 |
| **活跃连接** | 实时监控所有已连接的 MCP 客户端状态与正在执行的工具/后台任务、生成专属命名 URL（`/s/<token>/c/<label>/mcp`）、清理离线记录 |
| **连接与安全设置** | 编辑 `public_url`、显隐/复制/轮换 `bearer_token`、配置 `cloudflare_tunnel_token`、可视化增删 `allowed_roots`、调整同步超时、勾选 L2 白名单工具与指定 `adb.exe` 路径（智能区分「热生效」与「需重启」项） |
| **实时日志** | 一键切换查看 **审计日志 (`audit.log`)**、**服务日志 (`.logs/server.log`)** 与 **隧道日志 (`.logs/cloudflared.log`)**，采用 O(1) 尾部 64 KB 读取，永不卡顿界面 |

### 系统托盘图标颜色语义

| 图标右下角圆点 | 含义 |
| :---: | :--- |
| 红色 `#ef4444` | 本地 MCP 服务（8767）离线 |
| 琥珀 `#f59e0b` | MCP 本地在线，但 `cloudflared` 公网隧道未连接 |
| 紫色 `#a855f7` | 桌面遥控处于 `Control` 激活租约中（高醒目提示） |
| 天蓝 `#38bdf8` | 服务与隧道均正常，当前处于安全档位 `L0` 或 `L1` |
| 翠绿 `#22c55e` | 服务与隧道均正常，当前处于 `L2` 或 `L3` 高效模式 |

---

## 2. 日志体系与磁盘保护

| 日志文件 | 路径 | 轮转策略 | 说明 |
| :--- | :--- | :--- | :--- |
| **审计日志** | `audit.log` | 自动按大小/会话维护 | 记录每次工具调用、客户端归因 `[client_id]`、审批请求/决策、速率封禁事件 |
| **服务日志** | `.logs/server.log` | `RotatingFileHandler` 单文件 **5 MB**，保留 1 份备份 (`.1`) | 记录服务启动参数、HTTP 访问（自动过滤 `/health` 与 `/_internal/clients` 200 轮询噪音）、异常堆栈；**强制经过 `_RedactingFormatter` 脱敏** |
| **隧道日志** | `.logs/cloudflared.log` | 启动时超过 **5 MB** 自动归档为 `.1` | 记录 Cloudflare HTTP/2 边缘连接注册、断线重连信息（GUI 自动精简格式化 JSON 日志） |
| **后台任务日志** | `.logs/t_*.log` | 服务启动时自动清理过期日志 | 保存 `win_exec` / `win_run_python` 异步任务的标准输出 |

---

## 3. 开机自启与隧道自愈机制

- **开机 DNS 就绪探测 (`start-all.ps1`)**：Windows 刚登录桌面时网络与 DNS 往往尚未就绪，`start-all.ps1` 在拉起 `cloudflared.exe` 前会循环解析 `_v2-origintunneld._tcp.argotunnel.com` 的 SRV 记录（首轮最多等待 90 秒，支持 5 次指数退避重试），彻底消除开机冷启动断隧道问题。
- **托盘 60 秒限频自愈 (`tray_app.py`)**：若检测到本地 MCP 在线、已配置 `cloudflare_tunnel_token`、用户未手动点击「停止全部」而 `cloudflared.exe` 意外退出，托盘会自动调用 `start-all.ps1` 重新拉起隧道（每 60 秒最多触发一次）。
- **Explorer 重启 / 休眠唤醒托盘自愈**：后台监测 `explorer.exe` PID 变化与系统休眠时间跳跃，自动重建系统托盘图标防止托盘“隐身”。

---

## 4. 高频排障 FAQ

### Q1：点击“生成专属连接 URL”或“复制 Gemini MCP URL”后在 Gemini 连不上？
1. 检查 `status.ps1` 或控制台状态栏，确认 **MCP (8767)** 与 **隧道** 均为绿色在线。
2. 确认 `config.json` 中的 `public_url` 填写正确（例如 `https://your-host.example.com`，不带尾部斜杠），且与 Cloudflare Zero Trust 中绑定的 Public Hostname 一致。
3. 若刚刚修改或轮换了 `bearer_token`，必须点击 **「保存并重启」** 让 `server.py` 加载新密钥，并在 Gemini 侧同步更新 URL。

### Q2：用 Python 脚本测试公网 `/health` 返回 `403 Forbidden`，但浏览器能打开？
- 这是 Cloudflare **Bot Fight Mode** 拦截了 Python `urllib` 默认的 `Python-urllib/3.x` User-Agent。为测试脚本加上常规 `User-Agent` Header 即可通过；Gemini Web 官方请求不受影响。

### Q3：为什么「活跃连接」页看不到已连接的 2 个 Gemini Task？
- `WinControl_MCP` 采用无状态 HTTP，且追踪表驻留内存：
  - 若刚刚重启过 `server.py`，需要等 Gemini Task 发起**下一次**工具调用或心跳后才会重新出现在面板中。
  - 若两个 Task 恰好落在同一 Google `/24` 网段且共用通用 URL，它们会合并在一张卡片下；请为新 Task 生成 **专属连接 URL** 即可彻底拆分。

### Q4：服务日志页为空白或提示看不到日志？
- 检查是否运行在 v0.2.10+ 版本（早期版本在 `pythonw.exe` 下存在无标准流导致日志静默的问题，已在 v0.2.10 修复）。点击「实时日志 → 打开目录」查看 `.logs/server.log` 是否存在及更新时间。

### Q5：Gemini 执行命令或点击桌面被 `Blocked`？
- 查看返回的拦截提示：
  - `Blocked (profile L0/L1/L2)`：当前权限档位不允许自动直通且审批未通过/已关闭，请在控制台临时开启 **「L3 临时 15分」** 或确认 30s 桌面审批弹窗。
  - `Blocked: UI Remote is OFF`：桌面遥控默认关闭，请切至 `Observe` 或开启 **「遥控 15分」**。
  - `Path outside allowed workspace roots`：目标路径不在 `allowed_roots` 白名单中，请在「连接与安全设置」点击 **「+ 浏览添加」** 并「保存并重启」。

### Q6：如何运行全链路自检验证？
在项目根目录执行 18 项端到端回归测试（测试会自动备份并还原你的 `config.json`）：

```powershell
.\.venv\Scripts\python.exe .\test_mcp_smoke.py
```

看到全部 `[PASS]` 且退出码为 `0` 即表示所有核心工具、安全边界与多客户端追踪功能均健康可用。

---

> [← 上一章：MCP 工具参考手册](tools-reference.md) · [返回 Wiki 总目录](README.md)
