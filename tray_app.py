"""WinControl_MCP Native Desktop GUI (CustomTkinter) + System Tray (pystray)."""

from __future__ import annotations

import ctypes
import json
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
import winsound
from pathlib import Path
from typing import Any

import customtkinter as ctk
import psutil
import pystray
from PIL import Image, ImageDraw

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_DIR = BASE_DIR / ".logs"
APPROVAL_DIR = LOG_DIR / "approvals"
AUDIT_LOG = BASE_DIR / "audit.log"
CREATE_NO_WINDOW = 0x08000000
TASK_NAME = "WinControl_MCP_Autostart"
DEFAULT_L2 = ["py", "python", "git", "ffmpeg", "ffprobe", "rg", "adb"]

PROFILES = {
    "L0": "L0 纯只读",
    "L1": "L1 沙箱编辑",
    "L2": "L2 白名单命令",
    "L3": "L3 完整运维",
}

UI_MODES = {
    "off": "关闭 (Off)",
    "observe": "只读观察 (Observe)",
    "control": "遥控中 (Control)",
}

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _acquire_singleton() -> bool:
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, "WinControlMCP_Tray_Singleton_Mutex")
    err = ctypes.windll.kernel32.GetLastError()
    return bool(handle) and err != 183  # ERROR_ALREADY_EXISTS = 183


def _read_cfg() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        return {}
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _write_cfg(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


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


def _probe_runtime(cfg: dict[str, Any]) -> dict[str, Any]:
    host = str(cfg.get("bind_host", "127.0.0.1"))
    port = int(cfg.get("bind_port", 8767))
    mcp_ok = False
    try:
        with _NO_PROXY_OPENER.open(f"http://{host}:{port}/health", timeout=1.2) as r:
            mcp_ok = json.loads(r.read().decode("utf-8")).get("status") == "ok"
    except Exception:
        pass

    mcp_pids: list[int] = []
    cf_pids: list[int] = []
    base_low = str(BASE_DIR).lower()
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (p.info["name"] or "").lower()
            cmd = " ".join(p.info["cmdline"] or []).lower()
            if "python" in name and "wincontrol_mcp" in cmd and "server.py" in cmd and "admin_server.py" not in cmd:
                mcp_pids.append(p.info["pid"])
            elif name == "cloudflared.exe" and (base_low in cmd or "wincontrol_mcp" in cmd):
                cf_pids.append(p.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    auto_res = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )
    return {
        "mcp_ok": mcp_ok,
        "mcp_pids": mcp_pids,
        "cf_ok": len(cf_pids) > 0,
        "cf_pids": cf_pids,
        "autostart": auto_res.returncode == 0,
        "profile": _get_profile(cfg),
        "ui_mode": _get_ui_mode(cfg),
    }


def _make_tray_icon(mcp_ok: bool, cf_ok: bool, profile: str, ui_mode: str = "off") -> Image.Image:
    if not mcp_ok:
        fill = "#ef4444"  # Red: offline
    elif not cf_ok:
        fill = "#f59e0b"  # Amber: local only
    elif ui_mode == "control":
        fill = "#a855f7"  # Purple: active UI Remote control lease
    elif profile in ("L0", "L1"):
        fill = "#38bdf8"  # Sky Blue: safe read-only / sandbox edit
    else:
        fill = "#22c55e"  # Green: L2/L3 active + tunnel online

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill="#0f172a", outline=fill, width=6)
    draw.ellipse((20, 20, 44, 44), fill=fill)
    return img


def _run_ps(script_name: str) -> tuple[int, str]:
    script = BASE_DIR / script_name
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
    return res.returncode, (res.stdout + "\n" + res.stderr).strip()


