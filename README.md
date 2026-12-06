# WinControl_MCP

面向 Gemini Web Task 的轻量级 Windows 原生 MCP Server，通过 `cloudflared` 安全隧道暴露为公网 HTTPS Streamable HTTP 服务，实现与 Antigravity 类似的远程文件读写、精确局部编辑、检索、UTF-8 PowerShell 执行与长耗时异步任务管理。

## 图形化管理界面（推荐）

双击目录下的 [WinControl MCP 控制台.lnk](file:///d:/Google/Workspace/WinControl_MCP/WinControl%20MCP%20%E6%8E%A7%E5%88%B6%E5%8F%B0.lnk) 或 [open-admin.vbs](file:///d:/Google/Workspace/WinControl_MCP/open-admin.vbs)，将以 **无地址栏独立应用窗口** 打开本地控制台（仅监听 `127.0.0.1:8768`，与公网隧道端口 `8767` 物理隔离）：
- 可视化查看 MCP 服务、`cloudflared` 隧道、开机自启状态；
- 直接复制 Gemini Web 接入 URL 与 Bearer Token（支持一键轮换新 Token）；
- 填写/保存 `public_url`、Cloudflare Tunnel Token 与工作区目录白名单；
- 一键启动 / 重启 / 停止服务，开关开机自启，实时查看审计日志与隧道日志。

## 快速启用 Cloudflare 公网隧道

1. 登录 Cloudflare Zero Trust 控制台 -> `Networks` -> `Tunnels` -> `Create a tunnel`（选择 `Cloudflared`）。
2. 复制页面给出的 Tunnel Token，填入本目录下的 `config.json` 中的 `cloudflare_tunnel_token` 字段。
3. 在该 Tunnel 的 `Public Hostname` 中添加一条路由：
   - 子域名：例如 `win-mcp.<你的域名>`
   - Service Type：`HTTP`
   - URL：`127.0.0.1:8767`
4. 双击 `launch-silent.vbs`（或在终端执行 `.\start-all.ps1`）无黑框启动服务与隧道。
5. （可选）执行 `.\install-autostart.ps1` 注册当前用户登录开机自启。

## Gemini Web 接入参数

- **Endpoint URL**：`https://win-mcp.<你的域名>/mcp`
- **认证 Header**：`Authorization: Bearer <config.json 中的 bearer_token>`

## 常用运维脚本

- `launch-silent.vbs`：无终端黑框静默启动 MCP 与隧道。
- `status.ps1`：检查服务健康状态与后台进程。
- `stop-all.ps1`：停止 `WinControl_MCP` 与对应 `cloudflared` 进程。
- `test_mcp_smoke.py`：运行本地全链路协议与安全边界冒烟测试。
