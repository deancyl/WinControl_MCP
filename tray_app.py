"""WinControl_MCP v0.5.0 Native Desktop GUI (CustomTkinter) + Low-CPU System Tray (pystray)."""

from __future__ import annotations

import contextlib
import copy
import ctypes
import ctypes.wintypes as _wintypes
import datetime
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import winsound
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Any

import customtkinter as ctk
import psutil
import pystray
from PIL import Image, ImageDraw, ImageTk

import cdp_driver
import delegate_cli
import fs_atomic
import skills_dialog
import tunnel_watchdog
import ui_state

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

VISION_MODES = {
    "ocr": "系统离线 OCR (默认，零密钥)",
    "off": "关闭 (仅原生图片)",
    "ollama": "本地 Ollama / LM Studio",
    "gemini": "云端 Gemini API",
}
VISION_LABEL_TO_CODE = {v: k for k, v in VISION_MODES.items()}

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_TRAY_ICON_CACHE: dict[tuple[bool, bool, str, str, bool], Image.Image] = {}
_BASE_TRAY_IMG: Image.Image | None = None
_WIN_HICON_BIG: int | None = None
_WIN_HICON_SMALL: int | None = None

_APP_USER_MODEL_ID = "WinControl.MCP.Desktop.v0.2"


def _set_windows_app_id() -> None:
    """Assign explicit AppUserModelID so Windows taskbar uses WinControl logo instead of Python icon."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(_APP_USER_MODEL_ID)
    except Exception:
        pass


def _load_win32_icons() -> tuple[int, int]:
    global _WIN_HICON_BIG, _WIN_HICON_SMALL
    if _WIN_HICON_BIG is not None and _WIN_HICON_SMALL is not None:
        return _WIN_HICON_BIG, _WIN_HICON_SMALL
    if not ICON_ICO.is_file():
        return 0, 0
    try:
        user32 = ctypes.windll.user32
        user32.LoadImageW.argtypes = [
            _wintypes.HINSTANCE,
            _wintypes.LPCWSTR,
            _wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            _wintypes.UINT,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        ico_str = str(ICON_ICO)
        h_big = int(user32.LoadImageW(None, ico_str, 1, 48, 48, 0x00000010) or 0)
        h_small = int(user32.LoadImageW(None, ico_str, 1, 16, 16, 0x00000010) or 0)
        _WIN_HICON_BIG = h_big
        _WIN_HICON_SMALL = h_small
        return h_big, h_small
    except Exception:
        return 0, 0


def _apply_win32_window_icon(win: Any) -> None:
    """Set both Tk iconbitmap and Win32 WM_SETICON (ICON_BIG + ICON_SMALL) on the outer window frame."""
    try:
        if ICON_ICO.is_file():
            win.iconbitmap(str(ICON_ICO))
    except Exception:
        pass
    try:
        h_big, h_small = _load_win32_icons()
        if not (h_big or h_small):
            return
        win.update_idletasks()
        user32 = ctypes.windll.user32
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [ctypes.c_void_p, _wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        wid = int(win.winfo_id())
        hwnd = int(user32.GetParent(wid) or wid)
        if h_big:
            user32.SendMessageW(hwnd, 0x0080, 1, h_big)  # WM_SETICON, ICON_BIG
        if h_small:
            user32.SendMessageW(hwnd, 0x0080, 0, h_small)  # WM_SETICON, ICON_SMALL
    except Exception:
        pass


def _acquire_singleton() -> bool:
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, "WinControlMCP_Tray_Singleton_Mutex")
    err = ctypes.windll.kernel32.GetLastError()
    return bool(handle) and err != 183  # ERROR_ALREADY_EXISTS = 183


def _get_top_win32_hwnd(widget: Any) -> int:
    """Resolve the outer top-level Win32 HWND for a Tk/CTk widget."""
    if os.name != "nt":
        return 0
    try:
        wid = int(widget.winfo_id())
        user32 = ctypes.windll.user32
        user32.GetAncestor.argtypes = [ctypes.c_void_p, _wintypes.UINT]
        user32.GetAncestor.restype = ctypes.c_void_p
        GA_ROOT = 2
        root_hwnd = user32.GetAncestor(wid, GA_ROOT)
        return int(root_hwnd or wid)
    except Exception:
        return 0


def _enable_win32_composited(win: Any) -> None:
    """No-op kept for backward compatibility.

    NOTE (v0.3.8): Enabling Win32 WS_EX_COMPOSITED on Tk 8.6 top-level windows
    conflicts with GDI ScrollWindowEx / tk.Text painting, causing severe scroll
    ghosting in CTkScrollableFrame and unpainted bleed-through on CTkTextbox.
    Tear-free tab switching is handled cleanly via top-level WM_SETREDRAW +
    grid_remove/grid + update_idletasks + single-frame RedrawWindow.
    """
    return None


@contextlib.contextmanager
def _win32_freeze_redraw(widget: Any):
    """Freeze Win32 WM_PAINT on the top-level HWND during layout swaps, then flush atomically in one frame.

    Targeting GA_ROOT (top-level HWND) instead of a child frame ensures nested
    CTkScrollableFrame / Canvas child HWNDs cannot leak intermediate paints mid-switch.
    """
    hwnd = 0
    user32 = None
    if os.name == "nt":
        try:
            hwnd = _get_top_win32_hwnd(widget)
            user32 = ctypes.windll.user32
            user32.SendMessageW.argtypes = [ctypes.c_void_p, _wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p]
            user32.SendMessageW.restype = ctypes.c_ssize_t
            user32.RedrawWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, _wintypes.UINT]
            user32.RedrawWindow.restype = _wintypes.BOOL
        except Exception:
            hwnd = 0
    WM_SETREDRAW = 0x000B
    RDW_INVALIDATE = 0x0001
    RDW_ERASE = 0x0004
    RDW_ALLCHILDREN = 0x0080
    RDW_UPDATENOW = 0x0100
    RDW_FRAME = 0x0400
    if hwnd and user32 is not None:
        try:
            user32.SendMessageW(hwnd, WM_SETREDRAW, 0, 0)
        except Exception:
            hwnd = 0
    try:
        yield
    finally:
        if hwnd and user32 is not None:
            try:
                user32.SendMessageW(hwnd, WM_SETREDRAW, 1, 0)
                user32.RedrawWindow(
                    hwnd,
                    None,
                    None,
                    RDW_ERASE | RDW_FRAME | RDW_INVALIDATE | RDW_ALLCHILDREN | RDW_UPDATENOW,
                )
            except Exception:
                pass


class SmoothTabContainer(ctk.CTkFrame):
    """Tear-free, zero-bleed replacement for `CTkTabview` on Windows (v0.3.8).

    Uses true `grid_remove()` / `grid()` hiding (so inactive Win32 HWNDs are
    genuinely unmapped with SW_HIDE and can NEVER bleed through onto `CTkTextbox`
    or other tabs) wrapped inside top-level `WM_SETREDRAW(0/1)` + synchronous
    `update_idletasks()` + single-frame `RedrawWindow(RDW_ALLCHILDREN | RDW_UPDATENOW)`.
    """

    def __init__(
        self,
        master: Any,
        *,
        corner_radius: int = 10,
        command: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(master, corner_radius=corner_radius, fg_color="#1f232b", **kwargs)
        self._command = command
        self._tab_dict: dict[str, ctk.CTkFrame] = {}
        self._name_list: list[str] = []
        self._current_name: str = ""
        self._pending_cb_id: Any = None

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=0)
        self.grid_rowconfigure(1, weight=1)

        nav_bar = ctk.CTkFrame(self, fg_color="transparent")
        nav_bar.grid(row=0, column=0, padx=10, pady=(8, 4), sticky="ew")
        self._segmented_button = ctk.CTkSegmentedButton(
            nav_bar,
            values=[],
            corner_radius=8,
            command=self._on_seg_click,
        )
        self._segmented_button.pack(anchor="center")

        self._content_host = ctk.CTkFrame(self, corner_radius=8, fg_color="#1f232b")
        self._content_host.grid(row=1, column=0, padx=6, pady=(2, 6), sticky="nsew")
        self._content_host.grid_columnconfigure(0, weight=1)
        self._content_host.grid_rowconfigure(0, weight=1)

    def add(self, name: str) -> ctk.CTkFrame:
        if name in self._tab_dict:
            raise ValueError(f"Tab '{name}' already exists")
        frame = ctk.CTkFrame(self._content_host, corner_radius=0, fg_color="#1f232b")
        self._tab_dict[name] = frame
        self._name_list.append(name)
        self._segmented_button.insert(len(self._name_list) - 1, name)
        if len(self._name_list) == 1:
            self._current_name = name
            self._segmented_button.set(name)
            frame.grid(row=0, column=0, sticky="nsew")
            frame.tkraise()
        else:
            # Truly unmapped via grid_remove so inactive child HWNDs cannot ghost or bleed through
            frame.grid(row=0, column=0, sticky="nsew")
            frame.grid_remove()
        return frame

    def tab(self, name: str) -> ctk.CTkFrame:
        if name not in self._tab_dict:
            raise ValueError(f"Tab '{name}' not found")
        return self._tab_dict[name]

    def get(self) -> str:
        return self._current_name

    def _on_seg_click(self, name: str) -> None:
        self._switch_to(name, fire_command=True)

    def set(self, name: str) -> None:
        if name not in self._tab_dict:
            raise ValueError(f"Tab '{name}' not found")
        self._segmented_button.set(name)
        self._switch_to(name, fire_command=True)

    def _switch_to(self, name: str, *, fire_command: bool) -> None:
        if name not in self._tab_dict or name == self._current_name:
            return
        self._current_name = name

        with _win32_freeze_redraw(self.winfo_toplevel()):
            for tname, tframe in self._tab_dict.items():
                if tname != name:
                    tframe.grid_remove()
            target = self._tab_dict[name]
            target.grid(row=0, column=0, sticky="nsew")
            target.tkraise()
            # Flush geometry changes synchronously while WM_SETREDRAW is frozen
            # so RedrawWindow paints the final layout in a single crisp frame.
            self.update_idletasks()

        if fire_command and self._command:
            if self._pending_cb_id is not None:
                try:
                    self.after_cancel(self._pending_cb_id)
                except Exception:
                    pass
            self._pending_cb_id = self.after_idle(self._run_deferred_command)

    def _run_deferred_command(self) -> None:
        self._pending_cb_id = None
        if self._command:
            self._command()


_CFG_CACHE = fs_atomic.CachedJsonFile(lambda: CONFIG_PATH, missing_raises=False)
_CF_CACHE_LOCK = threading.Lock()
_CF_CACHE_GEN: int = 0
_CF_PROC_CACHE: list[tuple[int, float]] = []
_CF_LAST_SCAN_MONO: float = 0.0
_WATCHDOG_LOG_LOCK = threading.Lock()


def _invalidate_cloudflared_cache() -> None:
    global _CF_PROC_CACHE, _CF_LAST_SCAN_MONO, _CF_CACHE_GEN
    with _CF_CACHE_LOCK:
        _CF_CACHE_GEN += 1
        _CF_PROC_CACHE = []
        _CF_LAST_SCAN_MONO = 0.0


def _read_cfg() -> dict[str, Any]:
    return _CFG_CACHE.read()


def _write_cfg(cfg: dict[str, Any], *, retries: int = 3) -> None:
    _CFG_CACHE.write(cfg, trailing_newline=True, retries=retries)


def _get_profile(cfg: dict[str, Any]) -> str:
    if float(cfg.get("l3_lease_until", 0) or 0) > time.time():
        return "L3"
    p = str(cfg.get("security_profile", "")).strip().upper()
    if p in PROFILES:
        return p
    return "L0" if cfg.get("read_only_mode", False) else "L3"


def _lease_remaining_sec(cfg: dict[str, Any]) -> int:
    rem = int(float(cfg.get("l3_lease_until", 0) or 0) - time.time())
    return max(0, rem)


def _get_ui_mode(cfg: dict[str, Any]) -> str:
    if float(cfg.get("ui_remote_lease_until", 0) or 0) > time.time():
        return "control"
    m = str(cfg.get("ui_remote_mode", "off")).strip().lower()
    return m if m in UI_MODES else "off"


def _ui_lease_remaining_sec(cfg: dict[str, Any]) -> int:
    rem = int(float(cfg.get("ui_remote_lease_until", 0) or 0) - time.time())
    return max(0, rem)


def _query_autostart() -> bool:
    res = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )
    return res.returncode == 0


def _find_cloudflared_pids() -> list[int]:
    """Check cached cloudflared Process(pid, create_time) first; rescan only on miss/exit."""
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
    base_low = str(BASE_DIR).lower()
    for p in psutil.process_iter(["pid", "name", "create_time"]):
        try:
            if (p.info.get("name") or "").lower() == "cloudflared.exe":
                cmd = " ".join(p.cmdline() or []).lower()
                if base_low in cmd or "wincontrol_mcp" in cmd:
                    found.append((int(p.info["pid"]), float(p.info.get("create_time") or 0.0)))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    with _CF_CACHE_LOCK:
        if _CF_CACHE_GEN == gen_snap:
            _CF_PROC_CACHE = found
            _CF_LAST_SCAN_MONO = now_mono
    return [pid for pid, _ in found]


def _kill_cloudflared_processes() -> list[int]:
    """Terminate only WinControl_MCP's own cloudflared.exe processes and clear PID cache."""
    global _CF_PROC_CACHE, _CF_LAST_SCAN_MONO
    pids = _find_cloudflared_pids()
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
    _invalidate_cloudflared_cache()
    return killed


def _append_tunnel_heal_log(message: str, *, log_path: Path | None = None, max_bytes: int = 1 * 1024 * 1024) -> None:
    """Append watchdog events to dedicated .logs/watchdog.log with size rotation (never contends on server.log)."""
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


def _log_warn(tag: str, exc: BaseException | str) -> None:
    """Write a non-fatal warning line to stderr (routed into rotating tray.log)."""
    try:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        msg = f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else str(exc)
        sys.stderr.write(f"{ts} [WARN] {tag}: {msg}\n")
        sys.stderr.flush()
    except OSError:
        pass