class WinControlDesktopApp:
    def __init__(self, start_minimized: bool = False) -> None:
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.root = ctk.CTk()
        self.root.title("WinControl MCP 原生控制台")
        self.root.geometry("920x740")
        self.root.minsize(780, 620)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)

        self._tray: pystray.Icon | None = None
        self._stop_event = threading.Event()
        self._last_state: dict[str, Any] = {}
        self._show_bearer = False
        self._show_cf = False
        self._log_src = "audit"
        self._active_approvals: set[str] = set()
        self._explorer_pids: set[int] = set()
        self._tray_lock = threading.Lock()

        self._build_ui()
        self._load_cfg_to_ui()
        if start_minimized:
            self.root.withdraw()

        self._start_tray()
        threading.Thread(target=self._poll_loop, daemon=True).start()

    # ------------------------------------------------------------------
    # UI Layout
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(3, weight=1)

        # Header
        hdr = ctk.CTkFrame(self.root, corner_radius=10)
        hdr.grid(row=0, column=0, padx=14, pady=(12, 6), sticky="ew")
        hdr.grid_columnconfigure(0, weight=1)

        title_box = ctk.CTkFrame(hdr, fg_color="transparent")
        title_box.grid(row=0, column=0, padx=12, pady=10, sticky="w")
        ctk.CTkLabel(title_box, text="WinControl MCP 原生控制台", font=ctk.CTkFont(size=18, weight="bold")).pack(anchor="w")
        self.lbl_sub = ctk.CTkLabel(title_box, text="无浏览器原生桌面引擎 · 仅本机操控 + 系统托盘常驻", text_color="#94a3b8", font=ctk.CTkFont(size=12))
        self.lbl_sub.pack(anchor="w")

        btn_box = ctk.CTkFrame(hdr, fg_color="transparent")
        btn_box.grid(row=0, column=1, padx=12, pady=10, sticky="e")
        ctk.CTkButton(btn_box, text="启动全部", width=84, command=lambda: self._bg_action("start")).pack(side="left", padx=4)
        ctk.CTkButton(btn_box, text="重启生效", width=84, fg_color="#334155", command=lambda: self._bg_action("restart")).pack(side="left", padx=4)
        ctk.CTkButton(btn_box, text="停止全部", width=84, fg_color="#991b1b", hover_color="#b91c1c", command=lambda: self._bg_action("stop")).pack(side="left", padx=4)

        # Status & Profile Bar
        bar = ctk.CTkFrame(self.root, corner_radius=10)
        bar.grid(row=1, column=0, padx=14, pady=6, sticky="ew")
        bar.grid_columnconfigure((0, 1, 2), weight=1)

        self.lbl_mcp = ctk.CTkLabel(bar, text="MCP (8767): 检测中...", font=ctk.CTkFont(size=13, weight="bold"))
        self.lbl_mcp.grid(row=0, column=0, padx=12, pady=(10, 4), sticky="w")

        self.lbl_cf = ctk.CTkLabel(bar, text="隧道 (cloudflared): 检测中...", font=ctk.CTkFont(size=13, weight="bold"))
        self.lbl_cf.grid(row=0, column=1, padx=12, pady=(10, 4), sticky="w")

        auto_frm = ctk.CTkFrame(bar, fg_color="transparent")
        auto_frm.grid(row=0, column=2, padx=12, pady=(8, 4), sticky="e")
        self.btn_auto = ctk.CTkButton(auto_frm, text="开机自启: ...", width=130, fg_color="#334155", command=self._toggle_autostart)
        self.btn_auto.pack()

        prof_row = ctk.CTkFrame(bar, fg_color="transparent")
        prof_row.grid(row=1, column=0, columnspan=3, padx=12, pady=(4, 10), sticky="ew")
        ctk.CTkLabel(prof_row, text="权限档位 (热生效):", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=(0, 8))
        self.seg_prof = ctk.CTkSegmentedButton(
            prof_row,
            values=list(PROFILES.values()),
            command=self._on_profile_selected,
        )
        self.seg_prof.pack(side="left", fill="x", expand=True)
        self.btn_lease = ctk.CTkButton(prof_row, text="L3临时15分", width=96, fg_color="#0f766e", hover_color="#115e59", command=lambda: self._grant_lease(15))
        self.btn_lease.pack(side="left", padx=(8, 0))

        ui_row = ctk.CTkFrame(bar, fg_color="transparent")
        ui_row.grid(row=2, column=0, columnspan=3, padx=12, pady=(0, 10), sticky="ew")
        ctk.CTkLabel(ui_row, text="桌面遥控 (Remote):", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=(0, 8))
        self.seg_ui = ctk.CTkSegmentedButton(
            ui_row,
            values=list(UI_MODES.values()),
            command=self._on_ui_mode_selected,
        )
        self.seg_ui.pack(side="left", fill="x", expand=True)
        self.btn_ui_lease = ctk.CTkButton(ui_row, text="遥控15分", width=96, fg_color="#7e22ce", hover_color="#6b21a8", command=lambda: self._grant_ui_lease(15))
        self.btn_ui_lease.pack(side="left", padx=(8, 0))

        # Config Form
        form = ctk.CTkFrame(self.root, corner_radius=10)
        form.grid(row=2, column=0, padx=14, pady=6, sticky="ew")
        form.grid_columnconfigure(1, weight=1)

        # Endpoint URL
        ctk.CTkLabel(form, text="Gemini MCP URL").grid(row=0, column=0, padx=12, pady=6, sticky="w")
        self.ent_endpoint = ctk.CTkEntry(form)
        self.ent_endpoint.grid(row=0, column=1, padx=6, pady=6, sticky="ew")
        ctk.CTkButton(form, text="复制 URL", width=96, command=lambda: self._copy(self.ent_endpoint.get())).grid(row=0, column=2, padx=(4, 12), pady=6)

        # Bearer Token
        ctk.CTkLabel(form, text="Bearer Token").grid(row=1, column=0, padx=12, pady=6, sticky="w")
        self.ent_bearer = ctk.CTkEntry(form, show="*")
        self.ent_bearer.grid(row=1, column=1, padx=6, pady=6, sticky="ew")
        b_btns = ctk.CTkFrame(form, fg_color="transparent")
        b_btns.grid(row=1, column=2, padx=(4, 12), pady=6)
        ctk.CTkButton(b_btns, text="显隐", width=48, fg_color="#334155", command=self._toggle_bearer).pack(side="left", padx=2)
        ctk.CTkButton(b_btns, text="复制", width=48, command=lambda: self._copy(self.ent_bearer.get())).pack(side="left", padx=2)
        ctk.CTkButton(b_btns, text="轮换", width=48, fg_color="#475569", command=self._regen_bearer).pack(side="left", padx=2)

        # Public URL
        ctk.CTkLabel(form, text="公网域名根地址").grid(row=2, column=0, padx=12, pady=6, sticky="w")
        self.ent_pub = ctk.CTkEntry(form, placeholder_text="https://your-host.example.com")
        self.ent_pub.grid(row=2, column=1, columnspan=2, padx=(6, 12), pady=6, sticky="ew")

        # CF Token
        ctk.CTkLabel(form, text="CF Tunnel Token").grid(row=3, column=0, padx=12, pady=6, sticky="w")
        self.ent_cf = ctk.CTkEntry(form, show="*")
        self.ent_cf.grid(row=3, column=1, padx=6, pady=6, sticky="ew")
        ctk.CTkButton(form, text="显示/隐藏", width=96, fg_color="#334155", command=self._toggle_cf).grid(row=3, column=2, padx=(4, 12), pady=6)

        # Allowed roots & L2 allowlist
        ctk.CTkLabel(form, text="白名单目录 (换行)").grid(row=4, column=0, padx=12, pady=6, sticky="nw")
        self.txt_roots = ctk.CTkTextbox(form, height=58)
        self.txt_roots.grid(row=4, column=1, padx=6, pady=6, sticky="ew")

        right_meta = ctk.CTkFrame(form, fg_color="transparent")
        right_meta.grid(row=4, column=2, padx=(4, 12), pady=6, sticky="nsew")
        ctk.CTkLabel(right_meta, text="超时(秒):").pack(side="left")
        self.ent_timeout = ctk.CTkEntry(right_meta, width=52)
        self.ent_timeout.pack(side="left", padx=4)

        ctk.CTkLabel(form, text="L2 允许命令 (逗号)").grid(row=5, column=0, padx=12, pady=6, sticky="w")
        self.ent_l2 = ctk.CTkEntry(form)
        self.ent_l2.grid(row=5, column=1, padx=6, pady=6, sticky="ew")

        save_box = ctk.CTkFrame(form, fg_color="transparent")
        save_box.grid(row=5, column=2, padx=(4, 12), pady=6, sticky="e")
        ctk.CTkButton(save_box, text="保存", width=64, command=lambda: self._save_cfg(False)).pack(side="left", padx=2)
        ctk.CTkButton(save_box, text="保存并重启", width=92, command=lambda: self._save_cfg(True)).pack(side="left", padx=2)

        # Logs Panel
        log_card = ctk.CTkFrame(self.root, corner_radius=10)
        log_card.grid(row=3, column=0, padx=14, pady=(6, 12), sticky="nsew")
        log_card.grid_columnconfigure(0, weight=1)
        log_card.grid_rowconfigure(1, weight=1)

        log_hdr = ctk.CTkFrame(log_card, fg_color="transparent")
        log_hdr.grid(row=0, column=0, padx=12, pady=(8, 4), sticky="ew")
        ctk.CTkLabel(log_hdr, text="实时审计与运行日志", font=ctk.CTkFont(size=14, weight="bold")).pack(side="left")
        ctk.CTkButton(log_hdr, text="服务日志", width=76, fg_color="#334155", command=lambda: self._switch_log("server")).pack(side="right", padx=3)
        ctk.CTkButton(log_hdr, text="隧道日志", width=76, fg_color="#334155", command=lambda: self._switch_log("cloudflared")).pack(side="right", padx=3)
        ctk.CTkButton(log_hdr, text="审计日志", width=76, fg_color="#0284c7", command=lambda: self._switch_log("audit")).pack(side="right", padx=3)

        self.txt_logs = ctk.CTkTextbox(log_card, font=ctk.CTkFont(family="Consolas", size=12))
        self.txt_logs.grid(row=1, column=0, padx=12, pady=(0, 10), sticky="nsew")

    # ------------------------------------------------------------------
    # Data & Config Actions
    # ------------------------------------------------------------------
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

        self.txt_roots.delete("1.0", "end")
        self.txt_roots.insert("1.0", "\n".join(cfg.get("allowed_roots", [])))

        self.ent_timeout.delete(0, "end")
        self.ent_timeout.insert(0, str(cfg.get("max_sync_timeout_sec", 45)))

        self.ent_l2.delete(0, "end")
        self.ent_l2.insert(0, ", ".join(cfg.get("l2_allowlist", DEFAULT_L2)))

        prof = _get_profile(cfg)
        self.seg_prof.set(PROFILES[prof])

    def _save_cfg(self, restart: bool = False) -> None:
        cfg = _read_cfg()
        roots = [ln.strip() for ln in self.txt_roots.get("1.0", "end").splitlines() if ln.strip()]
        if roots:
            cfg["allowed_roots"] = roots
            cfg["default_root"] = roots[0]
        cfg["public_url"] = self.ent_pub.get().strip()
        cfg["cloudflare_tunnel_token"] = self.ent_cf.get().strip()
        try:
            cfg["max_sync_timeout_sec"] = max(5, min(int(self.ent_timeout.get().strip() or "45"), 60))
        except ValueError:
            pass
        l2 = [x.strip().lower() for x in self.ent_l2.get().split(",") if x.strip()]
        if l2:
            cfg["l2_allowlist"] = l2
        _write_cfg(cfg)
        self._load_cfg_to_ui()
        self.lbl_sub.configure(text="配置已保存至 config.json" + ("，正在重启服务..." if restart else ""))
        if restart:
            self._bg_action("restart")

    def _on_profile_selected(self, label: str) -> None:
        code = next((k for k, v in PROFILES.items() if v == label), "L0")
        self._set_profile(code)

    def _set_profile(self, code: str) -> None:
        cfg = _read_cfg()
        cfg["security_profile"] = code
        cfg["read_only_mode"] = code == "L0"
        if code != "L3":
            cfg["l3_lease_until"] = 0
        _write_cfg(cfg)
        self.root.after(0, lambda: self.seg_prof.set(PROFILES[code]))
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
        for f in sorted(APPROVAL_DIR.glob("apr_*.json")):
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
            # HWND_TOPMOST = -1, SWP_NOSIZE|SWP_NOMOVE|SWP_SHOWWINDOW = 0x0043
            ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0043)
            ctypes.windll.user32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def _show_approval_dialog(self, req_file: Path, data: dict[str, Any]) -> None:
        req_id = str(data.get("id", req_file.stem))
        tool = str(data.get("tool", "win_exec"))
        detail = str(data.get("detail", ""))
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

        dlg = ctk.CTkToplevel(self.root)
        dlg.withdraw()
        dlg.title("WinControl MCP 安全审批请求")

        ctk.CTkLabel(dlg, text=f"Gemini Web 请求执行提权操作: {tool}", font=ctk.CTkFont(size=15, weight="bold"), text_color="#fbbf24").pack(anchor="w", padx=16, pady=(14, 6))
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
                    req_file.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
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
        self.lbl_sub.configure(text="Bearer Token 已轮换，请点击“重启生效”并同步更新 Gemini Web。")

    def _toggle_bearer(self) -> None:
        self._show_bearer = not self._show_bearer
        self.ent_bearer.configure(show="" if self._show_bearer else "*")

    def _toggle_cf(self) -> None:
        self._show_cf = not self._show_cf
        self.ent_cf.configure(show="" if self._show_cf else "*")

    def _copy(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.lbl_sub.configure(text="已复制到剪贴板")

    def _toggle_autostart(self) -> None:
        act = "disable_autostart" if self._last_state.get("autostart") else "enable_autostart"
        self._bg_action(act)

    def _bg_action(self, action: str) -> None:
        def worker() -> None:
            self.root.after(0, lambda: self.lbl_sub.configure(text=f"正在执行: {action} ..."))
            if action == "start":
                rc, out = _run_ps("start-all.ps1")
            elif action == "stop":
                rc, out = _run_ps("stop-all.ps1")
            elif action == "restart":
                _run_ps("stop-all.ps1")
                rc, out = _run_ps("start-all.ps1")
            elif action == "enable_autostart":
                rc, out = _run_ps("install-autostart.ps1")
            elif action == "disable_autostart":
                res = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
                rc, out = res.returncode, (res.stdout + res.stderr).strip()
            else:
                rc, out = 1, "unknown action"
            msg = out.splitlines()[-1] if out else f"{action} rc={rc}"
            self.root.after(0, lambda: self.lbl_sub.configure(text=msg[:120]))
            self._refresh_once()

        threading.Thread(target=worker, daemon=True).start()

    def _switch_log(self, src: str) -> None:
        self._log_src = src
        self._refresh_logs()

    def _refresh_logs(self) -> None:
        p_map = {
            "audit": AUDIT_LOG,
            "cloudflared": LOG_DIR / "cloudflared.log",
            "server": LOG_DIR / "server.log",
        }
        target = p_map.get(self._log_src, AUDIT_LOG)
        if not target.is_file():
            content = "(暂无日志)"
        else:
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()[-100:]
            content = "\n".join(lines)
        self.txt_logs.delete("1.0", "end")
        self.txt_logs.insert("1.0", content)
        self.txt_logs.see("end")

    # ------------------------------------------------------------------
    # Polling & Tray Icon Management
    # ------------------------------------------------------------------
    def _refresh_once(self) -> None:
        cfg = _read_cfg()
        st = _probe_runtime(cfg)
        self._last_state = st
        self.root.after(0, lambda: self._apply_status_to_ui(st))
        if self._tray is not None:
            self._tray.icon = _make_tray_icon(st["mcp_ok"], st["cf_ok"], st["profile"], st.get("ui_mode", "off"))
            self._tray.title = (
                f"WinControl MCP [{PROFILES[st['profile']]} | Remote:{st.get('ui_mode', 'off').upper()}] | "
                f"MCP:{'ON' if st['mcp_ok'] else 'OFF'} | 隧道:{'ON' if st['cf_ok'] else 'OFF'}"
            )
            self._tray.update_menu()

    def _apply_status_to_ui(self, st: dict[str, Any]) -> None:
        mcp_txt = f"MCP (8767): ● 在线 (PID {','.join(map(str, st['mcp_pids']))})" if st["mcp_ok"] else "MCP (8767): ● 离线"
        self.lbl_mcp.configure(text=mcp_txt, text_color="#22c55e" if st["mcp_ok"] else "#ef4444")

        cf_txt = f"隧道: ● 已连接 (PID {','.join(map(str, st['cf_pids']))})" if st["cf_ok"] else "隧道: ● 未连接"
        self.lbl_cf.configure(text=cf_txt, text_color="#22c55e" if st["cf_ok"] else "#f59e0b")

        self.btn_auto.configure(text="开机自启: 已开启" if st["autostart"] else "开机自启: 未开启")
        self.seg_prof.set(PROFILES[st["profile"]])
        lease_rem = _lease_remaining_sec(_read_cfg())
        if lease_rem > 0:
            m, s = divmod(lease_rem, 60)
            self.btn_lease.configure(text=f"结束租约({m}:{s:02d})", fg_color="#b45309", command=lambda: self._grant_lease(0))
        else:
            self.btn_lease.configure(text="L3临时15分", fg_color="#0f766e", command=lambda: self._grant_lease(15))

        cur_cfg = _read_cfg()
        ui_mode = st.get("ui_mode", "off")
        self.seg_ui.set(UI_MODES.get(ui_mode, UI_MODES["off"]))
        ui_rem = _ui_lease_remaining_sec(cur_cfg)
        if ui_rem > 0:
            um, us = divmod(ui_rem, 60)
            self.btn_ui_lease.configure(text=f"急停遥控({um}:{us:02d})", fg_color="#b91c1c", hover_color="#991b1b", command=lambda: self._grant_ui_lease(0))
        else:
            self.btn_ui_lease.configure(text="遥控15分", fg_color="#7e22ce", hover_color="#6b21a8", command=lambda: self._grant_ui_lease(15))
        if self.root.state() != "withdrawn":
            self._refresh_logs()

    def _recreate_tray(self) -> None:
        """Rebuild tray icon after explorer.exe restart or sleep/wake resume."""
        with self._tray_lock:
            old = self._tray
            self._tray = None
        if old is not None:
            try:
                old.stop()
            except Exception:
                pass
        self._start_tray()
        self._refresh_once()

    def _poll_loop(self) -> None:
        wake_flag = LOG_DIR / "show_window.flag"
        tick = 0
        last_wall = time.time()
        self._explorer_pids = {p.pid for p in psutil.process_iter(["name"]) if (p.info.get("name") or "").lower() == "explorer.exe"}
        while not self._stop_event.is_set():
            try:
                now = time.time()
                wall_gap = now - last_wall
                last_wall = now
                if wall_gap > 12.0:
                    self._recreate_tray()

                self._check_approvals()
                if wake_flag.is_file():
                    wake_flag.unlink(missing_ok=True)
                    self.show_window()
                if tick % 8 == 0:
                    cur_exp = {p.pid for p in psutil.process_iter(["name"]) if (p.info.get("name") or "").lower() == "explorer.exe"}
                    if cur_exp and self._explorer_pids and cur_exp != self._explorer_pids:
                        self._explorer_pids = cur_exp
                        self._recreate_tray()
                    else:
                        if cur_exp:
                            self._explorer_pids = cur_exp
                        self._refresh_once()
                tick += 1
            except Exception:
                pass
            self._stop_event.wait(0.4)

    def show_window(self) -> None:
        self.root.after(0, self._do_show)

    def _do_show(self) -> None:
        self._load_cfg_to_ui()
        self._refresh_logs()
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def hide_window(self) -> None:
        self.root.withdraw()

    def quit_app(self) -> None:
        self._stop_event.set()
        if self._tray is not None:
            self._tray.stop()
        self.root.after(0, self.root.destroy)

    def _start_tray(self) -> None:
        def is_prof(code: str):
            return lambda _: _get_profile(_read_cfg()) == code

        def is_ui(mode: str):
            return lambda _: _get_ui_mode(_read_cfg()) == mode

        menu = pystray.Menu(
            pystray.MenuItem("打开控制面板", lambda icon, item: self.show_window(), default=True),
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
        img = _make_tray_icon(False, False, _get_profile(cfg), _get_ui_mode(cfg))
        self._tray = pystray.Icon("WinControl_MCP", img, "WinControl MCP", menu)
        threading.Thread(target=self._tray.run, daemon=True).start()

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    if sys.stdout is None or sys.stderr is None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _tlog = (LOG_DIR / "tray.log").open("a", encoding="utf-8", buffering=1)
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
