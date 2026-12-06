"""[DEPRECATED] Legacy local-only web management console (127.0.0.1:8768).

Replaced by the native desktop GUI & system tray (`tray_app.py`) since v0.2.0.
Kept only for backward reference; do not run alongside `tray_app.py`.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import psutil
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_DIR = BASE_DIR / ".logs"
AUDIT_LOG = BASE_DIR / "audit.log"
CREATE_NO_WINDOW = 0x08000000
TASK_NAME = "WinControl_MCP_Autostart"


def _read_cfg() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        return {}
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _write_cfg(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _find_service_pids() -> dict[str, list[int]]:
    mcp_pids: list[int] = []
    cf_pids: list[int] = []
    base_low = str(BASE_DIR).lower()
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (p.info["name"] or "").lower()
            cmd = " ".join(p.info["cmdline"] or []).lower()
            if "python" in name and "wincontrol_mcp" in cmd and "server.py" in cmd and "admin_server.py" not in cmd:
                mcp_pids.append(p.info["pid"])
            elif name == "cloudflared.exe" and (base_low in cmd or "wincontrol_mcp" in cmd or "--token" in cmd):
                if base_low in cmd or "wincontrol_mcp" in cmd:
                    cf_pids.append(p.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return {"mcp_pids": mcp_pids, "cloudflared_pids": cf_pids}


def _check_mcp_health(host: str, port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://{host}:{port}/health", timeout=1.5) as r:
            data = json.loads(r.read().decode("utf-8"))
            return data.get("status") == "ok"
    except Exception:
        return False


def _check_autostart() -> bool:
    res = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )
    return res.returncode == 0


def _run_ps_file(filename: str) -> tuple[int, str]:
    script = BASE_DIR / filename
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=CREATE_NO_WINDOW,
    )
    out = (res.stdout + "\n" + res.stderr).strip()
    return res.returncode, out


def api_status(_: Request) -> JSONResponse:
    cfg = _read_cfg()
    host = str(cfg.get("bind_host", "127.0.0.1"))
    port = int(cfg.get("bind_port", 8767))
    pids = _find_service_pids()
    mcp_ok = _check_mcp_health(host, port)
    cf_token = str(cfg.get("cloudflare_tunnel_token", ""))
    public_url = str(cfg.get("public_url", "")).strip()
    bearer_token = str(cfg.get("bearer_token", ""))
    if public_url:
        endpoint = f"{public_url.rstrip('/')}/s/{bearer_token}/mcp" if bearer_token else f"{public_url.rstrip('/')}/mcp"
    else:
        endpoint = f"http://{host}:{port}/mcp"

    return JSONResponse({
        "mcp_online": mcp_ok,
        "mcp_pids": pids["mcp_pids"],
        "cloudflared_online": len(pids["cloudflared_pids"]) > 0,
        "cloudflared_pids": pids["cloudflared_pids"],
        "autostart_enabled": _check_autostart(),
        "read_only_mode": bool(cfg.get("read_only_mode", False)),
        "endpoint_url": endpoint,
        "config": {
            "bind_host": host,
            "bind_port": port,
            "public_url": public_url,
            "bearer_token": bearer_token,
            "cloudflare_tunnel_token": cf_token,
            "default_root": str(cfg.get("default_root", "")),
            "allowed_roots": cfg.get("allowed_roots", []),
            "max_sync_timeout_sec": int(cfg.get("max_sync_timeout_sec", 45)),
            "read_only_mode": bool(cfg.get("read_only_mode", False)),
        },
    })


async def api_config(request: Request) -> JSONResponse:
    body = await request.json()
    cfg = _read_cfg()

    if body.get("regenerate_bearer"):
        cfg["bearer_token"] = "wk_" + secrets.token_urlsafe(32)
    if "public_url" in body:
        cfg["public_url"] = str(body["public_url"]).strip()
    if "cloudflare_tunnel_token" in body:
        cfg["cloudflare_tunnel_token"] = str(body["cloudflare_tunnel_token"]).strip()
    if "default_root" in body and str(body["default_root"]).strip():
        cfg["default_root"] = str(body["default_root"]).strip()
    if "allowed_roots" in body and isinstance(body["allowed_roots"], list):
        roots = [str(x).strip() for x in body["allowed_roots"] if str(x).strip()]
        if roots:
            cfg["allowed_roots"] = roots
    if "max_sync_timeout_sec" in body:
        cfg["max_sync_timeout_sec"] = max(5, min(int(body["max_sync_timeout_sec"]), 60))
    if "read_only_mode" in body:
        cfg["read_only_mode"] = bool(body["read_only_mode"])

    _write_cfg(cfg)
    msg = "只读模式已实时生效（无需重启）。" if list(body.keys()) == ["read_only_mode"] else "配置已保存，如修改了 Token 或白名单请点击“重启服务”使其生效。"
    return JSONResponse({"ok": True, "message": msg})


async def api_action(request: Request) -> JSONResponse:
    body = await request.json()
    act = str(body.get("action", "")).strip().lower()
    if act == "start":
        rc, out = await asyncio.to_thread(_run_ps_file, "start-all.ps1")
    elif act == "stop":
        rc, out = await asyncio.to_thread(_run_ps_file, "stop-all.ps1")
    elif act == "restart":
        await asyncio.to_thread(_run_ps_file, "stop-all.ps1")
        rc, out = await asyncio.to_thread(_run_ps_file, "start-all.ps1")
    elif act == "enable_autostart":
        rc, out = await asyncio.to_thread(_run_ps_file, "install-autostart.ps1")
    elif act == "disable_autostart":
        res = await asyncio.to_thread(
            subprocess.run,
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        rc, out = res.returncode, (res.stdout + res.stderr).strip()
    else:
        return JSONResponse({"ok": False, "message": f"Unknown action: {act}"}, status_code=400)

    return JSONResponse({"ok": rc == 0, "message": out or f"Action '{act}' finished (rc={rc})."})


def api_logs(request: Request) -> JSONResponse:
    src = request.query_params.get("source", "audit")
    path_map = {
        "audit": AUDIT_LOG,
        "cloudflared": LOG_DIR / "cloudflared.log",
        "server": LOG_DIR / "server.log",
    }
    target = path_map.get(src, AUDIT_LOG)
    if not target.is_file():
        return JSONResponse({"lines": ["(暂无日志)"]})
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()[-120:]
    return JSONResponse({"lines": lines})


DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>WinControl MCP 控制台</title>
<style>
  :root {
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8; --accent: #38bdf8;
    --ok: #22c55e; --warn: #f59e0b; --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Segoe UI", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); padding: 20px; }
  .wrap { max-width: 980px; margin: 0 auto; display: grid; gap: 16px; }
  header { display: flex; justify-content: space-between; align-items: center; }
  h1 { margin: 0; font-size: 20px; font-weight: 600; }
  .sub { color: var(--muted); font-size: 13px; margin-top: 4px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }
  .card h2 { margin: 0 0 12px; font-size: 15px; color: #f8fafc; }
  .badge { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #0f172a; border: 1px solid var(--border); }
  .dot { width: 8px; height: 8px; border-radius: 50%; }
  .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
  .dot.err { background: var(--err); }
  .dot.warn { background: var(--warn); }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  label { display: block; font-size: 12px; color: var(--muted); margin: 10px 0 4px; }
  input, textarea { width: 100%; background: #0f172a; color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-family: Consolas, monospace; font-size: 13px; }
  textarea { resize: vertical; min-height: 68px; }
  button { background: #334155; color: #f8fafc; border: 1px solid #475569; border-radius: 8px; padding: 7px 13px; font-size: 13px; cursor: pointer; transition: .15s; }
  button:hover { background: #475569; }
  button.primary { background: #0284c7; border-color: #0ea5e9; }
  button.primary:hover { background: #0369a1; }
  button.danger { background: #991b1b; border-color: #dc2626; }
  button.danger:hover { background: #b91c1c; }
  pre { margin: 0; background: #0b1220; border: 1px solid var(--border); border-radius: 8px; padding: 10px; font-size: 12px; line-height: 1.45; max-height: 240px; overflow: auto; color: #cbd5e1; white-space: pre-wrap; word-break: break-all; }
  .toast { position: fixed; right: 20px; bottom: 20px; background: #0284c7; color: #fff; padding: 10px 16px; border-radius: 8px; font-size: 13px; display: none; box-shadow: 0 8px 24px rgba(0,0,0,.4); }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>WinControl MCP 本地控制台</h1>
      <div class="sub">仅监听 127.0.0.1:8768（与公网隧道端口 8767 物理隔离）</div>
    </div>
    <div class="row">
      <button class="primary" onclick="doAction('start')">启动全部</button>
      <button onclick="doAction('restart')">重启生效</button>
      <button class="danger" onclick="doAction('stop')">停止全部</button>
    </div>
  </header>

  <div class="grid">
    <div class="card">
      <h2>MCP 服务 (127.0.0.1:8767)</h2>
      <div class="badge"><span id="mcpDot" class="dot err"></span><span id="mcpText">检测中...</span></div>
      <div class="sub" id="mcpPid" style="margin-top:8px;">PID: -</div>
    </div>
    <div class="card">
      <h2>Cloudflare Tunnel 隧道</h2>
      <div class="badge"><span id="cfDot" class="dot warn"></span><span id="cfText">检测中...</span></div>
      <div class="sub" id="cfPid" style="margin-top:8px;">PID: -</div>
    </div>
    <div class="card">
      <h2>开机自启任务</h2>
      <div class="row" style="justify-content:space-between;">
        <div class="badge"><span id="autoDot" class="dot warn"></span><span id="autoText">检测中...</span></div>
        <button id="autoBtn" onclick="toggleAutostart()">切换</button>
      </div>
    </div>
    <div class="card">
      <h2>远程权限模式（热生效）</h2>
      <div class="row" style="justify-content:space-between;">
        <div class="badge"><span id="roDot" class="dot ok"></span><span id="roText">检测中...</span></div>
        <button id="roBtn" onclick="toggleReadOnly()">切换</button>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>Gemini Web 接入信息 & Cloudflare Tunnel 配置</h2>
    <label>Gemini Web MCP Endpoint URL</label>
    <div class="row">
      <input id="endpointUrl" readonly style="flex:1;" />
      <button onclick="copyField('endpointUrl')">复制 URL</button>
    </div>

    <label>Authorization Bearer Token（防泄露保护）</label>
    <div class="row">
      <input id="bearerToken" type="password" readonly style="flex:1;" />
      <button onclick="toggleSecret('bearerToken')">显示/隐藏</button>
      <button onclick="copyField('bearerToken')">复制 Token</button>
      <button onclick="regenToken()">轮换新 Token</button>
    </div>

    <label>公网域名根地址（例如 https://win-mcp.yourdomain.com）</label>
    <input id="publicUrl" placeholder="https://win-mcp.yourdomain.com" />

    <label>Cloudflare Tunnel Token（Zero Trust 后台复制的长 Token）</label>
    <div class="row">
      <input id="cfToken" type="password" placeholder="粘贴 eyJ... 开头的 Tunnel Token" style="flex:1;" />
      <button onclick="toggleSecret('cfToken')">显示/隐藏</button>
    </div>

    <div class="grid" style="margin-top:6px;">
      <div>
        <label>允许访问的工作区目录白名单（每行一个路径）</label>
        <textarea id="allowedRoots"></textarea>
      </div>
      <div>
        <label>默认工作目录 (default_root)</label>
        <input id="defaultRoot" />
        <label>单条命令同步等待上限（秒，建议 15~45，超时自动转后台）</label>
        <input id="syncTimeout" type="number" min="5" max="60" />
      </div>
    </div>

    <div class="row" style="margin-top:14px; justify-content:flex-end;">
      <button class="primary" onclick="saveConfig()">保存配置</button>
      <button onclick="saveAndRestart()">保存并重启服务</button>
    </div>
  </div>

  <div class="card">
    <div class="row" style="justify-content:space-between; margin-bottom:10px;">
      <h2 style="margin:0;">运行与审计日志</h2>
      <div class="row">
        <button onclick="loadLogs('audit')">调用审计 (audit.log)</button>
        <button onclick="loadLogs('cloudflared')">隧道日志 (cloudflared)</button>
        <button onclick="loadLogs('server')">服务日志 (server)</button>
      </div>
    </div>
    <pre id="logBox">加载中...</pre>
  </div>
</div>
<div id="toast" class="toast"></div>

<script>
let currentLog = 'audit';
let autostartOn = false;
let readOnlyOn = false;

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  setTimeout(() => { el.style.display = 'none'; }, 3200);
}

function toggleSecret(id) {
  const el = document.getElementById(id);
  el.type = el.type === 'password' ? 'text' : 'password';
}

async function copyField(id) {
  const val = document.getElementById(id).value;
  await navigator.clipboard.writeText(val);
  toast('已复制到剪贴板');
}

async function refreshStatus() {
  const r = await fetch('/api/status');
  const d = await r.json();
  document.getElementById('mcpDot').className = 'dot ' + (d.mcp_online ? 'ok' : 'err');
  document.getElementById('mcpText').textContent = d.mcp_online ? '在线运行中' : '未运行';
  document.getElementById('mcpPid').textContent = 'PID: ' + (d.mcp_pids.join(', ') || '-');

  document.getElementById('cfDot').className = 'dot ' + (d.cloudflared_online ? 'ok' : 'warn');
  document.getElementById('cfText').textContent = d.cloudflared_online ? '隧道已连接' : '未启动';
  document.getElementById('cfPid').textContent = 'PID: ' + (d.cloudflared_pids.join(', ') || '-');

  autostartOn = d.autostart_enabled;
  document.getElementById('autoDot').className = 'dot ' + (autostartOn ? 'ok' : 'warn');
  document.getElementById('autoText').textContent = autostartOn ? '已开启登录自启' : '未开启';
  document.getElementById('autoBtn').textContent = autostartOn ? '取消自启' : '开启自启';

  readOnlyOn = !!d.read_only_mode;
  document.getElementById('roDot').className = 'dot ' + (readOnlyOn ? 'warn' : 'ok');
  document.getElementById('roText').textContent = readOnlyOn ? '只读锁定 (禁止写入/执行)' : '完整模式 (读写+执行)';
  document.getElementById('roBtn').textContent = readOnlyOn ? '恢复完整模式' : '切为只读锁定';

  document.getElementById('endpointUrl').value = d.endpoint_url;
  document.getElementById('bearerToken').value = d.config.bearer_token;
  if (!document.activeElement || document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') {
    document.getElementById('publicUrl').value = d.config.public_url || '';
    document.getElementById('cfToken').value = d.config.cloudflare_tunnel_token || '';
    document.getElementById('allowedRoots').value = (d.config.allowed_roots || []).join('\\n');
    document.getElementById('defaultRoot').value = d.config.default_root || '';
    document.getElementById('syncTimeout').value = d.config.max_sync_timeout_sec || 45;
  }
}

async function saveConfig(silent = false) {
  const roots = document.getElementById('allowedRoots').value.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
  const payload = {
    public_url: document.getElementById('publicUrl').value.trim(),
    cloudflare_tunnel_token: document.getElementById('cfToken').value.trim(),
    default_root: document.getElementById('defaultRoot').value.trim(),
    allowed_roots: roots,
    max_sync_timeout_sec: parseInt(document.getElementById('syncTimeout').value || '45', 10),
  };
  const r = await fetch('/api/config', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
  const d = await r.json();
  if (!silent) toast(d.message);
  await refreshStatus();
}

async function saveAndRestart() {
  await saveConfig(true);
  await doAction('restart');
}

async function regenToken() {
  if (!confirm('轮换 Bearer Token 后，Gemini Web 端也需要同步更新新 Token，确认继续？')) return;
  const r = await fetch('/api/config', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({regenerate_bearer: true}) });
  const d = await r.json();
  toast(d.message);
  await refreshStatus();
}

async function doAction(action) {
  toast('正在执行: ' + action + ' ...');
  const r = await fetch('/api/action', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({action}) });
  const d = await r.json();
  toast(d.message);
  setTimeout(refreshStatus, 800);
}

async function toggleAutostart() {
  await doAction(autostartOn ? 'disable_autostart' : 'enable_autostart');
}

async function toggleReadOnly() {
  const r = await fetch('/api/config', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({read_only_mode: !readOnlyOn}),
  });
  const d = await r.json();
  toast(d.message);
  await refreshStatus();
}

async function loadLogs(src) {
  currentLog = src || currentLog;
  const r = await fetch('/api/logs?source=' + encodeURIComponent(currentLog));
  const d = await r.json();
  const box = document.getElementById('logBox');
  box.textContent = (d.lines || []).join('\\n');
  box.scrollTop = box.scrollHeight;
}

refreshStatus();
loadLogs('audit');
setInterval(() => { refreshStatus(); loadLogs(); }, 5000);
</script>
</body>
</html>
"""