def _probe_runtime(
    cfg: dict[str, Any],
    autostart_cached: bool,
    etag: str = "",
    cached_snap: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Low-overhead runtime probe (single /_internal/clients with ETag 304 + cached Process check)."""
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
        with _NO_PROXY_OPENER.open(req, timeout=0.8) as r:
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
                with _NO_PROXY_OPENER.open(f"http://{host}:{port}/health", timeout=0.8) as r:
                    mcp_ok = json.loads(r.read().decode("utf-8")).get("status") == "ok"
            except (OSError, ValueError):
                pass
    except Exception:
        new_etag = ""
        try:
            with _NO_PROXY_OPENER.open(f"http://{host}:{port}/health", timeout=0.8) as r:
                mcp_ok = json.loads(r.read().decode("utf-8")).get("status") == "ok"
        except (OSError, ValueError):
            pass

    cf_pids = _find_cloudflared_pids()

    return {
        "cfg": cfg,
        "mcp_ok": mcp_ok,
        "cf_ok": len(cf_pids) > 0,
        "cf_pids": cf_pids,
        "autostart": autostart_cached,
        "profile": _get_profile(cfg),
        "ui_mode": _get_ui_mode(cfg),
        "writes_paused": bool(clients_snap.get("writes_paused", cfg.get("writes_paused", False))),
        "checkpoint_count": int(clients_snap.get("checkpoint_count", 0) or 0),
        "clients_snap": clients_snap,
        "etag": new_etag,
        "not_modified": not_modified,
    }


def _get_base_tray_image() -> Image.Image:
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


def _make_tray_icon(
    mcp_ok: bool,
    cf_ok: bool,
    profile: str,
    ui_mode: str = "off",
    writes_paused: bool = False,
) -> Image.Image:
    key = (mcp_ok, cf_ok, profile, ui_mode, writes_paused)
    cached = _TRAY_ICON_CACHE.get(key)
    if cached is not None:
        return cached

    if not mcp_ok:
        dot = "#ef4444"  # Red: offline
    elif writes_paused:
        dot = "#f97316"  # Orange-Red: emergency writes paused
    elif not cf_ok:
        dot = "#f59e0b"  # Amber: local only
    elif ui_mode == "control":
        dot = "#a855f7"  # Purple: active UI Remote control lease
    elif profile in ("L0", "L1"):
        dot = "#38bdf8"  # Sky Blue: safe read-only / sandbox edit
    else:
        dot = "#22c55e"  # Green: L2/L3 active + tunnel online

    img = _get_base_tray_image().copy()
    d = ImageDraw.Draw(img)
    # High-contrast bottom-right status badge
    d.ellipse((38, 38, 62, 62), fill="#020617", outline="#e2e8f0", width=2)
    d.ellipse((42, 42, 58, 58), fill=dot)
    _TRAY_ICON_CACHE[key] = img
    return img


def _run_ps(script_name: str, timeout: int = 30) -> tuple[int, str]:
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


class WinControlDesktopApp:
    def __init__(self, start_minimized: bool = False) -> None:
        _set_windows_app_id()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.root = ctk.CTk()
        self.root.title("WinControl MCP 控制台 v0.5.0")
        self.root.geometry("980x730")
        self.root.minsize(900, 660)
        self._tk_icon_photo: Any = None
        if ICON_PNG.is_file():
            try:
                _img_ico = Image.open(ICON_PNG).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
                self._tk_icon_photo = ImageTk.PhotoImage(_img_ico)
                self.root.iconphoto(True, self._tk_icon_photo)
            except Exception:
                pass
        _apply_win32_window_icon(self.root)
        # Re-apply after 260ms to override CustomTkinter's internal 200ms default icon reset
        self.root.after(260, lambda: _apply_win32_window_icon(self.root))
        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)
        self.root.report_callback_exception = self._report_tk_exception

        self._show_bearer = False
        self._show_cf = False
        self._log_src = "audit"
        self._log_sig: tuple[str, int, int] | None = None
        self._stop_event = threading.Event()
        self._tray: pystray.Icon | None = None
        self._tray_ready: bool = False
        self._tray_lock = threading.Lock()
        self._last_tray_sig: tuple[Any, ...] | None = None
        self._last_state: dict[str, Any] = {}
        self._loops_snap: dict[str, Any] = {}
        self._clients_etag: str = ""
        self._cached_clients_snap: dict[str, Any] = {}
        self._lease_deadline_mono: float = 0.0
        self._ui_lease_deadline_mono: float = 0.0
        self._tick_after_id: str | None = None
        self._ui_cache: dict[str, Any] = {}
        self._current_tab: str = "总览与控制"
        self._window_visible: bool = not start_minimized
        self._autostart_cached: bool = False
        self._active_approvals: set[str] = set()
        self._explorer_pids: set[int] = set()
        self._dirty_restart = False
        self._dirty_hot = False
        self._root_items: list[str] = []
        self._user_stopped = False
        self._cf_healing = False
        self._last_cf_heal_ts = 0.0
        self._subtitle_restore_after_id: str | None = None
        self._tunnel_watchdog = tunnel_watchdog.TunnelWatchdog()
        self._delegate_snap: dict[str, Any] = {}
        self._delegate_probe: list[dict[str, Any]] = []
        self._delegate_hosts: list[dict[str, Any]] = []
        self._last_cdp_probe_mono: float = 0.0
        self._activity_filter: str = "all"
        self._last_activity_sig: str = ""
        self._last_delegate_hosts_sig: str = ""
        self._last_delegate_acc_sig: str = ""
        self._last_unclaimed_sig: str = ""
        self._unclaimed_visible: bool = False
        self._proj_hosts_visible: bool = False
        self._local_agent_vars: dict[str, ctk.BooleanVar] = {}
        self._local_agent_widgets: dict[str, dict[str, Any]] = {}
        self._human_banner_visible: bool = False
        self._refresh_lock = threading.Lock()
        self._refresh_pending: bool = False
        self._notified_human_tasks: set[str] = set()

        self._build_ui()
        self._load_cfg_to_ui()
        self._start_tray()

        threading.Thread(target=self._init_autostart_async, daemon=True).start()
        threading.Thread(target=self._poll_loop, daemon=True).start()

        if start_minimized:
            self.root.withdraw()

    def _report_tk_exception(self, exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            err_log = LOG_DIR / "tray_ui_errors.log"
            ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            tb_txt = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            with err_log.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] Unhandled Tk callback exception:\n{tb_txt}\n")
        except Exception:
            pass

    def _init_autostart_async(self) -> None:
        self._autostart_cached = _query_autostart()
        self._refresh_once()

    # ------------------------------------------------------------------
    # UI Layout (Header + 4 Tabs)
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(2, weight=1)

        # 1. Header & Service Actions
        hdr = ctk.CTkFrame(self.root, corner_radius=10)
        hdr.grid(row=0, column=0, padx=14, pady=(12, 6), sticky="ew")
        hdr.grid_columnconfigure(0, weight=1)

        title_box = ctk.CTkFrame(hdr, fg_color="transparent")
        title_box.grid(row=0, column=0, padx=14, pady=10, sticky="w")
        if ICON_PNG.is_file():
            try:
                self._header_logo = ctk.CTkImage(
                    light_image=Image.open(ICON_PNG).convert("RGBA"),
                    dark_image=Image.open(ICON_PNG).convert("RGBA"),
                    size=(36, 36),
                )
                ctk.CTkLabel(title_box, image=self._header_logo, text="").pack(side="left", padx=(0, 10))
            except Exception:
                pass
        title_txt_box = ctk.CTkFrame(title_box, fg_color="transparent")
        title_txt_box.pack(side="left")
        ctk.CTkLabel(title_txt_box, text="WinControl MCP 原生控制台", font=ctk.CTkFont(size=18, weight="bold")).pack(anchor="w")
        self._default_subtitle = "统一双工桌面引擎 v0.5.0 · Gemini 控本机 + 省额委派 + Beta 双脑闭环 + 出图与 Flow 协同"
        self._default_subtitle_color = "#94a3b8"
        self.lbl_sub = ctk.CTkLabel(
            title_txt_box,
            text=self._default_subtitle,
            text_color=self._default_subtitle_color,
            font=ctk.CTkFont(size=12),
            anchor="w",
            justify="left",
        )
        self.lbl_sub.pack(anchor="w")

        btn_box = ctk.CTkFrame(hdr, fg_color="transparent")
        btn_box.grid(row=0, column=1, padx=14, pady=10, sticky="e")
        ctk.CTkButton(btn_box, text="操作手册", width=82, fg_color="#1e293b", hover_color="#334155", command=self._open_wiki).pack(side="left", padx=4)
        ctk.CTkButton(btn_box, text="启动全部", width=82, command=lambda: self._bg_action("start")).pack(side="left", padx=4)
        ctk.CTkButton(btn_box, text="重启服务", width=82, fg_color="#334155", command=lambda: self._bg_action("restart")).pack(side="left", padx=4)
        ctk.CTkButton(btn_box, text="停止全部", width=82, fg_color="#991b1b", hover_color="#b91c1c", command=lambda: self._bg_action("stop")).pack(side="left", padx=4)

        # 2. Live Status Strip
        bar = ctk.CTkFrame(self.root, corner_radius=10)
        bar.grid(row=1, column=0, padx=14, pady=(0, 6), sticky="ew")
        bar.grid_columnconfigure((0, 1, 2, 3), weight=1)

        self.lbl_mcp = ctk.CTkLabel(bar, text="MCP (8767): 检测中...", font=ctk.CTkFont(size=13, weight="bold"))
        self.lbl_mcp.grid(row=0, column=0, padx=(14, 6), pady=10, sticky="w")

        cf_strip = ctk.CTkFrame(bar, fg_color="transparent")
        cf_strip.grid(row=0, column=1, padx=6, pady=8, sticky="w")
        self.lbl_cf = ctk.CTkLabel(cf_strip, text="隧道: 检测中...", font=ctk.CTkFont(size=13, weight="bold"))
        self.lbl_cf.pack(side="left", padx=(0, 8))
        self.btn_reconnect_tunnel = ctk.CTkButton(
            cf_strip,
            text="重连隧道",
            height=24,
            width=68,
            fg_color="#1e293b",
            hover_color="#0284c7",
            text_color="#cbd5e1",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._reconnect_tunnel_manual,
        )
        self.btn_reconnect_tunnel.pack(side="left")

        self.btn_clients_pill = ctk.CTkButton(
            bar,
            text="账号: 检测中...",
            height=28,
            width=182,
            fg_color="#1e293b",
            hover_color="#334155",
            text_color="#94a3b8",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._jump_to_clients_tab,
        )
        self.btn_clients_pill.grid(row=0, column=2, padx=6, pady=8, sticky="w")

        right_st = ctk.CTkFrame(bar, fg_color="transparent")
        right_st.grid(row=0, column=3, padx=(6, 14), pady=8, sticky="e")
        self.lbl_badge = ctk.CTkLabel(right_st, text="L1 | Remote: OFF | 委派: OFF", text_color="#38bdf8", font=ctk.CTkFont(size=12, weight="bold"))
        self.lbl_badge.pack(side="left", padx=(0, 8))
        self.btn_pause_writes = ctk.CTkButton(
            right_st,
            text="暂停写入",
            width=96,
            fg_color="#334155",
            hover_color="#b45309",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._toggle_writes_paused,
        )
        self.btn_pause_writes.pack(side="left", padx=(0, 6))
        self.btn_auto = ctk.CTkButton(right_st, text="开机自启: ...", width=116, fg_color="#334155", command=self._toggle_autostart)
        self.btn_auto.pack(side="left")

        # 2.5 Human-Intervention Banner (hidden unless a delegated task awaits Allow/Deny or login)
        self.human_banner = ctk.CTkFrame(self.root, corner_radius=8, fg_color="#7c2d12", border_width=1, border_color="#f97316")
        self.human_banner.grid_columnconfigure(0, weight=1)
        self.lbl_human_banner = ctk.CTkLabel(
            self.human_banner,
            text="⚠️ Gemini Web 等待人工确认 (Allow/Deny 或登录)",
            text_color="#ffedd5",
            font=ctk.CTkFont(size=12, weight="bold"),
            anchor="w",
        )
        self.lbl_human_banner.grid(row=0, column=0, padx=12, pady=6, sticky="w")
        ctk.CTkButton(
            self.human_banner,
            text="一键置顶浏览器窗口",
            width=140,
            height=26,
            fg_color="#ea580c",
            hover_color="#c2410c",
            command=self._focus_gemini_browser,
        ).grid(row=0, column=1, padx=10, pady=6, sticky="e")
        # Initially hidden; shown at row=2 while tabs shift to row=3 when active
        self.root.grid_rowconfigure(2, weight=0)
        self.root.grid_rowconfigure(3, weight=1)

        # 3. Four-Tab Unified Cockpit Workspace (v0.3.6 Tear-Free SmoothTabContainer)
        self.tabs = SmoothTabContainer(self.root, corner_radius=10, command=self._on_tab_changed)
        self.tabs.grid(row=3, column=0, padx=14, pady=(0, 12), sticky="nsew")
        tab_ctrl = self.tabs.add("总览与控制")
        tab_acc = self.tabs.add("账号与接入")
        tab_logs = self.tabs.add("实时日志")
        tab_cfg = self.tabs.add("系统设置")

        self._build_control_tab(tab_ctrl)
        self._build_accounts_tab(tab_acc)
        self._build_logs_tab(tab_logs)
        self._build_settings_tab(tab_cfg)

    def _build_control_tab(self, parent: ctk.CTkFrame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        # Upper Half: Compact Unified Controls (Security Profile + Remote + Single Delegate Master Switch + Quick Actions)
        ctrl_card = ctk.CTkFrame(parent, corner_radius=10)
        ctrl_card.grid(row=0, column=0, padx=8, pady=(6, 6), sticky="ew")
        ctrl_card.grid_columnconfigure(0, weight=1)

        # Row 1: Security Profile
        r1 = ctk.CTkFrame(ctrl_card, fg_color="transparent")
        r1.grid(row=0, column=0, padx=12, pady=(10, 4), sticky="ew")
        ctk.CTkLabel(r1, text="安全权限档位", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=(0, 8))
        self.lbl_prof_hint = ctk.CTkLabel(r1, text=PROFILE_HINTS["L1"], text_color="#94a3b8", font=ctk.CTkFont(size=11))
        self.lbl_prof_hint.pack(side="left", padx=4)
        self.btn_lease = ctk.CTkButton(r1, text="L3 临时 15分", width=112, height=26, fg_color="#0f766e", hover_color="#115e59", command=self._on_btn_lease_click)
        self.btn_lease.pack(side="right")

        self.seg_prof = ctk.CTkSegmentedButton(ctrl_card, values=list(PROFILES.values()), command=self._on_profile_selected, height=28)
        self.seg_prof.grid(row=1, column=0, padx=12, pady=(0, 8), sticky="ew")

        # Row 2: Dual-Track UI Remote
        r2 = ctk.CTkFrame(ctrl_card, fg_color="transparent")
        r2.grid(row=2, column=0, padx=12, pady=(2, 4), sticky="ew")
        ctk.CTkLabel(r2, text="桌面遥控 Remote", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=(0, 8))
        ctk.CTkLabel(r2, text="Observe 仅观察截图；Control 租约内可点击输入，随时可急停", text_color="#94a3b8", font=ctk.CTkFont(size=11)).pack(side="left", padx=4)
        self.btn_ui_lease = ctk.CTkButton(r2, text="遥控 15分", width=112, height=26, fg_color="#7e22ce", hover_color="#6b21a8", command=self._on_btn_ui_lease_click)
        self.btn_ui_lease.pack(side="right")

        self.seg_ui = ctk.CTkSegmentedButton(ctrl_card, values=list(UI_MODES.values()), command=self._on_ui_mode_selected, height=28)
        self.seg_ui.grid(row=3, column=0, padx=12, pady=(0, 8), sticky="ew")

        # Row 3: Single Delegate Master Switch + Approval Switch + Quick Actions
        r3 = ctk.CTkFrame(ctrl_card, corner_radius=8, fg_color="#0f172a")
        r3.grid(row=4, column=0, padx=12, pady=(2, 10), sticky="ew")

        self.var_delegate_enabled = ctk.BooleanVar(value=False)
        self.sw_delegate_home = ctk.CTkSwitch(
            r3,
            text="省额委派模式",
            variable=self.var_delegate_enabled,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_delegate_switch_toggled,
        )
        self.sw_delegate_home.pack(side="left", padx=(10, 8), pady=8)

        self.lbl_delegate_home_hint = ctk.CTkLabel(
            r3,
            text="检测中...",
            text_color="#94a3b8",
            font=ctk.CTkFont(size=11),
        )
        self.lbl_delegate_home_hint.pack(side="left", padx=(0, 10))

        self.var_approval = ctk.BooleanVar(value=True)
        self.sw_approval = ctk.CTkSwitch(
            r3,
            text="提权弹窗确认",
            variable=self.var_approval,
            font=ctk.CTkFont(size=11),
            command=self._toggle_interactive_approval,
        )
        self.sw_approval.pack(side="left", padx=6)

        ctk.CTkButton(
            r3,
            text="▶ 发测试任务",
            width=102,
            height=26,
            fg_color="#15803d",
            hover_color="#166534",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._run_smoke_delegate_task,
        ).pack(side="right", padx=(4, 8), pady=6)
        self.btn_checkpoints = ctk.CTkButton(
            r3,
            text="文件撤回 / 快照",
            width=116,
            height=26,
            fg_color="#1e3a8a",
            hover_color="#1d4ed8",
            font=ctk.CTkFont(size=11),
            command=self._open_checkpoints_dialog,
        )
        self.btn_checkpoints.pack(side="right", padx=4, pady=6)
        ctk.CTkButton(
            r3,
            text="打开工作区",
            width=84,
            height=26,
            fg_color="#334155",
            font=ctk.CTkFont(size=11),
            command=self._open_default_workspace,
        ).pack(side="right", padx=4, pady=6)

        # Lower Half: Unified Live Activity Stream (Forward MCP + Reverse Delegation)
        feed_card = ctk.CTkFrame(parent, corner_radius=10)
        feed_card.grid(row=1, column=0, padx=8, pady=(0, 6), sticky="nsew")
        feed_card.grid_columnconfigure(0, weight=1)
        feed_card.grid_rowconfigure(1, weight=1)

        f_hdr = ctk.CTkFrame(feed_card, fg_color="transparent")
        f_hdr.grid(row=0, column=0, padx=12, pady=(8, 4), sticky="ew")
        ctk.CTkLabel(f_hdr, text="实时活动流", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=(0, 10))
        self._activity_filter_btns: dict[str, ctk.CTkButton] = {}
        for f_code, f_lbl in [("all", "全部"), ("forward", "正向控本机"), ("delegate", "反向委派")]:
            btn_f = ctk.CTkButton(
                f_hdr,
                text=f_lbl,
                width=74 if f_code != "all" else 52,
                height=24,
                fg_color="#0284c7" if f_code == "all" else "#334155",
                hover_color="#0369a1" if f_code == "all" else "#475569",
                font=ctk.CTkFont(size=11, weight="bold" if f_code == "all" else "normal"),
                command=lambda c=f_code: self._switch_activity_filter(c),
            )
            btn_f.pack(side="left", padx=2)
            self._activity_filter_btns[f_code] = btn_f

        ctk.CTkButton(f_hdr, text="清理离线", width=68, height=24, fg_color="#334155", font=ctk.CTkFont(size=11), command=self._clear_offline_clients).pack(side="right", padx=(4, 0))
        self.btn_stop_beta_loop = ctk.CTkButton(
            f_hdr,
            text="中止闭环",
            width=68,
            height=24,
            fg_color="#7f1d1d",
            hover_color="#991b1b",
            font=ctk.CTkFont(size=11),
            command=self._stop_active_beta_loop,
        )
        ctk.CTkButton(f_hdr, text="刷新", width=56, height=24, fg_color="#334155", font=ctk.CTkFont(size=11), command=self._refresh_delegate_async).pack(side="right", padx=4)

        # Single-HWND colored read-only text stream (zero child-Canvas scroll ghosting, 60fps smooth)
        self.activity_box = ctk.CTkTextbox(
            feed_card,
            corner_radius=8,
            fg_color="#0f172a",
            text_color="#cbd5e1",
            font=ctk.CTkFont(family="Microsoft YaHei UI", size=11),
            wrap="word",
            activate_scrollbars=True,
        )
        self.activity_box.grid(row=1, column=0, padx=10, pady=(0, 8), sticky="nsew")
        tb_inner = self.activity_box._textbox
        tb_inner.tag_configure("badge_fwd", foreground="#38bdf8")
        tb_inner.tag_configure("badge_del", foreground="#4ade80")
        tb_inner.tag_configure("badge_warn", foreground="#fbbf24")
        tb_inner.tag_configure("badge_err", foreground="#f87171")
        tb_inner.tag_configure("meta", foreground="#e2e8f0")
        tb_inner.tag_configure("ts", foreground="#64748b")
        tb_inner.tag_configure("body", foreground="#cbd5e1")
        tb_inner.tag_configure("sep", foreground="#1e293b")
        tb_inner.tag_configure("empty", foreground="#94a3b8")
        self.activity_box.configure(state="disabled")

    def _build_settings_tab(self, parent: ctk.CTkFrame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)

        scroll = ctk.CTkScrollableFrame(parent, fg_color="#1a1d24")
        scroll.grid(row=0, column=0, padx=4, pady=4, sticky="nsew")
        scroll.grid_columnconfigure(1, weight=1)

        # Endpoint preview (readonly-ish convenience)
        ctk.CTkLabel(scroll, text="Gemini MCP URL").grid(row=0, column=0, padx=10, pady=6, sticky="w")
        self.ent_endpoint = ctk.CTkEntry(scroll)
        self.ent_endpoint.grid(row=0, column=1, padx=6, pady=6, sticky="ew")
        ctk.CTkButton(scroll, text="复制 URL", width=96, command=self._copy_endpoint).grid(row=0, column=2, padx=(4, 10), pady=6)

        # Public URL (restart)
        ctk.CTkLabel(scroll, text="公网域名根地址").grid(row=1, column=0, padx=10, pady=6, sticky="w")
        self.ent_pub = ctk.CTkEntry(scroll, placeholder_text="https://your-host.example.com")
        self.ent_pub.grid(row=1, column=1, columnspan=2, padx=(6, 10), pady=6, sticky="ew")
        self.ent_pub.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=True))

        # Bearer Token (restart)
        ctk.CTkLabel(scroll, text="Bearer Token").grid(row=2, column=0, padx=10, pady=6, sticky="w")
        self.ent_bearer = ctk.CTkEntry(scroll, show="*")
        self.ent_bearer.grid(row=2, column=1, padx=6, pady=6, sticky="ew")
        self.ent_bearer.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=True))
        b_btns = ctk.CTkFrame(scroll, fg_color="transparent")
        b_btns.grid(row=2, column=2, padx=(4, 10), pady=6)
        ctk.CTkButton(b_btns, text="显隐", width=46, fg_color="#334155", command=self._toggle_bearer).pack(side="left", padx=2)
        ctk.CTkButton(b_btns, text="复制", width=46, command=lambda: self._copy(self.ent_bearer.get())).pack(side="left", padx=2)
        ctk.CTkButton(b_btns, text="轮换", width=46, fg_color="#475569", command=self._regen_bearer).pack(side="left", padx=2)

        # CF Token (restart) + v0.4.4 Tunnel Watchdog Toggle (hot)
        ctk.CTkLabel(scroll, text="CF Tunnel Token").grid(row=3, column=0, padx=10, pady=6, sticky="nw")
        cf_col = ctk.CTkFrame(scroll, fg_color="transparent")
        cf_col.grid(row=3, column=1, padx=6, pady=6, sticky="ew")
        cf_col.grid_columnconfigure(0, weight=1)
        self.ent_cf = ctk.CTkEntry(cf_col, show="*")
        self.ent_cf.grid(row=0, column=0, sticky="ew")
        self.ent_cf.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=True))

        tw_card = ctk.CTkFrame(cf_col, corner_radius=6, fg_color="#111827", border_width=1, border_color="#1e293b")
        tw_card.grid(row=1, column=0, pady=(6, 0), sticky="ew")
        self.var_tunnel_watchdog = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            tw_card,
            text="隧道假死自动自愈（检测 Fake-IP 断连 / 公网 530 自动重启隧道 · 热生效）",
            variable=self.var_tunnel_watchdog,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._mark_dirty(restart=False),
        ).pack(anchor="w", padx=10, pady=(7, 2))
        ctk.CTkLabel(
            tw_card,
            text="开启后：除监控进程意外退出外，还会自动识别切换代理/网络后 cloudflared 进程活着但缓存旧 Fake-IP 或公网持续返回 530 的假死状态，按指数退避冷却（90s→600s）自动仅重启隧道进程，不影响本地 8767 服务。",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            wraplength=540,
            justify="left",
        ).pack(anchor="w", padx=10, pady=(0, 7))
        ctk.CTkButton(scroll, text="显隐", width=96, fg_color="#334155", command=self._toggle_cf).grid(row=3, column=2, padx=(4, 10), pady=6, sticky="n")

        # Allowed roots visual list + Browse button (restart) + v0.4.1 Auto Temp-Pass Toggle (hot)
        ctk.CTkLabel(scroll, text="白名单工作区目录").grid(row=4, column=0, padx=10, pady=6, sticky="nw")
        roots_col = ctk.CTkFrame(scroll, fg_color="transparent")
        roots_col.grid(row=4, column=1, padx=6, pady=6, sticky="ew")
        roots_col.grid_columnconfigure(0, weight=1)
        self.txt_roots = ctk.CTkTextbox(roots_col, height=74)
        self.txt_roots.grid(row=0, column=0, sticky="ew")
        self.txt_roots.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=True))

        temp_pass_card = ctk.CTkFrame(roots_col, corner_radius=6, fg_color="#111827", border_width=1, border_color="#1e293b")
        temp_pass_card.grid(row=1, column=0, pady=(6, 0), sticky="ew")
        self.var_auto_temp_pass = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            temp_pass_card,
            text="自动临时放行当前项目目录（仅已开「全局」的客户端生效 · 热生效）",
            variable=self.var_auto_temp_pass,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._mark_dirty(restart=False),
        ).pack(anchor="w", padx=10, pady=(7, 2))
        ctk.CTkLabel(
            temp_pass_card,
            text="开启后：仅当对应 AI 工具在「账号与接入」已点开「全局」开关时，在任意代码目录用 /wincontrol（或 Codex $wincontrol）会自动临时放行当前项目，任务结束立刻收回（系统盘和 .ssh / .codex 等敏感目录永远拦截）。未开全局或关闭此项时：严格只允许访问上方白名单目录。",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            wraplength=540,
            justify="left",
        ).pack(anchor="w", padx=10, pady=(0, 7))
        root_btns = ctk.CTkFrame(scroll, fg_color="transparent")
        root_btns.grid(row=4, column=2, padx=(4, 10), pady=6, sticky="n")
        ctk.CTkButton(root_btns, text="+ 浏览添加", width=96, command=self._browse_add_root).pack(pady=(0, 4))
        ctk.CTkLabel(root_btns, text="超时(5-60s):", font=ctk.CTkFont(size=11)).pack()
        self.ent_timeout = ctk.CTkEntry(root_btns, width=64)
        self.ent_timeout.pack(pady=2)
        self.ent_timeout.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=True))

        # L2 Quick Toggles + Custom input (hot)
        ctk.CTkLabel(scroll, text="L2 允许命令 (热生效)").grid(row=5, column=0, padx=10, pady=6, sticky="nw")
        l2_box = ctk.CTkFrame(scroll, fg_color="transparent")
        l2_box.grid(row=5, column=1, columnspan=2, padx=6, pady=6, sticky="ew")
        self._l2_vars: dict[str, ctk.BooleanVar] = {}
        chk_grid = ctk.CTkFrame(l2_box, fg_color="transparent")
        chk_grid.pack(fill="x")
        for idx, tool in enumerate(COMMON_L2_TOOLS):
            var = ctk.BooleanVar(value=True)
            self._l2_vars[tool] = var
            cb = ctk.CTkCheckBox(chk_grid, text=tool, variable=var, width=82, command=self._on_l2_checkbox_changed)
            cb.grid(row=idx // 5, column=idx % 5, padx=4, pady=3, sticky="w")
        self.ent_l2_extra = ctk.CTkEntry(l2_box, placeholder_text="自定义追加命令（逗号分隔，如 godot, node）")
        self.ent_l2_extra.pack(fill="x", pady=(4, 0))
        self.ent_l2_extra.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))

        # ADB executable path (hot)
        ctk.CTkLabel(scroll, text="ADB 路径 (热生效)").grid(row=6, column=0, padx=10, pady=6, sticky="w")
        self.ent_adb = ctk.CTkEntry(scroll, placeholder_text="留空自动探测 (bin/adb.exe / PATH / SDK)")
        self.ent_adb.grid(row=6, column=1, padx=6, pady=6, sticky="ew")
        self.ent_adb.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))
        ctk.CTkButton(scroll, text="浏览...", width=96, command=self._browse_adb_path).grid(row=6, column=2, padx=(4, 10), pady=6)

        # Vision / OCR fallback (hot)
        ctk.CTkLabel(scroll, text="图片识图兜底 (热生效)").grid(row=7, column=0, padx=10, pady=6, sticky="nw")
        vis_box = ctk.CTkFrame(scroll, fg_color="transparent")
        vis_box.grid(row=7, column=1, columnspan=2, padx=6, pady=6, sticky="ew")
        vis_box.grid_columnconfigure(1, weight=1)

        vis_top = ctk.CTkFrame(vis_box, fg_color="transparent")
        vis_top.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        self.opt_vision = ctk.CTkOptionMenu(
            vis_top,
            values=list(VISION_MODES.values()),
            width=220,
            command=lambda _: self._mark_dirty(restart=False),
        )
        self.opt_vision.pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            vis_top,
            text="填 Ollama 预设",
            width=102,
            fg_color="#334155",
            command=self._fill_ollama_preset,
        ).pack(side="left", padx=3)
        ctk.CTkButton(
            vis_top,
            text="填 Gemini 预设",
            width=102,
            fg_color="#334155",
            command=self._fill_gemini_preset,
        ).pack(side="left", padx=3)

        ctk.CTkLabel(vis_box, text="API 地址", font=ctk.CTkFont(size=12)).grid(row=1, column=0, padx=(0, 6), pady=3, sticky="w")
        self.ent_vis_url = ctk.CTkEntry(vis_box, placeholder_text="离线 OCR 模式无需填写；如 http://127.0.0.1:11434/v1")
        self.ent_vis_url.grid(row=1, column=1, columnspan=2, pady=3, sticky="ew")
        self.ent_vis_url.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))

        ctk.CTkLabel(vis_box, text="视觉模型", font=ctk.CTkFont(size=12)).grid(row=2, column=0, padx=(0, 6), pady=3, sticky="w")
        self.ent_vis_model = ctk.CTkEntry(vis_box, placeholder_text="如 qwen2.5vl:7b 或 gemini-2.5-flash")
        self.ent_vis_model.grid(row=2, column=1, columnspan=2, pady=3, sticky="ew")
        self.ent_vis_model.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))

        ctk.CTkLabel(vis_box, text="API Key", font=ctk.CTkFont(size=12)).grid(row=3, column=0, padx=(0, 6), pady=3, sticky="w")
        self.ent_vis_key = ctk.CTkEntry(vis_box, show="*", placeholder_text="仅云端 API 需要，本机保存并全程脱敏")
        self.ent_vis_key.grid(row=3, column=1, pady=3, sticky="ew")
        self.ent_vis_key.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))
        ctk.CTkButton(vis_box, text="显隐", width=64, fg_color="#334155", command=self._toggle_vis_key).grid(row=3, column=2, padx=(6, 0), pady=3)

        # v0.3.8 Delegate & Governance Settings (hot-applied)
        ctk.CTkLabel(scroll, text="省额委派治理 (热生效)").grid(row=8, column=0, padx=10, pady=8, sticky="nw")
        del_box = ctk.CTkFrame(scroll, corner_radius=6, fg_color="#111827", border_width=1, border_color="#1e293b")
        del_box.grid(row=8, column=1, columnspan=2, padx=6, pady=6, sticky="ew")
        del_box.grid_columnconfigure(1, weight=1)

        del_r0 = ctk.CTkFrame(del_box, fg_color="transparent")
        del_r0.grid(row=0, column=0, columnspan=3, padx=8, pady=(8, 4), sticky="ew")
        self.var_redaction = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            del_r0,
            text="出网密钥自动脱敏（防 Token/私钥外泄）",
            variable=self.var_redaction,
            command=lambda: self._mark_dirty(restart=False),
        ).pack(side="left", padx=(0, 14))
        ctk.CTkLabel(del_r0, text="人工宽限(s):", font=ctk.CTkFont(size=11)).pack(side="left", padx=(4, 4))
        self.ent_human_grace = ctk.CTkEntry(del_r0, width=58)
        self.ent_human_grace.pack(side="left", padx=(0, 12))
        self.ent_human_grace.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))
        ctk.CTkLabel(del_r0, text="输出上限(字):", font=ctk.CTkFont(size=11)).pack(side="left", padx=(4, 4))
        self.ent_max_out = ctk.CTkEntry(del_r0, width=68)
        self.ent_max_out.pack(side="left")
        self.ent_max_out.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))

        ctk.CTkLabel(del_box, text="模型回退顺序", font=ctk.CTkFont(size=11)).grid(row=1, column=0, padx=(10, 6), pady=4, sticky="w")
        self.ent_model_cands = ctk.CTkEntry(del_box, placeholder_text="逗号分隔，默认: Neon, Helium, Carbon, Hydrogen, Auto")
        self.ent_model_cands.grid(row=1, column=1, columnspan=2, padx=(0, 10), pady=4, sticky="ew")
        self.ent_model_cands.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))

        ctk.CTkLabel(del_box, text="浏览器路径", font=ctk.CTkFont(size=11)).grid(row=2, column=0, padx=(10, 6), pady=(4, 4), sticky="w")
        self.ent_chrome_path = ctk.CTkEntry(del_box, placeholder_text="留空自动探测 Chrome / Edge 可执行文件")
        self.ent_chrome_path.grid(row=2, column=1, padx=(0, 6), pady=(4, 4), sticky="ew")
        self.ent_chrome_path.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))
        ctk.CTkButton(del_box, text="浏览...", width=72, fg_color="#334155", command=self._browse_chrome_path).grid(row=2, column=2, padx=(0, 10), pady=(4, 4))

        # v0.4.0 Image Generation & Media Pacing Settings (Settings Parity, hot-applied)
        ctk.CTkLabel(del_box, text="默认出图目录", font=ctk.CTkFont(size=11)).grid(row=3, column=0, padx=(10, 6), pady=4, sticky="w")
        self.ent_img_out_dir = ctk.CTkEntry(del_box, placeholder_text="留空则直落盘到当前工程 outputs/wincontrol_images/")
        self.ent_img_out_dir.grid(row=3, column=1, columnspan=2, padx=(0, 10), pady=4, sticky="ew")
        self.ent_img_out_dir.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))

        img_r4 = ctk.CTkFrame(del_box, fg_color="transparent")
        img_r4.grid(row=4, column=0, columnspan=3, padx=8, pady=(2, 8), sticky="ew")
        self.var_img_full = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            img_r4,
            text="优先下载无损原图",
            variable=self.var_img_full,
            command=lambda: self._mark_dirty(restart=False),
        ).pack(side="left", padx=(0, 10))
        ctk.CTkLabel(img_r4, text="出图超时(s):", font=ctk.CTkFont(size=11)).pack(side="left", padx=(2, 3))
        self.ent_img_timeout = ctk.CTkEntry(img_r4, width=54)
        self.ent_img_timeout.pack(side="left", padx=(0, 8))
        self.ent_img_timeout.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))
        ctk.CTkLabel(img_r4, text="全局/单号间隔(s):", font=ctk.CTkFont(size=11)).pack(side="left", padx=(2, 3))
        self.ent_media_stagger = ctk.CTkEntry(img_r4, width=44)
        self.ent_media_stagger.pack(side="left", padx=(0, 4))
        self.ent_media_stagger.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))
        self.ent_media_acc_interval = ctk.CTkEntry(img_r4, width=44)
        self.ent_media_acc_interval.pack(side="left")
        self.ent_media_acc_interval.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))

        beta_card = ctk.CTkFrame(del_box, corner_radius=6, fg_color="#111827", border_width=1, border_color="#1e3a5f")
        beta_card.grid(row=5, column=0, columnspan=3, padx=8, pady=(0, 8), sticky="ew")
        beta_top = ctk.CTkFrame(beta_card, fg_color="transparent")
        beta_top.pack(fill="x", padx=8, pady=(6, 2))
        self.var_beta_loop = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            beta_top,
            text="[Beta] 启用双脑闭环协作模式（热生效 · 默认关）",
            variable=self.var_beta_loop,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_beta_loop_toggled,
        ).pack(side="left", padx=(0, 8))
        self.btn_install_beta_skill = ctk.CTkButton(
            beta_top,
            text="安装/更新 Beta 技能",
            width=126,
            height=24,
            fg_color="#0369a1",
            hover_color="#0284c7",
            font=ctk.CTkFont(size=11),
            command=self._install_beta_loop_skills,
        )
        self.btn_install_beta_skill.pack(side="right", padx=(4, 0))
        ctk.CTkButton(
            beta_top,
            text="卸载 Beta 技能",
            width=96,
            height=24,
            fg_color="#334155",
            hover_color="#475569",
            font=ctk.CTkFont(size=11),
            command=self._uninstall_beta_loop_skills,
        ).pack(side="right", padx=4)

        beta_opts = ctk.CTkFrame(beta_card, fg_color="transparent")
        beta_opts.pack(fill="x", padx=8, pady=(2, 2))
        ctk.CTkLabel(beta_opts, text="最大闭环轮数(1-8):", font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 4))
        self.ent_beta_max_rounds = ctk.CTkEntry(beta_opts, width=44)
        self.ent_beta_max_rounds.pack(side="left", padx=(0, 10))
        self.ent_beta_max_rounds.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))
        ctk.CTkLabel(beta_opts, text="补证据轮数(0-4):", font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 4))
        self.ent_beta_max_ev = ctk.CTkEntry(beta_opts, width=44)
        self.ent_beta_max_ev.pack(side="left", padx=(0, 12))
        self.ent_beta_max_ev.bind("<KeyRelease>", lambda _: self._mark_dirty(restart=False))
        self.var_beta_req_verify = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            beta_opts,
            text="有验收命令时必须测试通过(exit 0)才提前结束",
            variable=self.var_beta_req_verify,
            font=ctk.CTkFont(size=11),
            command=lambda: self._mark_dirty(restart=False),
        ).pack(side="left")

        ctk.CTkLabel(
            beta_card,
            text="当前锁定「Web 只读参谋 + 本地唯一写者」（防双端同时改坏代码，且无需刷新 Gemini Developer Mode 工具列表）。开启并点「安装/更新 Beta 技能」后，在 Antigravity / Claude / TRAE / WorkBuddy 用 /wincontrol-loop，在 Codex 用 $wincontrol-loop 发起；随时可关闭开关秒停。",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            wraplength=560,
            justify="left",
        ).pack(anchor="w", padx=10, pady=(2, 6))

        # Quick Data & Maintenance Shortcuts (v0.3.5 ~ v0.3.8)
        ctk.CTkLabel(scroll, text="数据与维护快捷入口").grid(row=9, column=0, padx=10, pady=6, sticky="w")
        maint_bar = ctk.CTkFrame(scroll, fg_color="transparent")
        maint_bar.grid(row=9, column=1, columnspan=2, padx=6, pady=6, sticky="ew")
        ctk.CTkButton(maint_bar, text="自定义 Skill 预设目录", width=148, height=26, fg_color="#1e293b", hover_color="#334155", font=ctk.CTkFont(size=11), command=lambda: self._open_local_appdata_dir("user_skill_presets")).pack(side="left", padx=(0, 6))
        ctk.CTkButton(maint_bar, text="工作区外置笔记目录", width=136, height=26, fg_color="#1e293b", hover_color="#334155", font=ctk.CTkFont(size=11), command=lambda: self._open_local_appdata_dir("workspaces")).pack(side="left", padx=6)
        ctk.CTkButton(maint_bar, text="专用浏览器配置目录", width=136, height=26, fg_color="#1e293b", hover_color="#334155", font=ctk.CTkFont(size=11), command=lambda: self._open_local_appdata_dir("profiles")).pack(side="left", padx=6)

        # Bottom Save Footer with Dirty Status
        footer = ctk.CTkFrame(parent, corner_radius=8)
        footer.grid(row=1, column=0, padx=6, pady=(4, 6), sticky="ew")
        footer.grid_columnconfigure(0, weight=1)
        self.lbl_dirty = ctk.CTkLabel(footer, text="配置已同步", text_color="#94a3b8", font=ctk.CTkFont(size=12))
        self.lbl_dirty.grid(row=0, column=0, padx=12, pady=8, sticky="w")
        self.btn_save_hot = ctk.CTkButton(footer, text="保存配置", width=96, command=lambda: self._save_cfg(False))
        self.btn_save_hot.grid(row=0, column=1, padx=4, pady=8)
        self.btn_save_restart = ctk.CTkButton(footer, text="保存并重启", width=110, fg_color="#334155", command=lambda: self._save_cfg(True))
        self.btn_save_restart.grid(row=0, column=2, padx=(4, 10), pady=8)

    def _build_logs_tab(self, parent: ctk.CTkFrame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        log_hdr = ctk.CTkFrame(parent, fg_color="transparent")
        log_hdr.grid(row=0, column=0, padx=8, pady=(8, 4), sticky="ew")
        self._log_btns: dict[str, ctk.CTkButton] = {
            "audit": ctk.CTkButton(log_hdr, text="审计日志", width=78, fg_color="#0284c7", command=lambda: self._switch_log("audit")),
            "server": ctk.CTkButton(log_hdr, text="服务日志", width=78, fg_color="#334155", command=lambda: self._switch_log("server")),
            "cloudflared": ctk.CTkButton(log_hdr, text="隧道日志", width=78, fg_color="#334155", command=lambda: self._switch_log("cloudflared")),
            "watchdog": ctk.CTkButton(log_hdr, text="自愈日志", width=78, fg_color="#334155", command=lambda: self._switch_log("watchdog")),
        }
        for b in self._log_btns.values():
            b.pack(side="left", padx=3)
        self.lbl_log_meta = ctk.CTkLabel(log_hdr, text="", text_color="#94a3b8", font=ctk.CTkFont(size=11))
        self.lbl_log_meta.pack(side="left", padx=10)
        ctk.CTkButton(log_hdr, text="打开目录", width=78, fg_color="#334155", command=self._open_log_dir).pack(side="right", padx=3)
        self.var_autoscroll = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(log_hdr, text="自动滚屏", variable=self.var_autoscroll, width=90).pack(side="right", padx=8)

        self.txt_logs = ctk.CTkTextbox(
            parent,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#0f172a",
            text_color="#e2e8f0",
            wrap="char",
            activate_scrollbars=True,
        )
        self.txt_logs.grid(row=1, column=0, padx=8, pady=(0, 8), sticky="nsew")
        self.txt_logs.configure(state="disabled")

    # ------------------------------------------------------------------
    # Data & Config Actions
    # ------------------------------------------------------------------
    def _mark_dirty(self, restart: bool = False) -> None:
        if restart:
            self._dirty_restart = True
        else:
            self._dirty_hot = True
        if self._dirty_restart:
            self.lbl_dirty.configure(text="有未保存更改（涉及端口/密钥/目录，建议“保存并重启”）", text_color="#fbbf24")
            self.btn_save_restart.configure(fg_color="#0284c7")
            self.btn_save_hot.configure(fg_color="#1f6aa5")
        elif self._dirty_hot:
            self.lbl_dirty.configure(text="有未保存更改（热生效项，点击“保存配置”即可）", text_color="#38bdf8")
            self.btn_save_hot.configure(fg_color="#0284c7")

    def _clear_dirty(self) -> None:
        self._dirty_restart = False
        self._dirty_hot = False
        self.lbl_dirty.configure(text="配置已同步", text_color="#94a3b8")
        self.btn_save_hot.configure(fg_color="#1f6aa5")
        self.btn_save_restart.configure(fg_color="#334155")

    def _on_l2_checkbox_changed(self) -> None:
        self._mark_dirty(restart=False)

    def _browse_adb_path(self) -> None:
        chosen = filedialog.askopenfilename(
            title="选择 adb.exe",
            filetypes=[("ADB Executable", "adb.exe"), ("All Executables", "*.exe")],
        )
        if not chosen:
            return
        self.ent_adb.delete(0, "end")
        self.ent_adb.insert(0, str(Path(chosen).resolve()))
        self._mark_dirty(restart=False)

    def _browse_chrome_path(self) -> None:
        chosen = filedialog.askopenfilename(
            title="选择 Chrome / Edge 浏览器可执行文件",
            filetypes=[("Browser Executable", "*.exe"), ("All Files", "*.*")],
        )
        if not chosen:
            return
        self.ent_chrome_path.delete(0, "end")
        self.ent_chrome_path.insert(0, str(Path(chosen).resolve()))
        self._mark_dirty(restart=False)

    def _open_local_appdata_dir(self, sub: str) -> None:
        base = Path(os.environ.get("LOCALAPPDATA", "") or (Path.home() / "AppData" / "Local")) / "WinControl_MCP" / sub
        try:
            base.mkdir(parents=True, exist_ok=True)
            os.startfile(str(base))
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开目录 {base}：{exc}", parent=self.root)

    def _browse_add_root(self) -> None:
        chosen = filedialog.askdirectory(title="选择允许 Gemini 访问的工作区目录")
        if not chosen:
            return
        norm = str(Path(chosen).resolve())
        existing = [x.strip() for x in self.txt_roots.get("1.0", "end").splitlines() if x.strip()]
        if norm not in existing:
            existing.append(norm)
            self.txt_roots.delete("1.0", "end")
            self.txt_roots.insert("1.0", "\n".join(existing))
            self._mark_dirty(restart=True)

    def _load_cfg_to_ui(self) -> None:
        cfg = _read_cfg()
        pub = str(cfg.get("public_url", "")).strip()
        tok = str(cfg.get("bearer_token", ""))
        host = str(cfg.get("bind_host", "127.0.0.1"))
        port = int(cfg.get("bind_port", 8767))
        ep = f"{pub.rstrip('/')}/s/{tok}/mcp" if (pub and tok) else f"http://{host}:{port}/mcp"

        self.ent_endpoint.delete(0, "end")
        self.ent_endpoint.insert(0, ep)

        self.ent_bearer.delete(0, "end")
        self.ent_bearer.insert(0, tok)

        self.ent_pub.delete(0, "end")
        self.ent_pub.insert(0, pub)

        self.ent_cf.delete(0, "end")
        self.ent_cf.insert(0, str(cfg.get("cloudflare_tunnel_token", "")))
        self.var_tunnel_watchdog.set(bool(cfg.get("tunnel_watchdog_enabled", True)))

        roots = cfg.get("allowed_roots", [str(cfg.get("default_root", r"D:\Google\Gemini_Web"))])
        self.txt_roots.delete("1.0", "end")
        self.txt_roots.insert("1.0", "\n".join(str(r) for r in roots))

        self.ent_timeout.delete(0, "end")
        self.ent_timeout.insert(0, str(cfg.get("max_sync_timeout_sec", 45)))

        l2 = [str(x).strip().lower() for x in (cfg.get("l2_allowlist") or DEFAULT_L2) if str(x).strip()]
        l2_set = set(l2)
        for tool, var in self._l2_vars.items():
            var.set(tool in l2_set)
        extras = [x for x in l2 if x not in self._l2_vars]
        self.ent_l2_extra.delete(0, "end")
        if extras:
            self.ent_l2_extra.insert(0, ", ".join(extras))

        self.ent_adb.delete(0, "end")
        adb_p = str(cfg.get("adb_path", "") or "").strip()
        if adb_p:
            self.ent_adb.insert(0, adb_p)

        v_prov = str(cfg.get("vision_provider", "ocr") or "ocr").strip().lower()
        if v_prov not in VISION_MODES:
            v_prov = "ocr"
        self.opt_vision.set(VISION_MODES[v_prov])

        def _set_entry_preserve_placeholder(ent: ctk.CTkEntry, val: str) -> None:
            cur = ent.get()
            if val:
                if cur != val:
                    ent.delete(0, "end")
                    ent.insert(0, val)
            elif cur:
                ent.delete(0, "end")

        _set_entry_preserve_placeholder(self.ent_vis_url, str(cfg.get("vision_base_url", "") or "").strip())
        _set_entry_preserve_placeholder(self.ent_vis_model, str(cfg.get("vision_model", "") or "").strip())
        _set_entry_preserve_placeholder(self.ent_vis_key, str(cfg.get("vision_api_key", "") or "").strip())

        dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        self.var_auto_temp_pass.set(bool(dcfg.get("auto_temp_pass", True)))
        self.var_redaction.set(bool(dcfg.get("redaction_enabled", True)))
        self.ent_human_grace.delete(0, "end")
        self.ent_human_grace.insert(0, str(int(dcfg.get("human_grace_sec", 120) or 120)))
        self.ent_max_out.delete(0, "end")
        self.ent_max_out.insert(0, str(int(cfg.get("max_output_chars", 8000) or 8000)))
        cands = dcfg.get("default_model_candidates") or ["Neon", "Helium", "Carbon", "Hydrogen", "Auto"]
        _set_entry_preserve_placeholder(self.ent_model_cands, ", ".join(str(x) for x in cands if str(x).strip()))
        _set_entry_preserve_placeholder(self.ent_chrome_path, str(dcfg.get("chrome_path", "") or "").strip())
        _set_entry_preserve_placeholder(self.ent_img_out_dir, str(dcfg.get("image_output_dir", "") or "").strip())
        self.var_img_full.set(bool(dcfg.get("image_prefer_full_size", True)))
        self.ent_img_timeout.delete(0, "end")
        self.ent_img_timeout.insert(0, str(int(dcfg.get("image_timeout_sec", 180) or 180)))
        self.ent_media_stagger.delete(0, "end")
        self.ent_media_stagger.insert(0, str(int(dcfg.get("media_min_global_stagger_sec", 12) or 12)))
        self.ent_media_acc_interval.delete(0, "end")
        self.ent_media_acc_interval.insert(0, str(int(dcfg.get("media_min_account_interval_sec", 25) or 25)))
        beta_on = bool(dcfg.get("beta_loop_enabled", False))
        self.var_beta_loop.set(beta_on)
        self.ent_beta_max_rounds.delete(0, "end")
        self.ent_beta_max_rounds.insert(0, str(int(dcfg.get("beta_loop_max_rounds", 3) or 3)))
        self.ent_beta_max_ev.delete(0, "end")
        ev_raw = dcfg.get("beta_loop_max_evidence_rounds")
        self.ent_beta_max_ev.insert(0, str(2 if ev_raw is None else int(ev_raw)))
        self.var_beta_req_verify.set(bool(dcfg.get("beta_loop_require_verify_exit_0", True)))
        try:
            self.btn_install_beta_skill.configure(state="normal" if beta_on else "disabled")
        except Exception:
            pass

        self.var_approval.set(bool(cfg.get("interactive_approval", True)))
        prof = _get_profile(cfg)
        self.seg_prof.set(PROFILES[prof])
        self.lbl_prof_hint.configure(text=PROFILE_HINTS.get(prof, ""))
        self.seg_ui.set(UI_MODES[_get_ui_mode(cfg)])
        self._clear_dirty()

    def _save_cfg(self, restart: bool = False) -> None:
        cfg = _read_cfg()
        cfg["public_url"] = self.ent_pub.get().strip().rstrip("/")
        tok = self.ent_bearer.get().strip()
        if tok:
            cfg["bearer_token"] = tok
        cfg["cloudflare_tunnel_token"] = self.ent_cf.get().strip()
        cfg["tunnel_watchdog_enabled"] = bool(self.var_tunnel_watchdog.get())

        roots = [x.strip() for x in self.txt_roots.get("1.0", "end").splitlines() if x.strip()]
        if roots:
            cfg["allowed_roots"] = roots
            cfg["default_root"] = roots[0]

        try:
            cfg["max_sync_timeout_sec"] = max(5, min(int(self.ent_timeout.get().strip()), 60))
        except ValueError:
            pass

        selected_l2 = [t for t, v in self._l2_vars.items() if v.get()]
        extras = [x.strip().lower() for x in self.ent_l2_extra.get().split(",") if x.strip()]
        merged_l2 = list(dict.fromkeys(selected_l2 + extras))
        if merged_l2:
            cfg["l2_allowlist"] = merged_l2
        cfg["adb_path"] = self.ent_adb.get().strip()
        cfg["vision_provider"] = VISION_LABEL_TO_CODE.get(self.opt_vision.get(), "ocr")
        cfg["vision_base_url"] = self.ent_vis_url.get().strip().rstrip("/")
        cfg["vision_model"] = self.ent_vis_model.get().strip()
        cfg["vision_api_key"] = self.ent_vis_key.get().strip()

        try:
            cfg["max_output_chars"] = max(2000, min(int(self.ent_max_out.get().strip()), 32000))
        except ValueError:
            pass
        dcfg = cfg.setdefault("delegate", {})
        dcfg["auto_temp_pass"] = bool(self.var_auto_temp_pass.get())
        dcfg["redaction_enabled"] = bool(self.var_redaction.get())
        try:
            dcfg["human_grace_sec"] = max(30, min(int(self.ent_human_grace.get().strip()), 600))
        except ValueError:
            pass
        cands_raw = [x.strip() for x in self.ent_model_cands.get().split(",") if x.strip()]
        if cands_raw:
            dcfg["default_model_candidates"] = cands_raw
        chrome_p = self.ent_chrome_path.get().strip()
        if chrome_p:
            dcfg["chrome_path"] = chrome_p
        else:
            dcfg.pop("chrome_path", None)
        img_out = self.ent_img_out_dir.get().strip()
        if img_out:
            dcfg["image_output_dir"] = img_out
        else:
            dcfg.pop("image_output_dir", None)
        dcfg["image_prefer_full_size"] = bool(self.var_img_full.get())
        try:
            dcfg["image_timeout_sec"] = max(45, min(int(self.ent_img_timeout.get().strip()), 600))
        except ValueError:
            pass
        try:
            dcfg["media_min_global_stagger_sec"] = max(0, min(int(self.ent_media_stagger.get().strip()), 120))
        except ValueError:
            pass
        try:
            dcfg["media_min_account_interval_sec"] = max(0, min(int(self.ent_media_acc_interval.get().strip()), 300))
        except ValueError:
            pass
        dcfg["beta_loop_enabled"] = bool(self.var_beta_loop.get())
        dcfg["beta_loop_role_mode"] = "web_readonly"
        dcfg["beta_loop_require_verify_exit_0"] = bool(self.var_beta_req_verify.get())
        try:
            dcfg["beta_loop_max_rounds"] = max(1, min(int(self.ent_beta_max_rounds.get().strip()), 8))
        except ValueError:
            pass
        try:
            dcfg["beta_loop_max_evidence_rounds"] = max(0, min(int(self.ent_beta_max_ev.get().strip()), 4))
        except ValueError:
            pass

        _write_cfg(cfg)
        self._load_cfg_to_ui()
        self.lbl_sub.configure(text="配置已保存至 config.json" + ("，正在重启服务..." if restart else ""))
        if restart:
            self._bg_action("restart")

    def _toggle_interactive_approval(self) -> None:
        cfg = _read_cfg()
        val = bool(self.var_approval.get())
        cfg["interactive_approval"] = val
        _write_cfg(cfg)
        self.lbl_sub.configure(text=f"提权弹窗审批已{'开启' if val else '关闭'}（热生效）")

    def _on_beta_loop_toggled(self) -> None:
        val = bool(self.var_beta_loop.get())
        try:
            self.btn_install_beta_skill.configure(state="normal" if val else "disabled")
        except Exception:
            pass
        self._mark_dirty(restart=False)

    def _install_beta_loop_skills(self) -> None:
        cli_bat = (BASE_DIR / "wincontrol.bat").resolve()
        installed: list[str] = []
        for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
            if delegate_cli.is_global_skill_installed(ag):
                res = delegate_cli.install_beta_loop_skill(ag, cli_bat, scope="global")
                if res.get("ok"):
                    installed.append(ag)
        if installed:
            self._set_subtitle_flash(f"已安装 Beta 闭环技能：{', '.join(installed)}（新对话用 /wincontrol-loop 或 $wincontrol-loop）", "#38bdf8")
        else:
            self._set_subtitle_flash("未检测到已开启全局接入的宿主；请先在「账号与接入」开启至少一个客户端全局开关。", "#fbbf24")

    def _uninstall_beta_loop_skills(self) -> None:
        removed: list[str] = []
        for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
            res = delegate_cli.uninstall_beta_loop_skill(ag, scope="global")
            if res.get("removed"):
                removed.append(ag)
        msg = f"已卸载 Beta 闭环技能：{', '.join(removed)}" if removed else "未发现已安装的 Beta 闭环技能。"
        self._set_subtitle_flash(msg, "#94a3b8")

    def _active_beta_loop_id(self) -> str:
        lps = (self._loops_snap.get("loops") or []) if isinstance(self._loops_snap, dict) else []
        for lp in lps:
            if isinstance(lp, dict) and str(lp.get("status") or "") in ("active", "waiting_web", "waiting_local", "halted_needs_human"):
                return str(lp.get("loop_id") or "")
        return ""

    def _stop_active_beta_loop(self) -> None:
        lid = self._active_beta_loop_id()
        if not lid:
            self._set_subtitle_flash("当前没有运行中的 Beta 闭环任务。", "#94a3b8")
            return
        def _bg() -> None:
            gw = delegate_cli.GatewayClient(_read_cfg())
            ok_s, _ = gw.loop_stop(lid, reason="stopped_from_tray")
            self.root.after(0, lambda: self._set_subtitle_flash(
                f"已中止 Beta 闭环 {lid}" if ok_s else f"中止 Beta 闭环失败：{lid}",
                "#fbbf24" if ok_s else "#f87171",
            ))
            self._refresh_delegate_async()
        threading.Thread(target=_bg, daemon=True).start()

    def _on_profile_selected(self, label: str) -> None:
        code = next((k for k, v in PROFILES.items() if v == label), "L1")
        self._set_profile(code)

    def _set_profile(self, code: str) -> None:
        cfg = _read_cfg()
        cfg["security_profile"] = code
        cfg["read_only_mode"] = code == "L0"
        if code != "L3":
            cfg["l3_lease_until"] = 0
        _write_cfg(cfg)
        self.root.after(0, lambda: self.seg_prof.set(PROFILES[code]))
        self.root.after(0, lambda: self.lbl_prof_hint.configure(text=PROFILE_HINTS.get(code, "")))
        self.root.after(0, lambda: self.lbl_sub.configure(text=f"权限档位已热切换为: {PROFILES[code]}"))
        self._refresh_once()

    def _grant_lease(self, minutes: int) -> None:
        cfg = _read_cfg()
        if minutes <= 0:
            cfg["l3_lease_until"] = 0
            msg = "已结束 L3 临时提权租约，恢复基线权限。"
        else:
            if _get_profile(cfg) == "L3" and _lease_remaining_sec(cfg) == 0:
                cfg["security_profile"] = "L1"
            cfg["l3_lease_until"] = time.time() + minutes * 60
            msg = f"已开启 L3 临时提权租约 ({minutes} 分钟)，到期自动回落。"
        _write_cfg(cfg)
        self.root.after(0, lambda: self.lbl_sub.configure(text=msg))
        self._refresh_once()

    def _on_ui_mode_selected(self, label: str) -> None:
        code = next((k for k, v in UI_MODES.items() if v == label), "off")
        if code == "control":
            self._grant_ui_lease(15)
        else:
            self._set_ui_mode(code)

    def _set_ui_mode(self, mode: str) -> None:
        cfg = _read_cfg()
        cfg["ui_remote_mode"] = mode
        if mode != "control":
            cfg["ui_remote_lease_until"] = 0
        _write_cfg(cfg)
        self.root.after(0, lambda: self.seg_ui.set(UI_MODES[mode]))
        self.root.after(0, lambda: self.lbl_sub.configure(text=f"桌面遥控 (Remote) 已切换为: {UI_MODES[mode]}"))
        self._refresh_once()

    def _grant_ui_lease(self, minutes: int) -> None:
        cfg = _read_cfg()
        if minutes <= 0:
            cfg["ui_remote_mode"] = "off"
            cfg["ui_remote_lease_until"] = 0
            msg = "已急停关闭桌面遥控 (Remote)，恢复安全隔离。"
        else:
            cfg["ui_remote_mode"] = "control"
            cfg["ui_remote_lease_until"] = time.time() + minutes * 60
            msg = f"已开启桌面遥控租约 ({minutes} 分钟)，到期自动关闭。"
        _write_cfg(cfg)
        self.root.after(0, lambda: self.lbl_sub.configure(text=msg))
        self._refresh_once()

    def _check_approvals(self) -> None:
        if not APPROVAL_DIR.is_dir():
            return
        try:
            with os.scandir(APPROVAL_DIR) as it:
                candidates = [Path(e.path) for e in it if e.name.startswith("apr_") and e.name.endswith(".json")]
        except OSError:
            return
        if not candidates:
            return
        for f in sorted(candidates):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                req_id = str(data.get("id", f.stem))
                if data.get("status") == "pending" and req_id not in self._active_approvals:
                    self._active_approvals.add(req_id)
                    self.root.after(0, lambda p=f, d=data: self._show_approval_dialog(p, d))
            except Exception:
                continue

    def _force_window_topmost(self, win: ctk.CTkToplevel) -> None:
        if not win.winfo_exists():
            return
        try:
            win.attributes("-topmost", True)
            win.lift()
            win.focus_force()
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
            ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0043)
            ctypes.windll.user32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def _show_approval_dialog(self, req_file: Path, data: dict[str, Any]) -> None:
        req_id = str(data.get("id", req_file.stem))
        tool = str(data.get("tool", "win_exec"))
        client_lbl = str(data.get("client", "") or "").strip()
        detail = str(data.get("detail", ""))
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

        dlg = ctk.CTkToplevel(self.root)
        dlg.withdraw()
        dlg.title("WinControl MCP 安全审批请求")
        _apply_win32_window_icon(dlg)
        dlg.after(260, lambda: _apply_win32_window_icon(dlg))

        ctk.CTkLabel(dlg, text=f"远程客户端请求执行提权操作: {tool}", font=ctk.CTkFont(size=15, weight="bold"), text_color="#fbbf24").pack(anchor="w", padx=16, pady=(14, 2))
        if client_lbl:
            ctk.CTkLabel(dlg, text=f"来源客户端: {client_lbl}", font=ctk.CTkFont(size=12, weight="bold"), text_color="#38bdf8").pack(anchor="w", padx=16, pady=(0, 4))
        box = ctk.CTkTextbox(dlg, height=130, font=ctk.CTkFont(family="Consolas", size=12))
        box.pack(fill="both", expand=True, padx=16, pady=6)
        box.insert("1.0", detail)
        box.configure(state="disabled")

        lbl_cd = ctk.CTkLabel(dlg, text="请在 30 秒内确认（超时自动拒绝）", text_color="#94a3b8", font=ctk.CTkFont(size=12))
        lbl_cd.pack(anchor="w", padx=16, pady=(2, 6))

        def decide(decision: str) -> None:
            try:
                if req_file.is_file():
                    cur = json.loads(req_file.read_text(encoding="utf-8"))
                    cur["status"] = decision
                    fs_atomic.atomic_write_json(req_file, cur, indent=None, retries=3)
            except Exception as exc:
                _log_warn(f"approval_decide:{req_id}", exc)
            self._active_approvals.discard(req_id)
            if dlg.winfo_exists():
                dlg.destroy()

        dlg.protocol("WM_DELETE_WINDOW", lambda: decide("deny"))

        btn_row = ctk.CTkFrame(dlg, fg_color="transparent")
        btn_row.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkButton(btn_row, text="允许本次", width=110, fg_color="#16a34a", hover_color="#15803d", command=lambda: decide("allow_once")).pack(side="left", padx=4)
        if tool == "win_ui_act":
            ctk.CTkButton(btn_row, text="允许并开遥控 15分钟", width=165, fg_color="#7e22ce", hover_color="#6b21a8", command=lambda: decide("allow_ui_lease_15m")).pack(side="left", padx=4)
        else:
            ctk.CTkButton(btn_row, text="允许并开 L3 15分钟", width=150, fg_color="#0284c7", command=lambda: decide("allow_lease_15m")).pack(side="left", padx=4)
        ctk.CTkButton(btn_row, text="拒绝", width=90, fg_color="#991b1b", hover_color="#b91c1c", command=lambda: decide("deny")).pack(side="right", padx=4)

        dlg.update_idletasks()
        w, h = 560, 310
        x = max(0, (dlg.winfo_screenwidth() - w) // 2)
        y = max(0, (dlg.winfo_screenheight() - h) // 2)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        if self.root.state() != "withdrawn":
            dlg.transient(self.root)
        dlg.deiconify()
        self._force_window_topmost(dlg)
        dlg.after(150, lambda: self._force_window_topmost(dlg))

        created = float(data.get("created_at", time.time()))
        def tick_cd() -> None:
            if not dlg.winfo_exists():
                return
            rem = int(30 - (time.time() - created))
            if rem <= 0 or not req_file.is_file():
                self._active_approvals.discard(req_id)
                if dlg.winfo_exists():
                    dlg.destroy()
                return
            lbl_cd.configure(text=f"请在 {rem} 秒内确认（超时自动拒绝）")
            dlg.after(500, tick_cd)

        tick_cd()

    def _regen_bearer(self) -> None:
        cfg = _read_cfg()
        cfg["bearer_token"] = "wk_" + secrets.token_urlsafe(32)
        _write_cfg(cfg)
        self._load_cfg_to_ui()
        self.lbl_sub.configure(text="Bearer Token 已轮换，请点击“重启服务”并同步更新 Gemini Web。")

    def _toggle_bearer(self) -> None:
        self._show_bearer = not self._show_bearer
        self.ent_bearer.configure(show="" if self._show_bearer else "*")

    def _toggle_cf(self) -> None:
        self._show_cf = not self._show_cf
        self.ent_cf.configure(show="" if self._show_cf else "*")

    def _toggle_vis_key(self) -> None:
        self._show_vis_key = not getattr(self, "_show_vis_key", False)
        self.ent_vis_key.configure(show="" if self._show_vis_key else "*")

    def _fill_ollama_preset(self) -> None:
        self.opt_vision.set(VISION_MODES["ollama"])
        self.ent_vis_url.delete(0, "end")
        self.ent_vis_url.insert(0, "http://127.0.0.1:11434/v1")
        self.ent_vis_model.delete(0, "end")
        self.ent_vis_model.insert(0, "qwen2.5vl:7b")
        self._mark_dirty(restart=False)

    def _fill_gemini_preset(self) -> None:
        self.opt_vision.set(VISION_MODES["gemini"])
        self.ent_vis_url.delete(0, "end")
        self.ent_vis_url.insert(0, "https://generativelanguage.googleapis.com/v1beta")
        self.ent_vis_model.delete(0, "end")
        self.ent_vis_model.insert(0, "gemini-2.5-flash")
        self._mark_dirty(restart=False)

    def _internal_post(self, endpoint: str, payload: dict[str, Any], timeout: float = 3.0) -> tuple[bool, dict[str, Any]]:
        cfg = _read_cfg()
        host = str(cfg.get("bind_host", "127.0.0.1"))
        port = int(cfg.get("bind_port", 8767))
        token = str(cfg.get("bearer_token", "")).strip()
        hdrs = {"Content-Type": "application/json"}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(f"http://{host}:{port}{endpoint}", data=body, headers=hdrs, method="POST")
        try:
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as r:
                return True, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return False, json.loads(exc.read().decode("utf-8"))
            except Exception:
                return False, {"ok": False, "error": f"HTTP {exc.code}"}
        except Exception as exc:
            return False, {"ok": False, "error": str(exc)}

    def _internal_get(self, endpoint: str, timeout: float = 3.0) -> tuple[bool, dict[str, Any]]:
        cfg = _read_cfg()
        host = str(cfg.get("bind_host", "127.0.0.1"))
        port = int(cfg.get("bind_port", 8767))
        token = str(cfg.get("bearer_token", "")).strip()
        hdrs = {"Authorization": f"Bearer {token}"} if token else {}
        req = urllib.request.Request(f"http://{host}:{port}{endpoint}", headers=hdrs, method="GET")
        try:
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as r:
                return True, json.loads(r.read().decode("utf-8"))
        except Exception as exc:
            return False, {"ok": False, "error": str(exc)}

    def _toggle_writes_paused(self) -> None:
        cur_paused = bool(self._last_state.get("writes_paused", _read_cfg().get("writes_paused", False)))
        target = not cur_paused

        def worker() -> None:
            ok, _ = self._internal_post("/_internal/security/pause", {"paused": target}, timeout=2.0)
            if not ok:
                try:
                    cfg = _read_cfg()
                    cfg["writes_paused"] = target
                    _write_cfg(cfg)
                except Exception as exc:
                    _log_warn("writes_paused_fallback", exc)
            self._refresh_once()

        threading.Thread(target=worker, daemon=True).start()

    def _open_checkpoints_dialog(self) -> None:
        win = ctk.CTkToplevel(self.root)
        win.title("文件自动快照与一键撤回")
        win.geometry("760x500")
        win.transient(self.root)
        _apply_win32_window_icon(win)
        win.after(260, lambda: _apply_win32_window_icon(win))
        win.grid_columnconfigure(0, weight=1)
        win.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(win, fg_color="transparent")
        top.grid(row=0, column=0, padx=14, pady=(12, 6), sticky="ew")
        top.grid_columnconfigure(0, weight=1)
        lbl_info = ctk.CTkLabel(
            top,
            text="正在加载最近文件修改快照...",
            font=ctk.CTkFont(size=13, weight="bold"),
            anchor="w",
        )
        lbl_info.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(top, text="刷新", width=64, fg_color="#334155", command=lambda: load_rows()).grid(row=0, column=1, padx=(8, 0))

        scroll = ctk.CTkScrollableFrame(win, corner_radius=8)
        scroll.grid(row=1, column=0, padx=14, pady=(0, 8), sticky="nsew")
        scroll.grid_columnconfigure(0, weight=1)

        lbl_msg = ctk.CTkLabel(win, text="", text_color="#94a3b8", font=ctk.CTkFont(size=12), anchor="w")
        lbl_msg.grid(row=2, column=0, padx=14, pady=(0, 10), sticky="ew")

        def show_diff(cp_id: str, title_path: str) -> None:
            def w() -> None:
                ok, res = self._internal_post("/_internal/checkpoints/diff", {"id": cp_id}, timeout=4.0)
                txt = str(res.get("diff", "")) if ok else f"获取 Diff 失败：{res.get('error', '服务未在线')}"

                def pop() -> None:
                    if not win.winfo_exists():
                        return
                    dw = ctk.CTkToplevel(win)
                    dw.title(f"改动对比 Diff - {title_path}")
                    dw.geometry("760x480")
                    dw.transient(win)
                    _apply_win32_window_icon(dw)
                    dw.after(260, lambda: _apply_win32_window_icon(dw))
                    tb = ctk.CTkTextbox(dw, font=ctk.CTkFont(family="Consolas", size=12))
                    tb.pack(fill="both", expand=True, padx=12, pady=12)
                    tb.insert("1.0", txt)
                    tb.configure(state="disabled")

                self.root.after(0, pop)

            threading.Thread(target=w, daemon=True).start()

        def do_restore(cp_id: str, title_path: str, force: bool = False) -> None:
            lbl_msg.configure(text=f"正在恢复 {title_path} ...", text_color="#38bdf8")

            def w() -> None:
                ok, res = self._internal_post("/_internal/checkpoints/restore", {"id": cp_id, "force": force}, timeout=5.0)

                def done() -> None:
                    if not win.winfo_exists():
                        return
                    if ok and res.get("ok"):
                        lbl_msg.configure(text=f"✓ {res.get('message', '已恢复')}", text_color="#4ade80")
                        load_rows()
                    elif res.get("conflict"):
                        lbl_msg.configure(text="⚠ 检测到并发改动，请确认是否强制覆盖", text_color="#fbbf24")
                        cw = ctk.CTkToplevel(win)
                        cw.title("检测到并发改动")
                        cw.geometry("460x180")
                        cw.transient(win)
                        _apply_win32_window_icon(cw)
                        ctk.CTkLabel(
                            cw,
                            text=f"文件 {title_path} 在该快照之后又被改动过。\n确认要强制覆盖回快照 {cp_id} 吗？",
                            wraplength=420,
                            justify="left",
                        ).pack(padx=16, pady=(18, 14))
                        brow = ctk.CTkFrame(cw, fg_color="transparent")
                        brow.pack(pady=8)
                        ctk.CTkButton(brow, text="取消", width=90, fg_color="#334155", command=cw.destroy).pack(side="left", padx=6)
                        ctk.CTkButton(
                            brow,
                            text="强制恢复",
                            width=100,
                            fg_color="#b91c1c",
                            hover_color="#991b1b",
                            command=lambda: (cw.destroy(), do_restore(cp_id, title_path, force=True)),
                        ).pack(side="left", padx=6)
                    else:
                        lbl_msg.configure(text=f"✗ 恢复失败：{res.get('error', '未知错误')}", text_color="#f87171")

                self.root.after(0, done)

            threading.Thread(target=w, daemon=True).start()

        def render_rows(rows: list[dict[str, Any]], err: str = "") -> None:
            if not win.winfo_exists():
                return
            for child in scroll.winfo_children():
                child.destroy()
            if err:
                lbl_info.configure(text="无法读取快照（请先确认 MCP 服务在线）")
                ctk.CTkLabel(scroll, text=err, text_color="#f87171").grid(row=0, column=0, padx=10, pady=12, sticky="w")
                return
            lbl_info.configure(text=f"最近文件修改快照（共 {len(rows)} 条 · 自动保留最近 80 条）")
            if not rows:
                ctk.CTkLabel(
                    scroll,
                    text="暂无快照记录。AI 使用 win_edit 或 win_write 修改文件前会自动留存快照。",
                    text_color="#94a3b8",
                ).grid(row=0, column=0, padx=10, pady=16, sticky="w")
                return
            for idx, r in enumerate(rows):
                card = ctk.CTkFrame(scroll, corner_radius=8)
                card.grid(row=idx, column=0, padx=4, pady=4, sticky="ew")
                card.grid_columnconfigure(0, weight=1)
                ts = datetime.datetime.fromtimestamp(float(r.get("created_at", 0) or 0)).strftime("%m-%d %H:%M:%S")
                dp = str(r.get("display_path", "") or r.get("path", ""))
                kind = "修改" if r.get("existed", True) else "新建"
                cli = f" · 账号: {r['client']}" if r.get("client") else ""
                ctk.CTkLabel(card, text=dp, font=ctk.CTkFont(size=13, weight="bold"), anchor="w").grid(
                    row=0, column=0, padx=10, pady=(8, 2), sticky="w"
                )
                ctk.CTkLabel(
                    card,
                    text=f"{ts} · {r.get('action', '')} ({kind}) · {r.get('before_size', 0)}B → {r.get('after_size', 0)}B{cli}",
                    text_color="#94a3b8",
                    font=ctk.CTkFont(size=11),
                    anchor="w",
                ).grid(row=1, column=0, padx=10, pady=(0, 8), sticky="w")
                bcol = ctk.CTkFrame(card, fg_color="transparent")
                bcol.grid(row=0, column=1, rowspan=2, padx=10, pady=8, sticky="e")
                cp_id = str(r.get("id", ""))
                ctk.CTkButton(
                    bcol,
                    text="看 Diff",
                    width=66,
                    height=28,
                    fg_color="#334155",
                    command=lambda cid=cp_id, p=dp: show_diff(cid, p),
                ).pack(side="left", padx=3)
                ctk.CTkButton(
                    bcol,
                    text="一键恢复",
                    width=76,
                    height=28,
                    fg_color="#0f766e",
                    hover_color="#115e59",
                    command=lambda cid=cp_id, p=dp: do_restore(cid, p, False),
                ).pack(side="left", padx=3)

        def load_rows() -> None:
            def w() -> None:
                ok, res = self._internal_get("/_internal/checkpoints", timeout=3.0)
                if ok and res.get("ok"):
                    self.root.after(0, lambda: render_rows(list(res.get("checkpoints") or [])))
                else:
                    self.root.after(0, lambda: render_rows([], str(res.get("error", "服务未响应"))))

            threading.Thread(target=w, daemon=True).start()

        load_rows()

    def _copy(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.lbl_sub.configure(text="已复制到剪贴板")

    def _copy_endpoint(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self.ent_endpoint.get())
        if self._dirty_restart:
            self.lbl_sub.configure(text="已复制旧配置 URL；检测到未保存更改，请先“保存并重启”！")
        else:
            self.lbl_sub.configure(text="已复制 Gemini MCP URL 到剪贴板")

    def _open_default_workspace(self) -> None:
        cfg = _read_cfg()
        target = Path(str(cfg.get("default_root", r"D:\Google\Gemini_Web")))
        if target.exists():
            os.startfile(str(target))

    def _open_log_dir(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(LOG_DIR))

    def _open_wiki(self) -> None:
        for candidate in (BASE_DIR / "docs" / "manual.html", BASE_DIR / "docs" / "wiki.html", BASE_DIR / "README.md"):
            if candidate.is_file():
                os.startfile(str(candidate))
                self.lbl_sub.configure(text=f"已打开操作手册: {candidate.name}")
                return
        self.lbl_sub.configure(text="未找到本地操作手册")

    def _toggle_autostart(self) -> None:
        act = "disable_autostart" if self._autostart_cached else "enable_autostart"
        self._bg_action(act)

    def _bg_action(self, action: str) -> None:
        action_labels = {
            "start": "启动服务与隧道",
            "stop": "停止全部服务",
            "restart": "重启服务与隧道",
            "enable_autostart": "开启开机自启",
            "disable_autostart": "关闭开机自启",
        }
        self._set_subtitle_flash(f"正在{action_labels.get(action, action)}...", color="#38bdf8", auto_restore_sec=0)

        def worker() -> None:
            if action == "start":
                self._user_stopped = False
                rc, out = _run_ps("start-all.ps1", timeout=120)
            elif action == "stop":
                self._user_stopped = True
                rc, out = _run_ps("stop-all.ps1", timeout=30)
            elif action == "restart":
                self._user_stopped = False
                _run_ps("stop-all.ps1", timeout=30)
                rc, out = _run_ps("start-all.ps1", timeout=120)
            elif action == "enable_autostart":
                rc, out = _run_ps("install-autostart.ps1")
                self._autostart_cached = _query_autostart()
            elif action == "disable_autostart":
                res = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
                rc, out = res.returncode, (res.stdout + res.stderr).strip()
                self._autostart_cached = _query_autostart()
            else:
                rc, out = 1, "unknown action"
            raw_last = out.splitlines()[-1].strip() if out else f"{action} rc={rc}"
            if rc == 0:
                ok_map = {
                    "start": "本地服务与 Cloudflare 隧道已就绪",
                    "stop": "已停止本地服务与隧道",
                    "restart": "本地服务与 Cloudflare 隧道已重启就绪",
                    "enable_autostart": "已开启 Windows 开机静默自启",
                    "disable_autostart": "已关闭 Windows 开机自启",
                }
                msg = ok_map.get(action, raw_last)
                color = "#22c55e"
            else:
                msg = f"{action_labels.get(action, action)}失败: {raw_last}"
                color = "#fbbf24"
            self.root.after(0, lambda m=msg, c=color: self._set_subtitle_flash(m, color=c, auto_restore_sec=6.0))
            self._refresh_once()

        threading.Thread(target=worker, daemon=True).start()

    def _reconnect_tunnel_manual(self) -> None:
        if self._cf_healing:
            self._set_subtitle_flash("隧道正在重连中，请稍候...", color="#fbbf24", auto_restore_sec=4.0)
            return
        cfg = _read_cfg()
        if len(str(cfg.get("cloudflare_tunnel_token", "")).strip()) <= 10:
            self._set_subtitle_flash("尚未配置 CF Tunnel Token，请先在「系统设置」中填写", color="#fbbf24", auto_restore_sec=6.0)
            return
        self._user_stopped = False
        self._cf_healing = True
        self._last_cf_heal_ts = time.monotonic()
        self._set_subtitle_flash("正在单独重连 Cloudflare 隧道（不影响本地 8767 服务）...", color="#38bdf8", auto_restore_sec=0)
        try:
            self.btn_reconnect_tunnel.configure(state="disabled", text="重连中...")
        except Exception:
            pass

        def _worker() -> None:
            ok = False
            detail = ""
            try:
                _append_tunnel_heal_log("manual reconnect triggered from GUI")
                killed = _kill_cloudflared_processes()
                _append_tunnel_heal_log(f"manual reconnect terminated cloudflared pids={killed}")
                self._tunnel_watchdog.reset_backoff()
                time.sleep(0.8)
                rc, out = _run_ps("start-all.ps1", timeout=120)
                _invalidate_cloudflared_cache()
                ok = rc == 0
                if not ok:
                    detail = out.splitlines()[-1].strip() if out else f"rc={rc}"
            except Exception as exc:
                detail = str(exc)
            finally:
                self._cf_healing = False

                def _finish_ui() -> None:
                    try:
                        self.btn_reconnect_tunnel.configure(state="normal", text="重连隧道")
                    except Exception:
                        pass
                    if ok:
                        self._set_subtitle_flash("隧道已单独重连（本地 8767 服务未中断）", color="#22c55e", auto_restore_sec=6.0)
                    else:
                        self._set_subtitle_flash(f"隧道重连失败: {detail}", color="#fbbf24", auto_restore_sec=8.0)

                self.root.after(0, _finish_ui)
                self.root.after(200, lambda: threading.Thread(target=self._refresh_once, daemon=True).start())

        threading.Thread(target=_worker, daemon=True).start()

    def _on_tab_changed(self) -> None:
        tab = self.tabs.get()
        self._current_tab = tab
        if tab == "实时日志":
            # Always force a fresh paint when entering the logs tab
            self._log_sig = None
            self._refresh_logs()
        elif tab in ("总览与控制", "账号与接入"):
            if self._last_state:
                with _win32_freeze_redraw(self.root):
                    self._render_unified_views(
                        self._last_state.get("cfg") or _read_cfg(),
                        self._last_state,
                        dict(self._delegate_snap),
                        list(self._delegate_probe),
                        list(self._delegate_hosts),
                    )
            threading.Thread(target=self._refresh_once, daemon=True).start()

    # ------------------------------------------------------------------
    # v0.3.1 Unified Accounts, Local AI Switches & Activity Stream
    # ------------------------------------------------------------------
    def _restore_default_subtitle(self) -> None:
        self._subtitle_restore_after_id = None
        try:
            self.lbl_sub.configure(text=self._default_subtitle, text_color=self._default_subtitle_color)
        except Exception:
            pass

    def _set_subtitle_flash(self, msg: str, color: str | None = None, auto_restore_sec: float = 6.0) -> None:
        try:
            if self._subtitle_restore_after_id is not None:
                try:
                    self.root.after_cancel(self._subtitle_restore_after_id)
                except Exception:
                    pass
                self._subtitle_restore_after_id = None
            use_color = color or self._default_subtitle_color
            self.lbl_sub.configure(text=str(msg)[:120], text_color=use_color)
            if auto_restore_sec and auto_restore_sec > 0:
                self._subtitle_restore_after_id = self.root.after(
                    int(auto_restore_sec * 1000),
                    self._restore_default_subtitle,
                )
        except Exception:
            pass

    def _switch_activity_filter(self, code: str) -> None:
        norm = code if code in ("all", "forward", "delegate") else "all"
        self._activity_filter = norm
        for k, btn in self._activity_filter_btns.items():
            active = k == norm
            btn.configure(
                fg_color="#0284c7" if active else "#334155",
                hover_color="#0369a1" if active else "#475569",
                font=ctk.CTkFont(size=11, weight="bold" if active else "normal"),
            )
        self._last_activity_sig = ""
        cfg = (self._last_state or {}).get("cfg") or _read_cfg()
        st = self._last_state or {"clients_snap": self._cached_clients_snap, "mcp_ok": True}
        self._render_unified_views(
            cfg,
            st,
            dict(self._delegate_snap),
            list(self._delegate_probe),
            list(self._delegate_hosts),
        )

    def _on_activity_filter_changed(self, value: str) -> None:
        fmap = {"全部": "all", "正向控本机": "forward", "反向委派": "delegate"}
        self._switch_activity_filter(fmap.get(value, "all"))

    def _toggle_delegate_mode(self) -> None:
        cfg = _read_cfg()
        cur = bool((cfg.get("delegate") or {}).get("enabled", False))
        self._apply_delegate_enabled(not cur)

    def _on_delegate_switch_toggled(self) -> None:
        self._apply_delegate_enabled(bool(self.var_delegate_enabled.get()))

    def _apply_delegate_enabled(self, enabled: bool) -> None:
        cfg = _read_cfg()
        dcfg = cfg.setdefault("delegate", {})
        dcfg["enabled"] = bool(enabled)
        _write_cfg(cfg)
        self.var_delegate_enabled.set(bool(enabled))
        self._set_subtitle_flash("已开启「省额委派模式」" if enabled else "已关闭「省额委派模式」（本地 AI 自动派单已禁止）")
        self._invalidate_delegate_cache()
        threading.Thread(target=self._refresh_once, daemon=True).start()

    def _build_accounts_tab(self, parent: ctk.CTkFrame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)

        body_scroll = ctk.CTkScrollableFrame(parent, corner_radius=8, fg_color="#1a1d24")
        body_scroll.grid(row=0, column=0, padx=4, pady=4, sticky="nsew")
        body_scroll.grid_columnconfigure(0, weight=1)

        # 1. Unified Gemini Accounts Card (Forward MCP + Reverse Browser/DevMode in ONE card)
        acc_card = ctk.CTkFrame(body_scroll, corner_radius=8, fg_color="#111827", border_width=1, border_color="#1f2937")
        acc_card.pack(fill="x", padx=4, pady=(2, 8))

        a_hdr = ctk.CTkFrame(acc_card, fg_color="transparent")
        a_hdr.pack(fill="x", padx=10, pady=(8, 4))
        ctk.CTkLabel(
            a_hdr,
            text="① 我的 Gemini 账号（同一账号同时支持「正向控本机」与「反向省额委派」）",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).pack(side="left")
        ctk.CTkButton(a_hdr, text="刷新状态", width=74, height=24, fg_color="#334155", command=self._refresh_delegate_async).pack(side="right", padx=(4, 0))
        ctk.CTkButton(a_hdr, text="Web Skills", width=88, height=24, fg_color="#0f766e", hover_color="#115e59", command=lambda: self._open_skills_manager("")).pack(side="right", padx=4)
        ctk.CTkButton(a_hdr, text="+ 添加账号", width=88, height=24, fg_color="#1d4ed8", hover_color="#1e40af", command=lambda: self._open_account_editor(None)).pack(side="right", padx=4)

        self.delegate_acc_frame = ctk.CTkFrame(acc_card, fg_color="transparent", height=0)
        self.delegate_acc_frame.pack(fill="x", padx=8, pady=(0, 4))

        ctk.CTkLabel(
            acc_card,
            text="提示：Google 要求开启 Gemini 历史记录（Activity）才能使用满血 Helium/Neon 模型；建议在网页端关闭「记忆 / Personal Intelligence」防多项目上下文串味。",
            font=ctk.CTkFont(size=11),
            text_color="#64748b",
            anchor="w",
            justify="left",
            wraplength=820,
        ).pack(fill="x", padx=12, pady=(0, 4))

        # Unclaimed remote MCP connections banner (dynamically packed ONLY when anonymous remote clients exist)
        self.unclaimed_frame = ctk.CTkFrame(acc_card, fg_color="transparent", height=0)

        # Default Delegate Session Preset strip (4 unambiguous presets, hot-applied without restart)
        preset_bar = ctk.CTkFrame(acc_card, corner_radius=6, fg_color="#0f172a", border_width=1, border_color="#1e293b")
        self.preset_bar = preset_bar
        preset_bar.pack(fill="x", padx=8, pady=(2, 8))
        p_top = ctk.CTkFrame(preset_bar, fg_color="transparent")
        p_top.pack(fill="x", padx=10, pady=(6, 2))
        ctk.CTkLabel(
            p_top,
            text="默认委派策略（免重启热生效 · Antigravity / Codex 触发自动沿用）",
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="left")
        self._preset_label_to_key = {v["label"]: k for k, v in delegate_cli.SESSION_PRESETS.items()}
        self._preset_key_to_label = {k: v["label"] for k, v in delegate_cli.SESSION_PRESETS.items()}
        init_preset = delegate_cli.normalize_session_preset(
            ((_read_cfg().get("delegate") or {}).get("default_session_preset")),
            allow_inherit=False,
        )
        self.opt_default_preset = ctk.CTkOptionMenu(
            p_top,
            values=list(self._preset_label_to_key.keys()),
            width=320,
            height=26,
            command=self._on_default_preset_changed,
        )
        self.opt_default_preset.set(self._preset_key_to_label[init_preset])
        self.opt_default_preset.pack(side="right")
        self.lbl_preset_desc = ctk.CTkLabel(
            preset_bar,
            text=delegate_cli.SESSION_PRESETS[init_preset]["desc"],
            text_color="#94a3b8",
            font=ctk.CTkFont(size=11),
            anchor="w",
            justify="left",
            wraplength=820,
        )
        self.lbl_preset_desc.pack(fill="x", padx=10, pady=(0, 6))

        # 2. Local AI Tools Integration (3 Fixed Global Switch Rows + Single-Project Support)
        host_card = ctk.CTkFrame(body_scroll, corner_radius=8, fg_color="#111827", border_width=1, border_color="#1f2937")
        host_card.pack(fill="x", padx=4, pady=(0, 6))

        h_hdr = ctk.CTkFrame(host_card, fg_color="transparent")
        h_hdr.pack(fill="x", padx=10, pady=(8, 4))
        ctk.CTkLabel(
            h_hdr,
            text="② 本地 AI 工具接入（一键全局开关 · 支持单项目隔离 · 随时无痕回滚）",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).pack(side="left")
        ctk.CTkButton(
            h_hdr,
            text="+ Cursor / 其他（单项目）",
            width=154,
            height=24,
            fg_color="#1e293b",
            hover_color="#334155",
            font=ctk.CTkFont(size=11),
            command=self._choose_other_agent_rule,
        ).pack(side="right")

        ctk.CTkLabel(
            host_card,
            text="💡 全局开关：五端均写入原生按需 Skill（零常驻污染，绝不碰全局配置文件）；反向委派期间自动发放当前工程临时通行证、任务结束自动收回（开全局即可跨任意工程免改白名单）。Codex 开启后请在「新聊天」输入 $wincontrol 自检。",
            text_color="#94a3b8",
            font=ctk.CTkFont(size=11),
            anchor="w",
            justify="left",
            wraplength=820,
        ).pack(fill="x", padx=12, pady=(0, 6))

        # 5 Fixed Switch Rows: Antigravity, Codex, Claude, TRAE, WorkBuddy
        fixed_box = ctk.CTkFrame(host_card, fg_color="transparent")
        fixed_box.pack(fill="x", padx=10, pady=(0, 6))
        trae_dir_lbl = delegate_cli.trae_data_folder_name()
        trae_title = "TRAE CN" if trae_dir_lbl == ".trae-cn" else "TRAE"
        for ag_key, ag_title, ag_desc in [
            ("antigravity", "Antigravity", "原生 Skill (~/.gemini/config/skills/wincontrol/ · /wincontrol)"),
            ("codex", "Codex CLI", "原生 Skill ($CODEX_HOME/skills/wincontrol/ · $wincontrol)"),
            ("claude", "Claude Code", "原生 Skill (~/.claude/skills/wincontrol/ · /wincontrol)"),
            ("trae", trae_title, f"原生 Skill (~/{trae_dir_lbl}/skills/wincontrol/ · /wincontrol)"),
            ("workbuddy", "WorkBuddy", "原生 Skill (~/.workbuddy/skills/wincontrol/ · /wincontrol)"),
        ]:
            row = ctk.CTkFrame(fixed_box, corner_radius=6, fg_color="#172033")
            row.pack(fill="x", pady=3)
            var_sw = ctk.BooleanVar(value=False)
            self._local_agent_vars[ag_key] = var_sw

            lbl_name = ctk.CTkLabel(row, text=ag_title, width=92, anchor="w", font=ctk.CTkFont(size=12, weight="bold"))
            lbl_name.pack(side="left", padx=(10, 4), pady=6)
            lbl_st = ctk.CTkLabel(row, text="○ 未接入", text_color="#94a3b8", font=ctk.CTkFont(size=11))
            lbl_st.pack(side="left", padx=(0, 8))
            ctk.CTkLabel(row, text=ag_desc, text_color="#64748b", font=ctk.CTkFont(size=10)).pack(side="left")

            btn_proj = ctk.CTkButton(
                row,
                text="仅全局" if ag_key == "workbuddy" else "+ 单项目",
                width=64,
                height=22,
                fg_color="#1e293b" if ag_key == "workbuddy" else "#334155",
                hover_color="#1e293b" if ag_key == "workbuddy" else "#475569",
                font=ctk.CTkFont(size=11),
                state="disabled" if ag_key == "workbuddy" else "normal",
                command=lambda a=ag_key: self._install_host_rule_ui(a, force_scope="project"),
            )
            btn_proj.pack(side="right", padx=(3, 8), pady=5)
            btn_open = ctk.CTkButton(
                row,
                text="看 Skill",
                width=58,
                height=22,
                fg_color="#1e293b",
                hover_color="#334155",
                font=ctk.CTkFont(size=11),
                state="disabled",
                command=lambda a=ag_key: self._open_global_agent_rule(a),
            )
            btn_open.pack(side="right", padx=3, pady=5)
            btn_act = ctk.CTkButton(
                row,
                text="验证",
                width=66,
                height=22,
                fg_color="#0369a1",
                hover_color="#0284c7",
                font=ctk.CTkFont(size=11),
                state="disabled",
                command=lambda a=ag_key: self._handle_global_agent_action(a),
            )
            btn_act.pack(side="right", padx=3, pady=5)
            sw = ctk.CTkSwitch(
                row,
                text="全局",
                width=70,
                variable=var_sw,
                font=ctk.CTkFont(size=11, weight="bold"),
                command=lambda a=ag_key: self._toggle_global_agent_switch(a),
            )
            sw.pack(side="right", padx=(6, 4), pady=5)
            self._local_agent_widgets[ag_key] = {
                "status": lbl_st,
                "open_btn": btn_open,
                "action_btn": btn_act,
                "switch": sw,
                "action_mode": "verify",
            }

        # Project-scoped rules list (dynamically packed ONLY when single-project / Cursor integrations exist)
        self.delegate_hosts_frame = ctk.CTkFrame(host_card, corner_radius=6, fg_color="#0b1220", height=0)

    def _on_default_preset_changed(self, selected_label: str) -> None:
        key = self._preset_label_to_key.get(selected_label, "balanced")
        cfg = _read_cfg()
        dcfg = cfg.setdefault("delegate", {})
        dcfg["default_session_preset"] = key
        try:
            _write_cfg(cfg)
        except Exception as exc:
            messagebox.showerror("保存失败", f"写入默认策略失败：{exc}", parent=self.root)
            return
        pdef = delegate_cli.SESSION_PRESETS[key]
        self.lbl_preset_desc.configure(text=pdef["desc"])
        self._set_subtitle_flash(f"已热切换默认委派策略 → {pdef['short_label']}（下次触发立即生效）")
        self._invalidate_delegate_cache()
        self._refresh_delegate_async()

    def _invalidate_delegate_cache(self) -> None:
        self._last_delegate_hosts_sig = ""
        self._last_delegate_acc_sig = ""
        self._last_unclaimed_sig = ""
        self._last_activity_sig = ""

    def _refresh_delegate_async(self) -> None:
        self._invalidate_delegate_cache()
        threading.Thread(target=self._refresh_once, daemon=True).start()

    def _open_global_agent_rule(self, agent: str) -> None:
        gt = delegate_cli.global_rule_target(agent)
        if gt and gt[1].is_file():
            os.startfile(str(gt[1]))

    def _handle_global_agent_action(self, agent: str) -> None:
        wmap = self._local_agent_widgets.get(agent) or {}
        mode = str(wmap.get("action_mode") or "verify")
        if mode == "upgrade":
            def _do_upgrade() -> None:
                rc = delegate_cli.main(["install-rule", "--agent", agent, "--scope", "global", "--format", "json"])
                if rc == 0:
                    self.root.after(0, lambda: self._set_subtitle_flash(f"已将 {agent} 升级迁移至 v{delegate_cli.SKILL_VERSION} 原生 Skill（旧规则已无痕清理）"))
                else:
                    self.root.after(0, lambda: messagebox.showerror("升级失败", f"升级 {agent} Skill 失败，请检查目录写权限。", parent=self.root))
                self._invalidate_delegate_cache()
                self._refresh_once()

            threading.Thread(target=_do_upgrade, daemon=True).start()
            return

        trig = delegate_cli.trigger_syntax_for_agent(agent)
        verify_prompt = f"{trig} 自检"
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(verify_prompt)
        except Exception:
            pass

        title_map = {
            "antigravity": "Antigravity",
            "codex": "Codex CLI / Desktop",
            "claude": "Claude Code",
            "trae": "TRAE CN / 国际版",
            "workbuddy": "WorkBuddy",
        }
        cname = title_map.get(agent, agent)
        sandbox_tip = (
            "\n\n• Codex Windows 提示：若开启了 unelevated 沙箱，首次调用工作区外 wincontrol.bat 时宿主可能会弹确认框，允许一次即可。"
            if agent == "codex"
            else (
                "\n\n• TRAE 合规提示：可在 TRAE Agent 窗口或 IDE 窗口新开对话粘贴发送（也可说「用 wincontrol 技能自检」）；若处于手动审批模式，首次执行 wincontrol.bat 时按 TRAE 弹窗放行即可。"
                if agent == "trae"
                else (
                    "\n\n• WorkBuddy 合规提示：在新对话粘贴发送即可自检；派发代码任务时请说明实际工程目录（勿把 ~/WorkBuddy/<timestamp> 会话目录传给 --isolate）。"
                    if agent == "workbuddy"
                    else ""
                )
            )
        )
        msg = (
            f"已自动复制 {cname} 验证口令到剪贴板：\n\n"
            f"    {verify_prompt}\n\n"
            f"验证步骤（免重启客户端）：\n"
            f"1. 在 {cname} 中新开一个对话，直接 Ctrl+V 发送上面这句口令。\n"
            f"2. 客户端将执行只读命令 `wincontrol ping --host-agent {agent}`。\n"
            f"3. 跑通后，控制台本行状态会自动点亮为「● 已验证 · 刚刚」！{sandbox_tip}"
        )
        self._set_subtitle_flash(f"已复制验证口令「{verify_prompt}」到剪贴板")
        messagebox.showinfo(f"{cname} 双向实机验证", msg, parent=self.root)

    def _toggle_global_agent_switch(self, agent: str) -> None:
        want_on = bool(self._local_agent_vars[agent].get())

        def _do() -> None:
            if want_on:
                rc = delegate_cli.main(["install-rule", "--agent", agent, "--scope", "global", "--format", "json"])
                if rc != 0:
                    self.root.after(0, lambda: (
                        self._local_agent_vars[agent].set(False),
                        messagebox.showerror("接入失败", f"写入 {agent} 全局 Skill 失败，请检查目录写权限。", parent=self.root),
                    ))
                    return
                trig = delegate_cli.trigger_syntax_for_agent(agent)
                self.root.after(0, lambda t=trig: self._set_subtitle_flash(f"已安装 {agent} 原生 Skill（新开对话输入「{t} 自检」即可验通）"))
            else:
                gt = delegate_cli.global_rule_target(agent)
                tdir = gt[0] if gt else Path.home()
                delegate_cli.remove_host_rule(agent, tdir, scope="global")
                self.root.after(0, lambda: self._set_subtitle_flash(f"已无痕移除 {agent} 全局 Skill"))
            self._invalidate_delegate_cache()
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()

    def _copy_account_mcp_url(self, acc_id: str, label: str) -> None:
        url, has_pub = self._build_account_url(acc_id)
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
        except Exception:
            pass
        suffix = "" if has_pub else "（未配置公网域名，已复制本机地址）"
        self._set_subtitle_flash(f"已复制账号「{label}」专属 MCP URL 到剪贴板{suffix}")

    def _claim_unclaimed_client(self, bucket: dict[str, Any], target_acc_label: str) -> None:
        client_ids = list(bucket.get("client_ids") or [])
        if not client_ids:
            cid = str(bucket.get("primary_client_id", "") or "")
            if cid:
                client_ids = [cid]
        gkey = str(bucket.get("group_key", "") or "").strip()
        if gkey.startswith("default:") and gkey not in client_ids:
            # Persist bucket-level default entry mapping so rotating Gemini sessions / Google egress IPs
            # are automatically claimed under target_acc_label instead of reappearing as unclaimed.
            client_ids = [gkey] + client_ids
        if not client_ids:
            return

        def _do() -> None:
            cfg = _read_cfg()
            host = str(cfg.get("bind_host", "127.0.0.1") or "127.0.0.1")
            port = int(cfg.get("bind_port", 8767) or 8767)
            token = str(cfg.get("bearer_token", "") or "")
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            payload = json.dumps({"client_ids": client_ids, "account": target_acc_label, "task": ""}).encode("utf-8")
            req = urllib.request.Request(f"http://{host}:{port}/_internal/clients/alias", data=payload, headers=headers, method="POST")
            ok_claim = False
            err_msg = ""
            try:
                with delegate_cli._NO_PROXY_OPENER.open(req, timeout=4.0) as resp:
                    body = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                    ok_claim = bool(body.get("ok"))
                    if not ok_claim:
                        err_msg = str(body.get("error") or "未知错误")
            except Exception as exc:
                err_msg = str(exc)
            self._invalidate_delegate_cache()
            if ok_claim:
                self.root.after(0, lambda: self._set_subtitle_flash(f"已将未认领连接归入账号「{target_acc_label}」"))
            else:
                self.root.after(0, lambda e=err_msg: messagebox.showerror("归入失败", f"归入账号失败：{e}", parent=self.root))
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()

    def _focus_gemini_browser(self) -> None:
        ok = cdp_driver.bring_chrome_window_to_front("Gemini")
        if not ok:
            cdp_driver.bring_chrome_window_to_front("Chrome")

    def _open_skills_manager(self, account_id: str = "") -> None:
        cfg = _read_cfg()
        accs = delegate_cli.get_accounts(cfg)
        chrome_path = str((cfg.get("delegate") or {}).get("chrome_path", "") or "")
        skills_dialog.GeminiSkillsDialog(
            self.root,
            accounts=accs,
            initial_account_id=account_id,
            chrome_path=chrome_path,
            on_changed=self._refresh_delegate_async,
        )

    def _open_account_editor(self, existing: dict[str, Any] | None) -> None:
        """Plain-language modal to add or edit a Gemini account slot."""
        win = ctk.CTkToplevel(self.root)
        win.title("编辑 Gemini 账号" if existing else "添加 Gemini 账号")
        win.geometry("490x525")
        win.minsize(450, 490)
        win.transient(self.root)
        win.grab_set()

        cfg = _read_cfg()
        accs = delegate_cli.get_accounts(cfg)
        used_ports = {int(a.get("cdp_port", 9222) or 9222) for a in accs}
        next_port = 9223
        while next_port in used_ports:
            next_port += 1

        ctk.CTkLabel(win, text="账号备注名（方便你自己区分）", anchor="w").pack(fill="x", padx=18, pady=(14, 2))
        ent_label = ctk.CTkEntry(win, placeholder_text="例如：我的美区 Pro 号")
        ent_label.pack(fill="x", padx=18, pady=(0, 8))
        ent_label.insert(0, str((existing or {}).get("label", f"Gemini 专用号 #{len(accs) + 1}")))

        ctk.CTkLabel(win, text="浏览器方式（新手强烈建议选「专用浏览器」）", anchor="w").pack(fill="x", padx=18, pady=(4, 2))
        mode_map = {
            "独立专用浏览器（推荐，不干扰日常上网）": "managed_profile",
            "复用主浏览器指定槽位（需主浏览器开启调试端口）": "attach_existing",
        }
        rev_mode = {v: k for k, v in mode_map.items()}
        cur_mode = rev_mode.get(str((existing or {}).get("browser_mode", "managed_profile")), list(mode_map.keys())[0])
        opt_mode = ctk.CTkOptionMenu(win, values=list(mode_map.keys()))
        opt_mode.set(cur_mode)
        opt_mode.pack(fill="x", padx=18, pady=(0, 8))

        row_np = ctk.CTkFrame(win, fg_color="transparent")
        row_np.pack(fill="x", padx=18, pady=(4, 8))
        row_np.grid_columnconfigure((0, 1), weight=1)
        ctk.CTkLabel(row_np, text="Google 账号槽位号 (/u/N)", anchor="w").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ctk.CTkLabel(row_np, text="本地调试端口 (默认 9222+)", anchor="w").grid(row=0, column=1, sticky="w", padx=(6, 0))
        ent_u = ctk.CTkEntry(row_np)
        ent_u.grid(row=1, column=0, sticky="ew", padx=(0, 6))
        ent_u.insert(0, str((existing or {}).get("authuser", 0)))
        ent_port = ctk.CTkEntry(row_np)
        ent_port.grid(row=1, column=1, sticky="ew", padx=(6, 0))
        ent_port.insert(0, str((existing or {}).get("cdp_port", next_port)))

        ctk.CTkLabel(win, text="你在 Gemini Developer Mode 里填的应用名（不含 @）", anchor="w").pack(fill="x", padx=18, pady=(4, 2))
        ent_app = ctk.CTkEntry(win, placeholder_text="例如：WinControl")
        ent_app.pack(fill="x", padx=18, pady=(0, 10))
        ent_app.insert(0, str((existing or {}).get("app_mention", "WinControl")))

        ctk.CTkLabel(win, text="本账号策略覆写（可选，默认跟随全局策略档位）", anchor="w").pack(fill="x", padx=18, pady=(2, 2))
        acc_preset_map = {"跟随全局默认（推荐）": "inherit"}
        for pk, pv in delegate_cli.SESSION_PRESETS.items():
            acc_preset_map[pv["label"]] = pk
        rev_acc_preset = {v: k for k, v in acc_preset_map.items()}
        cur_ap = delegate_cli.normalize_session_preset((existing or {}).get("session_preset"), allow_inherit=True)
        opt_acc_preset = ctk.CTkOptionMenu(win, values=list(acc_preset_map.keys()))
        opt_acc_preset.set(rev_acc_preset.get(cur_ap, "跟随全局默认（推荐）"))
        opt_acc_preset.pack(fill="x", padx=18, pady=(0, 8))

        var_dev = ctk.BooleanVar(value=bool((existing or {}).get("devmode_enabled", False)))
        ctk.CTkCheckBox(
            win,
            text="此账号已在 Gemini 网页端开启 Developer Mode 并绑定了 WinControl",
            variable=var_dev,
        ).pack(anchor="w", padx=18, pady=(2, 12))

        def _save() -> None:
            label = ent_label.get().strip() or "Gemini 账号"
            bmode = mode_map.get(opt_mode.get(), "managed_profile")
            try:
                authuser = max(0, int(ent_u.get().strip() or "0"))
                port = max(1024, min(65535, int(ent_port.get().strip() or str(next_port))))
            except ValueError:
                messagebox.showerror("填写有误", "槽位号和端口必须是数字。", parent=win)
                return
            app_name = ent_app.get().strip().lstrip("@")
            sel_acc_preset = acc_preset_map.get(opt_acc_preset.get(), "inherit")
            c_now = _read_cfg()
            dcfg = c_now.setdefault("delegate", {})
            cur_list = dcfg.get("accounts")
            if not isinstance(cur_list, list) or not cur_list:
                cur_list = delegate_cli.get_accounts(c_now)
                dcfg["accounts"] = cur_list

            if existing:
                acc_id = str(existing.get("id", "default"))
                for item in cur_list:
                    if isinstance(item, dict) and str(item.get("id")) == acc_id:
                        item.update({
                            "label": label,
                            "browser_mode": bmode,
                            "authuser": authuser,
                            "cdp_port": port,
                            "app_mention": app_name,
                            "devmode_enabled": bool(var_dev.get()),
                            "session_preset": sel_acc_preset,
                        })
                        if bmode == "managed_profile" and not item.get("user_data_dir"):
                            item["user_data_dir"] = str(cdp_driver.default_profiles_dir() / acc_id)
                        break
            else:
                acc_id = f"acc_{int(time.time()) % 100000}"
                new_acc: dict[str, Any] = {
                    "id": acc_id,
                    "label": label,
                    "browser_mode": bmode,
                    "authuser": authuser,
                    "cdp_port": port,
                    "app_mention": app_name,
                    "devmode_enabled": bool(var_dev.get()),
                    "session_preset": sel_acc_preset,
                }
                if bmode == "managed_profile":
                    new_acc["user_data_dir"] = str(cdp_driver.default_profiles_dir() / acc_id)
                cur_list.append(new_acc)
            try:
                _write_cfg(c_now)
            except Exception as exc:
                messagebox.showerror("保存失败", f"写入 config.json 失败：{exc}", parent=win)
                return
            win.destroy()
            self._set_subtitle_flash(f"已保存账号「{label}」")
            self._refresh_delegate_async()

        btn_row = ctk.CTkFrame(win, fg_color="transparent")
        btn_row.pack(fill="x", padx=18, pady=(6, 14))
        ctk.CTkButton(btn_row, text="取消", width=88, fg_color="#334155", command=win.destroy).pack(side="right", padx=(6, 0))
        ctk.CTkButton(btn_row, text="保存", width=108, fg_color="#1d4ed8", command=_save).pack(side="right")

    def _delete_account(self, acc_id: str, label: str) -> None:
        if not messagebox.askyesno("删除账号", f"确定从列表移除账号「{label}」吗？（不会删除你浏览器里的登录数据）", parent=self.root):
            return
        cfg = _read_cfg()
        dcfg = cfg.setdefault("delegate", {})
        accs = dcfg.get("accounts")
        if isinstance(accs, list):
            dcfg["accounts"] = [a for a in accs if not (isinstance(a, dict) and str(a.get("id")) == acc_id)]
            _write_cfg(cfg)
        self._set_subtitle_flash(f"已移除账号「{label}」")
        self._refresh_delegate_async()

    def _launch_account_login(self, acc: dict[str, Any]) -> None:
        cfg = _read_cfg()
        chrome_path = str((cfg.get("delegate") or {}).get("chrome_path", "") or "")
        bmode = str(acc.get("browser_mode", "managed_profile"))
        port = int(acc.get("cdp_port", 9222) or 9222)

        def _do() -> None:
            ok, msg = cdp_driver.launch_account_chrome(acc, chrome_path=chrome_path, visible=True)
            if not ok and bmode == "attach_existing":
                hint = (
                    f"主浏览器尚未开启本地调试端口 {port}。\n\n"
                    "你有两种简单选择：\n"
                    "1. 推荐：点击该账号的「编辑」，改为「独立专用浏览器」——点「启动并登录」即可一键拉起，无需改主浏览器。\n"
                    f"2. 或者完全关闭主浏览器后，用参数 --remote-debugging-port={port} 重新启动主浏览器。"
                )
                self.root.after(0, lambda h=hint: messagebox.showinfo("如何连接主浏览器", h, parent=self.root))
            else:
                self.root.after(0, lambda m=msg: self._set_subtitle_flash(m))
            time.sleep(1.0)
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()

    def _open_account_devmode_guide(self, acc: dict[str, Any]) -> None:
        authuser = acc.get("authuser")
        url = cdp_driver.gemini_devmode_url(authuser)
        acc_id = str(acc.get("id", "default"))
        mcp_url, _ = self._build_account_url(acc_id)
        if mcp_url:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(mcp_url)
            except Exception:
                pass
        cfg = _read_cfg()
        chrome_path = str((cfg.get("delegate") or {}).get("chrome_path", "") or "")
        threading.Thread(
            target=lambda: cdp_driver.launch_account_chrome(acc, chrome_path=chrome_path, open_url=url, visible=True),
            daemon=True,
        ).start()
        guide = (
            f"已为你打开配置页：{url}\n"
            "且已自动复制该账号的专属 WinControl MCP 链接到剪贴板！\n\n"
            "绑定步骤（仅需 1 次）：\n"
            "1. 确认该 Google 账号满足官方条件：界面语言 English (US)、美区个人号、已开启历史记录。\n"
            "2. 在 Developer Mode 点「Add Custom MCP App」，协议选 Streamable HTTP。\n"
            "3. 名称填 WinControl（需与账号编辑里的应用名一致），URL 直接 Ctrl+V 粘贴并保存。\n"
            "4. 保存成功后，在本页面点击该账号的「编辑」勾选「已开启 Developer Mode」即可！"
        )
        messagebox.showinfo("如何绑定 Gemini Developer Mode", guide, parent=self.root)

    def _choose_other_agent_rule(self) -> None:
        win = ctk.CTkToplevel(self.root)
        win.title("选择要接入的其他本地 AI 工具")
        win.geometry("360x160")
        win.transient(self.root)
        win.grab_set()
        ctk.CTkLabel(win, text="Cursor / 通用工具仅支持「单项目」接入，点击后选择代码文件夹：", wraplength=320).pack(padx=16, pady=(14, 10))
        for label, code in [("Cursor (写入 .cursor/rules)", "cursor"), ("其他通用工具 (生成 WINCONTROL_DELEGATE.md)", "generic")]:
            ctk.CTkButton(
                win,
                text=label,
                height=30,
                command=lambda c=code, w=win: (w.destroy(), self._install_host_rule_ui(c, force_scope="project")),
            ).pack(fill="x", padx=24, pady=4)

    def _install_host_rule_ui(self, agent: str, force_scope: str | None = None) -> None:
        scope = force_scope or "project"
        if scope == "global" and delegate_cli.global_rule_target(agent) is None:
            scope = "project"

        target = ""
        if scope == "project":
            cfg = _read_cfg()
            init_dir = str(cfg.get("default_root") or "")
            if not init_dir or not Path(init_dir).is_dir():
                init_dir = str(BASE_DIR.parent)
            target = filedialog.askdirectory(
                title=f"选择要启用 {agent} 省额委派的代码项目文件夹",
                initialdir=init_dir,
            )
            if not target:
                return

        def _do() -> None:
            argv = ["install-rule", "--agent", agent, "--scope", scope, "--format", "json"]
            if target:
                argv += ["--target", target]
            rc = delegate_cli.main(argv)
            if rc == 0:
                if scope == "global":
                    gt = delegate_cli.global_rule_target(agent)
                    loc = str(gt[1]) if gt else "全局目录"
                    trig = delegate_cli.trigger_syntax_for_agent(agent)
                    tip = (
                        f"已为 {agent} 安装【全局原生 Skill v{delegate_cli.SKILL_VERSION}】！\n写入位置：{loc}\n\n"
                        f"使用与验证（免重启客户端，新开对话即生效）：\n"
                        f"• 一键自检：在新对话发送「{trig} 自检」即可点亮控制台「已验证」绿灯\n"
                        f"• 明确调用：直接输入「{trig} 帮我...」或「用 wincontrol ...」\n"
                        f"• 随时秒停：关闭顶部「省额委派模式」总开关立即拦截（免重启）\n"
                        f"• 无痕回滚：关闭对应开关即可彻底清理 Skill 目录"
                    )
                else:
                    tip = (
                        f"已为 {agent} 完成【单项目接入】！\n目标目录：{target}\n\n"
                        f"在该项目中新开一个对话即可生效（无需重启客户端）。\n"
                        f"随时可关闭顶部总开关秒停，或点右侧「移除」无痕回滚。"
                    )
                self.root.after(0, lambda t=tip: (self._refresh_delegate_async(), messagebox.showinfo("接入成功", t, parent=self.root)))
            else:
                self.root.after(0, lambda: messagebox.showerror("接入失败", f"写入 {agent} 规则失败，请检查目录写权限。", parent=self.root))

        threading.Thread(target=_do, daemon=True).start()

    def _remove_host_rule_ui(self, agent: str, target_dir: str, scope: str = "project") -> None:
        scope_cn = "全局" if scope == "global" else "单项目"
        if not messagebox.askyesno(
            "无痕移除接入",
            f"确定移除 {agent} 的【{scope_cn}】派单 Skill / 规则吗？\n目录：{target_dir}\n\n"
            "• 全局模式：安全删除 WinControl 托管的 SKILL.md（及 Codex agents/openai.yaml）并剥离历史旧标记块\n"
            "• 单项目模式：仅删除独立规则文件或精准剥离标记块，绝不动你原有内容",
            parent=self.root,
        ):
            return

        def _do() -> None:
            delegate_cli.remove_host_rule(agent, target_dir, scope=scope)
            self.root.after(0, lambda: (self._set_subtitle_flash(f"已无痕移除 {agent}（{scope_cn}）接入"), self._refresh_delegate_async()))

        threading.Thread(target=_do, daemon=True).start()

    def _run_smoke_delegate_task(self) -> None:
        """One-click test dispatch so the user can immediately verify the end-to-end pipeline."""
        cfg = _read_cfg()
        if not bool((cfg.get("delegate") or {}).get("enabled", False)):
            if messagebox.askyesno("省额委派模式未开启", "当前「省额委派模式」处于关闭状态，是否立即开启并发送测试任务？", parent=self.root):
                self._apply_delegate_enabled(True)
            else:
                return
        probes = list(self._delegate_probe or [])
        any_usable = any(p.get("cdp_reachable") or p.get("profile_initialized") for p in probes)
        if not any_usable:
            messagebox.showwarning(
                "请先完成首次登录",
                "目前还没有任何已完成登录的账号。\n\n请先在「账号与接入」点击账号右侧的「启动并登录」完成一次 Gemini 登录，之后即可按需自动拉起并直接测试！",
                parent=self.root,
            )
            return

        cwd = str(cfg.get("default_root", str(BASE_DIR)))
        self._set_subtitle_flash("正在派发测试任务到 Gemini 网页端，请观察下方任务列表...")

        def _do() -> None:
            delegate_cli.main([
                "delegate",
                "--host-agent",
                "控制台自测",
                "--cwd",
                cwd,
                "--task",
                "这是一条 WinControl 连通性测试任务：无需修改任何文件，请直接简短回复「WinControl 双工连通测试成功」并结束任务。",
                "--mode",
                "auto",
                "--detach",
                "--format",
                "json",
            ])
            time.sleep(0.6)
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()

    def _update_human_banner(self, d_snap: dict[str, Any]) -> None:
        human_events = list(d_snap.get("human_events") or [])
        if human_events:
            ev = human_events[0]
            tid = str(ev.get("task_id", ""))
            msg = str(ev.get("message", "Gemini 网页端等待你点击确认"))
            self._cfg_if_changed("lbl_human_banner", self.lbl_human_banner, text=f"⚠️ [{tid}] {msg}")
            if not self._human_banner_visible:
                self.human_banner.grid(row=2, column=0, padx=14, pady=(0, 6), sticky="ew")
                self._human_banner_visible = True
            if tid and tid not in self._notified_human_tasks:
                self._notified_human_tasks.add(tid)
                if self._tray is not None and self._tray_ready:
                    try:
                        self._tray.notify(msg, "WinControl 等待你在浏览器确认")
                    except Exception:
                        pass
        elif self._human_banner_visible:
            self.human_banner.grid_forget()
            self._human_banner_visible = False

    def _update_status_pills(
        self,
        st: dict[str, Any],
        unified: dict[str, Any],
        local_sum: dict[str, Any],
        dcfg: dict[str, Any],
        del_enabled: bool,
    ) -> str:
        ready_cnt = int(unified["ready_count"])
        standby_cnt = int(unified.get("standby_count", 0) or 0)
        exec_cnt = int(unified["executing_count"])
        if not st.get("mcp_ok"):
            self._cfg_if_changed("btn_clients_pill", self.btn_clients_pill, text="账号: 网关离线", fg_color="#1e293b", text_color="#64748b")
        elif exec_cnt > 0:
            self._cfg_if_changed("btn_clients_pill", self.btn_clients_pill, text=f"账号: {ready_cnt} 就绪 · {exec_cnt} 执行中", fg_color="#0c4a6e", text_color="#38bdf8")
        elif ready_cnt > 0 and standby_cnt >= ready_cnt:
            self._cfg_if_changed("btn_clients_pill", self.btn_clients_pill, text=f"账号: {ready_cnt} 就绪 (待机)", fg_color="#134e4a", text_color="#5eead4")
        elif ready_cnt > 0:
            self._cfg_if_changed("btn_clients_pill", self.btn_clients_pill, text=f"账号: {ready_cnt} 就绪 · 0 执行中", fg_color="#14532d", text_color="#4ade80")
        else:
            self._cfg_if_changed("btn_clients_pill", self.btn_clients_pill, text="账号: 0 就绪", fg_color="#1e293b", text_color="#94a3b8")

        n_tools = int(local_sum["total_valid"])
        cur_glb_preset = delegate_cli.normalize_session_preset(dcfg.get("default_session_preset"), allow_inherit=False)
        cur_preset_short = delegate_cli.SESSION_PRESETS[cur_glb_preset]["short_label"]
        if del_enabled:
            hint_txt = f"已就绪 {ready_cnt} 账号 · 已接入 {n_tools} 项本地 AI · 策略: {cur_preset_short}"
            hint_col = "#4ade80" if ready_cnt > 0 else "#fbbf24"
        else:
            hint_txt = "已关闭（仅正向控本机，禁止本地 AI 派单）"
            hint_col = "#94a3b8"
        self._cfg_if_changed("lbl_delegate_home_hint", self.lbl_delegate_home_hint, text=hint_txt, text_color=hint_col)
        return cur_glb_preset

    def _render_activity_stream(
        self, cfg: dict[str, Any], clients_snap: dict[str, Any], d_snap: dict[str, Any]
    ) -> None:
        feed = ui_state.build_unified_activity_feed(
            cfg, clients_snap, d_snap, loops_snap=self._loops_snap, filter_kind=self._activity_filter, limit=30
        )
        try:
            active_lid = self._active_beta_loop_id()
            if active_lid:
                if not self.btn_stop_beta_loop.winfo_ismapped():
                    self.btn_stop_beta_loop.pack(side="right", padx=(0, 4))
            else:
                if self.btn_stop_beta_loop.winfo_ismapped():
                    self.btn_stop_beta_loop.pack_forget()
        except Exception:
            pass
        act_sig = json.dumps(
            [(self._activity_filter, it.get("kind"), it.get("badge"), it.get("source"), it.get("status"), it.get("title"), it.get("detail"), int(it.get("ts", 0))) for it in feed],
            sort_keys=True,
        )
        if act_sig == self._last_activity_sig:
            return
        self._last_activity_sig = act_sig
        tb = self.activity_box._textbox
        y_pos = tb.yview()
        self.activity_box.configure(state="normal")
        tb.delete("1.0", "end")
        if not feed:
            empty_map = {
                "all": "暂无实时活动记录。在 Gemini 网页端调用 WinControl 工具，或点上方「▶ 发测试任务」即可实时查看。",
                "forward": "当前「正向控本机」筛选下暂无记录。在 Gemini 网页端调用 @WinControl 工具后将实时显示在这里。",
                "delegate": "当前「反向委派」筛选下暂无记录。在本地 AI 触发省额委派或点「▶ 发测试任务」后将实时显示在这里。",
            }
            tb.insert("end", "\n  " + empty_map.get(self._activity_filter, empty_map["all"]) + "\n", ("empty",))
        else:
            cur_yr = time.localtime().tm_year
            for idx_it, it in enumerate(feed):
                if idx_it > 0:
                    tb.insert("end", "─" * 96 + "\n", ("sep",))
                kind = str(it.get("kind", ""))
                is_err = not bool(it.get("ok", True))
                if is_err:
                    b_tag = "badge_err"
                elif kind == "forward":
                    b_tag = "badge_fwd"
                elif it.get("downgraded"):
                    b_tag = "badge_warn"
                else:
                    b_tag = "badge_del"
                ts_val = float(it.get("ts", 0.0) or 0.0)
                if ts_val > 0:
                    lt = time.localtime(ts_val)
                    ts_fmt = "%m-%d %H:%M:%S" if lt.tm_year == cur_yr else "%Y-%m-%d %H:%M:%S"
                    ts_str = time.strftime(ts_fmt, lt)
                else:
                    ts_str = "--/-- --:--:--"
                tb.insert("end", f"[{ts_str}] ", ("ts",))
                tb.insert("end", f"[{it['badge']}] ", (b_tag,))
                tb.insert("end", f"{it['source']} · {it['status_cn']}\n", ("meta",))
                title_txt = str(it.get("title", "") or "").strip()
                detail_txt = str(it.get("detail", "") or "").strip()
                if title_txt:
                    tb.insert("end", f"  {title_txt}\n", ("body",))
                if detail_txt:
                    tb.insert("end", f"  {detail_txt}\n", ("ts",))
        self.activity_box.configure(state="disabled")
        if y_pos and y_pos[0] > 0:
            try:
                tb.yview_moveto(y_pos[0])
            except Exception:
                pass
        self.activity_box.update_idletasks()

    def _render_accounts_section(self, u_accs: list[dict[str, Any]]) -> None:
        acc_sig = json.dumps(
            [
                (
                    a["id"], a["label"], a["browser_mode"], a["cdp_port"], a["cdp_reachable"],
                    a.get("standby_ready", False),
                    a["mcp_ready"], a["downgrade_reason"], a["cooldown_sec"] // 10,
                    a["cooldown_task_sec"] // 10, a["cooldown_chat_sec"] // 10,
                    a["session_preset"], a["mcp_status"], a["mcp_tool_calls"], a["is_executing"],
                    a.get("skills_count"),
                )
                for a in u_accs
            ],
            sort_keys=True,
        )
        if acc_sig == self._last_delegate_acc_sig:
            return
        self._last_delegate_acc_sig = acc_sig
        for w in self.delegate_acc_frame.winfo_children():
            w.destroy()
        if not u_accs:
            ctk.CTkLabel(
                self.delegate_acc_frame,
                text="暂无已配置账号。点击右上角「+ 添加账号」添加一个专用浏览器账号即可同时使用正向控本机与反向省额委派。",
                text_color="#94a3b8",
                font=ctk.CTkFont(size=11),
            ).pack(padx=10, pady=12)
            return
        for a in u_accs:
            acc_cfg = a["raw_account_cfg"]
            acc_id = a["id"]
            cdp_ok = bool(a["cdp_reachable"])
            standby_ok = bool(a.get("standby_ready", False))
            needs_first_login = (not cdp_ok) and (not standby_ok)
            card = ctk.CTkFrame(self.delegate_acc_frame, corner_radius=6, fg_color="#1e293b")
            card.pack(fill="x", padx=2, pady=3)

            r1 = ctk.CTkFrame(card, fg_color="transparent")
            r1.pack(fill="x", padx=10, pady=(6, 2))
            chan_txt = f"主浏览器 /u/{a['authuser']}" if a["browser_mode"] == "attach_existing" else f"专用浏览器 :{a['cdp_port']}"
            ctk.CTkLabel(r1, text=a["label"], font=ctk.CTkFont(size=12, weight="bold")).pack(side="left")
            ctk.CTkLabel(r1, text=f"  ({chan_txt})", text_color="#94a3b8", font=ctk.CTkFont(size=11)).pack(side="left")

            ctk.CTkButton(r1, text="删除", width=46, height=24, fg_color="#7f1d1d", hover_color="#991b1b", command=lambda aid=acc_id, lb=a["label"]: self._delete_account(aid, lb)).pack(side="right", padx=(4, 0))
            ctk.CTkButton(r1, text="编辑", width=46, height=24, fg_color="#334155", hover_color="#475569", command=lambda ac=acc_cfg: self._open_account_editor(ac)).pack(side="right", padx=3)
            sk_cnt = a.get("skills_count")
            sk_lbl = f"Skills ({sk_cnt})" if isinstance(sk_cnt, int) else "Skills"
            ctk.CTkButton(r1, text=sk_lbl, width=76, height=24, fg_color="#0f766e", hover_color="#115e59", command=lambda aid=acc_id: self._open_skills_manager(aid)).pack(side="right", padx=3)
            ctk.CTkButton(r1, text="复制 URL", width=68, height=24, fg_color="#334155", hover_color="#475569", command=lambda aid=acc_id, lb=a["label"]: self._copy_account_mcp_url(aid, lb)).pack(side="right", padx=3)
            ctk.CTkButton(r1, text="绑定 MCP", width=74, height=24, fg_color="#0284c7", hover_color="#0369a1", command=lambda ac=acc_cfg: self._open_account_devmode_guide(ac)).pack(side="right", padx=3)
            ctk.CTkButton(
                r1,
                text="启动并登录" if needs_first_login else "打开网页",
                width=84,
                height=24,
                fg_color="#15803d" if needs_first_login else "#334155",
                hover_color="#166534" if needs_first_login else "#475569",
                command=lambda ac=acc_cfg: self._launch_account_login(ac),
            ).pack(side="right", padx=3)

            r2 = ctk.CTkFrame(card, fg_color="transparent")
            r2.pack(fill="x", padx=10, pady=(0, 6))
            if a["mcp_status"] == "executing":
                fwd_txt, fwd_col = f"● 正向 MCP：执行中 ({a['mcp_tool_calls']}次)", "#38bdf8"
            elif a["mcp_status"] == "active":
                fwd_txt, fwd_col = f"● 正向 MCP：在线活跃 ({a['mcp_tool_calls']}次)", "#4ade80"
            elif a["mcp_tool_calls"] > 0:
                fwd_txt, fwd_col = f"○ 正向 MCP：待机 (累计{a['mcp_tool_calls']}次)", "#94a3b8"
            else:
                fwd_txt, fwd_col = "○ 正向 MCP：待机", "#94a3b8"
            ctk.CTkLabel(r2, text=fwd_txt, text_color=fwd_col, font=ctk.CTkFont(size=11)).pack(side="left")

            if cdp_ok and a["mcp_ready"]:
                rev_txt, rev_col = "   |   ● 反向委派：运行中 · ⚡ 完整模式", "#4ade80"
            elif cdp_ok:
                rev_txt, rev_col = f"   |   ● 反向委派：运行中 · 📦 简化模式 ({a['downgrade_short']})", "#fbbf24"
            elif standby_ok and a["mcp_ready"]:
                rev_txt, rev_col = "   |   ● 反向委派：待机就绪（委派自动拉起 · ⚡ 完整模式）", "#38bdf8"
            elif standby_ok:
                rev_txt, rev_col = "   |   ● 反向委派：待机就绪（委派自动拉起 · 📦 简化模式）", "#38bdf8"
            elif a["browser_mode"] == "attach_existing":
                rev_txt, rev_col = "   |   ○ 反向委派：主浏览器未连上 CDP", "#f97316"
            else:
                rev_txt, rev_col = "   |   ○ 反向委派：待首次登录", "#f97316"
            if a.get("session_preset_short"):
                rev_txt += f" · 策略: {a['session_preset_short']}"
            if a.get("cooldown_task_sec", 0) > 0 and a.get("cooldown_chat_sec", 0) == 0:
                rev_txt += f" · Task冷却 {a['cooldown_task_sec']}s(Chat可用)"
            elif a.get("cooldown_chat_sec", 0) > 0 and a.get("cooldown_task_sec", 0) == 0:
                rev_txt += f" · Chat冷却 {a['cooldown_chat_sec']}s(Task可用)"
            elif a["cooldown_sec"] > 0:
                rev_txt += f" · 冷却 {a['cooldown_sec']}s"
            if isinstance(a.get("skills_count"), int):
                rev_txt += f" · Skills: {a['skills_count']}"
            ctk.CTkLabel(r2, text=rev_txt, text_color=rev_col, font=ctk.CTkFont(size=11)).pack(side="left")

    def _render_unclaimed_banner(
        self, unified: dict[str, Any], u_accs: list[dict[str, Any]]
    ) -> None:
        unclaimed = unified["unclaimed_clients"]
        uncl_sig = json.dumps(
            [(u.get("group_key"), u.get("account_name"), u.get("status"), u.get("tool_calls"), [a["label"] for a in u_accs]) for u in unclaimed],
            sort_keys=True,
        )
        if uncl_sig == self._last_unclaimed_sig:
            return
        self._last_unclaimed_sig = uncl_sig
        for w in self.unclaimed_frame.winfo_children():
            w.destroy()
        if not unclaimed:
            if self._unclaimed_visible:
                self.unclaimed_frame.pack_forget()
                self._unclaimed_visible = False
            return
        if not self._unclaimed_visible:
            self.unclaimed_frame.pack(fill="x", padx=8, pady=(0, 6), before=self.preset_bar)
            self._unclaimed_visible = True
        for u in unclaimed:
            u_row = ctk.CTkFrame(self.unclaimed_frame, corner_radius=6, fg_color="#27272a", border_width=1, border_color="#52525b")
            u_row.pack(fill="x", padx=2, pady=2)
            uname = str(u.get("account_name", "未认领连接"))
            calls = int(u.get("tool_calls", 0) or 0)
            ctk.CTkLabel(
                u_row,
                text=f"⚠️ 未认领公网连接：{uname}（调用 {calls} 次）",
                text_color="#fbbf24",
                font=ctk.CTkFont(size=11),
            ).pack(side="left", padx=10, pady=5)
            if u_accs:
                first_lbl = u_accs[0]["label"]
                ctk.CTkButton(
                    u_row,
                    text=f"归入「{first_lbl}」",
                    width=108,
                    height=22,
                    fg_color="#0284c7",
                    font=ctk.CTkFont(size=11),
                    command=lambda b=u, lbl=first_lbl: self._claim_unclaimed_client(b, lbl),
                ).pack(side="right", padx=(4, 8), pady=4)
            ctk.CTkButton(
                u_row,
                text="新建为账号",
                width=80,
                height=22,
                fg_color="#334155",
                font=ctk.CTkFont(size=11),
                command=lambda: self._open_account_editor(None),
            ).pack(side="right", padx=4, pady=4)

    def _render_local_agents_section(self, local_sum: dict[str, Any]) -> None:
        g_rows = local_sum["global_rows"]
        for ag_key, info in g_rows.items():
            var_sw = self._local_agent_vars.get(ag_key)
            wmap = self._local_agent_widgets.get(ag_key)
            if var_sw is not None and bool(var_sw.get()) != bool(info["connected"]):
                var_sw.set(bool(info["connected"]))
            if not wmap:
                continue
            st_lvl = str(info.get("status_level", "uninstalled"))
            st_txt = str(info.get("status_text", "未接入"))
            if st_lvl == "verified":
                self._cfg_if_changed(f"ag_st_{ag_key}", wmap["status"], text=f"● {st_txt}", text_color="#4ade80")
                self._cfg_if_changed(f"ag_ob_{ag_key}", wmap["open_btn"], state="normal")
                wmap["action_mode"] = "verify"
                self._cfg_if_changed(f"ag_act_{ag_key}", wmap["action_btn"], text="验证", fg_color="#0369a1", hover_color="#0284c7", state="normal")
            elif st_lvl == "installed_unverified":
                self._cfg_if_changed(f"ag_st_{ag_key}", wmap["status"], text=f"◐ {st_txt}", text_color="#38bdf8")
                self._cfg_if_changed(f"ag_ob_{ag_key}", wmap["open_btn"], state="normal")
                wmap["action_mode"] = "verify"
                self._cfg_if_changed(f"ag_act_{ag_key}", wmap["action_btn"], text="验证", fg_color="#0369a1", hover_color="#0284c7", state="normal")
            elif st_lvl == "needs_attention":
                self._cfg_if_changed(f"ag_st_{ag_key}", wmap["status"], text=f"⚠ {st_txt}", text_color="#fbbf24")
                self._cfg_if_changed(f"ag_ob_{ag_key}", wmap["open_btn"], state="normal")
                wmap["action_mode"] = "upgrade"
                self._cfg_if_changed(f"ag_act_{ag_key}", wmap["action_btn"], text="升级迁移", fg_color="#d97706", hover_color="#b45309", state="normal")
            else:
                un_txt = "○ 未接入" if info.get("host_detected", True) else "○ 未检测到客户端"
                self._cfg_if_changed(f"ag_st_{ag_key}", wmap["status"], text=un_txt, text_color="#94a3b8")
                self._cfg_if_changed(f"ag_ob_{ag_key}", wmap["open_btn"], state="disabled")
                wmap["action_mode"] = "verify"
                self._cfg_if_changed(f"ag_act_{ag_key}", wmap["action_btn"], text="验证", fg_color="#1e293b", hover_color="#334155", state="disabled")

    def _render_project_hosts_section(self, local_sum: dict[str, Any]) -> None:
        proj_items = local_sum["project_items"]
        hosts_sig = json.dumps(
            [(h.get("agent"), h.get("scope"), h.get("target_dir"), h.get("valid"), h.get("needs_upgrade"), h.get("status_text")) for h in proj_items],
            sort_keys=True,
        )
        if hosts_sig == self._last_delegate_hosts_sig:
            return
        self._last_delegate_hosts_sig = hosts_sig
        for w in self.delegate_hosts_frame.winfo_children():
            w.destroy()
        if not proj_items:
            if self._proj_hosts_visible:
                self.delegate_hosts_frame.pack_forget()
                self._proj_hosts_visible = False
            return
        if not self._proj_hosts_visible:
            self.delegate_hosts_frame.pack(fill="x", padx=10, pady=(2, 8))
            self._proj_hosts_visible = True
        for h in proj_items:
            h_row = ctk.CTkFrame(self.delegate_hosts_frame, corner_radius=5, fg_color="#172033")
            h_row.pack(fill="x", padx=2, pady=2)
            is_v = bool(h.get("valid"))
            needs_up = bool(h.get("needs_upgrade"))
            dot = "●" if is_v else "○"
            col = "#fbbf24" if (is_v and needs_up) else ("#4ade80" if is_v else "#f97316")
            ag = str(h.get("agent", "")).capitalize()
            sc = str(h.get("scope", "project") or "project")
            tdir = str(h.get("target_dir", ""))
            rpath = str(h.get("rule_path", ""))
            ctk.CTkLabel(
                h_row,
                text=f"{dot} [单项目] {ag} · {tdir}  [{h.get('status_text', '')}]",
                text_color=col,
                font=ctk.CTkFont(size=11),
            ).pack(side="left", padx=8, pady=4)
            ctk.CTkButton(
                h_row,
                text="移除",
                width=46,
                height=20,
                fg_color="#7f1d1d",
                hover_color="#991b1b",
                command=lambda a=h["agent"], td=tdir, s=sc: self._remove_host_rule_ui(a, td, scope=s),
            ).pack(side="right", padx=(4, 6), pady=3)
            if is_v and Path(rpath).is_file():
                ctk.CTkButton(
                    h_row,
                    text="看规则",
                    width=58,
                    height=20,
                    fg_color="#334155",
                    command=lambda p=rpath: os.startfile(p),
                ).pack(side="right", padx=3, pady=3)
                if needs_up:
                    ctk.CTkButton(
                        h_row,
                        text="升级",
                        width=52,
                        height=20,
                        fg_color="#d97706",
                        hover_color="#b45309",
                        command=lambda a=h["agent"], td=tdir, s=sc: threading.Thread(
                            target=lambda: (
                                delegate_cli.main(["install-rule", "--agent", a, "--scope", s, "--target", td, "--format", "json"]),
                                self.root.after(0, lambda: self._set_subtitle_flash(f"已升级 {a} 单项目规则至 v{delegate_cli.SKILL_VERSION}")),
                                self._refresh_delegate_async(),
                            ),
                            daemon=True,
                        ).start(),
                    ).pack(side="right", padx=3, pady=3)
            else:
                ctk.CTkButton(
                    h_row,
                    text="修复",
                    width=52,
                    height=20,
                    fg_color="#b45309",
                    command=lambda a=h["agent"], td=tdir, s=sc: threading.Thread(
                        target=lambda: (delegate_cli.main(["install-rule", "--agent", a, "--scope", s, "--target", td, "--format", "json"]), self._refresh_delegate_async()),
                        daemon=True,
                    ).start(),
                ).pack(side="right", padx=3, pady=3)

    def _render_unified_views(
        self,
        cfg: dict[str, Any],
        st: dict[str, Any],
        d_snap: dict[str, Any],
        probes: list[dict[str, Any]],
        hosts: list[dict[str, Any]],
    ) -> None:
        dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        del_enabled = bool(dcfg.get("enabled", False))
        if bool(self.var_delegate_enabled.get()) != del_enabled:
            self.var_delegate_enabled.set(del_enabled)

        self._update_human_banner(d_snap)
        clients_snap = st.get("clients_snap") or self._cached_clients_snap or {}
        unified = ui_state.build_unified_accounts(cfg, clients_snap, probes, d_snap)
        local_sum = ui_state.summarize_local_agents(hosts)
        cur_glb_preset = self._update_status_pills(st, unified, local_sum, dcfg, del_enabled)

        if self._current_tab == "总览与控制":
            self._render_activity_stream(cfg, clients_snap, d_snap)
            return
        if self._current_tab != "账号与接入":
            return

        want_preset_lbl = self._preset_key_to_label[cur_glb_preset]
        if self.opt_default_preset.get() != want_preset_lbl:
            self.opt_default_preset.set(want_preset_lbl)
        self._cfg_if_changed("lbl_preset_desc", self.lbl_preset_desc, text=delegate_cli.SESSION_PRESETS[cur_glb_preset]["desc"])

        u_accs = unified["accounts"]
        self._render_accounts_section(u_accs)
        self._render_unclaimed_banner(unified, u_accs)
        self._render_local_agents_section(local_sum)
        self._render_project_hosts_section(local_sum)

    def _jump_to_clients_tab(self) -> None:
        self.tabs.set("账号与接入")
        self._on_tab_changed()

    def _build_account_url(self, account: str, task: str = "") -> tuple[str, bool]:
        cfg = _read_cfg()
        pub = str(cfg.get("public_url", "")).strip().rstrip("/")
        host = str(cfg.get("bind_host", "127.0.0.1")).strip() or "127.0.0.1"
        port = int(cfg.get("bind_port", 8767))
        token = str(cfg.get("bearer_token", "")).strip()
        enc_acc = urllib.parse.quote(account, safe="")
        enc_task = urllib.parse.quote(task, safe="") if task else ""
        base = pub if pub else f"http://{host}:{port}"
        if token:
            if enc_task:
                url = f"{base}/s/{token}/a/{enc_acc}/t/{enc_task}/mcp"
            else:
                url = f"{base}/s/{token}/a/{enc_acc}/mcp"
        else:
            q = f"account={enc_acc}" + (f"&task={enc_task}" if enc_task else "")
            url = f"{base}/mcp?{q}"
        return url, bool(pub)

    def _open_account_url_dialog(self, prefill_account: str = "") -> None:
        dlg = ctk.CTkToplevel(self.root)
        dlg.title("生成 Gemini 账号专属 MCP URL")
        dlg.resizable(False, False)
        _apply_win32_window_icon(dlg)
        dlg.after(260, lambda: _apply_win32_window_icon(dlg))

        ctk.CTkLabel(
            dlg,
            text="按 Gemini Web 账号生成专属接入地址",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).pack(anchor="w", padx=18, pady=(14, 4))
        ctk.CTkLabel(
            dlg,
            text="同一账号下新建多个 Task 时，填写相同的“账号名”+不同“用途”，控制台会自动归类在同一账号卡片下。",
            text_color="#94a3b8",
            font=ctk.CTkFont(size=11),
            wraplength=420,
            justify="left",
        ).pack(anchor="w", padx=18, pady=(0, 10))

        ctk.CTkLabel(dlg, text="Gemini 账号名称（必填，如 主号 / 工作号 / alice@gmail）：", font=ctk.CTkFont(size=12)).pack(anchor="w", padx=18)
        ent_acc = ctk.CTkEntry(dlg, width=420, placeholder_text="例如：主号")
        ent_acc.pack(padx=18, pady=(4, 10))
        if prefill_account:
            ent_acc.insert(0, prefill_account)

        ctk.CTkLabel(dlg, text="任务 / 用途备注（可选，如 手机调试 / 代码助手）：", font=ctk.CTkFont(size=12)).pack(anchor="w", padx=18)
        ent_task = ctk.CTkEntry(dlg, width=420, placeholder_text="留空则直接作为该账号通用入口")
        ent_task.pack(padx=18, pady=(4, 14))

        def do_copy() -> None:
            acc = re.sub(r"[\x00-\x1f\x7f/\\]+", "", ent_acc.get().strip())[:32]
            tsk = re.sub(r"[\x00-\x1f\x7f/\\]+", "", ent_task.get().strip())[:32]
            if not acc:
                ent_acc.focus_set()
                return
            url, has_pub = self._build_account_url(acc, tsk)
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            tag = f"{acc} / {tsk}" if tsk else acc
            suffix = "" if has_pub else "（未配置 public_url，已生成本地地址）"
            self.lbl_sub.configure(text=f"已复制账号专属 URL [{tag}] 到剪贴板{suffix}")
            dlg.destroy()

        btns = ctk.CTkFrame(dlg, fg_color="transparent")
        btns.pack(fill="x", padx=18, pady=(0, 14))
        ctk.CTkButton(btns, text="生成并复制 URL", width=140, fg_color="#0284c7", command=do_copy).pack(side="right", padx=(6, 0))
        ctk.CTkButton(btns, text="取消", width=76, fg_color="#334155", command=dlg.destroy).pack(side="right")

        dlg.transient(self.root)
        dlg.grab_set()
        dlg.update_idletasks()
        w, h = 460, 265
        x = max(0, (dlg.winfo_screenwidth() - w) // 2)
        y = max(0, (dlg.winfo_screenheight() - h) // 2)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        (ent_task if prefill_account else ent_acc).focus_set()

    def _open_bind_account_dialog(self, client_ids: list[str], cur_account: str = "", cur_task: str = "") -> None:
        dlg = ctk.CTkToplevel(self.root)
        dlg.title("绑定 / 修改 Gemini 账号名")
        dlg.resizable(False, False)
        _apply_win32_window_icon(dlg)
        dlg.after(260, lambda: _apply_win32_window_icon(dlg))

        ctk.CTkLabel(
            dlg,
            text="为当前连接绑定 Gemini 账号备注（本地持久化，重启不丢失）",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).pack(anchor="w", padx=18, pady=(14, 6))
        ctk.CTkLabel(
            dlg,
            text="老连接无需去网页改 URL；若多个连接绑定同一账号名，它们会自动合并展示在同一个账号分组下。",
            text_color="#94a3b8",
            font=ctk.CTkFont(size=11),
            wraplength=420,
            justify="left",
        ).pack(anchor="w", padx=18, pady=(0, 10))

        ctk.CTkLabel(dlg, text="Gemini 账号名（如 主号 / 副号 / 工作号）：", font=ctk.CTkFont(size=12)).pack(anchor="w", padx=18)
        ent_acc = ctk.CTkEntry(dlg, width=420, placeholder_text="输入账号名称（留空则取消绑定）")
        ent_acc.pack(padx=18, pady=(4, 10))
        if cur_account:
            ent_acc.insert(0, cur_account)

        ctk.CTkLabel(dlg, text="任务 / 用途备注（可选，如 手机调试 / 日常问答）：", font=ctk.CTkFont(size=12)).pack(anchor="w", padx=18)
        ent_task = ctk.CTkEntry(dlg, width=420, placeholder_text="可选备注")
        ent_task.pack(padx=18, pady=(4, 14))
        if cur_task:
            ent_task.insert(0, cur_task)

        def do_save() -> None:
            acc = re.sub(r"[\x00-\x1f\x7f/\\]+", "", ent_acc.get().strip())[:32]
            tsk = re.sub(r"[\x00-\x1f\x7f/\\]+", "", ent_task.get().strip())[:32]
            dlg.destroy()

            def worker() -> None:
                cfg = _read_cfg()
                host = str(cfg.get("bind_host", "127.0.0.1"))
                port = int(cfg.get("bind_port", 8767))
                token = str(cfg.get("bearer_token", "")).strip()
                try:
                    hdrs = {"Content-Type": "application/json"}
                    if token:
                        hdrs["Authorization"] = f"Bearer {token}"
                    payload = json.dumps({"client_ids": client_ids, "account": acc, "task": tsk}).encode("utf-8")
                    req = urllib.request.Request(
                        f"http://{host}:{port}/_internal/clients/alias",
                        data=payload,
                        headers=hdrs,
                        method="POST",
                    )
                    with _NO_PROXY_OPENER.open(req, timeout=2.0) as r:
                        _ = r.read()
                    msg = f"已绑定账号名: {acc}" if acc else "已取消账号绑定"
                    if acc and not cur_account:
                        msg += "（提示：通用入口换 IP 会回落默认卡，建议点「+ 生成账号专属 URL」）"
                    self.root.after(0, lambda m=msg: self.lbl_sub.configure(text=m))
                except Exception as exc:
                    self.root.after(0, lambda: self.lbl_sub.configure(text=f"绑定失败: {exc}"))
                self._last_clients_sig = ""
                self._clients_etag = ""
                self._refresh_once()

            threading.Thread(target=worker, daemon=True).start()

        btns = ctk.CTkFrame(dlg, fg_color="transparent")
        btns.pack(fill="x", padx=18, pady=(0, 14))
        ctk.CTkButton(btns, text="保存绑定", width=110, fg_color="#0284c7", command=do_save).pack(side="right", padx=(6, 0))
        ctk.CTkButton(btns, text="取消", width=76, fg_color="#334155", command=dlg.destroy).pack(side="right")

        dlg.transient(self.root)
        dlg.grab_set()
        dlg.update_idletasks()
        w, h = 460, 265
        x = max(0, (dlg.winfo_screenwidth() - w) // 2)
        y = max(0, (dlg.winfo_screenheight() - h) // 2)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        ent_acc.focus_set()

    def _remove_account_group(self, client_ids: list[str], display_name: str) -> None:
        def worker() -> None:
            cfg = _read_cfg()
            host = str(cfg.get("bind_host", "127.0.0.1"))
            port = int(cfg.get("bind_port", 8767))
            token = str(cfg.get("bearer_token", "")).strip()
            try:
                hdrs = {"Content-Type": "application/json"}
                if token:
                    hdrs["Authorization"] = f"Bearer {token}"
                payload = json.dumps({"client_ids": client_ids}).encode("utf-8")
                req = urllib.request.Request(
                    f"http://{host}:{port}/_internal/clients/remove",
                    data=payload,
                    headers=hdrs,
                    method="POST",
                )
                with _NO_PROXY_OPENER.open(req, timeout=2.0) as r:
                    res = json.loads(r.read().decode("utf-8"))
                    n = int(res.get("removed", 0))
                    self.root.after(0, lambda: self.lbl_sub.configure(text=f"已移除 [{display_name}] ({n} 条记录)"))
            except Exception as exc:
                self.root.after(0, lambda: self.lbl_sub.configure(text=f"移除失败: {exc}"))
            self._last_clients_sig = ""
            self._clients_etag = ""
            self._refresh_once()

        threading.Thread(target=worker, daemon=True).start()

    def _clear_offline_clients(self) -> None:
        def worker() -> None:
            cfg = _read_cfg()
            host = str(cfg.get("bind_host", "127.0.0.1"))
            port = int(cfg.get("bind_port", 8767))
            token = str(cfg.get("bearer_token", "")).strip()
            try:
                hdrs = {"Authorization": f"Bearer {token}"} if token else {}
                req = urllib.request.Request(
                    f"http://{host}:{port}/_internal/clients/clear",
                    data=b"",
                    headers=hdrs,
                    method="POST",
                )
                with _NO_PROXY_OPENER.open(req, timeout=1.5) as r:
                    res = json.loads(r.read().decode("utf-8"))
                    n = int(res.get("removed", 0))
                    self.root.after(0, lambda: self.lbl_sub.configure(text=f"已清理 {n} 条离线记录"))
            except Exception as exc:
                self.root.after(0, lambda: self.lbl_sub.configure(text=f"清理失败: {exc}"))
            self._last_clients_sig = ""
            self._clients_etag = ""
            self._refresh_once()

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _fmt_ago(sec: float) -> str:
        s = max(0, int(sec))
        if s < 5:
            return "刚刚"
        if s < 60:
            return f"{s}秒前"
        m, rem = divmod(s, 60)
        if m < 60:
            return f"{m}分{rem}秒前" if rem else f"{m}分钟前"
        h, m2 = divmod(m, 60)
        return f"{h}小时{m2}分前"

    def _copy_account_log(self, acc: dict[str, Any]) -> None:
        acc_name = str(acc.get("account_name", "未命名账号"))
        lines: list[str] = [f"=== {acc_name} ({acc.get('status', 'offline')}) ==="]
        for act in acc.get("recent_actions") or []:
            mark = "✓" if act.get("ok", True) else "✗"
            stag = f"[#{act['session_tag']}] " if act.get("session_tag") else ""
            svc_l = act.get("service_label") or "服务"
            act_zh = act.get("action_zh") or act.get("tool", "")
            summ = f" — {act['summary']}" if act.get("summary") else ""
            lines.append(f"{mark} {stag}[{svc_l}] {act_zh}{summ}")
        self._copy("\n".join(lines))
        self.lbl_sub.configure(text=f"已复制 [{acc_name}] 最近命令记录到剪贴板")

    def _switch_log(self, src: str) -> None:
        self._log_src = src
        self._log_sig = None  # Force refresh on tab switch
        for k, btn in self._log_btns.items():
            btn.configure(fg_color="#0284c7" if k == src else "#334155")
        self._refresh_logs()

    @staticmethod
    def _read_log_tail(path: Path, max_bytes: int = 65536, max_lines: int = 120) -> list[str]:
        """O(1) tail reader: seek near EOF so multi-MB logs never stall the UI."""
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            chunk = f.read(max_bytes)
        lines = chunk.decode("utf-8", errors="replace").splitlines()
        if size > max_bytes and len(lines) > 1:
            lines = lines[1:]  # Drop potentially split partial first line
        return lines[-max_lines:]

    @staticmethod
    def _format_cf_line(line: str) -> str:
        s = line.strip()
        if not s.startswith("{"):
            return line
        try:
            obj = json.loads(s)
            ts = str(obj.get("time", ""))[11:19] or "--:--:--"
            lvl = str(obj.get("level", "info")).upper()
            msg = str(obj.get("message", ""))
            err = str(obj.get("error", ""))
            return f"[{ts}] [{lvl}] {msg}" + (f" | {err}" if err else "")
        except Exception:
            return line

    def _refresh_logs(self) -> None:
        p_map = {
            "audit": AUDIT_LOG,
            "cloudflared": LOG_DIR / "cloudflared.log",
            "server": LOG_DIR / "server.log",
            "watchdog": LOG_DIR / "watchdog.log",
        }
        target = p_map.get(self._log_src, AUDIT_LOG)
        try:
            if not target.is_file():
                sig = (self._log_src, -1, 0)
                if sig == self._log_sig:
                    return
                self._log_sig = sig
                self.lbl_log_meta.configure(text="0 B")
                content = "(暂无日志)"
            else:
                st = target.stat()
                sig = (self._log_src, int(st.st_size), int(st.st_mtime_ns))
                if sig == self._log_sig:
                    return
                self._log_sig = sig
                if st.st_size == 0:
                    self.lbl_log_meta.configure(text="0 B")
                    content = "(暂无日志)"
                else:
                    kb = st.st_size / 1024.0
                    sz_txt = f"{kb / 1024.0:.2f} MB" if kb >= 1024.0 else f"{kb:.1f} KB"
                    self.lbl_log_meta.configure(text=f"{sz_txt} · 末尾 120 行")
                    lines = self._read_log_tail(target)
                    if self._log_src == "cloudflared":
                        lines = [self._format_cf_line(ln) for ln in lines]
                    # Cap extreme single-line lengths so Tk text layout stays crisp and responsive
                    lines = [(ln[:500] + " ...[truncated]") if len(ln) > 500 else ln for ln in lines]
                    content = "\n".join(lines) or "(暂无日志)"
        except OSError:
            return

        self.txt_logs.configure(state="normal")
        self.txt_logs.delete("1.0", "end")
        self.txt_logs.insert("1.0", content)
        if self.var_autoscroll.get():
            self.txt_logs.see("end")
        self.txt_logs.configure(state="disabled")
        self.txt_logs.update_idletasks()

    # ------------------------------------------------------------------
    # Polling & Tray Icon Management (Cached & Adaptive)
    # ------------------------------------------------------------------
    def _refresh_once(self) -> None:
        if not self._refresh_lock.acquire(blocking=False):
            self._refresh_pending = True
            return
        try:
            while True:
                self._refresh_pending = False
                self._refresh_once_impl()
                if not self._refresh_pending:
                    break
        finally:
            self._refresh_lock.release()

    def _refresh_once_impl(self) -> None:
        cfg = _read_cfg()
        st = _probe_runtime(
            cfg,
            self._autostart_cached,
            etag=self._clients_etag,
            cached_snap=self._cached_clients_snap,
        )
        self._clients_etag = str(st.get("etag", "") or "")
        if not st.get("not_modified") and isinstance(st.get("clients_snap"), dict):
            self._cached_clients_snap = st["clients_snap"]
        self._last_state = st
        if st.get("mcp_ok"):
            try:
                gw = delegate_cli.GatewayClient(cfg)
                ok_d, d_res = gw.list_tasks()
                if ok_d and isinstance(d_res, dict):
                    self._delegate_snap = d_res
                ok_l, l_res = gw.loop_list(limit=20)
                if ok_l and isinstance(l_res, dict):
                    self._loops_snap = l_res
            except Exception as exc:
                _log_warn("refresh_delegate_snap", exc)
        # Probe account CDP reachability on background thread (throttled when accounts tab is hidden)
        now_m = time.monotonic()
        need_probe = (self._current_tab == "账号与接入") or (not self._delegate_probe) or ((now_m - self._last_cdp_probe_mono) >= 10.0)
        if need_probe:
            self._last_cdp_probe_mono = now_m
            tunnel_ok = bool(st.get("cf_ok")) and bool(str(cfg.get("public_url", "")).strip())
            pub_url = str(cfg.get("public_url", "") or "")
            self._delegate_probe = [
                cdp_driver.probe_account_readiness(a, tunnel_online=tunnel_ok, public_url=pub_url)
                for a in delegate_cli.get_accounts(cfg)
            ]
            self._delegate_hosts = delegate_cli.scan_connected_hosts(cfg)
        # Evaluate tunnel watchdog (process exit + v0.4.4 zombie/Fake-IP/530 self-heal)
        cf_token = str(cfg.get("cloudflare_tunnel_token", "")).strip()
        tw_enabled = bool(cfg.get("tunnel_watchdog_enabled", True))
        pub_url_cfg = str(cfg.get("public_url", "") or "").strip()
        tw_decision = self._tunnel_watchdog.evaluate(
            mcp_ok=bool(st["mcp_ok"]),
            cf_ok=bool(st["cf_ok"]),
            cf_token_configured=len(cf_token) > 10,
            public_url=pub_url_cfg,
            log_path=LOG_DIR / "cloudflared.log",
            enabled=tw_enabled,
            user_stopped=bool(self._user_stopped),
            healing=bool(self._cf_healing),
        )
        st["cf_degraded"] = bool(tw_decision.degraded or self._cf_healing)
        st["cf_degraded_label"] = tw_decision.degraded_label or ("假死自愈中..." if self._cf_healing else "")

        probes_now = list(self._delegate_probe)
        hosts_now = list(self._delegate_hosts)
        d_snap_copy = dict(self._delegate_snap)
        self.root.after(
            0,
            lambda s=st, c=cfg, ds=d_snap_copy, pr=probes_now, hs=hosts_now: (
                self._apply_status_to_ui(s),
                self._render_unified_views(c, s, ds, pr, hs),
            ),
        )

        # Rate-limited self-heal: handle both unexpected exit ("start_tunnel") and zombie/530 ("restart_tunnel")
        if tw_decision.action in ("start_tunnel", "restart_tunnel") and not self._cf_healing:
            self._cf_healing = True
            self._last_cf_heal_ts = time.monotonic()
            heal_action = tw_decision.action
            heal_reason = tw_decision.reason
            heal_summary = tw_decision.summary_cn

            def _heal_tunnel() -> None:
                healed_ok = False
                try:
                    _append_tunnel_heal_log(f"action={heal_action} reason={heal_reason} — {heal_summary}")
                    if heal_summary:
                        self.root.after(0, lambda msg=heal_summary: self._set_subtitle_flash(msg, color="#fbbf24", auto_restore_sec=0))
                    if heal_action == "restart_tunnel":
                        killed = _kill_cloudflared_processes()
                        _append_tunnel_heal_log(f"terminated stale cloudflared pids={killed}")
                        time.sleep(1.0)
                    rc, _ = _run_ps("start-all.ps1", timeout=120)
                    _invalidate_cloudflared_cache()
                    healed_ok = rc == 0
                finally:
                    self._cf_healing = False
                    if healed_ok:
                        self.root.after(
                            0,
                            lambda: self._set_subtitle_flash("隧道已自动重连恢复（本地 8767 服务未中断）", color="#22c55e", auto_restore_sec=6.0),
                        )
                    else:
                        self.root.after(
                            0,
                            lambda: self._set_subtitle_flash("隧道自动重连未成功，稍后将按退避策略重试", color="#fbbf24", auto_restore_sec=8.0),
                        )
                    self.root.after(200, lambda: threading.Thread(target=self._refresh_once, daemon=True).start())

            threading.Thread(target=_heal_tunnel, daemon=True).start()

        snap_obj = st.get("clients_snap") or {}
        c_sum = snap_obj.get("remote_summary") or snap_obj.get("summary") or {}
        n_exec = int(c_sum.get("executing", 0))
        n_live = n_exec + int(c_sum.get("active", 0))
        is_paused = bool(st.get("writes_paused", False))
        cf_degraded = bool(st.get("cf_degraded", False))
        cf_deg_lbl = str(st.get("cf_degraded_label", "") or "")
        tray_sig = (
            bool(st["mcp_ok"]),
            bool(st["cf_ok"]) and not cf_degraded,
            str(st["profile"]),
            str(st.get("ui_mode", "off")),
            n_live,
            n_exec,
            is_paused,
            cf_deg_lbl,
        )
        if self._tray is not None and self._tray_ready and tray_sig != self._last_tray_sig:
            self._last_tray_sig = tray_sig
            self._tray.icon = _make_tray_icon(
                bool(st["mcp_ok"]),
                bool(st["cf_ok"]) and not cf_degraded,
                str(st["profile"]),
                str(st.get("ui_mode", "off")),
                is_paused,
            )
            c_txt = f" | 账号:{n_live}在线({n_exec}执行中)" if n_exec > 0 else f" | 账号:{n_live}在线"
            p_txt = " [已冻结写入]" if is_paused else ""
            if cf_degraded:
                cf_tip = cf_deg_lbl or "异常"
            else:
                cf_tip = "ON" if st["cf_ok"] else "OFF"
            self._tray.title = (
                f"WinControl MCP [{PROFILES[st['profile']]} | Remote:{st.get('ui_mode', 'off').upper()}]{p_txt} | "
                f"MCP:{'ON' if st['mcp_ok'] else 'OFF'} | 隧道:{cf_tip}{c_txt}"
            )
            self._tray.update_menu()

    def _cfg_if_changed(self, cache_key: str, widget: Any, **kwargs: Any) -> None:
        if self._ui_cache.get(cache_key) == kwargs:
            return
        self._ui_cache[cache_key] = dict(kwargs)
        widget.configure(**kwargs)

    def _on_btn_lease_click(self) -> None:
        rem_l3 = max(0, int(round(self._lease_deadline_mono - time.monotonic()))) if self._lease_deadline_mono > 0 else 0
        self._grant_lease(0 if rem_l3 > 0 else 15)

    def _on_btn_ui_lease_click(self) -> None:
        rem_ui = max(0, int(round(self._ui_lease_deadline_mono - time.monotonic()))) if self._ui_lease_deadline_mono > 0 else 0
        self._grant_ui_lease(0 if rem_ui > 0 else 15)

    def _render_lease_widgets(self) -> None:
        now_mono = time.monotonic()
        rem_l3 = max(0, int(round(self._lease_deadline_mono - now_mono))) if self._lease_deadline_mono > 0 else 0
        if rem_l3 > 0:
            m, s = divmod(rem_l3, 60)
            self._cfg_if_changed(
                "btn_lease",
                self.btn_lease,
                text=f"结束租约({m}:{s:02d})",
                fg_color="#b45309",
            )
        else:
            self._cfg_if_changed(
                "btn_lease",
                self.btn_lease,
                text="L3 临时 15分",
                fg_color="#0f766e",
            )

        rem_ui = max(0, int(round(self._ui_lease_deadline_mono - now_mono))) if self._ui_lease_deadline_mono > 0 else 0
        prof = str((self._last_state or {}).get("profile", "L1"))
        ui_mode = str((self._last_state or {}).get("ui_mode", "off"))
        del_tag = "ON" if bool(self.var_delegate_enabled.get()) else "OFF"
        if rem_ui > 0:
            um, us = divmod(rem_ui, 60)
            self._cfg_if_changed(
                "btn_ui_lease",
                self.btn_ui_lease,
                text=f"急停遥控({um}:{us:02d})",
                fg_color="#b91c1c",
                hover_color="#991b1b",
            )
            self._cfg_if_changed("lbl_badge", self.lbl_badge, text=f"{prof} | 遥控 {um}:{us:02d} | 委派: {del_tag}", text_color="#c084fc")
        else:
            self._cfg_if_changed(
                "btn_ui_lease",
                self.btn_ui_lease,
                text="遥控 15分",
                fg_color="#7e22ce",
                hover_color="#6b21a8",
            )
            self._cfg_if_changed(
                "lbl_badge",
                self.lbl_badge,
                text=f"{prof} | Remote: {ui_mode.upper()} | 委派: {del_tag}",
                text_color="#38bdf8" if ui_mode == "off" else "#fbbf24",
            )

    def _cancel_local_tick(self) -> None:
        if self._tick_after_id is not None:
            try:
                self.root.after_cancel(self._tick_after_id)
            except Exception:
                pass
            self._tick_after_id = None

    def _ensure_local_tick(self) -> None:
        if not self._window_visible:
            self._cancel_local_tick()
            return
        if self._tick_after_id is None:
            self._tick_after_id = self.root.after(1000, self._tick_local_timers)

    def _tick_local_timers(self) -> None:
        self._tick_after_id = None
        if not self._window_visible or self._stop_event.is_set():
            return
        now_mono = time.monotonic()
        expired = False
        if self._lease_deadline_mono > 0 and now_mono >= self._lease_deadline_mono:
            self._lease_deadline_mono = 0.0
            expired = True
        if self._ui_lease_deadline_mono > 0 and now_mono >= self._ui_lease_deadline_mono:
            self._ui_lease_deadline_mono = 0.0
            expired = True

        self._render_lease_widgets()

        if expired:
            threading.Thread(target=self._refresh_once, daemon=True).start()
        self._tick_after_id = self.root.after(1000, self._tick_local_timers)

    def _apply_status_to_ui(self, st: dict[str, Any]) -> None:
        mcp_txt = "MCP (8767): ● 在线" if st["mcp_ok"] else "MCP (8767): ● 离线"
        self._cfg_if_changed("lbl_mcp", self.lbl_mcp, text=mcp_txt, text_color="#22c55e" if st["mcp_ok"] else "#ef4444")

        if st.get("cf_degraded"):
            deg_lbl = str(st.get("cf_degraded_label") or "异常自愈中")
            cf_txt = f"隧道: ● {deg_lbl}"
            cf_col_hex = "#f59e0b"
        elif st["cf_ok"]:
            cf_txt = f"隧道: ● 已连接 (PID {','.join(map(str, st['cf_pids']))})"
            cf_col_hex = "#22c55e"
        else:
            cf_txt = "隧道: ● 未连接"
            cf_col_hex = "#f59e0b"
        self._cfg_if_changed("lbl_cf", self.lbl_cf, text=cf_txt, text_color=cf_col_hex)
        if not self._cf_healing:
            need_attn = bool(st.get("cf_degraded")) or (not bool(st["cf_ok"]))
            self._cfg_if_changed(
                "btn_reconnect_tunnel",
                self.btn_reconnect_tunnel,
                text="重连隧道",
                state="normal",
                fg_color="#b45309" if need_attn else "#1e293b",
                hover_color="#d97706" if need_attn else "#0284c7",
                text_color="#ffffff" if need_attn else "#cbd5e1",
            )

        self._cfg_if_changed("btn_auto", self.btn_auto, text="开机自启: 已开启" if st["autostart"] else "开机自启: 未开启")

        is_paused = bool(st.get("writes_paused", False))
        if is_paused:
            self._cfg_if_changed("btn_pause_writes", self.btn_pause_writes, text="已冻结写入", fg_color="#b91c1c", hover_color="#991b1b", text_color="#ffffff")
        else:
            self._cfg_if_changed("btn_pause_writes", self.btn_pause_writes, text="暂停写入", fg_color="#334155", hover_color="#b45309", text_color="#e2e8f0")

        cp_cnt = int(st.get("checkpoint_count", 0) or 0)
        self._cfg_if_changed("btn_checkpoints", self.btn_checkpoints, text=f"文件撤回 / 快照 ({cp_cnt})" if cp_cnt > 0 else "文件撤回 / 快照")

        cur_cfg = st.get("cfg") or _read_cfg()
        prof = st["profile"]
        ui_mode = st.get("ui_mode", "off")
        target_prof = PROFILES[prof]
        if self.seg_prof.get() != target_prof:
            self.seg_prof.set(target_prof)
        self._cfg_if_changed("lbl_prof_hint", self.lbl_prof_hint, text=PROFILE_HINTS.get(prof, ""))

        target_ui = UI_MODES.get(ui_mode, UI_MODES["off"])
        if self.seg_ui.get() != target_ui:
            self.seg_ui.set(target_ui)

        now_mono = time.monotonic()
        lease_rem = _lease_remaining_sec(cur_cfg)
        self._lease_deadline_mono = (now_mono + lease_rem) if lease_rem > 0 else 0.0
        ui_rem = _ui_lease_remaining_sec(cur_cfg)
        self._ui_lease_deadline_mono = (now_mono + ui_rem) if ui_rem > 0 else 0.0
        self._render_lease_widgets()

        if self.root.state() != "withdrawn":
            cur_tab = self.tabs.get()
            if cur_tab == "实时日志":
                self._refresh_logs()
            self._ensure_local_tick()

    def _recreate_tray(self) -> None:
        """Rebuild tray icon after explorer.exe restart or sleep/wake resume."""
        with self._tray_lock:
            old = self._tray
            self._tray = None
            self._tray_ready = False
        if old is not None:
            try:
                old.stop()
            except Exception:
                pass
        self._last_tray_sig = None
        self._start_tray()
        self._refresh_once()

    def _poll_loop(self) -> None:
        wake_flag = LOG_DIR / "show_window.flag"
        last_wall = time.time()
        last_probe = 0.0
        last_exp_check = 0.0
        self._explorer_pids = {p.pid for p in psutil.process_iter(["name"]) if (p.info.get("name") or "").lower() == "explorer.exe"}

        while not self._stop_event.is_set():
            try:
                now = time.time()
                if now - last_wall > 15.0:
                    self._recreate_tray()
                last_wall = now

                self._check_approvals()
                if wake_flag.is_file():
                    wake_flag.unlink(missing_ok=True)
                    self.show_window()

                is_hidden = not self._window_visible
                if is_hidden:
                    probe_interval = 12.0
                elif self._current_tab == "总览与控制":
                    probe_interval = 2.5
                else:
                    probe_interval = 5.0
                if now - last_probe >= probe_interval:
                    last_probe = now
                    self._refresh_once()

                if now - last_exp_check >= 15.0:
                    last_exp_check = now
                    all_exp_alive = bool(self._explorer_pids)
                    for epid in self._explorer_pids:
                        try:
                            ep = psutil.Process(epid)
                            if not ep.is_running() or ep.name().lower() != "explorer.exe":
                                all_exp_alive = False
                                break
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            all_exp_alive = False
                            break
                    if not all_exp_alive:
                        cur_exp = {p.pid for p in psutil.process_iter(["name"]) if (p.info.get("name") or "").lower() == "explorer.exe"}
                        if cur_exp and self._explorer_pids and cur_exp != self._explorer_pids:
                            self._explorer_pids = cur_exp
                            self._recreate_tray()
                        elif cur_exp:
                            self._explorer_pids = cur_exp
            except Exception:
                pass
            self._stop_event.wait(0.5)

    def show_window(self) -> None:
        self.root.after(0, self._do_show)

    def _do_show(self) -> None:
        self._window_visible = True
        self._load_cfg_to_ui()
        self._log_sig = None
        self._clients_etag = ""
        if self.tabs.get() == "实时日志":
            self._refresh_logs()
        self._refresh_once()
        self._ensure_local_tick()
        self.root.deiconify()
        _apply_win32_window_icon(self.root)
        self.root.after(260, lambda: _apply_win32_window_icon(self.root))
        self.root.lift()
        self.root.focus_force()

    def hide_window(self) -> None:
        self._window_visible = False
        self._cancel_local_tick()
        self.root.withdraw()

    def quit_app(self) -> None:
        self._stop_event.set()
        self._cancel_local_tick()
        if self._tray is not None:
            self._tray.stop()
        self.root.after(0, self.root.destroy)

    def _start_tray(self) -> None:
        def is_prof(code: str):
            return lambda _: _get_profile(_read_cfg()) == code

        def is_ui(mode: str):
            return lambda _: _get_ui_mode(_read_cfg()) == mode

        def is_paused(_item: Any) -> bool:
            return bool(self._last_state.get("writes_paused", _read_cfg().get("writes_paused", False)))

        menu = pystray.Menu(
            pystray.MenuItem("打开控制面板", lambda icon, item: self.show_window(), default=True),
            pystray.MenuItem("打开操作手册", lambda icon, item: self.root.after(0, self._open_wiki)),
            pystray.MenuItem("紧急暂停写入 (冻结全部修改)", lambda icon, item: self._toggle_writes_paused(), checked=is_paused),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "桌面遥控 (Remote)",
                pystray.Menu(
                    pystray.MenuItem("关闭 (Off) - 急停", lambda i, it: self._grant_ui_lease(0), checked=is_ui("off"), radio=True),
                    pystray.MenuItem("只读观察 (Observe)", lambda i, it: self._set_ui_mode("observe"), checked=is_ui("observe"), radio=True),
                    pystray.MenuItem("开启遥控 15 分钟", lambda i, it: self._grant_ui_lease(15), checked=is_ui("control"), radio=True),
                    pystray.MenuItem("开启遥控 30 分钟", lambda i, it: self._grant_ui_lease(30)),
                ),
            ),
            pystray.MenuItem(
                "权限档位 (热生效)",
                pystray.Menu(
                    pystray.MenuItem(PROFILES["L0"], lambda i, it: self._set_profile("L0"), checked=is_prof("L0"), radio=True),
                    pystray.MenuItem(PROFILES["L1"], lambda i, it: self._set_profile("L1"), checked=is_prof("L1"), radio=True),
                    pystray.MenuItem(PROFILES["L2"], lambda i, it: self._set_profile("L2"), checked=is_prof("L2"), radio=True),
                    pystray.MenuItem(PROFILES["L3"], lambda i, it: self._set_profile("L3"), checked=is_prof("L3"), radio=True),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("L3 临时提权 15 分钟", lambda i, it: self._grant_lease(15)),
                    pystray.MenuItem("L3 临时提权 30 分钟", lambda i, it: self._grant_lease(30)),
                    pystray.MenuItem("立即结束 L3 租约", lambda i, it: self._grant_lease(0)),
                ),
            ),
            pystray.MenuItem("启动全部", lambda icon, item: self._bg_action("start")),
            pystray.MenuItem("重启服务", lambda icon, item: self._bg_action("restart")),
            pystray.MenuItem("停止服务", lambda icon, item: self._bg_action("stop")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("复制 Gemini Endpoint URL", lambda icon, item: self.root.after(0, lambda: self._copy(self.ent_endpoint.get()))),
            pystray.MenuItem("复制 Bearer Token", lambda icon, item: self.root.after(0, lambda: self._copy(self.ent_bearer.get()))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出托盘", lambda icon, item: self.quit_app()),
        )
        cfg = _read_cfg()
        sig = (False, False, _get_profile(cfg), _get_ui_mode(cfg), bool(cfg.get("writes_paused", False)))
        self._last_tray_sig = None
        self._tray_ready = False
        self._tray = pystray.Icon("WinControl_MCP", _make_tray_icon(*sig), "WinControl MCP", menu)

        def _on_tray_setup(icon: Any) -> None:
            icon.visible = True
            self._tray_ready = True
            self._last_tray_sig = None
            threading.Thread(target=self._refresh_once, daemon=True).start()

        threading.Thread(target=lambda: self._tray.run(setup=_on_tray_setup), daemon=True).start()

    def run(self) -> None:
        self.root.mainloop()


class _RotatingTextStream:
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


if __name__ == "__main__":
    if sys.stdout is None or sys.stderr is None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _tlog = _RotatingTextStream(LOG_DIR / "tray.log", max_bytes=2 * 1024 * 1024)
        if sys.stdout is None:
            sys.stdout = _tlog
        if sys.stderr is None:
            sys.stderr = _tlog

    if not _acquire_singleton():
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        (LOG_DIR / "show_window.flag").write_text("1", encoding="utf-8")
        sys.exit(0)

    minimized = "--minimized" in sys.argv
    WinControlDesktopApp(start_minimized=minimized).run()
