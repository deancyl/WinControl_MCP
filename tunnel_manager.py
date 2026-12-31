"""Unified Tunnel Manager for WinControl_MCP v0.5.4.

Supports:
- cf_named_local: CLI-managed Cloudflare Named Tunnel (zero Zero Trust dashboard clicks)
- cf_token: Legacy remotely-managed Cloudflare Tunnel (--token)
- cf_quick: Ephemeral Cloudflare Quick Tunnel (*.trycloudflare.com)
- tailscale_funnel: Zero-domain permanent HTTPS via Tailscale Funnel
- custom_external: User-managed reverse proxy / custom public HTTPS URL
- unconfigured: No public tunnel configured yet

Security contract:
- Never log, decode, or expose cert.pem apiToken, tunnel secrets, or credentials JSON.
- All local subprocesses use CREATE_NO_WINDOW on Windows.
- Tailscale CLI probes are cached (12s TTL, thread-safe) so 2s UI polling never spams CLI.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import psutil

from runtime_common import (
    APP_VERSION as _APP_VERSION,
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    DETACHED_PROCESS,
    NO_PROXY_OPENER as _NO_PROXY_OPENER,
)

VALID_TUNNEL_MODES: tuple[str, ...] = (
    "unconfigured",
    "cf_named_local",
    "cf_token",
    "cf_quick",
    "tailscale_funnel",
    "custom_external",
)

TUNNEL_MODE_LABELS: dict[str, str] = {
    "unconfigured": "未配置",
    "cf_named_local": "Cloudflare 域名全自动",
    "cf_token": "Cloudflare 密钥模式",
    "cf_quick": "Cloudflare 临时体验",
    "tailscale_funnel": "Tailscale 免费永久地址",
    "custom_external": "自定义外部地址",
}

_TS_CACHE_TTL_SEC = 12.0
_TS_CACHE_LOCK = threading.Lock()
_TS_CACHE_DATA: dict[str, Any] | None = None
_TS_CACHE_PORT: int = -1
_TS_CACHE_MONO: float = 0.0

_QUICK_URL_RE = re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com", re.IGNORECASE)
_CF_TOKEN_RE = re.compile(r"(eyJ[A-Za-z0-9_\-=]{40,})")
_TS_CONSENT_RE = re.compile(r"https://login\.tailscale\.com/[^\s<>\"']+", re.IGNORECASE)
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_QUICK_LOG_NAME = "cloudflared_quick.log"
_NAMED_LOG_NAME = "cloudflared.log"
_QUICK_PID_NAME = "quick_tunnel.pid"


# ---------------------------------------------------------------------------
# Config & smart-paste helpers
# ---------------------------------------------------------------------------

def infer_tunnel_mode(cfg: dict[str, Any] | None) -> str:
    """Infer tunnel_mode with 100% backward compatibility for legacy config.json."""
    data = cfg if isinstance(cfg, dict) else {}
    explicit = str(data.get("tunnel_mode", "") or "").strip()
    if explicit in VALID_TUNNEL_MODES:
        return explicit
    cf_tok = str(data.get("cloudflare_tunnel_token", "") or "").strip()
    if len(cf_tok) > 10:
        return "cf_token"
    pub = str(data.get("public_url", "") or "").strip()
    if pub:
        return "custom_external"
    return "unconfigured"


def extract_cf_token(raw: str) -> str:
    """Extract raw base64 Cloudflare tunnel token from pasted CLI commands or quotes."""
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _CF_TOKEN_RE.search(s)
    if m:
        return m.group(1).strip()
    return s.strip().strip('"').strip("'")


def normalize_public_url(raw: str) -> str:
    """Normalize a pasted public URL down to scheme://host[:port] with no trailing slash/path."""
    s = str(raw or "").strip().strip('"').strip("'")
    if not s:
        return ""
    # Strip trailing whitespace/punctuation
    s = s.rstrip("/")
    if not re.match(r"^https?://", s, re.IGNORECASE):
        if s.startswith(("127.0.0.1", "localhost")):
            s = f"http://{s}"
        else:
            s = f"https://{s}"
    try:
        parts = urllib.parse.urlsplit(s)
        if not parts.netloc:
            return s.rstrip("/")
        scheme = parts.scheme.lower()
        host_port = parts.netloc.rstrip(".")
        return f"{scheme}://{host_port}"
    except ValueError:
        return s.rstrip("/")


def cf_runtime_dir(base_dir: Path | str) -> Path:
    return Path(base_dir) / ".runtime" / "cf"


def cf_cert_path(base_dir: Path | str) -> Path:
    return cf_runtime_dir(base_dir) / "cert.pem"


def cf_config_path(base_dir: Path | str) -> Path:
    return cf_runtime_dir(base_dir) / "config.yml"


def quick_log_path(base_dir: Path | str) -> Path:
    return Path(base_dir) / ".logs" / _QUICK_LOG_NAME


def named_log_path(base_dir: Path | str) -> Path:
    return Path(base_dir) / ".logs" / _NAMED_LOG_NAME


def quick_pid_path(base_dir: Path | str) -> Path:
    return Path(base_dir) / ".runtime" / _QUICK_PID_NAME


def find_cloudflared_exe(base_dir: Path | str) -> str | None:
    bundled = Path(base_dir) / "bin" / "cloudflared.exe"
    if bundled.is_file():
        return str(bundled)
    return shutil.which("cloudflared")


# ---------------------------------------------------------------------------
# Process classification & isolation (Named vs Quick)
# ---------------------------------------------------------------------------

