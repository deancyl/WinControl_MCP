"""Shared Qt 6 core layer for WinControl_MCP native desktop console (zero WebView2 / zero WebEngine).

Provides:
- Clean dark QSS theme styled for Windows 11 High-DPI displays
- Native Win32 dark titlebar & icon helpers
- Thread-safe main-thread callback dispatcher (Qt Signal/Slot)
- Shared config cache, runtime probe, cloudflared process cache, rotating logs,
  and dynamic status-badge tray QIcon generator
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as _wintypes
import datetime
import io
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

import psutil
from PIL import Image, ImageDraw
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QIcon, QPixmap

import fs_atomic
import settings_presets
import tunnel_manager

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_DIR = BASE_DIR / ".logs"
APPROVAL_DIR = LOG_DIR / "approvals"
AUDIT_LOG = BASE_DIR / "audit.log"
ASSETS_DIR = BASE_DIR / "assets"
ICON_ICO = ASSETS_DIR / "wincontrol.ico"
ICON_PNG = ASSETS_DIR / "wincontrol.png"

CREATE_NO_WINDOW = 0x08000000
TASK_NAME = "WinControl_MCP_Autostart"
APP_USER_MODEL_ID = "WinControl.MCP.Desktop.v0.5"
DEFAULT_L2 = ["py", "python", "git", "ffmpeg", "ffprobe", "rg", "adb", "dotnet", "cargo"]
COMMON_L2_TOOLS = ["py", "python", "git", "rg", "ffmpeg", "ffprobe", "adb", "dotnet", "cargo"]

PROFILES = {
    "L0": "L0 纯只读",
    "L1": "L1 沙箱编辑",
    "L2": "L2 白名单命令",
    "L3": "L3 完整运维",
}

PROFILE_HINTS = {
    "L0": "最高安全：禁止所有写入与命令执行，遥控输入强制压制。",
    "L1": "日常推荐：仅允许沙箱内读写编辑 + 只读诊断命令（如 git/rg/版本探针），提权命令需 30s 弹窗确认。",
    "L2": "开发提速：工作区内白名单命令（不含 py -c / 危险参数）免弹窗，其他命令需 30s 审批。",
    "L3": "完全放行：工作区内全命令直通执行（建议优先使用 15/30 分钟临时租约）。",
}

UI_MODES = {
    "off": "关闭 (Off)",
    "observe": "只读观察 (Observe)",
    "control": "遥控中 (Control)",
}

VISION_MODES = dict(settings_presets.VISION_PLAIN_MODES)
VISION_LABEL_TO_CODE = dict(settings_presets.VISION_PLAIN_LABEL_TO_CODE)

NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_CFG_CACHE = fs_atomic.CachedJsonFile(lambda: CONFIG_PATH, missing_raises=False)
_CF_CACHE_LOCK = threading.Lock()
_CF_CACHE_GEN: int = 0
_CF_PROC_CACHE: list[tuple[int, float]] = []
_CF_LAST_SCAN_MONO: float = 0.0
_WATCHDOG_LOG_LOCK = threading.Lock()
_BASE_TRAY_IMG: Image.Image | None = None
_TRAY_QICON_CACHE: dict[tuple[bool, bool, str, str, bool], QIcon] = {}
_SINGLETON_MUTEX: Any = None


DARK_QSS = """
QWidget {
    background-color: #161920;
    color: #e2e8f0;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 12px;
}
QDialog {
    background-color: #0f172a;
}
QFrame[role="card"] {
    background-color: #111827;
    border: 1px solid #1f2937;
    border-radius: 8px;
}
QFrame[role="panel"] {
    background-color: #1a1d24;
    border: 1px solid #1f2937;
    border-radius: 8px;
}
QFrame[role="subcard"] {
    background-color: #0f172a;
    border: 1px solid #1e293b;
    border-radius: 6px;
}
QFrame[role="itemcard"] {
    background-color: #1e293b;
    border: 1px solid #293548;
    border-radius: 6px;
}
QFrame[role="itemcard_alt"] {
    background-color: #172033;
    border: 1px solid #243047;
    border-radius: 6px;
}
QFrame[role="betacard"] {
    background-color: #111827;
    border: 1px solid #1e3a5f;
    border-radius: 8px;
}
QFrame[role="warnbanner"] {
    background-color: #7c2d12;
    border: 1px solid #f97316;
    border-radius: 8px;
}
QFrame[role="unclaimed"] {
    background-color: #27272a;
    border: 1px solid #52525b;
    border-radius: 6px;
}
QFrame[role="flat"], QWidget[role="flat"] {
    background-color: transparent;
    border: none;
}
QLabel {
    background-color: transparent;
    border: none;
}
QLabel[muted="true"] {
    color: #94a3b8;
    font-size: 11px;
}
QLabel[subtle="true"] {
    color: #64748b;
    font-size: 11px;
}
QLabel[title="true"] {
    font-size: 17px;
    font-weight: 700;
    color: #f8fafc;
}
QLabel[section="true"] {
    font-size: 13px;
    font-weight: 700;
    color: #f1f5f9;
}
QLabel[cat_title="true"] {
    font-size: 15px;
    font-weight: 700;
    color: #f8fafc;
}
QPushButton {
    background-color: #334155;
    color: #e2e8f0;
    border: 1px solid #3f4d63;
    border-radius: 6px;
    padding: 4px 10px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #475569;
}
QPushButton:pressed {
    background-color: #1e293b;
}
QPushButton:disabled {
    background-color: #1e293b;
    color: #64748b;
    border-color: #263143;
}
QPushButton[variant="primary"] {
    background-color: #1d4ed8;
    border-color: #2563eb;
    color: #ffffff;
}
QPushButton[variant="primary"]:hover {
    background-color: #2563eb;
}
QPushButton[variant="sky"] {
    background-color: #0284c7;
    border-color: #0ea5e9;
    color: #ffffff;
}
QPushButton[variant="sky"]:hover {
    background-color: #0369a1;
}
QPushButton[variant="green"] {
    background-color: #15803d;
    border-color: #16a34a;
    color: #ffffff;
}
QPushButton[variant="green"]:hover {
    background-color: #166534;
}
QPushButton[variant="teal"] {
    background-color: #0f766e;
    border-color: #14b8a6;
    color: #ffffff;
}
QPushButton[variant="teal"]:hover {
    background-color: #115e59;
}
QPushButton[variant="purple"] {
    background-color: #7e22ce;
    border-color: #9333ea;
    color: #ffffff;
}
QPushButton[variant="purple"]:hover {
    background-color: #6b21a8;
}
QPushButton[variant="amber"] {
    background-color: #b45309;
    border-color: #d97706;
    color: #ffffff;
}
QPushButton[variant="amber"]:hover {
    background-color: #d97706;
}
QPushButton[variant="danger"] {
    background-color: #991b1b;
    border-color: #b91c1c;
    color: #ffffff;
}
QPushButton[variant="danger"]:hover {
    background-color: #b91c1c;
}
QPushButton[variant="nav"] {
    background-color: transparent;
    border: 1px solid transparent;
    color: #cbd5e1;
    text-align: left;
    padding: 8px 12px;
    border-radius: 6px;
}
QPushButton[variant="nav"]:hover {
    background-color: #1e293b;
}
QPushButton[variant="nav_active"] {
    background-color: #1d4ed8;
    border: 1px solid #2563eb;
    color: #ffffff;
    text-align: left;
    padding: 8px 12px;
    border-radius: 6px;
}
QPushButton[variant="seg"] {
    background-color: #273244;
    border: 1px solid #334155;
    color: #cbd5e1;
    padding: 5px 12px;
    border-radius: 6px;
}
QPushButton[variant="seg"]:hover {
    background-color: #334155;
}
QPushButton[variant="seg_active"] {
    background-color: #0284c7;
    border: 1px solid #38bdf8;
    color: #ffffff;
    padding: 5px 12px;
    border-radius: 6px;
}
QLineEdit, QPlainTextEdit, QTextEdit {
    background-color: #0f172a;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 5px 8px;
    color: #f1f5f9;
    selection-background-color: #0284c7;
}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {
    border-color: #38bdf8;
}
QComboBox {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 4px 10px;
    color: #f1f5f9;
    min-height: 24px;
}
QComboBox:hover {
    border-color: #38bdf8;
}
QComboBox::drop-down {
    border: none;
    width: 22px;
}
QComboBox QAbstractItemView {
    background-color: #0f172a;
    border: 1px solid #334155;
    color: #f1f5f9;
    selection-background-color: #1d4ed8;
    outline: 0;
}
QCheckBox {
    background-color: transparent;
    spacing: 7px;
    color: #e2e8f0;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid #475569;
    background-color: #0f172a;
}
QCheckBox::indicator:checked {
    background-color: #0284c7;
    border-color: #38bdf8;
}
QScrollArea {
    background-color: transparent;
    border: none;
}
QScrollBar:vertical {
    background: #0f172a;
    width: 10px;
    margin: 0;
    border-radius: 5px;
}
QScrollBar::handle:vertical {
    background: #334155;
    min-height: 28px;
    border-radius: 5px;
}
QScrollBar::handle:vertical:hover {
    background: #475569;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar:horizontal {
    background: #0f172a;
    height: 10px;
    margin: 0;
    border-radius: 5px;
}
QScrollBar::handle:horizontal {
    background: #334155;
    min-width: 28px;
    border-radius: 5px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0;
}
QMenu {
    background-color: #111827;
    border: 1px solid #334155;
    color: #e2e8f0;
    padding: 4px;
}
QMenu::item {
    padding: 6px 22px;
    border-radius: 4px;
}
QMenu::item:selected {
    background-color: #1d4ed8;
    color: #ffffff;
}
QMenu::separator {
    height: 1px;
    background-color: #1f2937;
    margin: 4px 8px;
}
QToolTip {
    background-color: #0f172a;
    color: #f1f5f9;
    border: 1px solid #334155;
    padding: 4px 6px;
}
"""


class UiDispatcher(QObject):
    """Thread-safe signal bridge from background worker threads to the Qt GUI thread."""

    _invoke = Signal(object)
    _invoke_delayed = Signal(int, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._invoke.connect(self._run_cb)
        self._invoke_delayed.connect(self._run_delayed)

    def call(self, fn: Callable[[], Any]) -> None:
        self._invoke.emit(fn)

    def call_later(self, ms: int, fn: Callable[[], Any]) -> None:
        self._invoke_delayed.emit(max(0, int(ms)), fn)

    def _run_cb(self, fn: object) -> None:
        try:
            if callable(fn):
                fn()
        except Exception as exc:
            log_ui_exception(type(exc), exc, exc.__traceback__)

    def _run_delayed(self, ms: int, fn: object) -> None:
        if callable(fn):
            QTimer.singleShot(ms, lambda f=fn: self._run_cb(f))


def log_ui_exception(exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        err_log = LOG_DIR / "tray_ui_errors.log"
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tb_txt = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        with err_log.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] Unhandled Qt UI exception:\n{tb_txt}\n")
    except Exception:
        pass


def set_windows_app_id() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def apply_win32_dark_titlebar(widget: Any) -> None:
    if os.name != "nt":
        return
    try:
        hwnd = int(widget.winId())
        val = ctypes.c_int(1)
        dwmapi = ctypes.windll.dwmapi
        rc = dwmapi.DwmSetWindowAttribute(_wintypes.HWND(hwnd), 20, ctypes.byref(val), ctypes.sizeof(val))
        if rc != 0:
            dwmapi.DwmSetWindowAttribute(_wintypes.HWND(hwnd), 19, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


def force_window_topmost(widget: Any) -> None:
    if os.name != "nt":
        return
    try:
        hwnd = int(widget.winId())
        user32 = ctypes.windll.user32
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_SHOWWINDOW = 0x0040
        user32.SetWindowPos(_wintypes.HWND(hwnd), _wintypes.HWND(-1), 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetForegroundWindow(_wintypes.HWND(hwnd))
    except Exception:
        pass


def acquire_singleton() -> bool:
    global _SINGLETON_MUTEX
    if os.name != "nt":
        return True
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, "WinControlMCP_Tray_Singleton_Mutex")
    err = ctypes.windll.kernel32.GetLastError()
    _SINGLETON_MUTEX = handle
    return bool(handle) and err != 183


def load_app_icon() -> QIcon:
    if ICON_ICO.is_file():
        return QIcon(str(ICON_ICO))
    if ICON_PNG.is_file():
        return QIcon(str(ICON_PNG))
    return QIcon()


def get_base_tray_image() -> Image.Image:
    global _BASE_TRAY_IMG
    if _BASE_TRAY_IMG is not None:
        return _BASE_TRAY_IMG
    if ICON_PNG.is_file():
        _BASE_TRAY_IMG = Image.open(ICON_PNG).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
    else:
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((4, 4, 60, 60), radius=14, fill="#0f172a", outline="#38bdf8", width=4)
        _BASE_TRAY_IMG = img
    return _BASE_TRAY_IMG


def make_tray_qicon(
    mcp_ok: bool,
    cf_ok: bool,
    profile: str,
    ui_mode: str = "off",
    writes_paused: bool = False,
) -> QIcon:
    key = (mcp_ok, cf_ok, profile, ui_mode, writes_paused)
    cached = _TRAY_QICON_CACHE.get(key)
    if cached is not None:
        return cached
    if not mcp_ok:
        dot = "#ef4444"
    elif writes_paused:
        dot = "#f97316"
    elif not cf_ok:
        dot = "#f59e0b"
    elif ui_mode == "control":
        dot = "#a855f7"
    elif profile in ("L0", "L1"):
        dot = "#38bdf8"
    else:
        dot = "#22c55e"
    img = get_base_tray_image().copy()
    d = ImageDraw.Draw(img)
    d.ellipse((38, 38, 62, 62), fill="#020617", outline="#e2e8f0", width=2)
    d.ellipse((42, 42, 58, 58), fill=dot)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    pm = QPixmap()
    pm.loadFromData(buf.getvalue(), "PNG")
    ico = QIcon(pm)
    _TRAY_QICON_CACHE[key] = ico
    return ico


def set_config_path_for_test(path: Path) -> Path:
    global CONFIG_PATH, _CFG_CACHE
    old = CONFIG_PATH
    CONFIG_PATH = Path(path)
    _CFG_CACHE = fs_atomic.CachedJsonFile(lambda: CONFIG_PATH, missing_raises=False)
    return old


def read_cfg() -> dict[str, Any]:
    return _CFG_CACHE.read()


def write_cfg(cfg: dict[str, Any], *, retries: int = 3) -> None:
    _CFG_CACHE.write(cfg, trailing_newline=True, retries=retries)


def get_profile(cfg: dict[str, Any]) -> str:
    if float(cfg.get("l3_lease_until", 0) or 0) > time.time():
        return "L3"
    p = str(cfg.get("security_profile", "")).strip().upper()
    if p in PROFILES:
        return p
    return "L0" if cfg.get("read_only_mode", False) else "L3"


def lease_remaining_sec(cfg: dict[str, Any]) -> int:
    return max(0, int(float(cfg.get("l3_lease_until", 0) or 0) - time.time()))


def get_ui_mode(cfg: dict[str, Any]) -> str:
    if float(cfg.get("ui_remote_lease_until", 0) or 0) > time.time():
        return "control"
    m = str(cfg.get("ui_remote_mode", "off")).strip().lower()
    return m if m in UI_MODES else "off"


def ui_lease_remaining_sec(cfg: dict[str, Any]) -> int:
    return max(0, int(float(cfg.get("ui_remote_lease_until", 0) or 0) - time.time()))


def query_autostart() -> bool:
    res = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )
    return res.returncode == 0


def invalidate_cloudflared_cache() -> None:
    global _CF_PROC_CACHE, _CF_LAST_SCAN_MONO, _CF_CACHE_GEN
    with _CF_CACHE_LOCK:
        _CF_CACHE_GEN += 1
        _CF_PROC_CACHE = []
        _CF_LAST_SCAN_MONO = 0.0
    try:
        tunnel_manager.invalidate_tunnel_cache()
    except Exception:
        pass


def find_cloudflared_pids(kind: str = "all") -> list[int]:
    norm_kind = str(kind or "all").strip().lower()
    if norm_kind not in ("all", "named", "quick"):
        norm_kind = "all"
    if norm_kind != "all":
        return tunnel_manager.find_cloudflared_pids_by_kind(BASE_DIR, kind=norm_kind)

    global _CF_PROC_CACHE, _CF_LAST_SCAN_MONO
    now_mono = time.monotonic()
    with _CF_CACHE_LOCK:
        gen_snap = _CF_CACHE_GEN
        cached = list(_CF_PROC_CACHE)
        last_scan = _CF_LAST_SCAN_MONO
    if cached and (now_mono - last_scan) < 20.0:
        alive: list[int] = []
        all_ok = True
        for pid, ctime in cached:
            try:
                proc = psutil.Process(pid)
                if proc.is_running() and proc.name().lower() == "cloudflared.exe" and abs(proc.create_time() - ctime) < 1.5:
                    alive.append(pid)
                else:
                    all_ok = False
                    break
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                all_ok = False
                break
        if all_ok and alive:
            return alive
    elif not cached and last_scan > 0.0 and (now_mono - last_scan) < 5.0:
        return []

    found: list[tuple[int, float]] = []
    for p in psutil.process_iter(["pid", "name", "create_time"]):
        try:
            if (p.info.get("name") or "").lower() == "cloudflared.exe":
                cmd = " ".join(p.cmdline() or [])
                if tunnel_manager.classify_cloudflared_cmdline(cmd, base_dir=BASE_DIR) in ("named", "quick"):
                    found.append((int(p.info["pid"]), float(p.info.get("create_time") or 0.0)))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    with _CF_CACHE_LOCK:
        if _CF_CACHE_GEN == gen_snap:
            _CF_PROC_CACHE = found
            _CF_LAST_SCAN_MONO = now_mono
    return [pid for pid, _ in found]


def kill_cloudflared_processes(kind: str = "all") -> list[int]:
    norm_kind = str(kind or "all").strip().lower()
    if norm_kind not in ("all", "named", "quick"):
        norm_kind = "all"
    killed = tunnel_manager.kill_cloudflared_by_kind(BASE_DIR, kind=norm_kind)
    invalidate_cloudflared_cache()
    return killed


def append_tunnel_heal_log(message: str, *, log_path: Path | None = None, max_bytes: int = 1 * 1024 * 1024) -> None:
    target = log_path if log_path is not None else (LOG_DIR / "watchdog.log")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{ts} [WARN] tunnel_watchdog: {message}\n"
        with _WATCHDOG_LOG_LOCK:
            if target.is_file() and target.stat().st_size >= max_bytes:
                bak = target.with_suffix(target.suffix + ".1")
                try:
                    bak.unlink(missing_ok=True)
                    target.replace(bak)
                except OSError:
                    pass
            with target.open("a", encoding="utf-8", errors="ignore") as fp:
                fp.write(line)
    except OSError:
        pass


def log_warn(tag: str, exc: BaseException | str) -> None:
    try:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        msg = f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else str(exc)
        sys.stderr.write(f"{ts} [WARN] {tag}: {msg}\n")
        sys.stderr.flush()
    except OSError:
        pass


def probe_runtime(
    cfg: dict[str, Any],
    autostart_cached: bool,
    etag: str = "",
    cached_snap: dict[str, Any] | None = None,
) -> dict[str, Any]:
    host = str(cfg.get("bind_host", "127.0.0.1"))
    port = int(cfg.get("bind_port", 8767))
    token = str(cfg.get("bearer_token", "")).strip()
    mcp_ok = False
    new_etag = etag
    not_modified = False
    clients_snap: dict[str, Any] = cached_snap if isinstance(cached_snap, dict) and "clients" in cached_snap else {
        "summary": {"total": 0, "executing": 0, "active": 0, "idle": 0, "offline": 0, "bg_tasks_running": 0},
        "accounts": [],
        "clients": [],
        "running_tasks": [],
    }
    try:
        hdrs: dict[str, str] = {}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        if etag:
            hdrs["If-None-Match"] = etag
        req = urllib.request.Request(f"http://{host}:{port}/_internal/clients", headers=hdrs, method="GET")
        with NO_PROXY_OPENER.open(req, timeout=0.8) as r:
            mcp_ok = True
            new_etag = str(r.headers.get("ETag", "") or "").strip() or new_etag
            data = json.loads(r.read().decode("utf-8"))
            if isinstance(data, dict) and "clients" in data:
                clients_snap = data
    except urllib.error.HTTPError as he:
        if he.code == 304:
            mcp_ok = True
            not_modified = True
            new_etag = str(he.headers.get("ETag", "") or "").strip() or etag
        else:
            new_etag = ""
            try:
                with NO_PROXY_OPENER.open(f"http://{host}:{port}/health", timeout=0.8) as r:
                    mcp_ok = json.loads(r.read().decode("utf-8")).get("status") == "ok"
            except (OSError, ValueError):
                pass
    except Exception:
        new_etag = ""
        try:
            with NO_PROXY_OPENER.open(f"http://{host}:{port}/health", timeout=0.8) as r:
                mcp_ok = json.loads(r.read().decode("utf-8")).get("status") == "ok"
        except (OSError, ValueError):
            pass

    tunnel_st = tunnel_manager.probe_tunnel_status(cfg, BASE_DIR, bind_port=port)
    cf_pids = list(tunnel_st.get("cf_pids") or [])
    cf_ok = bool(tunnel_st.get("cf_ok", False))
    return {
        "cfg": cfg,
        "mcp_ok": mcp_ok,
        "cf_ok": cf_ok,
        "cf_pids": cf_pids,
        "tunnel": tunnel_st,
        "autostart": autostart_cached,
        "profile": get_profile(cfg),
        "ui_mode": get_ui_mode(cfg),
        "writes_paused": bool(clients_snap.get("writes_paused", cfg.get("writes_paused", False))),
        "checkpoint_count": int(clients_snap.get("checkpoint_count", 0) or 0),
        "clients_snap": clients_snap,
        "etag": new_etag,
        "not_modified": not_modified,
    }


def run_ps(script_name: str, timeout: int = 30) -> tuple[int, str]:
    script = BASE_DIR / script_name
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )
    return res.returncode, (res.stdout + "\n" + res.stderr).strip()


def internal_post(endpoint: str, payload: dict[str, Any], timeout: float = 3.0) -> tuple[bool, dict[str, Any]]:
    cfg = read_cfg()
    host = str(cfg.get("bind_host", "127.0.0.1"))
    port = int(cfg.get("bind_port", 8767))
    token = str(cfg.get("bearer_token", "")).strip()
    hdrs = {"Content-Type": "application/json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"http://{host}:{port}{endpoint}", data=body, headers=hdrs, method="POST")
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            return True, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return False, json.loads(exc.read().decode("utf-8"))
        except Exception:
            return False, {"ok": False, "error": f"HTTP {exc.code}"}
    except Exception as exc:
        return False, {"ok": False, "error": str(exc)}


def internal_get(endpoint: str, timeout: float = 3.0) -> tuple[bool, dict[str, Any]]:
    cfg = read_cfg()
    host = str(cfg.get("bind_host", "127.0.0.1"))
    port = int(cfg.get("bind_port", 8767))
    token = str(cfg.get("bearer_token", "")).strip()
    hdrs = {"Authorization": f"Bearer {token}"} if token else {}
    req = urllib.request.Request(f"http://{host}:{port}{endpoint}", headers=hdrs, method="GET")
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            return True, json.loads(r.read().decode("utf-8"))
    except Exception as exc:
        return False, {"ok": False, "error": str(exc)}


class RotatingTextStream:
    """Thread-safe line-buffered text stream with size-based single-backup rotation."""

    def __init__(self, path: Path, max_bytes: int = 2 * 1024 * 1024) -> None:
        self.path = Path(path)
        self.max_bytes = max(1024, int(max_bytes))
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = self.path.open("a", encoding="utf-8", buffering=1)

    def _rotate_locked(self) -> None:
        try:
            self._fp.flush()
            self._fp.close()
        except OSError:
            pass
        bak = self.path.with_suffix(self.path.suffix + ".1")
        try:
            bak.unlink(missing_ok=True)
            if self.path.exists():
                self.path.replace(bak)
        except OSError:
            pass
        self._fp = self.path.open("a", encoding="utf-8", buffering=1)

    def write(self, s: str) -> int:
        if not s:
            return 0
        with self._lock:
            try:
                if self.path.is_file() and self.path.stat().st_size >= self.max_bytes:
                    self._rotate_locked()
            except OSError:
                pass
            return self._fp.write(s)

    def flush(self) -> None:
        with self._lock:
            try:
                self._fp.flush()
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            try:
                self._fp.close()
            except OSError:
                pass

    def isatty(self) -> bool:
        return False


def clear_layout(layout: Any) -> None:
    """Safely remove and deleteLater all items/widgets inside a Qt layout."""
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.deleteLater()
        else:
            sub = item.layout()
            if sub is not None:
                clear_layout(sub)


def set_btn_variant(btn: Any, variant: str) -> None:
    if btn.property("variant") == variant:
        return
    btn.setProperty("variant", variant)
    btn.style().unpolish(btn)
    btn.style().polish(btn)
    btn.update()
