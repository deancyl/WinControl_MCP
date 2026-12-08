# 02. 安装部署与 Gemini 接入指南

> [← 上一章：系统架构与数据流](architecture.md) · [返回总目录](README.md) · [下一章：安全模型与纵深防御 →](security-model.md)

---

## 1. 环境前置要求

- **操作系统**：Windows 10 / Windows 11（64 位）
- **Python**：Python 3.11+（建议使用虚拟环境 `.venv`）
- **域名与隧道**：一个托管在 Cloudflare 的域名（免费套餐即可），用于配置 Cloudflare Zero Trust Tunnel
- **可选组件**：
  - `bin/cloudflared.exe`：Cloudflare 官方隧道二进制
  - `bin/rg.exe`：ripgrep 搜索引擎（缺失时自动回退到纯 Python 搜索）
  - `adb.exe`：如需启用 Android 设备调试（`win_adb`），可在控制台「连接与安全设置」指定路径，或让系统自动从 `PATH` / Android SDK 探测

---

## 2. 本地初始化安装

### 2.1 创建虚拟环境并安装依赖

在项目根目录下打开 PowerShell：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2.2 生成配置文件 `config.json`

复制 `config.example.json` 为 `config.json`（`config.json` 已加入 `.gitignore`，严禁提交到仓库）：

```powershell
Copy-Item config.example.json config.json
```

关键配置字段说明：

| 字段 | 必填 | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `bind_host` / `bind_port` | 是 | `127.0.0.1` / `8767` | 本地监听地址，**强烈建议保持 `127.0.0.1`**，不要绑定 `0.0.0.0` |
| `public_url` | 推荐 | `""` | Cloudflare 绑定的完整公网根地址，如 `https://win-mcp.example.com`（末尾不带 `/`） |
| `bearer_token` | 是 | 随机密钥 | 鉴权核心密钥，建议 32 字节以上随机字符串（控制台支持一键轮换） |
| `cloudflare_tunnel_token` | 公网必填 | `""` | Cloudflare Zero Trust 颁发的 Tunnel Token |
| `default_root` | 是 | `D:\Google\Gemini_Web` | 相对路径的默认工作区根目录 |
| `allowed_roots` | 是 | `[default_root]` | 允许 AI 访问的目录白名单列表；任何越界访问都会被路径沙箱拒绝 |
| `security_profile` | 是 | `"L1"` | 默认安全档位：`L0` / `L1` / `L2` / `L3` |
| `interactive_approval` | 是 | `true` | 越级操作时是否弹出 30 秒桌面人工审批窗口 |
| `ui_remote_mode` | 是 | `"off"` | 桌面遥控模式：`off` / `observe` / `control` |
| `l2_allowlist` | 否 | `["py","python","git",...]` | L2 档位允许免审批直通的可执行命令名 |
| `adb_path` | 否 | `""` | 手动指定 `adb.exe` 绝对路径，留空自动探测 |
| `max_sync_timeout_sec` | 否 | `45` | `win_exec` / `win_run_python` 同步等待上限（5–60s），超时自动转后台 |
| `max_output_chars` | 否 | `8000` | 单次工具返回字符截断上限（2000–16000），保护 AI 上下文窗口 |

---

## 3. 配置 Cloudflare Zero Trust 公网隧道