def classify_cloudflared_cmdline(cmdline: str, base_dir: Path | str | None = None) -> str:
    """Classify a cloudflared command line as 'quick', 'named', or 'other'."""
    low = str(cmdline or "").lower()
    if not low:
        return "other"
    belongs = "wincontrol_mcp" in low
    if base_dir is not None:
        base_low = str(Path(base_dir)).lower()
        if base_low and base_low in low:
            belongs = True
    if not belongs:
        return "other"
    if _QUICK_LOG_NAME in low or _QUICK_PID_NAME in low:
        return "quick"
    # Quick tunnels use `--url <origin>` without `--config` / `--token`
    if ("--url " in low or "--url=" in low or "--hello-world" in low) and "--config" not in low and "--token" not in low:
        return "quick"
    return "named"


_CF_PID_CACHE_TTL_SEC = 20.0
_CF_PID_NEG_TTL_SEC = 5.0
_CF_PID_CACHE_LOCK = threading.Lock()
_CF_PID_CACHE_GEN: int = 0
_CF_PID_CACHE: dict[tuple[str, str], tuple[list[tuple[int, float]], float]] = {}


def invalidate_cf_pid_cache() -> None:
    """Clear cached cloudflared PID scan results across all tunnel kinds."""
    global _CF_PID_CACHE_GEN
    with _CF_PID_CACHE_LOCK:
        _CF_PID_CACHE_GEN += 1
        _CF_PID_CACHE.clear()


def find_cloudflared_pids_by_kind(base_dir: Path | str, kind: str = "all") -> list[int]:
    """Return WinControl-managed cloudflared PIDs filtered by kind ('all'|'named'|'quick').

    Uses a 20s positive / 5s negative per-(base_dir, kind) cache so frequent UI polls
    only verify cached PIDs instead of enumerating every Windows process.
    """
    want = kind if kind in ("all", "named", "quick") else "all"
    cache_key = (str(Path(base_dir)).lower(), want)
    now_mono = time.monotonic()

    with _CF_PID_CACHE_LOCK:
        gen_snap = _CF_PID_CACHE_GEN
        entry = _CF_PID_CACHE.get(cache_key)

    if entry is not None:
        cached_list, last_scan = entry
        if cached_list and (now_mono - last_scan) < _CF_PID_CACHE_TTL_SEC:
            alive: list[int] = []
            all_ok = True
            for pid, ctime in cached_list:
                try:
                    proc = psutil.Process(pid)
                    if (
                        proc.is_running()
                        and proc.name().lower() == "cloudflared.exe"
                        and abs(proc.create_time() - ctime) < 1.5
                    ):
                        alive.append(pid)
                    else:
                        all_ok = False
                        break
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    all_ok = False
                    break
            if all_ok and alive:
                return alive
        elif not cached_list and (now_mono - last_scan) < _CF_PID_NEG_TTL_SEC:
            return []

    found: list[tuple[int, float]] = []
    for p in psutil.process_iter(["pid", "name", "create_time"]):
        try:
            if (p.info.get("name") or "").lower() != "cloudflared.exe":
                continue
            cmd = " ".join(p.cmdline() or [])
            cls = classify_cloudflared_cmdline(cmd, base_dir)
            if cls == "other":
                continue
            if want == "all" or cls == want:
                found.append((int(p.info["pid"]), float(p.info.get("create_time") or 0.0)))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    with _CF_PID_CACHE_LOCK:
        if _CF_PID_CACHE_GEN == gen_snap:
            _CF_PID_CACHE[cache_key] = (found, now_mono)
    return [pid for pid, _ in found]


