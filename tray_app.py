"""WinControl_MCP v0.5.1 Native Desktop GUI (PySide6-Essentials / Qt 6) + Native QSystemTrayIcon.

Pure Python + C++/Qt 6 native rendering (zero WebView2 / zero QtWebEngine / zero Chromium).
All backend modules (`server.py`, `delegate_cli.py`, `cdp_driver.py`, `loop_bus.py`,
`ui_state.py`, `settings_presets.py`, `tunnel_watchdog.py`) remain untouched.
"""

from __future__ import annotations

import datetime
import html
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup, QFont, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QSystemTrayIcon,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import cdp_driver
import delegate_cli
import qt_core
import qt_dialogs
import qt_tunnel_wizards
import settings_presets
import skills_dialog
import tunnel_manager
import tunnel_watchdog
import ui_state
from qt_tab_accounts import AccountsTabMixin, LOCAL_AGENT_ROWS
from qt_tab_control import ControlTabMixin
from qt_tab_settings import SettingsTabMixin

# Public compatibility aliases referenced by existing tests/scripts
APP_VERSION = delegate_cli.APP_VERSION
BASE_DIR = qt_core.BASE_DIR
CONFIG_PATH = qt_core.CONFIG_PATH
LOG_DIR = qt_core.LOG_DIR
APPROVAL_DIR = qt_core.APPROVAL_DIR
AUDIT_LOG = qt_core.AUDIT_LOG
ICON_ICO = qt_core.ICON_ICO
ICON_PNG = qt_core.ICON_PNG
DEFAULT_L2 = qt_core.DEFAULT_L2
COMMON_L2_TOOLS = qt_core.COMMON_L2_TOOLS
PROFILES = qt_core.PROFILES
PROFILE_HINTS = qt_core.PROFILE_HINTS
UI_MODES = qt_core.UI_MODES
VISION_MODES = qt_core.VISION_MODES
VISION_LABEL_TO_CODE = qt_core.VISION_LABEL_TO_CODE

_read_cfg = qt_core.read_cfg
_write_cfg = qt_core.write_cfg
_get_profile = qt_core.get_profile
_get_ui_mode = qt_core.get_ui_mode
_lease_remaining_sec = qt_core.lease_remaining_sec
_ui_lease_remaining_sec = qt_core.ui_lease_remaining_sec
_invalidate_cloudflared_cache = qt_core.invalidate_cloudflared_cache
_find_cloudflared_pids = qt_core.find_cloudflared_pids
_kill_cloudflared_processes = qt_core.kill_cloudflared_processes
_append_tunnel_heal_log = qt_core.append_tunnel_heal_log
_log_warn = qt_core.log_warn
_RotatingTextStream = qt_core.RotatingTextStream

TAB_NAMES = ("总览与控制", "账号与接入", "实时日志", "系统设置")