1. 登录 [Cloudflare Zero Trust 控制台](https://one.dash.cloudflare.com/)。
2. 进入左侧 **Networks → Tunnels**，点击 **Create a tunnel**，类型选择 **Cloudflared**，给隧道命名（例如 `wincontrol-mcp`）。
3. 在安装命令页面复制 `--token` 后面的长字符串，粘贴到控制台 **「连接与安全设置 → CF Tunnel Token」**（或直接写入 `config.json` 的 `cloudflare_tunnel_token`）。
4. 切换到该 Tunnel 的 **Public Hostname** 页签，点击 **Add a public hostname**：
   - **Subdomain / Domain**：例如 `thinkbook.example.com`
   - **Service Type**：`HTTP`
   - **URL**：`127.0.0.1:8767`
5. 保存后，将 `https://thinkbook.example.com` 填入 `config.json` 的 `public_url`（或在控制台保存并重启）。

### 防火墙与 Bot Fight Mode 注意事项

- 如果你的 Cloudflare 域名启用了 **Bot Fight Mode** 或严格 WAF，使用 Python `urllib` 默认 UA 探测公网 `/health` 可能收到 `403`；这不影响 Gemini Web 官方出口正常访问，如需自测脚本探测请附带常规 `User-Agent` Header。
- 强烈建议在 Cloudflare 侧 **不要** 关闭 TLS（保持 Full/HTTPS），确保路径中的 `/s/<token>/` 全程处于 TLS 加密传输中。

---

## 4. 启动服务与设置开机自启

### 日常启动方式

- **无黑框全栈启动（推荐）**：双击 `launch-silent.vbs`
  - 自动在后台静默运行 `start-all.ps1`（拉起 `server.py` 与 `cloudflared.exe`）
  - 同时拉起最小化到系统托盘的 `tray_app.py --minimized`
- **打开/唤醒控制台界面**：双击 `WinControl MCP 控制台.lnk` 或 `open-admin.vbs`（如果已在托盘运行，不会重复启动第二实例，而是自动把现有窗口置顶弹出）
- **开启开机自启**：
  - 方式一：在原生控制台顶部状态栏直接点击 **「开机自启: 未开启」** 按钮切换。
  - 方式二：运行 `.\install-autostart.ps1` 注册计划任务 `WinControl_MCP_Autostart`。

### 本地验证

执行健康与进程检查：

```powershell
.\status.ps1
```

正常输出应显示 `[HEALTH] {"status":"ok","service":"WinControl_MCP"}`，并列出 `server.py`、`tray_app.py` 与 `cloudflared.exe` 三个进程。

---

## 5. 在 Gemini Web Task 中接入 MCP

由于 Gemini Web Task 配置远程 MCP 时通常只需要一个 HTTPS URL（不方便或不支持配置自定义 `Authorization` Header），`WinControl_MCP` 专门提供了**路径密钥鉴权**与**专属客户端命名路径**两种接入 URL：

### 方式 A：按 Gemini 账号生成专属 URL（多账号 / 多 Task 强烈推荐）

1. 打开 WinControl 原生控制台，切换到 **「活跃连接」** 页签。
2. 点击右上角 **「+ 生成账号专属 URL」**。
3. 填写 **Gemini 账号名称**（例如 `主号`、`工作号`、`alice@gmail`）和可选的 **任务/用途备注**（例如 `手机调试`、`代码助手`）。
4. 程序会自动生成并复制如下格式的 URL 到剪贴板：
   ```text
   https://<你的域名>/s/<bearer_token>/a/<账号名>/mcp
   或（带任务区分）：
   https://<你的域名>/s/<bearer_token>/a/<账号名>/t/<用途>/mcp
   ```
5. 在 Gemini Web 的 MCP 配置界面粘贴该 URL 保存即可。同一账号下配置多个不同用途的 URL，控制台会自动合并展示在同一个 **👤 账号大卡片** 下面，并在卡片内列出该账号正在使用的服务和最近命令！

> **老连接免改 URL 技巧**：如果现有 Gemini 已经用通用 URL 连上了，不需要立刻去网页修改——直接在「活跃连接」卡片右上角点 **「绑定账号」**，填写对应 Gemini 账号名即可永久记住（保存在本地 `config.json` 的 `client_aliases` 中，重启不丢失）。

### 方式 B：通用 URL（单客户端或快速临时接入）

- 在控制台 **「控制台与权限」** 点击 **「复制 Gemini MCP URL」**，获取：
  ```text
  https://<你的域名>/s/<bearer_token>/mcp
  ```
- 接入后服务端会自动按来源网段（`/24`）或 `Mcp-Session-Id` 识别展示。

### 方式 C：标准 MCP 客户端（支持 Bearer Header）

对于 Claude Desktop、Cursor、Antigravity 或自研脚本等支持自定义请求头的客户端，也可以使用标准路径 + Header 方式：
- **URL**：`https://<你的域名>/mcp`（或本地 `http://127.0.0.1:8767/mcp`）
- **Header**：`Authorization: Bearer <bearer_token>`
- 可选通过 Query 参数指定名称：`https://<你的域名>/mcp?client=my-agent`

---

> [← 上一章：系统架构与数据流](architecture.md) · [返回总目录](README.md) · [下一章：安全模型与纵深防御 →](security-model.md)