def kill_cloudflared_by_kind(base_dir: Path | str, kind: str = "all") -> list[int]:
    """Terminate WinControl-managed cloudflared processes matching kind ('all'|'named'|'quick')."""
    pids = find_cloudflared_pids_by_kind(base_dir, kind=kind)
    killed: list[int] = []
    procs: list[psutil.Process] = []
    for pid in pids:
        try:
            proc = psutil.Process(pid)
            if proc.is_running() and proc.name().lower() == "cloudflared.exe":
                proc.terminate()
                procs.append(proc)
                killed.append(pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if procs:
        _, alive = psutil.wait_procs(procs, timeout=2.5)
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    if kind in ("all", "quick"):
        try:
            quick_pid_path(base_dir).unlink(missing_ok=True)
        except OSError:
            pass
    invalidate_cf_pid_cache()
    return killed


def invalidate_tunnel_cache() -> None:
    """Clear cached Tailscale CLI probe and cloudflared PID scan data so the next poll refreshes immediately."""
    global _TS_CACHE_DATA, _TS_CACHE_PORT, _TS_CACHE_MONO
    with _TS_CACHE_LOCK:
        _TS_CACHE_DATA = None
        _TS_CACHE_PORT = -1
        _TS_CACHE_MONO = 0.0
    invalidate_cf_pid_cache()


# ---------------------------------------------------------------------------
# Tailscale Funnel helpers
# ---------------------------------------------------------------------------

def find_tailscale_exe() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    for cand in (
        r"C:\Program Files\Tailscale\tailscale.exe",
        r"C:\Program Files (x86)\Tailscale\tailscale.exe",
    ):
        if Path(cand).is_file():
            return cand
    return None


def extract_tailscale_consent_url(text: str) -> str:
    m = _TS_CONSENT_RE.search(str(text or ""))
    return m.group(0).rstrip(".,;)") if m else ""


def parse_tailscale_status_json(data: dict[str, Any] | None) -> dict[str, Any]:
    """Parse `tailscale status --json` into normalized fields."""
    d = data if isinstance(data, dict) else {}
    backend = str(d.get("BackendState", "") or "").strip()
    auth_url = str(d.get("AuthURL", "") or "").strip()
    self_obj = d.get("Self") if isinstance(d.get("Self"), dict) else {}
    dns_name = str(self_obj.get("DNSName", "") or "").strip().rstrip(".")
    tailnet = d.get("CurrentTailnet") if isinstance(d.get("CurrentTailnet"), dict) else {}
    magic_dns = bool(tailnet.get("MagicDNSEnabled", False))
    cert_domains_raw = d.get("CertDomains")
    cert_domains = [str(x).strip().rstrip(".") for x in cert_domains_raw if str(x).strip()] if isinstance(cert_domains_raw, list) else []
    caps = self_obj.get("Capabilities") if isinstance(self_obj.get("Capabilities"), list) else []
    cap_map = self_obj.get("CapMap") if isinstance(self_obj.get("CapMap"), dict) else {}
    has_funnel_cap = any("funnel" in str(c).lower() for c in caps) or any("funnel" in str(k).lower() for k in cap_map.keys())
    return {
        "backend_state": backend,
        "running": backend == "Running",
        "needs_login": backend == "NeedsLogin",
        "auth_url": auth_url,
        "dns_name": dns_name,
        "magic_dns_enabled": magic_dns,
        "cert_domains": cert_domains,
        "https_enabled": len(cert_domains) > 0,
        "has_funnel_cap": has_funnel_cap,
    }


def _proxy_matches_port(proxy_val: str, port: int) -> bool:
    p = str(proxy_val or "").strip().lower().rstrip("/")
    if not p:
        return False
    targets = (
        f"http://127.0.0.1:{port}",
        f"https://127.0.0.1:{port}",
        f"127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"https://localhost:{port}",
        f"localhost:{port}",
    )
    return any(p == t for t in targets) or p.endswith(f":{port}")


def parse_tailscale_funnel_json(data: dict[str, Any] | None, bind_port: int = 8767) -> dict[str, Any]:
    """Parse `tailscale funnel status --json` (ServeConfig) for a given local port."""
    d = data if isinstance(data, dict) else {}
    web = d.get("Web") if isinstance(d.get("Web"), dict) else {}
    allow_funnel = d.get("AllowFunnel") if isinstance(d.get("AllowFunnel"), dict) else {}

    matched_url = ""
    matched_host_port = ""
    allow_public = False

    for host_port, entry in web.items():
        if not isinstance(entry, dict):
            continue
        handlers = entry.get("Handlers") if isinstance(entry.get("Handlers"), dict) else {}
        root_h = handlers.get("/") if isinstance(handlers.get("/"), dict) else {}
        proxy = str(root_h.get("Proxy", "") or "")
        if _proxy_matches_port(proxy, int(bind_port)):
            matched_host_port = str(host_port).strip()
            is_allowed = bool(allow_funnel.get(matched_host_port, False))
            if ":" in matched_host_port:
                fqdn, ext_port = matched_host_port.rsplit(":", 1)
                fqdn = fqdn.rstrip(".")
                matched_url = f"https://{fqdn}" if ext_port == "443" else f"https://{fqdn}:{ext_port}"
            else:
                matched_url = f"https://{matched_host_port.rstrip('.')}"
            allow_public = is_allowed
            if allow_public:
                break

    return {
        "configured": bool(matched_host_port),
        "active": bool(matched_host_port and allow_public),
        "allow_funnel": allow_public,
        "host_port": matched_host_port,
        "public_url": matched_url,
    }


def _run_hidden(cmd: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def detect_tailscale_state(*, use_cache: bool = True, bind_port: int = 8767) -> dict[str, Any]:
    """Detect Tailscale installation, login, MagicDNS/HTTPS, and Funnel status (12s TTL cache)."""
    global _TS_CACHE_DATA, _TS_CACHE_PORT, _TS_CACHE_MONO
    now_m = time.monotonic()
    if use_cache:
        with _TS_CACHE_LOCK:
            if (
                _TS_CACHE_DATA is not None
                and _TS_CACHE_PORT == int(bind_port)
                and (now_m - _TS_CACHE_MONO) < _TS_CACHE_TTL_SEC
            ):
                return dict(_TS_CACHE_DATA)

    exe = find_tailscale_exe()
    if not exe:
        res = {
            "installed": False,
            "exe": "",
            "backend_state": "NotInstalled",
            "running": False,
            "needs_login": False,
            "auth_url": "",
            "dns_name": "",
            "magic_dns_enabled": False,
            "cert_domains": [],
            "https_enabled": False,
            "has_funnel_cap": False,
            "funnel": {"configured": False, "active": False, "allow_funnel": False, "host_port": "", "public_url": ""},
            "error": "未检测到 Tailscale 客户端",
        }
        with _TS_CACHE_LOCK:
            _TS_CACHE_DATA = dict(res)
            _TS_CACHE_PORT = int(bind_port)
            _TS_CACHE_MONO = now_m
        return res

    status_info = parse_tailscale_status_json({})
    err_msg = ""
    try:
        r_st = _run_hidden([exe, "status", "--json"], timeout=6.0)
        raw_st = (r_st.stdout or "").strip()
        if raw_st.startswith("{"):
            status_info = parse_tailscale_status_json(json.loads(raw_st))
        elif r_st.returncode != 0:
            err_msg = ((r_st.stderr or r_st.stdout) or "").strip()[:240]
    except Exception as exc:
        err_msg = str(exc)[:240]

    funnel_info = parse_tailscale_funnel_json({}, bind_port=bind_port)
    if status_info.get("running"):
        try:
            r_fn = _run_hidden([exe, "funnel", "status", "--json"], timeout=6.0)
            raw_fn = (r_fn.stdout or "").strip()
            if raw_fn.startswith("{"):
                funnel_info = parse_tailscale_funnel_json(json.loads(raw_fn), bind_port=bind_port)
        except Exception as exc:
            if not err_msg:
                err_msg = str(exc)[:240]

    res = {
        "installed": True,
        "exe": exe,
        **status_info,
        "funnel": funnel_info,
        "error": err_msg,
    }
    with _TS_CACHE_LOCK:
        _TS_CACHE_DATA = dict(res)
        _TS_CACHE_PORT = int(bind_port)
        _TS_CACHE_MONO = now_m
    return res


def get_tailscale_funnel_status(bind_port: int = 8767, *, use_cache: bool = True) -> dict[str, Any]:
    st = detect_tailscale_state(use_cache=use_cache, bind_port=bind_port)
    return dict(st.get("funnel") or {})


def enable_tailscale_funnel(bind_port: int = 8767, *, timeout: float = 30.0) -> dict[str, Any]:
    """Enable persistent Tailscale Funnel for local bind_port."""
    exe = find_tailscale_exe()
    if not exe:
        return {"ok": False, "error": "未安装 Tailscale 客户端", "needs_consent_url": "", "public_url": ""}
    try:
        res = _run_hidden([exe, "funnel", "--bg", "--yes", str(int(bind_port))], timeout=timeout)
    except subprocess.TimeoutExpired:
        invalidate_tunnel_cache()
        return {"ok": False, "error": "开启 Funnel 超时，请检查 Tailscale 是否已登录", "needs_consent_url": "", "public_url": ""}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:240], "needs_consent_url": "", "public_url": ""}

    combined = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
    consent = extract_tailscale_consent_url(combined)
    invalidate_tunnel_cache()
    if consent:
        return {
            "ok": False,
            "error": "需要在浏览器中点一下开启 Tailscale Funnel 权限",
            "needs_consent_url": consent,
            "public_url": "",
            "raw": combined[:600],
        }
    if res.returncode != 0:
        return {
            "ok": False,
            "error": combined[:280] or f"tailscale funnel exited {res.returncode}",
            "needs_consent_url": "",
            "public_url": "",
        }
    st = detect_tailscale_state(use_cache=False, bind_port=bind_port)
    funnel = st.get("funnel") or {}
    pub = str(funnel.get("public_url") or "")
    if not pub and st.get("dns_name"):
        pub = f"https://{st['dns_name']}"
    return {
        "ok": bool(funnel.get("active") or pub),
        "public_url": pub,
        "needs_consent_url": "",
        "error": "" if pub else "未能确认 Funnel 公网地址",
    }