def _extract_human_needed_tasks(
    tasks: list[Any],
    *,
    dismissed_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return active awaiting_human tasks plus latest-per-account needs_human tasks."""
    dismissed = dismissed_ids or set()
    awaiting: list[dict[str, Any]] = []
    latest_by_acc: dict[str, tuple[tuple[float, int], dict[str, Any]]] = {}
    for idx, t in enumerate(tasks):
        if not isinstance(t, dict):
            continue
        st = str(t.get("status") or "").strip().lower()
        if st == "awaiting_human":
            awaiting.append(t)
        acc = str(t.get("account_id") or t.get("resolved_account") or t.get("account") or "").strip()
        try:
            ts = max(float(t.get("finished_at") or 0.0), float(t.get("created_at") or 0.0))
        except Exception:
            ts = 0.0
        key = (ts, idx)
        prev = latest_by_acc.get(acc)
        if prev is None or key >= prev[0]:
            latest_by_acc[acc] = (key, t)

    result: list[dict[str, Any]] = list(awaiting)
    seen_ids = {id(t) for t in awaiting}
    for _key, t in latest_by_acc.values():
        tid = str(t.get("task_id") or "").strip()
        if tid and tid in dismissed:
            continue
        if str(t.get("status") or "").strip().lower() == "needs_human" and id(t) not in seen_ids:
            result.append(t)
            seen_ids.add(id(t))
    return result


class WinControlDesktopApp(ControlTabMixin, AccountsTabMixin, SettingsTabMixin, QMainWindow):
    def __init__(self, start_minimized: bool = False) -> None:
        super().__init__()
        self._ui = qt_core.UiDispatcher(self)
        self._quitting = False
        self._show_bearer = False
        self._show_cf = False
        self._show_vis_key = False
        self._log_src = "audit"
        self._log_sig: tuple[str, int, int] | None = None
        self._stop_event = threading.Event()
        self._last_state: dict[str, Any] = {}
        self._loops_snap: dict[str, Any] = {}
        self._clients_etag: str = ""
        self._cached_clients_snap: dict[str, Any] = {}
        self._lease_deadline_mono: float = 0.0
        self._ui_lease_deadline_mono: float = 0.0
        self._ui_cache: dict[str, Any] = {}
        self._current_tab: str = "总览与控制"
        self._window_visible: bool = not start_minimized
        self._autostart_cached: bool = False
        self._active_approvals: set[str] = set()
        self._notified_human_task_ids: set[str] = set()
        self._dismissed_human_task_ids: set[str] = set()
        self._human_banner_accounts: list[str] = []
        self._human_banner_task_ids: list[str] = []
        self._dirty_restart = False
        self._dirty_hot = False
        self._loading_cfg = False
        self._settings_cur_cat = "conn"
        self._settings_extra_redaction_open = False
        self._user_stopped = False
        self._cf_healing = False
        self._last_cf_heal_ts = 0.0
        self._tunnel_watchdog = tunnel_watchdog.TunnelWatchdog()
        self._delegate_snap: dict[str, Any] = {}
        self._delegate_probe: list[dict[str, Any]] = []
        self._delegate_hosts: list[dict[str, Any]] = []
        self._last_cdp_probe_mono: float = 0.0
        self._force_cdp_probe: bool = False
        self._activity_filter: str = "all"
        self._last_activity_sig: str = ""
        self._last_delegate_hosts_sig: str = ""
        self._last_local_agents_sig: str = ""
        self._last_delegate_acc_sig: str = ""
        self._last_unclaimed_sig: str = ""
        self._last_tray_sig: tuple[Any, ...] | None = None
        self._approval_dir_mtime_ns: int = -1
        self._approval_seen_files: dict[str, int] = {}
        self._log_loading: bool = False
        self._local_agent_checks: dict[str, QCheckBox] = {}
        self._local_agent_widgets: dict[str, dict[str, Any]] = {}
        self._refresh_lock = threading.Lock()
        self._refresh_pending = False
        self._notified_human_tasks: set[str] = set()
        self._open_approval_dialogs: dict[str, qt_dialogs.ApprovalDialog] = {}
        self._skills_dlg: skills_dialog.GeminiSkillsDialog | None = None
        self._tray: QSystemTrayIcon | None = None
        self._tray_prof_actions: dict[str, QAction] = {}
        self._tray_ui_actions: dict[str, QAction] = {}
        self._tray_pause_action: QAction | None = None
        self._subtitle_timer = QTimer(self)
        self._subtitle_timer.setSingleShot(True)
        self._subtitle_timer.timeout.connect(self._restore_default_subtitle)
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._tick_local_timers)

        self.setWindowTitle(f"WinControl MCP 控制台 v{delegate_cli.APP_VERSION}")
        self.setWindowIcon(qt_core.load_app_icon())
        self.resize(1000, 740)
        self.setMinimumSize(900, 660)

        self._build_ui()
        self._load_cfg_to_ui()
        qt_core.apply_win32_dark_titlebar(self)
        self._start_tray()

        threading.Thread(target=self._init_autostart_async, daemon=True).start()
        threading.Thread(target=self._poll_loop, daemon=True).start()

        if start_minimized:
            self.hide()
        else:
            self.show()
            self._tick_timer.start()


    def _init_autostart_async(self) -> None:
        self._autostart_cached = qt_core.query_autostart()
        self._refresh_once()


    def closeEvent(self, event: Any) -> None:
        if self._quitting:
            event.accept()
            return
        event.ignore()
        self.hide_window()


    def show_window(self) -> None:
        self._ui.call(self._do_show)


    def _do_show(self) -> None:
        self._window_visible = True
        self._load_cfg_to_ui()
        self._log_sig = None
        self._clients_etag = ""
        if self._current_tab == "实时日志":
            self._refresh_logs()
        threading.Thread(target=self._refresh_once, daemon=True).start()
        if not self._tick_timer.isActive():
            self._tick_timer.start()
        self.showNormal()
        self.raise_()
        self.activateWindow()


    def hide_window(self) -> None:
        self._window_visible = False
        self._tick_timer.stop()
        self.hide()


    def quit_app(self) -> None:
        self._quitting = True
        self._stop_event.set()
        self._tick_timer.stop()
        self._subtitle_timer.stop()
        if self._tray is not None:
            self._tray.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()


    def _start_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        cfg = qt_core.read_cfg()
        tray = QSystemTrayIcon(self)
        tray.setIcon(
            qt_core.make_tray_qicon(False, False, qt_core.get_profile(cfg), qt_core.get_ui_mode(cfg), bool(cfg.get("writes_paused", False)))
        )
        tray.setToolTip("WinControl MCP")
        menu = QMenu()

        act_open = menu.addAction("打开控制面板")
        act_open.triggered.connect(self.show_window)
        act_wiki = menu.addAction("打开操作手册")
        act_wiki.triggered.connect(self._open_wiki)
        act_pause = menu.addAction("紧急暂停写入 (冻结全部修改)")
        act_pause.setCheckable(True)
        act_pause.triggered.connect(self._toggle_writes_paused)
        self._tray_pause_action = act_pause
        menu.addSeparator()

        m_ui = menu.addMenu("桌面遥控 (Remote)")
        ui_grp = QActionGroup(self)
        ui_grp.setExclusive(True)
        for code, lbl in [("off", "关闭 (Off) - 急停"), ("observe", "只读观察 (Observe)"), ("control", "遥控中 (Control)")]:
            a = m_ui.addAction(lbl)
            a.setCheckable(True)
            ui_grp.addAction(a)
            if code == "off":
                a.triggered.connect(lambda: self._grant_ui_lease(0))
            elif code == "observe":
                a.triggered.connect(lambda: self._set_ui_mode("observe"))
            else:
                a.triggered.connect(lambda: self._grant_ui_lease(15))
            self._tray_ui_actions[code] = a
        m_ui.addSeparator()
        m_ui.addAction("开启遥控 15 分钟").triggered.connect(lambda: self._grant_ui_lease(15))
        m_ui.addAction("开启遥控 30 分钟").triggered.connect(lambda: self._grant_ui_lease(30))

        m_prof = menu.addMenu("权限档位 (热生效)")
        prof_grp = QActionGroup(self)
        prof_grp.setExclusive(True)
        for code in ("L0", "L1", "L2", "L3"):
            a = m_prof.addAction(PROFILES[code])
            a.setCheckable(True)
            prof_grp.addAction(a)
            a.triggered.connect(lambda _=False, c=code: self._set_profile(c))
            self._tray_prof_actions[code] = a
        m_prof.addSeparator()
        m_prof.addAction("L3 临时提权 15 分钟").triggered.connect(lambda: self._grant_lease(15))
        m_prof.addAction("L3 临时提权 30 分钟").triggered.connect(lambda: self._grant_lease(30))
        m_prof.addAction("立即结束 L3 租约").triggered.connect(lambda: self._grant_lease(0))

        menu.addAction("启动全部").triggered.connect(lambda: self._bg_action("start"))
        menu.addAction("重启服务").triggered.connect(lambda: self._bg_action("restart"))
        menu.addAction("停止全部").triggered.connect(lambda: self._bg_action("stop"))
        menu.addSeparator()
        menu.addAction("复制 Gemini Endpoint URL").triggered.connect(self._copy_endpoint)
        menu.addAction("复制 Bearer Token").triggered.connect(lambda: self._copy(self._current_bearer_token()))
        menu.addSeparator()
        menu.addAction("退出托盘").triggered.connect(self.quit_app)

        menu.aboutToShow.connect(self._sync_tray_menu_checks)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray
        self._sync_tray_menu_checks()


    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.DoubleClick,
            QSystemTrayIcon.ActivationReason.Trigger,
        ):
            self.show_window()


    def _sync_tray_menu_checks(self) -> None:
        cfg = qt_core.read_cfg()
        cur_p = qt_core.get_profile(cfg)
        for code, act in self._tray_prof_actions.items():
            act.setChecked(code == cur_p)
        cur_u = qt_core.get_ui_mode(cfg)
        for code, act in self._tray_ui_actions.items():
            act.setChecked(code == cur_u)
        if self._tray_pause_action is not None:
            paused = bool((self._last_state or {}).get("writes_paused", cfg.get("writes_paused", False)))
            self._tray_pause_action.setChecked(paused)


    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        # 1. Header
        hdr = QFrame()
        hdr.setProperty("role", "card")
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(14, 10, 14, 10)
        hl.setSpacing(10)

        if ICON_PNG.is_file():
            logo = QLabel()
            pm = QPixmap(str(ICON_PNG)).scaled(36, 36, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            logo.setPixmap(pm)
            hl.addWidget(logo)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        lbl_t = QLabel("WinControl MCP 原生控制台")
        lbl_t.setProperty("title", "true")
        title_col.addWidget(lbl_t)
        self._default_subtitle = f"统一双工桌面引擎 v{delegate_cli.APP_VERSION} · Qt 6 原生渲染 · 零拖影"
        self._default_subtitle_color = "#94a3b8"
        self.lbl_sub = QLabel(self._default_subtitle)
        self.lbl_sub.setStyleSheet(f"color: {self._default_subtitle_color}; font-size: 11px;")
        title_col.addWidget(self.lbl_sub)
        hl.addLayout(title_col, 1)

        for text, variant, cb in [
            ("操作手册", "", self._open_wiki),
            ("启动全部", "primary", lambda: self._bg_action("start")),
            ("重启服务", "", lambda: self._bg_action("restart")),
            ("停止全部", "danger", lambda: self._bg_action("stop")),
        ]:
            b = QPushButton(text)
            if variant:
                b.setProperty("variant", variant)
            b.setMinimumWidth(80)
            b.clicked.connect(cb)
            hl.addWidget(b)
        outer.addWidget(hdr)

        # 2. Live Status Bar (native QHBoxLayout + stretch = zero clipping/overlap)
        bar = QFrame()
        bar.setProperty("role", "card")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(14, 8, 14, 8)
        bl.setSpacing(12)

        self.lbl_mcp = QLabel(f"MCP ({self._current_port()}): 检测中...")
        self.lbl_mcp.setStyleSheet("font-weight: 700; font-size: 12px;")
        bl.addWidget(self.lbl_mcp)

        self.lbl_cf = QLabel("隧道: 检测中...")
        self.lbl_cf.setStyleSheet("font-weight: 700; font-size: 12px;")
        bl.addWidget(self.lbl_cf)

        self.btn_reconnect_tunnel = QPushButton("重连隧道")
        self.btn_reconnect_tunnel.setFixedHeight(26)
        self.btn_reconnect_tunnel.clicked.connect(self._reconnect_tunnel_manual)
        bl.addWidget(self.btn_reconnect_tunnel)

        self.btn_clients_pill = QPushButton("账号: 检测中...")
        self.btn_clients_pill.setFixedHeight(28)
        self.btn_clients_pill.clicked.connect(lambda: self._switch_main_tab("账号与接入"))
        bl.addWidget(self.btn_clients_pill)

        bl.addStretch(1)

        self.lbl_badge = QLabel("L1 | Remote: OFF | 委派: OFF")
        self.lbl_badge.setStyleSheet("color: #38bdf8; font-weight: 700; font-size: 12px;")
        bl.addWidget(self.lbl_badge)

        self.btn_pause_writes = QPushButton("暂停写入")
        self.btn_pause_writes.setMinimumWidth(86)
        self.btn_pause_writes.clicked.connect(self._toggle_writes_paused)
        bl.addWidget(self.btn_pause_writes)

        self.btn_auto = QPushButton("开机自启: ...")
        self.btn_auto.setMinimumWidth(112)
        self.btn_auto.clicked.connect(self._toggle_autostart)
        bl.addWidget(self.btn_auto)
        outer.addWidget(bar)

        # 2.5 Human intervention banner (hidden unless task awaits Allow/Deny or login)
        self.human_banner = QFrame()
        self.human_banner.setProperty("role", "warnbanner")
        hbl = QHBoxLayout(self.human_banner)
        hbl.setContentsMargins(12, 6, 12, 6)
        self.lbl_human_banner = QLabel("⚠ Gemini Web 等待人工确认 (Allow/Deny 或登录)")
        self.lbl_human_banner.setStyleSheet("color: #ffedd5; font-weight: 700;")
        hbl.addWidget(self.lbl_human_banner, 1)
        b_front = QPushButton("一键置顶浏览器窗口")
        b_front.setProperty("variant", "amber")
        b_front.clicked.connect(self._focus_gemini_browser)
        hbl.addWidget(b_front)
        b_done = QPushButton("已完成验证（恢复账号）")
        b_done.clicked.connect(self._mark_human_resolved)
        hbl.addWidget(b_done)
        self.human_banner.setVisible(False)
        outer.addWidget(self.human_banner)

        # 3. Main 4-Tab Workspace (explicit buttons + QStackedWidget)
        nav_row = QHBoxLayout()
        nav_row.setSpacing(6)
        nav_row.addStretch(1)
        self._main_tab_btns: dict[str, QPushButton] = {}
        for idx, tname in enumerate(TAB_NAMES):
            tb = QPushButton(tname)
            tb.setMinimumWidth(104)
            tb.setProperty("variant", "seg_active" if idx == 0 else "seg")
            tb.clicked.connect(lambda _=False, n=tname: self._switch_main_tab(n))
            nav_row.addWidget(tb)
            self._main_tab_btns[tname] = tb
        nav_row.addStretch(1)
        outer.addLayout(nav_row)

        self.main_stack = QStackedWidget()
        outer.addWidget(self.main_stack, 1)

        self._tab_pages: dict[str, QWidget] = {}
        for tname, builder in [
            ("总览与控制", self._build_control_tab),
            ("账号与接入", self._build_accounts_tab),
            ("实时日志", self._build_logs_tab),
            ("系统设置", self._build_settings_tab),
        ]:
            page = QWidget()
            page.setProperty("role", "flat")
            builder(page)
            self._tab_pages[tname] = page
            self.main_stack.addWidget(page)


    def _switch_main_tab(self, name: str) -> None:
        if name not in self._tab_pages:
            return
        self._current_tab = name
        self.main_stack.setCurrentWidget(self._tab_pages[name])
        for n, btn in self._main_tab_btns.items():
            qt_core.set_btn_variant(btn, "seg_active" if n == name else "seg")
        if name == "实时日志":
            self._log_sig = None
            self._refresh_logs_async()
        elif name in ("总览与控制", "账号与接入"):
            if name == "账号与接入":
                self._force_cdp_probe = True
            if self._last_state:
                self._render_unified_views(
                    self._last_state.get("cfg") or qt_core.read_cfg(),
                    self._last_state,
                    dict(self._delegate_snap),
                    list(self._delegate_probe),
                    list(self._delegate_hosts),
                )
            threading.Thread(target=self._refresh_once, daemon=True).start()


    def _build_logs_tab(self, parent: QWidget) -> None:
        lay = QVBoxLayout(parent)
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(8)

        card = QFrame()
        card.setProperty("role", "card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(12, 10, 12, 10)
        cl.setSpacing(8)

        hdr = QHBoxLayout()
        self._log_btns: dict[str, QPushButton] = {}
        for code, lbl in [("audit", "审计日志"), ("server", "服务日志"), ("cloudflared", "隧道日志"), ("watchdog", "自愈日志")]:
            b = QPushButton(lbl)
            b.setProperty("variant", "seg_active" if code == "audit" else "seg")
            b.clicked.connect(lambda _=False, c=code: self._switch_log(c))
            hdr.addWidget(b)
            self._log_btns[code] = b
        self.lbl_log_meta = QLabel("")
        self.lbl_log_meta.setProperty("muted", "true")
        hdr.addWidget(self.lbl_log_meta)
        hdr.addStretch(1)

        self.chk_autoscroll = QCheckBox("自动滚屏")
        self.chk_autoscroll.setChecked(True)
        hdr.addWidget(self.chk_autoscroll)
        b_dir = QPushButton("打开目录")
        b_dir.clicked.connect(self._open_log_dir)
        hdr.addWidget(b_dir)
        cl.addLayout(hdr)

        self.txt_logs = QPlainTextEdit()
        self.txt_logs.setReadOnly(True)
        self.txt_logs.setFont(QFont("Consolas", 10))
        cl.addWidget(self.txt_logs, 1)
        lay.addWidget(card, 1)


    def _current_port(self, cfg: dict[str, Any] | None = None) -> int:
        c = cfg if isinstance(cfg, dict) else qt_core.read_cfg()
        try:
            return int(c.get("bind_port", 8767) or 8767)
        except (TypeError, ValueError):
            return 8767


    def _copy(self, text: str) -> None:
        QApplication.clipboard().setText(text)
        self._set_subtitle_flash("已复制到剪贴板")


    def _current_endpoint_url(self) -> str:
        cfg = qt_core.read_cfg()
        pub = str(cfg.get("public_url", "") or "").strip().rstrip("/")
        tok = str(cfg.get("bearer_token", "") or "").strip()
        if pub and tok:
            return f"{pub}/s/{tok}/mcp"
        return ""


    def _current_bearer_token(self) -> str:
        return str(qt_core.read_cfg().get("bearer_token", "") or "").strip()


    def _copy_endpoint(self) -> None:
        ep = self.ent_endpoint.text().strip() or self._current_endpoint_url()
        if not ep:
            self._set_subtitle_flash("尚未打通公网连接，请先在「系统设置 → 连接与密码」中配置", color="#fbbf24", auto_restore_sec=6.0)
            return
        QApplication.clipboard().setText(ep)
        if self._dirty_restart:
            self._set_subtitle_flash("已复制旧地址；你有未保存修改，请先点「保存并重启」！", color="#fbbf24")
        else:
            self._set_subtitle_flash("已复制 Gemini 连接地址到剪贴板")


    def _open_default_workspace(self) -> None:
        target = Path(str(qt_core.read_cfg().get("default_root", r"D:\Google\Gemini_Web")))
        if target.exists():
            os.startfile(str(target))


    def _open_log_dir(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(LOG_DIR))


    def _open_wiki(self) -> None:
        for candidate in (BASE_DIR / "docs" / "manual.html", BASE_DIR / "docs" / "wiki.html", BASE_DIR / "README.md"):
            if candidate.is_file():
                os.startfile(str(candidate))
                self._set_subtitle_flash(f"已打开操作手册: {candidate.name}")
                return
        self._set_subtitle_flash("未找到本地操作手册", color="#fbbf24")


    def _restore_default_subtitle(self) -> None:
        self.lbl_sub.setText(self._default_subtitle)
        self.lbl_sub.setStyleSheet(f"color: {self._default_subtitle_color}; font-size: 11px;")


    def _set_subtitle_flash(self, text: str, color: str = "#38bdf8", auto_restore_sec: float = 5.0) -> None:
        self.lbl_sub.setText(text)
        self.lbl_sub.setStyleSheet(f"color: {color}; font-size: 11px;")
        if auto_restore_sec > 0:
            self._subtitle_timer.start(int(auto_restore_sec * 1000))
        else:
            self._subtitle_timer.stop()


    def _set_text_cached(self, key: str, widget: Any, text: str) -> bool:
        if self._ui_cache.get(("t", key)) == text:
            return False
        self._ui_cache[("t", key)] = text
        widget.setText(text)
        return True


    def _set_qss_cached(self, key: str, widget: Any, qss: str) -> bool:
        if self._ui_cache.get(("q", key)) == qss:
            return False
        self._ui_cache[("q", key)] = qss
        widget.setStyleSheet(qss)
        return True


    def _set_enabled_cached(self, key: str, widget: Any, enabled: bool) -> bool:
        b = bool(enabled)
        if self._ui_cache.get(("e", key)) is b:
            return False
        self._ui_cache[("e", key)] = b
        widget.setEnabled(b)
        return True


    def _set_btn_variant_cached(self, key: str, btn: QPushButton, variant: str) -> bool:
        if self._ui_cache.get(("v", key)) == variant:
            return False
        self._ui_cache[("v", key)] = variant
        qt_core.set_btn_variant(btn, variant)
        return True


    def _post_internal_async(self, path: str, payload: dict[str, Any], *, on_fail_msg: str = "") -> None:
        def _worker() -> None:
            ok, _ = qt_core.internal_post(path, payload, timeout=2.0)
            if not ok and on_fail_msg:
                self._ui.call(lambda m=on_fail_msg: self._set_subtitle_flash(m, color="#fbbf24", auto_restore_sec=5.0))
            self._refresh_once()

        threading.Thread(target=_worker, daemon=True).start()


    def _toggle_autostart(self) -> None:
        self._bg_action("disable_autostart" if self._autostart_cached else "enable_autostart")


    def _bg_action(self, action: str) -> None:
        labels = {
            "start": "启动服务与隧道",
            "stop": "停止全部服务",
            "restart": "重启服务与隧道",
            "enable_autostart": "开启开机自启",
            "disable_autostart": "关闭开机自启",
        }
        self._set_subtitle_flash(f"正在{labels.get(action, action)}...", color="#38bdf8", auto_restore_sec=0)

        def _worker() -> None:
            if action == "start":
                self._user_stopped = False
                rc, out = qt_core.run_ps("start-all.ps1", timeout=120)
            elif action == "stop":
                self._user_stopped = True
                rc, out = qt_core.run_ps("stop-all.ps1", timeout=30)
            elif action == "restart":
                self._user_stopped = False
                qt_core.run_ps("stop-all.ps1", timeout=30)
                rc, out = qt_core.run_ps("start-all.ps1", timeout=120)
            elif action == "enable_autostart":
                rc, out = qt_core.run_ps("install-autostart.ps1")
                self._autostart_cached = qt_core.query_autostart()
            elif action == "disable_autostart":
                res = subprocess.run(
                    ["schtasks", "/Delete", "/TN", qt_core.TASK_NAME, "/F"],
                    capture_output=True, text=True, creationflags=qt_core.CREATE_NO_WINDOW,
                )
                rc, out = res.returncode, (res.stdout + res.stderr).strip()
                self._autostart_cached = qt_core.query_autostart()
            else:
                rc, out = 1, "unknown action"
            raw_last = out.splitlines()[-1].strip() if out else f"{action} rc={rc}"
            ok_map = {
                "start": "本地服务与 Cloudflare 隧道已就绪",
                "stop": "已停止本地服务与隧道",
                "restart": "本地服务与 Cloudflare 隧道已重启就绪",
                "enable_autostart": "已开启 Windows 开机静默自启",
                "disable_autostart": "已关闭 Windows 开机自启",
            }
            msg = ok_map.get(action, raw_last) if rc == 0 else f"{labels.get(action, action)}失败: {raw_last}"
            col = "#22c55e" if rc == 0 else "#fbbf24"
            self._ui.call(lambda m=msg, c=col: self._set_subtitle_flash(m, color=c, auto_restore_sec=6.0))
            self._refresh_once()

        threading.Thread(target=_worker, daemon=True).start()


    def _reconnect_tunnel_manual(self) -> None:
        if self._cf_healing:
            self._set_subtitle_flash("隧道正在重连中，请稍候...", color="#fbbf24", auto_restore_sec=4.0)
            return
        cfg = qt_core.read_cfg()
        mode = tunnel_manager.infer_tunnel_mode(cfg)
        if mode == "unconfigured":
            self._jump_to_settings_category("conn")
            self._set_subtitle_flash("请先在「连接与密码」选择一种公网连接方式", color="#38bdf8", auto_restore_sec=5.0)
            return
        if mode == "cf_quick":
            self._open_quick_tunnel_wizard()
            return
        if mode == "tailscale_funnel":
            self._open_tailscale_wizard()
            return
        if mode == "custom_external":
            self._test_public_connectivity()
            return
        if mode == "cf_token" and len(str(cfg.get("cloudflare_tunnel_token", "")).strip()) <= 10:
            self._set_subtitle_flash("尚未配置隧道连接密钥，请先在「连接与密码」中配置", color="#fbbf24", auto_restore_sec=6.0)
            return
        self._user_stopped = False
        self._cf_healing = True
        self._last_cf_heal_ts = time.monotonic()
        self._set_subtitle_flash(f"正在单独重连 Cloudflare 隧道（不影响本地 {self._current_port()} 服务）...", color="#38bdf8", auto_restore_sec=0)
        self.btn_reconnect_tunnel.setEnabled(False)
        self.btn_reconnect_tunnel.setText("重连中...")

        def _worker() -> None:
            ok = False
            detail = ""
            try:
                qt_core.append_tunnel_heal_log("manual reconnect triggered from GUI")
                killed = qt_core.kill_cloudflared_processes(kind="named")
                qt_core.append_tunnel_heal_log(f"manual reconnect terminated cloudflared pids={killed}")
                self._tunnel_watchdog.reset_backoff()
                time.sleep(0.8)
                rc, out = qt_core.run_ps("start-all.ps1", timeout=120)
                qt_core.invalidate_cloudflared_cache()
                ok = rc == 0
                if not ok:
                    detail = out.splitlines()[-1].strip() if out else f"rc={rc}"
            except Exception as exc:
                detail = str(exc)
            finally:
                self._cf_healing = False

                def _done() -> None:
                    self.btn_reconnect_tunnel.setEnabled(True)
                    self.btn_reconnect_tunnel.setText("重连隧道")
                    if ok:
                        self._set_subtitle_flash(f"隧道已单独重连（本地 {self._current_port()} 服务未中断）", color="#22c55e", auto_restore_sec=6.0)
                    else:
                        self._set_subtitle_flash(f"隧道重连失败: {detail}", color="#fbbf24", auto_restore_sec=8.0)

                self._ui.call(_done)
                self._ui.call_later(200, lambda: threading.Thread(target=self._refresh_once, daemon=True).start())

        threading.Thread(target=_worker, daemon=True).start()


    def _render_unified_views(
        self,
        cfg: dict[str, Any],
        st: dict[str, Any],
        d_snap: dict[str, Any],
        probes: list[dict[str, Any]],
        hosts: list[dict[str, Any]],
        *,
        precomputed_unified: dict[str, Any] | None = None,
        precomputed_local_sum: dict[str, Any] | None = None,
    ) -> None:
        dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        del_enabled = bool(dcfg.get("enabled", False))
        if self.chk_delegate_home.isChecked() != del_enabled:
            self.chk_delegate_home.setChecked(del_enabled)

        # Human banner
        need_human = _extract_human_needed_tasks(
            d_snap.get("tasks") or [],
            dismissed_ids=getattr(self, "_dismissed_human_task_ids", None),
        )
        self._human_banner_accounts = list(dict.fromkeys(
            str(t.get("account_id") or t.get("resolved_account") or t.get("account") or "").strip()
            for t in need_human
            if str(t.get("account_id") or t.get("resolved_account") or t.get("account") or "").strip()
        ))
        self._human_banner_task_ids = [
            str(t.get("task_id") or "").strip()
            for t in need_human
            if str(t.get("task_id") or "").strip()
        ]
        self.human_banner.setVisible(bool(need_human))
        if need_human:
            self._set_text_cached(
                "human_banner",
                self.lbl_human_banner,
                f"⚠ 有 {len(need_human)} 个任务等待你在 Gemini 浏览器处理（人机验证 / 登录 / Allow）",
            )
            new_ids = [tid for tid in self._human_banner_task_ids if tid not in self._notified_human_task_ids]
            if new_ids:
                self._notified_human_task_ids.update(new_ids)
                if getattr(self, "_tray", None) is not None:
                    try:
                        self._tray.showMessage(
                            "WinControl 需要人工处理",
                            f"检测到 {len(need_human)} 个任务等待处理（人机验证 / 登录），请打开控制台点「一键置顶浏览器窗口」完成。",
                            QSystemTrayIcon.MessageIcon.Warning,
                            8000,
                        )
                    except Exception:
                        pass

        clients_snap = st.get("clients_snap") or self._cached_clients_snap or {}
        unified = precomputed_unified if precomputed_unified is not None else ui_state.build_unified_accounts(cfg, clients_snap, probes, d_snap)
        local_sum = precomputed_local_sum if precomputed_local_sum is not None else ui_state.summarize_local_agents(hosts)
        cur_preset = delegate_cli.normalize_session_preset(dcfg.get("default_session_preset"), allow_inherit=False)

        # Clients pill
        u_accs = unified["accounts"]
        ready_n = sum(1 for a in u_accs if a.get("cdp_reachable") or a.get("standby_ready"))
        exec_n = sum(1 for a in u_accs if a.get("is_executing"))
        self._set_text_cached("clients_pill", self.btn_clients_pill, f"账号: {ready_n} 就绪 ({exec_n} 执行中)" if exec_n else f"账号: {ready_n} 就绪 (待机)")
        self._set_btn_variant_cached("clients_pill", self.btn_clients_pill, "teal" if ready_n > 0 else "")

        self._set_text_cached(
            "del_home_hint",
            self.lbl_delegate_home_hint,
            f"已就绪 {ready_n} 账号 · 已接入 {local_sum.get('connected_count', 0)} 项本地 AI"
            if del_enabled
            else "已关闭（点击开关免重启启用）",
        )

        if self._current_tab == "总览与控制":
            self._render_activity_stream(cfg, clients_snap, d_snap)
            return
        if self._current_tab != "账号与接入":
            return

        plain = settings_presets.SESSION_PRESET_PLAIN[cur_preset]
        self._set_text_cached("acc_preset_st", self.lbl_acc_preset_status, f"平时怎么让 Gemini 帮忙：{plain['label']}")
        self._set_text_cached("acc_preset_desc", self.lbl_preset_desc, plain["desc"])
        self._render_accounts_section(u_accs)
        self._render_unclaimed_banner(unified, u_accs)
        self._render_local_agents_section(local_sum)
        self._render_project_hosts_section(local_sum)


    def _switch_log(self, src: str) -> None:
        self._log_src = src
        for c, b in self._log_btns.items():
            self._set_btn_variant_cached(f"log_btn_{c}", b, "seg_active" if c == src else "seg")
        self._log_sig = None
        self._refresh_logs_async()


    def _read_log_tail(self, path: Path, max_lines: int = 120) -> list[str]:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            chunk = min(size, 64 * 1024)
            fh.seek(size - chunk)
            raw = fh.read().decode("utf-8", errors="replace")
        return raw.splitlines()[-max_lines:]


    @staticmethod
    def _format_cf_line(line: str) -> str:
        try:
            obj = json.loads(line)
            ts = str(obj.get("time", ""))[:19].replace("T", " ")
            lvl = str(obj.get("level", "info")).upper()
            msg = str(obj.get("message", ""))
            err = str(obj.get("error", ""))
            return f"[{ts}] [{lvl}] {msg}" + (f" | {err}" if err else "")
        except Exception:
            return line


    def _load_log_payload(self, src: str, prev_sig: Any) -> tuple[Any, str, str] | None:
        p_map = {
            "audit": AUDIT_LOG,
            "cloudflared": LOG_DIR / "cloudflared.log",
            "server": LOG_DIR / "server.log",
            "watchdog": LOG_DIR / "watchdog.log",
        }
        target = p_map.get(src, AUDIT_LOG)
        try:
            if not target.is_file():
                sig = (src, -1, 0)
                if sig == prev_sig:
                    return None
                return sig, "0 B", "(暂无日志)"
            st = target.stat()
            sig = (src, int(st.st_size), int(st.st_mtime_ns))
            if sig == prev_sig:
                return None
            if st.st_size == 0:
                return sig, "0 B", "(暂无日志)"
            kb = st.st_size / 1024.0
            meta = f"{kb / 1024.0:.2f} MB · 末尾 120 行" if kb >= 1024.0 else f"{kb:.1f} KB · 末尾 120 行"
            lines = self._read_log_tail(target)
            if src == "cloudflared":
                lines = [self._format_cf_line(ln) for ln in lines]
            lines = [(ln[:500] + " ...[truncated]") if len(ln) > 500 else ln for ln in lines]
            return sig, meta, "\n".join(lines) or "(暂无日志)"
        except OSError:
            return None


    def _apply_log_payload(self, src: str, sig: Any, meta: str, content: str) -> None:
        if src != self._log_src:
            return
        self._log_sig = sig
        self._set_text_cached("log_meta", self.lbl_log_meta, meta)
        self.txt_logs.setPlainText(content)
        if self.chk_autoscroll.isChecked():
            sb = self.txt_logs.verticalScrollBar()
            sb.setValue(sb.maximum())


    def _refresh_logs(self) -> None:
        res = self._load_log_payload(self._log_src, self._log_sig)
        if res is not None:
            sig, meta, content = res
            self._apply_log_payload(self._log_src, sig, meta, content)


    def _refresh_logs_async(self) -> None:
        if self._log_loading:
            return
        src = self._log_src
        prev_sig = self._log_sig
        self._log_loading = True

        def _worker() -> None:
            try:
                res = self._load_log_payload(src, prev_sig)
                if res is not None:
                    sig, meta, content = res
                    self._ui.call(lambda: self._apply_log_payload(src, sig, meta, content))
            finally:
                self._log_loading = False

        threading.Thread(target=_worker, daemon=True).start()


    def _tick_local_timers(self) -> None:
        if not self._window_visible:
            return
        now_m = time.monotonic()
        expired = (0 < self._lease_deadline_mono <= now_m) or (0 < self._ui_lease_deadline_mono <= now_m)
        if 0 < self._lease_deadline_mono <= now_m:
            self._lease_deadline_mono = 0.0
        if 0 < self._ui_lease_deadline_mono <= now_m:
            self._ui_lease_deadline_mono = 0.0
        self._render_lease_widgets()
        if expired:
            threading.Thread(target=self._refresh_once, daemon=True).start()


    def _apply_status_to_ui(self, st: dict[str, Any]) -> None:
        cur_port = self._current_port(st.get("cfg") if isinstance(st.get("cfg"), dict) else None)
        self._set_text_cached("lbl_mcp", self.lbl_mcp, f"MCP ({cur_port}): ● 在线" if st.get("mcp_ok") else f"MCP ({cur_port}): ● 离线")
        self._set_qss_cached("lbl_mcp", self.lbl_mcp, f"color: {'#22c55e' if st.get('mcp_ok') else '#ef4444'}; font-weight: 700; font-size: 12px;")

        tst = st.get("tunnel") if isinstance(st.get("tunnel"), dict) else {}
        t_mode = str(tst.get("mode") or ("cf_token" if st.get("cf_ok") else "unconfigured"))
        t_online = bool(tst.get("online", st.get("cf_ok", False)))
        t_pids = list(tst.get("pid_list") or st.get("cf_pids") or [])

        if st.get("cf_degraded"):
            cf_txt = f"隧道: ● {st.get('cf_degraded_label') or '异常自愈中'}"
            cf_col = "#f59e0b"
        elif t_mode in ("cf_token", "cf_named_local"):
            if t_online:
                pid_s = f" (PID {','.join(map(str, t_pids))})" if t_pids else ""
                cf_txt = f"CF 隧道: ● 已连接{pid_s}"
                cf_col = "#22c55e"
            else:
                cf_txt = "CF 隧道: ● 未连接"
                cf_col = "#f59e0b"
        elif t_mode == "cf_quick":
            cf_txt = "CF 临时: ● 临时在线" if t_online else "CF 临时: ● 已断开"
            cf_col = "#38bdf8" if t_online else "#f59e0b"
        elif t_mode == "tailscale_funnel":
            cf_txt = "Tailscale: ● 已连接" if t_online else "Tailscale: ● 未就绪"
            cf_col = "#22c55e" if t_online else "#f59e0b"
        elif t_mode == "custom_external":
            cf_txt = "外部域名: ● 已配置"
            cf_col = "#22c55e"
        else:
            cf_txt = "公网隧道: ● 未配置"
            cf_col = "#f59e0b"

        self._set_text_cached("lbl_cf", self.lbl_cf, cf_txt)
        self._set_qss_cached("lbl_cf", self.lbl_cf, f"color: {cf_col}; font-weight: 700; font-size: 12px;")
        if hasattr(self, "lbl_conn_live_dot"):
            self._set_text_cached("conn_dot", self.lbl_conn_live_dot, cf_txt)
            self._set_qss_cached("conn_dot", self.lbl_conn_live_dot, f"color: {cf_col}; font-weight: 700; font-size: 12px;")

        if not self._cf_healing:
            need_attn = bool(st.get("cf_degraded")) or (not t_online)
            top_btn_labels = {
                "cf_token": "重连隧道",
                "cf_named_local": "重连隧道",
                "cf_quick": "重启临时隧道",
                "tailscale_funnel": "检查 Funnel",
                "custom_external": "测试连通性",
                "unconfigured": "立即配置",
            }
            self._set_btn_variant_cached("btn_reconn", self.btn_reconnect_tunnel, "amber" if need_attn else "")
            self._set_text_cached("btn_reconn", self.btn_reconnect_tunnel, top_btn_labels.get(t_mode, "重连隧道"))

        self._set_text_cached("btn_auto", self.btn_auto, "开机自启: 已开启" if st.get("autostart") else "开机自启: 未开启")
        paused = bool(st.get("writes_paused", False))
        self._set_text_cached("btn_pause", self.btn_pause_writes, "已冻结写入" if paused else "暂停写入")
        self._set_btn_variant_cached("btn_pause", self.btn_pause_writes, "danger" if paused else "")

        cp_cnt = int(st.get("checkpoint_count", 0) or 0)
        self._set_text_cached("btn_cp", self.btn_checkpoints, f"文件撤回 / 快照 ({cp_cnt})" if cp_cnt > 0 else "文件撤回 / 快照")

        cur_cfg = st.get("cfg") or qt_core.read_cfg()
        self._highlight_profile_ui(str(st.get("profile") or qt_core.get_profile(cur_cfg)))
        self._highlight_ui_mode_ui(st.get("ui_mode", "off"))

        now_m = time.monotonic()
        lr = qt_core.lease_remaining_sec(cur_cfg)
        self._lease_deadline_mono = (now_m + lr) if lr > 0 else 0.0
        ur = qt_core.ui_lease_remaining_sec(cur_cfg)
        self._ui_lease_deadline_mono = (now_m + ur) if ur > 0 else 0.0
        self._render_lease_widgets()

        if self._window_visible and self._current_tab == "实时日志":
            self._refresh_logs_async()


    def _check_approvals(self) -> None:
        if not APPROVAL_DIR.is_dir():
            return
        try:
            dir_mtime = int(APPROVAL_DIR.stat().st_mtime_ns)
        except OSError:
            return
        if dir_mtime == self._approval_dir_mtime_ns and self._approval_seen_files:
            return
        self._approval_dir_mtime_ns = dir_mtime
        live_names: set[str] = set()
        for f in APPROVAL_DIR.glob("apr_*.json"):
            live_names.add(f.name)
            try:
                f_mtime = int(f.stat().st_mtime_ns)
                if self._approval_seen_files.get(f.name) == f_mtime:
                    continue
                data = json.loads(f.read_text(encoding="utf-8"))
                req_id = str(data.get("id", f.stem))
                if data.get("status") != "pending" or req_id in self._active_approvals:
                    self._approval_seen_files[f.name] = f_mtime
                    continue
                self._active_approvals.add(req_id)
                self._approval_seen_files[f.name] = f_mtime

                def _open(p: Path = f, d: dict[str, Any] = data, rid: str = req_id) -> None:
                    dlg = qt_dialogs.ApprovalDialog(
                        self if self._window_visible else None,
                        req_file=p,
                        data=d,
                        on_done=lambda x: (self._active_approvals.discard(x), self._open_approval_dialogs.pop(x, None)),
                    )
                    self._open_approval_dialogs[rid] = dlg
                    dlg.show()

                self._ui.call(_open)
            except Exception:
                continue
        if len(self._approval_seen_files) > len(live_names):
            self._approval_seen_files = {k: v for k, v in self._approval_seen_files.items() if k in live_names}


    def _refresh_once(self) -> None:
        if not self._refresh_lock.acquire(blocking=False):
            self._refresh_pending = True
            return
        try:
            while not self._stop_event.is_set():
                self._refresh_pending = False
                self._refresh_once_impl()
                if not self._refresh_pending:
                    break
        finally:
            self._refresh_lock.release()


    def _refresh_once_impl(self) -> None:
        cfg = qt_core.read_cfg()
        st = qt_core.probe_runtime(cfg, self._autostart_cached, etag=self._clients_etag, cached_snap=self._cached_clients_snap)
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
                qt_core.log_warn("refresh_delegate_snap", exc)

        tst = st.get("tunnel") if isinstance(st.get("tunnel"), dict) else {}
        t_online = bool(tst.get("online", st.get("cf_ok", False)))
        t_wd_supported = bool(tst.get("watchdog_supported", False))
        now_m = time.monotonic()
        if self._force_cdp_probe or (not self._delegate_probe) or ((now_m - self._last_cdp_probe_mono) >= 10.0):
            self._force_cdp_probe = False
            self._last_cdp_probe_mono = now_m
            pub_url = str(cfg.get("public_url", "") or "")
            tunnel_ok = t_online and bool(pub_url.strip())
            self._delegate_probe = [
                cdp_driver.probe_account_readiness(a, tunnel_online=tunnel_ok, public_url=pub_url)
                for a in delegate_cli.get_accounts(cfg)
            ]
            self._delegate_hosts = delegate_cli.scan_connected_hosts(cfg)

        if t_wd_supported:
            tw_decision = self._tunnel_watchdog.evaluate(
                mcp_ok=bool(st["mcp_ok"]),
                cf_ok=t_online,
                cf_token_configured=True,
                public_url=str(cfg.get("public_url", "") or "").strip(),
                log_path=LOG_DIR / "cloudflared.log",
                enabled=bool(cfg.get("tunnel_watchdog_enabled", True)),
                user_stopped=bool(self._user_stopped),
                healing=bool(self._cf_healing),
            )
            st["cf_degraded"] = bool(tw_decision.degraded or self._cf_healing)
            st["cf_degraded_label"] = tw_decision.degraded_label or ("假死自愈中..." if self._cf_healing else "")
        else:
            tw_decision = tunnel_watchdog.WatchdogDecision(action="none", reason="mode_watchdog_skipped", degraded=False, degraded_label="", summary_cn="")
            st["cf_degraded"] = False
            st["cf_degraded_label"] = ""

        probes_now = list(self._delegate_probe)
        hosts_now = list(self._delegate_hosts)
        d_snap_copy = dict(self._delegate_snap)
        if self._window_visible:
            clients_snap_bg = st.get("clients_snap") or self._cached_clients_snap or {}
            pre_unified = ui_state.build_unified_accounts(cfg, clients_snap_bg, probes_now, d_snap_copy)
            pre_local = ui_state.summarize_local_agents(hosts_now)
            self._ui.call(
                lambda s=st, c=cfg, ds=d_snap_copy, pr=probes_now, hs=hosts_now, pu=pre_unified, pl=pre_local: (
                    self._apply_status_to_ui(s),
                    self._render_unified_views(c, s, ds, pr, hs, precomputed_unified=pu, precomputed_local_sum=pl),
                )
            )

        # Watchdog self-heal
        if tw_decision.action in ("start_tunnel", "restart_tunnel") and not self._cf_healing:
            self._cf_healing = True
            self._last_cf_heal_ts = time.monotonic()
            heal_action = tw_decision.action
            heal_summary = tw_decision.summary_cn

            def _heal() -> None:
                ok_h = False
                try:
                    qt_core.append_tunnel_heal_log(f"action={heal_action} reason={tw_decision.reason} — {heal_summary}")
                    if heal_summary:
                        self._ui.call(lambda m=heal_summary: self._set_subtitle_flash(m, color="#fbbf24", auto_restore_sec=0))
                    if heal_action == "restart_tunnel":
                        killed = qt_core.kill_cloudflared_processes(kind="named")
                        qt_core.append_tunnel_heal_log(f"terminated stale cloudflared pids={killed}")
                        time.sleep(1.0)
                    rc, _ = qt_core.run_ps("start-all.ps1", timeout=120)
                    qt_core.invalidate_cloudflared_cache()
                    ok_h = rc == 0
                except Exception as exc:
                    qt_core.log_warn("watchdog_heal", exc)
                    ok_h = False
                finally:
                    self._cf_healing = False
                    self._ui.call(
                        lambda: self._set_subtitle_flash(
                            f"隧道已自动重连恢复（本地 {self._current_port()} 服务未中断）" if ok_h else "隧道自动重连未成功，稍后将按退避策略重试",
                            color="#22c55e" if ok_h else "#fbbf24",
                            auto_restore_sec=6.0 if ok_h else 8.0,
                        )
                    )
                    self._ui.call_later(200, lambda: threading.Thread(target=self._refresh_once, daemon=True).start())

            threading.Thread(target=_heal, daemon=True).start()

        # Tray icon update
        if self._tray is not None:
            snap_obj = st.get("clients_snap") or {}
            c_sum = snap_obj.get("remote_summary") or snap_obj.get("summary") or {}
            n_exec = int(c_sum.get("executing", 0))
            n_live = n_exec + int(c_sum.get("active", 0))
            is_paused = bool(st.get("writes_paused", False))
            cf_deg = bool(st.get("cf_degraded", False))
            cf_lbl = str(st.get("cf_degraded_label", "") or "")
            sig = (bool(st["mcp_ok"]), bool(st["cf_ok"]) and not cf_deg, str(st["profile"]), str(st.get("ui_mode", "off")), n_live, n_exec, is_paused, cf_lbl)
            if sig != self._last_tray_sig:
                self._last_tray_sig = sig
                cf_tip = (cf_lbl or "异常") if cf_deg else ("ON" if st["cf_ok"] else "OFF")
                c_txt = f" | 账号:{n_live}在线({n_exec}执行中)" if n_exec > 0 else f" | 账号:{n_live}在线"
                p_txt = " [已冻结写入]" if is_paused else ""
                tip = f"WinControl MCP [{PROFILES[st['profile']]} | Remote:{st.get('ui_mode', 'off').upper()}]{p_txt} | MCP:{'ON' if st['mcp_ok'] else 'OFF'} | 隧道:{cf_tip}{c_txt}"
                self._ui.call(
                    lambda m=bool(st["mcp_ok"]), c=bool(st["cf_ok"]) and not cf_deg, p=str(st["profile"]), u=str(st.get("ui_mode", "off")), wp=is_paused, t=tip: (
                        self._tray.setIcon(qt_core.make_tray_qicon(m, c, p, u, wp)),
                        self._tray.setToolTip(t),
                    )
                )


    def _poll_loop(self) -> None:
        wake_flag = LOG_DIR / "show_window.flag"
        last_probe = 0.0
        while not self._stop_event.is_set():
            try:
                self._check_approvals()
                if wake_flag.is_file():
                    wake_flag.unlink(missing_ok=True)
                    self.show_window()
                interval = 12.0 if not self._window_visible else (2.5 if self._current_tab == "总览与控制" else 5.0)
                now = time.time()
                if now - last_probe >= interval:
                    last_probe = now
                    self._refresh_once()
            except Exception as exc:
                qt_core.log_warn("poll_loop", exc)
            self._stop_event.wait(0.5)


    def run(self) -> int:
        app = QApplication.instance()
        return app.exec() if app is not None else 0



_FAULT_LOG_FH: Any = None


def main() -> int:
    global _FAULT_LOG_FH
    if sys.stdout is None or sys.stderr is None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _tlog = qt_core.RotatingTextStream(LOG_DIR / "tray.log", max_bytes=2 * 1024 * 1024)
        if sys.stdout is None:
            sys.stdout = _tlog
        if sys.stderr is None:
            sys.stderr = _tlog

    try:
        import faulthandler

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _FAULT_LOG_FH = open(LOG_DIR / "tray_crash.log", "a", encoding="utf-8", buffering=1)
        faulthandler.enable(file=_FAULT_LOG_FH, all_threads=True)
    except Exception:
        pass

    if not qt_core.acquire_singleton():
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        (LOG_DIR / "show_window.flag").write_text("1", encoding="utf-8")
        return 0

    sys.excepthook = qt_core.log_ui_exception
    threading.excepthook = lambda args: qt_core.log_warn(
        f"thread:{getattr(args.thread, 'name', '?')}",
        args.exc_value or RuntimeError("thread_error"),
    )
    qt_core.set_windows_app_id()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(qt_core.DARK_QSS)
    app.setWindowIcon(qt_core.load_app_icon())

    minimized = "--minimized" in sys.argv
    win = WinControlDesktopApp(start_minimized=minimized)
    rc = app.exec()
    del win
    return rc


if __name__ == "__main__":
    sys.exit(main())
