# 01. 系统架构与数据流

> [← 返回 Wiki 总目录](README.md) · [下一章：安装部署与 Gemini 接入指南 →](setup-and-gemini.md)

---

## 1. 设计目标与核心原则

`WinControl_MCP` 专为 **云端 AI（特别是 Gemini Web Task）远程受控操作个人 Windows 主机** 设计，围绕四个工程原则构建：

1. **无公网暴露端口（Outbound-Only Tunnel）**：本地 MCP 服务仅监听 `127.0.0.1:8767`，通过 `cloudflared` 主动发起 HTTP/2 加密出站隧道连接 Cloudflare Edge，宿主机无需公网 IP，也无需配置路由器端口转发。
2. **默认最小权限 + 热切换（Zero-Trust & Hot-Reload）**：权限档位（`L0–L3`）、L2 白名单、桌面遥控模式（`Off/Observe/Control`）与临时租约均保存在 `config.json`，每次调用通过 `mtime` 缓存实现毫秒级热生效，无需重启服务。
3. **低耗无黑框原生托管**：后端 `server.py` 与前端 `tray_app.py` 均通过 `pythonw.exe` + `CREATE_NO_WINDOW`（`0x08000000`）静默运行，绝不在桌面残留任何终端黑框；托盘空闲轮询周期自动退避至 12 秒，几乎零 CPU 占用。
4. **控制面与数据面物理隔离**：管理控制台不是暴露在公网的 Web 页面，而是纯本地原生客户端 `tray_app.py`；仅供客户端读取监控数据的 `/_internal/*` 接口在 ASGI 层强制拦截一切非回环或带代理头请求。

---

## 2. 组件分层架构

```mermaid
flowchart TB
    subgraph External["外部网络层"]
        Client["Gemini Web Task / MCP Client"]
        CFEdge["Cloudflare Zero Trust Edge (HTTPS)"]
    end

    subgraph LocalHost["Windows 宿主机 (127.0.0.1)"]
        Tunnel["bin/cloudflared.exe<br/>(HTTP/2 Tunnel, 无窗口)"]

        subgraph Server["server.py (FastMCP + Uvicorn ASGI, 127.0.0.1:8767)"]
            Auth["ASGI 守门员<br/>• 路径密钥 /s/&lt;token&gt;/[c/&lt;label&gt;/]mcp<br/>• Bearer Header 鉴权<br/>• 失败速率封禁 (10次/分 → 封10分)"]
            Tracker["多客户端实时追踪器<br/>• 请求体非侵入解析 (4MB上限)<br/>• ContextVar 客户端归因<br/>• 响应错误态检测"]
            Internal["本机内部接口<br/>GET /_internal/clients<br/>POST /_internal/clients/clear"]
            Tools["17 个 MCP 工具集<br/>文件 / 搜索 / 命令 / UIA / ADB / 传档"]
            Guard["安全策略引擎<br/>L0-L3 / L2守卫 / 路径沙箱 / 30s桌面审批"]
        end

        subgraph Modules["功能子模块"]
            Desktop["desktop_remote.py<br/>UIA后台Pattern / PrintWindow / SendInput"]
            ADB["adb_bridge.py<br/>ADB 只读/控制桥接 + su/破坏命令拦截"]
            RG["bin/rg.exe<br/>内置 ripgrep 极速搜索引擎"]
        end

        subgraph GUI["tray_app.py (CustomTkinter + pystray)"]
            Panel["4 页签主界面<br/>控制台与权限 | 活跃连接 | 连接与安全设置 | 实时日志"]
            Popup["30s 置顶安全审批弹窗<br/>(展示来源客户端与操作详情)"]
            Tray["系统托盘图标<br/>颜色编码状态点 + 快捷菜单 + Explorer重启自愈"]
        end

        subgraph Storage["本地状态与日志"]
            Cfg[("config.json")]
            Apr[(".logs/approvals/apr_*.json")]
            Logs[(".logs/server.log & cloudflared.log<br/>audit.log")]
        end
    end

    Client -->|HTTPS| CFEdge <--> Tunnel -->|HTTP 127.0.0.1:8767| Auth
    Auth --> Tracker --> Tools
    Tools <--> Guard
    Tools --> Desktop & ADB & RG
    Guard <-->|写入pending / 轮询决策| Apr
    Popup <-->|0.5s 扫描并写入决策| Apr
    Panel <-->|本机回环 + Bearer| Internal
    Panel <-->|热读写配置| Cfg
    Guard -->|mtime热加载| Cfg
    Server --> Logs
    Panel -->|O(1) 尾部读取| Logs
```

---

## 3. 一次远程工具调用的完整生命周期