def disable_tailscale_funnel(port: int = 443, *, timeout: float = 15.0) -> dict[str, Any]:
    """Disable Tailscale Funnel on a specific HTTPS port (never calls global reset)."""
    exe = find_tailscale_exe()
    if not exe:
        return {"ok": True, "skipped": True}
    try:
        res = _run_hidden([exe, "funnel", f"--https={int(port)}", "off"], timeout=timeout)
        invalidate_tunnel_cache()
        return {"ok": res.returncode == 0, "error": "" if res.returncode == 0 else ((res.stderr or res.stdout) or "").strip()[:240]}
    except Exception as exc:
        invalidate_tunnel_cache()
        return {"ok": False, "error": str(exc)[:240]}


# ---------------------------------------------------------------------------
# Cloudflare Named Local (cf_named_local) helpers
# ---------------------------------------------------------------------------

def _wait_cancellable(
    proc: subprocess.Popen[str],
    *,
    timeout: float,
    cancel_event: threading.Event | None = None,
) -> tuple[int | None, bool, bool]:
    """Wait for proc with optional cancellation. Returns (returncode, cancelled, timed_out)."""
    deadline = time.monotonic() + max(1.0, float(timeout))
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc, False, False
        if cancel_event is not None and cancel_event.is_set():
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            return None, True, False
        if time.monotonic() >= deadline:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            return None, False, True
        time.sleep(0.25)