async def index(_: Request) -> HTMLResponse:
    return HTMLResponse(DASHBOARD_HTML)


_starlette_app = Starlette(
    routes=[
        Route("/", index),
        Route("/api/status", api_status),
        Route("/api/config", api_config, methods=["POST"]),
        Route("/api/action", api_action, methods=["POST"]),
        Route("/api/logs", api_logs),
    ]
)

_ADMIN_PORT = int(_read_cfg().get("admin_port", 8768))
_ALLOWED_HOSTS = {f"127.0.0.1:{_ADMIN_PORT}", f"localhost:{_ADMIN_PORT}"}
_ALLOWED_ORIGINS = {f"http://127.0.0.1:{_ADMIN_PORT}", f"http://localhost:{_ADMIN_PORT}"}


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """CSRF & DNS-rebinding guard: only allow local loopback Host and same-origin POST."""
    if scope["type"] == "http":
        headers = dict(scope.get("headers", []))
        host = headers.get(b"host", b"").decode("latin-1").strip().lower()
        if host not in _ALLOWED_HOSTS:
            resp = JSONResponse({"error": "Forbidden host"}, status_code=403)
            await resp(scope, receive, send)
            return

        if scope.get("method", "GET").upper() not in ("GET", "HEAD", "OPTIONS"):
            origin = headers.get(b"origin", b"").decode("latin-1").strip().lower()
            referer = headers.get(b"referer", b"").decode("latin-1").strip().lower()
            if origin and origin not in _ALLOWED_ORIGINS:
                resp = JSONResponse({"error": "Forbidden cross-origin request"}, status_code=403)
                await resp(scope, receive, send)
                return
            if referer and not any(referer.startswith(o) for o in _ALLOWED_ORIGINS):
                resp = JSONResponse({"error": "Forbidden cross-site referer"}, status_code=403)
                await resp(scope, receive, send)
                return

    await _starlette_app(scope, receive, send)


if __name__ == "__main__":
    if sys.stdout is None or sys.stderr is None:
        _adm_log = (LOG_DIR / "admin.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = _adm_log
        if sys.stderr is None:
            sys.stderr = _adm_log
    uvicorn.run(app, host="127.0.0.1", port=_ADMIN_PORT, log_level="warning", log_config=None)