```mermaid
sequenceDiagram
    participant G as Gemini Web Task
    participant CF as Cloudflare Tunnel
    participant A as server.py (ASGI 入口)
    participant T as MCP Tool + 安全引擎
    participant UI as tray_app.py (桌面托盘)

    G->>CF: POST /s/<token>/c/research/mcp (tools/call)
    CF->>A: 转发请求 (附带 CF-Connecting-IP)
    A->>A: 校验路径 token (constant-time hmac.compare_digest)
    A->>A: 提取专属标签 research，剥离前缀为 /mcp
    A->>A: 缓冲请求体 (≤4MB) 解析 method/tool/args 摘要
    A->>A: 写入 _CLIENTS[named:research].in_flight 并设置 ContextVar
    A->>T: 透传给 FastMCP (stateless_http=True)
    T->>T: 校验路径沙箱 & 当前 L0-L3 / UI Remote 策略
    alt 需要人工提权审批
        T->>UI: 写入 .logs/approvals/apr_xxxx.json (含 client 标签)
        UI-->>UI: 蜂鸣 + 置顶弹出 30s 倒计时审批窗口
        UI->>T: 用户点击“允许本次 / 15分钟租约 / 拒绝”
    end
    T->>T: 执行操作，输出经 ANSI 清洗与密钥脱敏
    T->>T: 写入 audit.log (自动附带 [named:research] 归因)
    T-->>A: 返回 JSON-RPC 响应
    A->>A: 检查响应状态与 isError/Blocked，移除 in_flight，更新统计
    A-->>CF: HTTP 200 JSON-RPC Response
    CF-->>G: 返回结果
```

---

## 4. 关键协议与传输选型

| 项 | 选型与理由 |
| :--- | :--- |
| **MCP 传输模式** | `streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True)`。Gemini Web Task 多节点短连接并发访问时，`stateless_http=True` 彻底避免因会话漂移导致的 `404 Session not found`。 |
| **鉴权双通道** | 同时支持 `Authorization: Bearer <token>`（供本地/标准客户端使用）与路径密钥 `/s/<token>/mcp` 及 `/s/<token>/c/<label>/mcp`（专为不支持自定义 Header 的 Gemini Web 设计）。 |
| **大文件下载** | 不把大文件塞进 MCP JSON 响应，而是通过 `win_create_transfer_url` 签发带 `exp` 的 HMAC-SHA256 短期令牌（30s–3600s），由 `/transfer?token=...` 直接流式下发。 |
| **日志脱敏** | 全局 `_RedactingFormatter` + `_redact_log_text` 拦截所有日志文本，自动抹除真实 `bearer_token`、`cloudflare_tunnel_token`、`/s/[REDACTED]/` 路径密钥及 `?token=[REDACTED]` 下载令牌。 |

---

## 5. 仓库文件目录说明

```text
WinControl_MCP/
├── server.py                 # 核心 MCP 服务端、ASGI 鉴权、多客户端追踪与 17 个工具
├── tray_app.py               # 原生 CustomTkinter + pystray 桌面控制台与托盘守护
├── desktop_remote.py         # 双轨桌面遥控引擎（UIA 后台 Pattern / PrintWindow / SendInput）
├── adb_bridge.py             # Android ADB 桥接器（设备信息、UI 树、截屏、受控操作）
├── config.example.json       # 配置模板（真实密钥放在被 gitignore 的 config.json）
├── launch-silent.vbs         # 无黑框全栈启动器（拉起 server + cloudflared + 托盘）
├── open-admin.vbs            # 打开/唤醒桌面控制台窗口
├── start-all.ps1             # 服务与隧道启动脚本（含 DNS SRV 探测与重试）
├── stop-all.ps1              # 停止服务与隧道脚本（可选 -IncludeTray）
├── status.ps1                # 健康检查与进程状态查询脚本
├── install-autostart.ps1     # 注册开机登录自动启动计划任务
├── test_mcp_smoke.py         # 18 项端到端功能与安全自动化回归测试
├── bin/
│   ├── cloudflared.exe       # Cloudflare Tunnel 客户端
│   └── rg.exe                # 内置 ripgrep 搜索引擎
├── assets/                   # 托盘与窗口多分辨率品牌图标
├── scripts/
│   └── build_wiki_html.py    # 从 docs/*.md 编译离线单页可视化 Wiki 的脚本
└── docs/                     # 完整项目 Wiki（Markdown + 离线 wiki.html）
```

> **关于遗留文件 `admin_server.py`**：该文件为 v0.2.5 之前早期本地 Web 控制台（8768 端口）的历史残留，已由原生 `tray_app.py` 取代并于 v0.4.9 移除（历史代码见 Git 提交记录）。

---

> [← 返回 Wiki 总目录](README.md) · [下一章：安装部署与 Gemini 接入指南 →](setup-and-gemini.md)