def run_cf_login(
    base_dir: Path | str,
    *,
    cancel_event: threading.Event | None = None,
    timeout: float = 180.0,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run `cloudflared tunnel login` storing cert.pem under .runtime/cf/cert.pem.

    Never reads, decodes, logs, or returns cert.pem contents.
    """
    exe = find_cloudflared_exe(base_dir)
    if not exe:
        return {"ok": False, "cert_exists": False, "error": "未找到 cloudflared.exe"}
    rt_dir = cf_runtime_dir(base_dir)
    rt_dir.mkdir(parents=True, exist_ok=True)
    cert = cf_cert_path(base_dir)
    if progress_cb:
        progress_cb("正在打开浏览器进行 Cloudflare 授权，请在浏览器选择你的域名并点击 Authorize...")

    env = dict(os.environ)
    env["TUNNEL_ORIGIN_CERT"] = str(cert)
    try:
        proc = subprocess.Popen(
            [exe, "tunnel", "login"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        return {"ok": False, "cert_exists": cert.is_file(), "error": str(exc)[:240]}

    rc, cancelled, timed_out = _wait_cancellable(proc, timeout=timeout, cancel_event=cancel_event)
    if cancelled:
        return {"ok": False, "cancelled": True, "cert_exists": cert.is_file(), "error": "已取消授权"}
    if timed_out:
        return {"ok": False, "timed_out": True, "cert_exists": cert.is_file(), "error": "等待浏览器授权超时，请重试或确认账号下已托管域名"}

    cert_ok = cert.is_file() and cert.stat().st_size > 0
    if rc == 0 and cert_ok:
        return {"ok": True, "cert_path": str(cert), "cert_exists": True, "error": ""}

    # Wait briefly in case cert.pem was flushed right before exit
    if not cert_ok:
        try:
            err = (proc.stderr.read() if proc.stderr else "").strip()[:240]
        except Exception:
            err = ""
        return {"ok": False, "cert_exists": False, "error": err or f"授权未完成 (exit={rc})"}
    return {"ok": True, "cert_path": str(cert), "cert_exists": True, "error": ""}


def list_cf_tunnels(base_dir: Path | str, *, timeout: float = 20.0) -> list[dict[str, Any]]:
    """List existing Cloudflare tunnels using app-private cert.pem."""
    exe = find_cloudflared_exe(base_dir)
    cert = cf_cert_path(base_dir)
    if not exe or not cert.is_file():
        return []
    try:
        res = _run_hidden([exe, "tunnel", "--origincert", str(cert), "list", "-o", "json"], timeout=timeout)
        raw = (res.stdout or "").strip()
        if res.returncode == 0 and raw.startswith("["):
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [x for x in parsed if isinstance(x, dict)]
    except Exception:
        pass
    return []


def create_or_reuse_cf_tunnel(
    base_dir: Path | str,
    name: str,
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Create a Cloudflare tunnel (or reuse existing one if credentials JSON exists)."""
    exe = find_cloudflared_exe(base_dir)
    cert = cf_cert_path(base_dir)
    if not exe:
        return {"ok": False, "error": "未找到 cloudflared.exe"}
    if not cert.is_file():
        return {"ok": False, "error": "尚未完成 Cloudflare 授权（缺少 cert.pem）"}

    clean_name = re.sub(r"[^a-zA-Z0-9_-]", "-", str(name or "wincontrol-pc").strip()).strip("-") or "wincontrol-pc"
    rt_dir = cf_runtime_dir(base_dir)
    rt_dir.mkdir(parents=True, exist_ok=True)

    # Check if tunnel with same name already exists
    existing = list_cf_tunnels(base_dir)
    for t in existing:
        if str(t.get("name", "")).strip().lower() == clean_name.lower() and not t.get("deleted_at"):
            tid = str(t.get("id", "")).strip()
            cred_file = rt_dir / f"{tid}.json"
            if tid and cred_file.is_file():
                return {"ok": True, "reused": True, "tunnel_id": tid, "name": clean_name, "credentials_file": str(cred_file), "error": ""}
            # Try fetching token into credentials file without printing it
            if tid:
                try:
                    rtok = _run_hidden(
                        [exe, "tunnel", "--origincert", str(cert), "token", "--cred-file", str(cred_file), tid],
                        timeout=timeout,
                    )
                    if rtok.returncode == 0 and cred_file.is_file():
                        return {"ok": True, "reused": True, "tunnel_id": tid, "name": clean_name, "credentials_file": str(cred_file), "error": ""}
                except Exception:
                    pass
            # Fallback to unique name suffix so we never fail on stale remote tunnel
            clean_name = f"{clean_name}-{int(time.time()) % 10000}"
            break

    tmp_cred = rt_dir / f".pending_{clean_name}.json"
    try:
        res = _run_hidden(
            [exe, "tunnel", "--origincert", str(cert), "create", "-o", "json", "--credentials-file", str(tmp_cred), clean_name],
            timeout=timeout,
        )
    except Exception as exc:
        tmp_cred.unlink(missing_ok=True)
        return {"ok": False, "error": str(exc)[:240]}

    combined = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
    if res.returncode != 0:
        tmp_cred.unlink(missing_ok=True)
        return {"ok": False, "error": combined[:260] or f"create tunnel failed (exit={res.returncode})"}

    tid = ""
    raw_out = (res.stdout or "").strip()
    if raw_out.startswith("{"):
        try:
            obj = json.loads(raw_out)
            tid = str(obj.get("id", "")).strip()
        except Exception:
            pass
    if not tid:
        m = _UUID_RE.search(combined)
        if m:
            tid = m.group(0)
    if not tid:
        tmp_cred.unlink(missing_ok=True)
        return {"ok": False, "error": "隧道已创建但未能解析 Tunnel UUID"}

    final_cred = rt_dir / f"{tid}.json"
    try:
        if tmp_cred.is_file():
            tmp_cred.replace(final_cred)
    except OSError:
        if not final_cred.is_file():
            return {"ok": False, "error": "未能写入隧道凭据文件"}

    return {
        "ok": True,
        "reused": False,
        "tunnel_id": tid,
        "name": clean_name,
        "credentials_file": str(final_cred),
        "error": "",
    }


def route_cf_dns(
    base_dir: Path | str,
    tunnel_name_or_id: str,
    hostname: str,
    *,
    overwrite: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Create CNAME record for hostname pointing to tunnel. Never silently overwrites conflicts."""
    exe = find_cloudflared_exe(base_dir)
    cert = cf_cert_path(base_dir)
    if not exe or not cert.is_file():
        return {"ok": False, "conflict": False, "error": "缺少 cloudflared.exe 或 cert.pem"}
    clean_host = normalize_public_url(hostname)
    clean_host = re.sub(r"^https?://", "", clean_host, flags=re.IGNORECASE).strip("/")
    if not clean_host or "." not in clean_host:
        return {"ok": False, "conflict": False, "error": "请输入有效的完整域名（例如 win.example.com）"}

    cmd = [exe, "tunnel", "--origincert", str(cert), "route", "dns"]
    if overwrite:
        cmd.append("--overwrite-dns")
    cmd.extend([str(tunnel_name_or_id).strip(), clean_host])
    try:
        res = _run_hidden(cmd, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "conflict": False, "error": str(exc)[:240]}

    combined = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
    if res.returncode == 0:
        return {"ok": True, "conflict": False, "hostname": clean_host, "error": ""}

    low = combined.lower()
    is_conflict = any(k in low for k in ("already exists", "cname", "record exists", "overwrite"))
    return {
        "ok": False,
        "conflict": is_conflict,
        "hostname": clean_host,
        "error": "该域名已存在 DNS 解析记录，是否确认覆盖？" if is_conflict else (combined[:260] or f"route dns failed (exit={res.returncode})"),
    }


def render_cf_config_yaml(
    tunnel_id: str,
    credentials_file: Path | str,
    hostname: str,
    service_url: str = "http://127.0.0.1:8767",
) -> str:
    clean_host = re.sub(r"^https?://", "", normalize_public_url(hostname), flags=re.IGNORECASE).strip("/")
    cred_str = str(credentials_file)
    return (
        f"tunnel: {str(tunnel_id).strip()}\n"
        f"credentials-file: {cred_str}\n"
        f"ingress:\n"
        f"  - hostname: {clean_host}\n"
        f"    service: {service_url}\n"
        f"  - service: http_status:404\n"
    )


def write_and_validate_cf_config(
    base_dir: Path | str,
    tunnel_id: str,
    hostname: str,
    *,
    bind_host: str = "127.0.0.1",
    bind_port: int = 8767,
    credentials_file: Path | str | None = None,
) -> dict[str, Any]:
    """Write .runtime/cf/config.yml and validate via `cloudflared tunnel ingress validate`."""
    exe = find_cloudflared_exe(base_dir)
    if not exe:
        return {"ok": False, "config_path": "", "error": "未找到 cloudflared.exe"}
    rt_dir = cf_runtime_dir(base_dir)
    rt_dir.mkdir(parents=True, exist_ok=True)
    cred = Path(credentials_file) if credentials_file else (rt_dir / f"{tunnel_id}.json")
    cfg_file = cf_config_path(base_dir)
    yaml_text = render_cf_config_yaml(
        tunnel_id=tunnel_id,
        credentials_file=cred,
        hostname=hostname,
        service_url=f"http://{bind_host}:{int(bind_port)}",
    )
    cfg_file.write_text(yaml_text, encoding="utf-8")
    try:
        res = _run_hidden([exe, "tunnel", "--config", str(cfg_file), "ingress", "validate"], timeout=15.0)
    except Exception as exc:
        return {"ok": False, "config_path": str(cfg_file), "error": str(exc)[:240]}
    if res.returncode != 0:
        combined = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
        return {"ok": False, "config_path": str(cfg_file), "error": combined[:240] or "ingress validate 失败"}
    return {"ok": True, "config_path": str(cfg_file), "error": ""}


def start_cf_named_local(
    base_dir: Path | str,
    tunnel_id: str,
    *,
    config_path: Path | str | None = None,
    log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Launch locally-managed Named Tunnel detached and hidden."""
    exe = find_cloudflared_exe(base_dir)
    if not exe:
        return {"ok": False, "pid": 0, "error": "未找到 cloudflared.exe"}
    cfg_file = Path(config_path) if config_path else cf_config_path(base_dir)
    if not cfg_file.is_file():
        return {"ok": False, "pid": 0, "error": "缺少隧道配置文件 config.yml"}
    log_file = Path(log_path) if log_path else named_log_path(base_dir)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        "tunnel",
        "--no-autoupdate",
        "--logfile",
        str(log_file),
        "--config",
        str(cfg_file),
        "run",
        "--protocol",
        "http2",
        str(tunnel_id).strip(),
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(base_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        )
        return {"ok": True, "pid": int(proc.pid), "error": ""}
    except Exception as exc:
        return {"ok": False, "pid": 0, "error": str(exc)[:240]}


# ---------------------------------------------------------------------------
# Cloudflare Quick Tunnel (cf_quick) helpers
# ---------------------------------------------------------------------------

def parse_quick_tunnel_log(text: str) -> dict[str, Any]:
    """Extract ephemeral *.trycloudflare.com URL or HTTP 429 rate-limit error from logs."""
    raw = str(text or "")
    low = raw.lower()
    if "status 429" in low or "quick tunnel provisioning failed with status 429" in low:
        return {
            "url": "",
            "rate_limited": True,
            "error": "Cloudflare 临时体验接口当前限流（HTTP 429），通常是因为共享代理/VPN 出口请求过多；建议切换 Tailscale 免费永久地址或稍后再试。",
        }
    for m in _QUICK_URL_RE.finditer(raw):
        sub = m.group(1).lower()
        if sub == "api":
            continue
        return {"url": f"https://{sub}.trycloudflare.com", "rate_limited": False, "error": ""}
    return {"url": "", "rate_limited": False, "error": ""}


def start_cf_quick_tunnel(
    base_dir: Path | str,
    bind_port: int = 8767,
    *,
    bind_host: str = "127.0.0.1",
    timeout: float = 30.0,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Start an isolated Cloudflare Quick Tunnel and wait for its ephemeral URL."""
    exe = find_cloudflared_exe(base_dir)
    if not exe:
        return {"ok": False, "url": "", "pid": 0, "rate_limited": False, "error": "未找到 cloudflared.exe"}

    # Stop any prior Quick Tunnel without touching Named Tunnels
    kill_cloudflared_by_kind(base_dir, kind="quick")

    log_file = quick_log_path(base_dir)
    pid_file = quick_pid_path(base_dir)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        log_file.write_text("", encoding="utf-8")
    except OSError:
        pass

    cmd = [
        exe,
        "tunnel",
        "--url",
        f"http://{bind_host}:{int(bind_port)}",
        "--protocol",
        "http2",
        "--no-autoupdate",
        "--logfile",
        str(log_file),
        "--pidfile",
        str(pid_file),
        "--loglevel",
        "info",
        "--output",
        "json",
    ]
    if progress_cb:
        progress_cb("正在向 Cloudflare 申请临时 HTTPS 体验地址...")
    err_file = log_file.with_suffix(".err")
    err_fp = None
    try:
        err_fp = err_file.open("w", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(
            cmd,
            cwd=str(base_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_fp,
            creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        )
    except Exception as exc:
        if err_fp:
            err_fp.close()
        return {"ok": False, "url": "", "pid": 0, "rate_limited": False, "error": str(exc)[:240]}

    deadline = time.monotonic() + max(5.0, float(timeout))
    try:
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                kill_cloudflared_by_kind(base_dir, kind="quick")
                return {"ok": False, "cancelled": True, "url": "", "pid": 0, "rate_limited": False, "error": "已取消启动"}

            combined = ""
            if log_file.is_file():
                try:
                    combined += log_file.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    pass
            if err_file.is_file():
                try:
                    combined += "\n" + err_file.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    pass

            parsed = parse_quick_tunnel_log(combined)
            if parsed["rate_limited"]:
                kill_cloudflared_by_kind(base_dir, kind="quick")
                return {"ok": False, "url": "", "pid": 0, "rate_limited": True, "error": parsed["error"]}
            if parsed["url"]:
                return {"ok": True, "url": parsed["url"], "pid": int(proc.pid), "rate_limited": False, "error": ""}

            if proc.poll() is not None:
                return {
                    "ok": False,
                    "url": "",
                    "pid": 0,
                    "rate_limited": False,
                    "error": parsed["error"] or f"临时隧道提前退出 (exit={proc.returncode})",
                }
            time.sleep(0.4)

        kill_cloudflared_by_kind(base_dir, kind="quick")
        return {"ok": False, "url": "", "pid": 0, "rate_limited": False, "error": "等待临时地址超时，请检查网络或改用 Tailscale"}
    finally:
        if err_fp:
            try:
                err_fp.close()
            except OSError:
                pass


def stop_cf_quick_tunnel(base_dir: Path | str) -> list[int]:
    return kill_cloudflared_by_kind(base_dir, kind="quick")


# ---------------------------------------------------------------------------
# Health probe, unified status & mode switch cleanup
# ---------------------------------------------------------------------------

def _probe_health_once(opener: Any, req: urllib.request.Request, timeout_sec: float) -> dict[str, Any]:
    """Run a single GET /health probe via the provided urllib opener."""
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            code = int(getattr(resp, "status", 200) or 200)
            body = resp.read(2048).decode("utf-8", errors="ignore")
            if code == 200:
                return {"ok": True, "status_code": 200, "message_cn": "公网连通正常，Gemini 可以访问本机！", "detail": body[:120]}
            return {"ok": False, "status_code": code, "message_cn": f"公网返回异常状态码 HTTP {code}", "detail": f"http_{code}"}
    except urllib.error.HTTPError as he:
        code = int(getattr(he, "code", 0) or 0)
        if code == 530:
            msg = "公网返回 530：隧道未连接或域名解析未生效"
        elif code in (502, 503, 504):
            msg = f"公网返回 {code}：隧道已通但本地服务未响应"
        else:
            msg = f"公网返回 HTTP {code}"
        return {"ok": False, "status_code": code, "message_cn": msg, "detail": f"http_{code}"}
    except Exception as exc:
        return {"ok": False, "status_code": 0, "message_cn": "暂时无法从公网连上该地址，请检查网络或隧道状态", "detail": str(exc)[:160]}


def check_public_health(
    public_url: str,
    timeout: float = 6.0,
    *,
    _direct_opener: Any | None = None,
    _proxy_opener: Any | None = None,
    _has_proxy_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Probe <public_url>/health direct-first, falling back to system proxy on transport/TLS failure."""
    base = normalize_public_url(public_url)
    if not base or not (base.startswith("http://") or base.startswith("https://")):
        return {"ok": False, "status_code": 0, "message_cn": "公网地址格式无效", "detail": "invalid_url"}
    req = urllib.request.Request(
        f"{base}/health",
        headers={"User-Agent": f"WinControl-TunnelManager/{_APP_VERSION}", "Accept": "application/json"},
        method="GET",
    )
    has_proxy = bool((_has_proxy_fn or (lambda: bool(urllib.request.getproxies())))())
    direct_opener = _direct_opener or _NO_PROXY_OPENER
    direct_timeout = min(float(timeout), 2.5) if has_proxy else float(timeout)
    direct_res = _probe_health_once(direct_opener, req, direct_timeout)
    if direct_res.get("ok") or int(direct_res.get("status_code") or 0) != 0:
        return direct_res
    if not has_proxy:
        return direct_res

    proxy_opener = _proxy_opener or urllib.request.build_opener()
    proxy_timeout = max(float(timeout), 6.0)
    proxy_res = _probe_health_once(proxy_opener, req, proxy_timeout)
    if proxy_res.get("ok"):
        proxy_res["via_proxy"] = True
        proxy_res["message_cn"] = "公网连通正常（经本机代理验证），Gemini 可以访问本机！"
        return proxy_res
    if int(proxy_res.get("status_code") or 0) != 0:
        proxy_res["via_proxy"] = True
        return proxy_res
    return direct_res


def probe_tunnel_status(
    cfg: dict[str, Any],
    base_dir: Path | str,
    bind_port: int | None = None,
) -> dict[str, Any]:
    """Return unified TunnelStatus dict with backward-compatible cf_ok / cf_pids aliases."""
    mode = infer_tunnel_mode(cfg)
    pub_url = str(cfg.get("public_url", "") or "").strip()
    port = int(bind_port if bind_port is not None else cfg.get("bind_port", 8767))

    if mode in ("cf_token", "cf_named_local"):
        pids = find_cloudflared_pids_by_kind(base_dir, kind="named")
        online = len(pids) > 0
        label = ("CF 隧道: 已连接" if online else "CF 隧道: 未连接")
        return {
            "mode": mode,
            "online": online,
            "degraded": False,
            "label": label,
            "public_url": pub_url,
            "pid_list": pids,
            "needs_consent_url": "",
            "watchdog_supported": True,
            "can_reconnect": True,
            "cf_ok": online,
            "cf_pids": pids,
        }

    if mode == "cf_quick":
        pids = find_cloudflared_pids_by_kind(base_dir, kind="quick")
        online = len(pids) > 0
        if not pub_url and online:
            lf = quick_log_path(base_dir)
            if lf.is_file():
                try:
                    parsed = parse_quick_tunnel_log(lf.read_text(encoding="utf-8", errors="ignore"))
                    if parsed["url"]:
                        pub_url = parsed["url"]
                except OSError:
                    pass
        return {
            "mode": mode,
            "online": online,
            "degraded": online,
            "label": ("CF 临时: 在线" if online else "CF 临时: 已断开"),
            "public_url": pub_url,
            "pid_list": pids,
            "needs_consent_url": "",
            "watchdog_supported": False,
            "can_reconnect": True,
            "cf_ok": online,
            "cf_pids": pids,
        }

    if mode == "tailscale_funnel":
        ts = detect_tailscale_state(use_cache=True, bind_port=port)
        funnel = ts.get("funnel") or {}
        online = bool(ts.get("running") and funnel.get("active"))
        eff_url = str(funnel.get("public_url") or pub_url or "")
        return {
            "mode": mode,
            "online": online,
            "degraded": False,
            "label": ("Tailscale: 已连接" if online else "Tailscale: 未开启"),
            "public_url": eff_url,
            "pid_list": [],
            "needs_consent_url": "",
            "watchdog_supported": False,
            "can_reconnect": True,
            "cf_ok": online,
            "cf_pids": [],
        }

    if mode == "custom_external":
        online = bool(pub_url)
        return {
            "mode": mode,
            "online": online,
            "degraded": False,
            "label": ("外部地址: 已配置" if online else "隧道: 未配置"),
            "public_url": pub_url,
            "pid_list": [],
            "needs_consent_url": "",
            "watchdog_supported": False,
            "can_reconnect": False,
            "cf_ok": False,
            "cf_pids": [],
        }

    return {
        "mode": "unconfigured",
        "online": False,
        "degraded": False,
        "label": "隧道: 未配置",
        "public_url": "",
        "pid_list": [],
        "needs_consent_url": "",
        "watchdog_supported": False,
        "can_reconnect": False,
        "cf_ok": False,
        "cf_pids": [],
    }


def switch_tunnel_mode_cleanup(old_mode: str, new_mode: str, base_dir: Path | str) -> dict[str, Any]:
    """Tear down previous mode's managed tunnel cleanly when switching modes or disconnecting."""
    old_m = old_mode if old_mode in VALID_TUNNEL_MODES else "unconfigured"
    new_m = new_mode if new_mode in VALID_TUNNEL_MODES else "unconfigured"
    result: dict[str, Any] = {"ok": True, "stopped_pids": [], "disabled_funnel": False}
    if old_m == new_m:
        return result

    if old_m in ("cf_token", "cf_named_local"):
        result["stopped_pids"] = kill_cloudflared_by_kind(base_dir, kind="named")
    elif old_m == "cf_quick":
        result["stopped_pids"] = kill_cloudflared_by_kind(base_dir, kind="quick")
    elif old_m == "tailscale_funnel":
        ts_res = disable_tailscale_funnel(port=443)
        result["disabled_funnel"] = bool(ts_res.get("ok"))
        if not ts_res.get("ok"):
            result["ok"] = False
            result["error"] = ts_res.get("error", "")

    invalidate_tunnel_cache()
    return result
