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

# Public compatibility aliases referenced by existing tests/scripts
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

LOCAL_AGENT_ROWS: list[tuple[str, str, str, bool]] = [
    ("antigravity", "Antigravity", "原生 Skill (~/.gemini/config/skills/wincontrol*/ · /wincontrol)", True),
    ("codex", "Codex CLI", "原生 Skill ($CODEX_HOME/skills/wincontrol*/ · $wincontrol)", True),
    ("claude", "Claude Code", "原生 Skill (~/.claude/skills/wincontrol*/ · /wincontrol)", True),
    ("trae", "TRAE CN", "原生 Skill (~/.trae-cn/skills/wincontrol*/ · /wincontrol)", True),
    ("workbuddy", "WorkBuddy", "原生 Skill (~/.workbuddy/skills/wincontrol*/ · /wincontrol)", False),
]


class WinControlDesktopApp(QMainWindow):
    """Main Qt 6 cockpit window + integrated native QSystemTrayIcon."""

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
        self._activity_filter: str = "all"
        self._last_activity_sig: str = ""
        self._last_delegate_hosts_sig: str = ""
        self._last_delegate_acc_sig: str = ""
        self._last_unclaimed_sig: str = ""
        self._last_tray_sig: tuple[Any, ...] | None = None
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

        self.setWindowTitle("WinControl MCP 控制台 v0.5.4")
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

    # ------------------------------------------------------------------
    # Window lifecycle
    # ------------------------------------------------------------------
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
        menu.addAction("停止服务").triggered.connect(lambda: self._bg_action("stop"))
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

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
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
        self._default_subtitle = "统一双工桌面引擎 v0.5.4 · Qt 6 原生渲染 · 零拖影"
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

        self.lbl_mcp = QLabel("MCP (8767): 检测中...")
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
            self._refresh_logs()
        elif name in ("总览与控制", "账号与接入"):
            if self._last_state:
                self._render_unified_views(
                    self._last_state.get("cfg") or qt_core.read_cfg(),
                    self._last_state,
                    dict(self._delegate_snap),
                    list(self._delegate_probe),
                    list(self._delegate_hosts),
                )
            threading.Thread(target=self._refresh_once, daemon=True).start()

    # ------------------------------------------------------------------
    # Tab 1: 总览与控制
    # ------------------------------------------------------------------
    def _build_control_tab(self, parent: QWidget) -> None:
        lay = QVBoxLayout(parent)
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(8)

        ctrl = QFrame()
        ctrl.setProperty("role", "card")
        cl = QVBoxLayout(ctrl)
        cl.setContentsMargins(14, 10, 14, 10)
        cl.setSpacing(8)

        # Security profile row
        r1 = QHBoxLayout()
        lp = QLabel("安全权限档位")
        lp.setProperty("section", "true")
        r1.addWidget(lp)
        self.lbl_prof_hint = QLabel(PROFILE_HINTS["L1"])
        self.lbl_prof_hint.setProperty("muted", "true")
        r1.addWidget(self.lbl_prof_hint, 1)
        self.btn_lease = QPushButton("L3 临时 15分")
        self.btn_lease.setProperty("variant", "teal")
        self.btn_lease.setMinimumWidth(116)
        self.btn_lease.clicked.connect(self._on_btn_lease_click)
        r1.addWidget(self.btn_lease)
        cl.addLayout(r1)

        prof_row = QHBoxLayout()
        prof_row.setSpacing(6)
        self._prof_btns: dict[str, QPushButton] = {}
        for code in ("L0", "L1", "L2", "L3"):
            b = QPushButton(PROFILES[code])
            b.setProperty("variant", "seg_active" if code == "L1" else "seg")
            b.clicked.connect(lambda _=False, c=code: self._set_profile(c))
            prof_row.addWidget(b, 1)
            self._prof_btns[code] = b
        cl.addLayout(prof_row)

        # UI Remote row
        r2 = QHBoxLayout()
        lu = QLabel("桌面遥控 Remote")
        lu.setProperty("section", "true")
        r2.addWidget(lu)
        luh = QLabel("Observe 仅观察截图；Control 租约内可点击输入，随时可急停")
        luh.setProperty("muted", "true")
        r2.addWidget(luh, 1)
        self.btn_ui_lease = QPushButton("遥控 15分")
        self.btn_ui_lease.setProperty("variant", "purple")
        self.btn_ui_lease.setMinimumWidth(116)
        self.btn_ui_lease.clicked.connect(self._on_btn_ui_lease_click)
        r2.addWidget(self.btn_ui_lease)
        cl.addLayout(r2)

        ui_row = QHBoxLayout()
        ui_row.setSpacing(6)
        self._ui_btns: dict[str, QPushButton] = {}
        for code in ("off", "observe", "control"):
            b = QPushButton(UI_MODES[code])
            b.setProperty("variant", "seg_active" if code == "off" else "seg")
            b.clicked.connect(lambda _=False, c=code: self._set_ui_mode(c))
            ui_row.addWidget(b, 1)
            self._ui_btns[code] = b
        cl.addLayout(ui_row)

        # Single delegate master switch + quick actions
        r3 = QFrame()
        r3.setProperty("role", "subcard")
        r3l = QHBoxLayout(r3)
        r3l.setContentsMargins(10, 8, 10, 8)
        r3l.setSpacing(10)

        self.chk_delegate_home = QCheckBox("省额委派模式")
        self.chk_delegate_home.setStyleSheet("font-weight: 700;")
        self.chk_delegate_home.clicked.connect(lambda: self._apply_delegate_enabled(self.chk_delegate_home.isChecked()))
        r3l.addWidget(self.chk_delegate_home)

        self.lbl_delegate_home_hint = QLabel("检测中...")
        self.lbl_delegate_home_hint.setProperty("muted", "true")
        r3l.addWidget(self.lbl_delegate_home_hint, 1)

        self.chk_approval = QCheckBox("提权弹窗确认")
        self.chk_approval.clicked.connect(self._toggle_interactive_approval)
        r3l.addWidget(self.chk_approval)

        b_ws = QPushButton("打开工作区")
        b_ws.clicked.connect(self._open_default_workspace)
        r3l.addWidget(b_ws)

        self.btn_checkpoints = QPushButton("文件撤回 / 快照")
        self.btn_checkpoints.setProperty("variant", "primary")
        self.btn_checkpoints.clicked.connect(self._open_checkpoints_dialog)
        r3l.addWidget(self.btn_checkpoints)

        b_smoke = QPushButton("▶ 发测试任务")
        b_smoke.setProperty("variant", "green")
        b_smoke.clicked.connect(self._run_smoke_delegate_task)
        r3l.addWidget(b_smoke)
        cl.addWidget(r3)
        lay.addWidget(ctrl)

        # Live Activity Stream
        feed = QFrame()
        feed.setProperty("role", "card")
        fl = QVBoxLayout(feed)
        fl.setContentsMargins(12, 10, 12, 10)
        fl.setSpacing(6)

        fh = QHBoxLayout()
        lf = QLabel("实时活动流")
        lf.setProperty("section", "true")
        fh.addWidget(lf)
        self._activity_filter_btns: dict[str, QPushButton] = {}
        for f_code, f_lbl in [("all", "全部"), ("forward", "正向控本机"), ("delegate", "反向委派")]:
            bf = QPushButton(f_lbl)
            bf.setFixedHeight(26)
            bf.setProperty("variant", "seg_active" if f_code == "all" else "seg")
            bf.clicked.connect(lambda _=False, c=f_code: self._switch_activity_filter(c))
            fh.addWidget(bf)
            self._activity_filter_btns[f_code] = bf
        fh.addStretch(1)

        b_ref = QPushButton("刷新")
        b_ref.setFixedHeight(26)
        b_ref.clicked.connect(self._refresh_delegate_async)
        fh.addWidget(b_ref)

        self.btn_stop_beta_loop = QPushButton("中止闭环")
        self.btn_stop_beta_loop.setFixedHeight(26)
        self.btn_stop_beta_loop.setProperty("variant", "danger")
        self.btn_stop_beta_loop.clicked.connect(self._stop_active_beta_loop)
        self.btn_stop_beta_loop.setVisible(False)
        fh.addWidget(self.btn_stop_beta_loop)

        b_clr = QPushButton("清理离线")
        b_clr.setFixedHeight(26)
        b_clr.clicked.connect(self._clear_offline_clients)
        fh.addWidget(b_clr)
        fl.addLayout(fh)

        self.activity_box = QTextEdit()
        self.activity_box.setReadOnly(True)
        self.activity_box.setFont(QFont("Microsoft YaHei UI", 10))
        fl.addWidget(self.activity_box, 1)
        lay.addWidget(feed, 1)

    # ------------------------------------------------------------------
    # Tab 2: 账号与接入
    # ------------------------------------------------------------------
    def _build_accounts_tab(self, parent: QWidget) -> None:
        outer = QVBoxLayout(parent)
        outer.setContentsMargins(0, 2, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        inner.setProperty("role", "flat")
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(2, 2, 6, 4)
        lay.setSpacing(10)

        # Card 1: Gemini Accounts
        acc_card = QFrame()
        acc_card.setProperty("role", "card")
        al = QVBoxLayout(acc_card)
        al.setContentsMargins(12, 10, 12, 10)
        al.setSpacing(6)

        ah = QHBoxLayout()
        la = QLabel("① 我的 Gemini 账号（同一账号同时支持「正向控本机」与「反向省额委派」）")
        la.setProperty("section", "true")
        ah.addWidget(la, 1)
        b_add = QPushButton("+ 添加账号")
        b_add.setProperty("variant", "primary")
        b_add.clicked.connect(lambda: self._open_account_editor(None))
        ah.addWidget(b_add)
        b_sk = QPushButton("Web Skills")
        b_sk.setProperty("variant", "teal")
        b_sk.clicked.connect(lambda: self._open_skills_manager(""))
        ah.addWidget(b_sk)
        b_rf = QPushButton("刷新状态")
        b_rf.clicked.connect(self._refresh_delegate_async)
        ah.addWidget(b_rf)
        al.addLayout(ah)

        self.acc_rows_lay = QVBoxLayout()
        self.acc_rows_lay.setSpacing(6)
        al.addLayout(self.acc_rows_lay)

        tip = QLabel("提示：Google 要求开启 Gemini 历史记录（Activity）才能使用满血 Helium/Neon 模型；建议在网页端关闭「记忆」防多项目串味。")
        tip.setProperty("subtle", "true")
        tip.setWordWrap(True)
        al.addWidget(tip)

        self.unclaimed_box = QWidget()
        self.unclaimed_box.setProperty("role", "flat")
        self.unclaimed_lay = QVBoxLayout(self.unclaimed_box)
        self.unclaimed_lay.setContentsMargins(0, 0, 0, 0)
        self.unclaimed_lay.setSpacing(4)
        self.unclaimed_box.setVisible(False)
        al.addWidget(self.unclaimed_box)

        # Single source of truth strip linking to「系统设置 → 让 Gemini 帮忙」
        pbar = QFrame()
        pbar.setProperty("role", "subcard")
        pl = QVBoxLayout(pbar)
        pl.setContentsMargins(10, 7, 10, 7)
        pl.setSpacing(2)
        pr = QHBoxLayout()
        init_preset = delegate_cli.normalize_session_preset(
            ((qt_core.read_cfg().get("delegate") or {}).get("default_session_preset")), allow_inherit=False
        )
        plain_init = settings_presets.SESSION_PRESET_PLAIN[init_preset]
        self.lbl_acc_preset_status = QLabel(f"平时怎么让 Gemini 帮忙：{plain_init['label']}")
        self.lbl_acc_preset_status.setStyleSheet("font-weight: 700;")
        pr.addWidget(self.lbl_acc_preset_status, 1)
        b_jump = QPushButton("去修改 →")
        b_jump.setFixedHeight(24)
        b_jump.clicked.connect(lambda: self._jump_to_settings_category("delegate"))
        pr.addWidget(b_jump)
        pl.addLayout(pr)
        self.lbl_preset_desc = QLabel(plain_init["desc"])
        self.lbl_preset_desc.setProperty("muted", "true")
        self.lbl_preset_desc.setWordWrap(True)
        pl.addWidget(self.lbl_preset_desc)
        al.addWidget(pbar)
        lay.addWidget(acc_card)

        # Card 2: Local AI Tools
        host_card = QFrame()
        host_card.setProperty("role", "card")
        hl = QVBoxLayout(host_card)
        hl.setContentsMargins(12, 10, 12, 10)
        hl.setSpacing(6)

        hh = QHBoxLayout()
        lh = QLabel("② 本地 AI 工具接入（一键全局开关 · 支持单项目隔离 · 随时无痕回滚）")
        lh.setProperty("section", "true")
        hh.addWidget(lh, 1)
        b_oth = QPushButton("+ Cursor / 其他（单项目）")
        b_oth.clicked.connect(self._choose_other_agent_rule)
        hh.addWidget(b_oth)
        hl.addLayout(hh)

        hnote = QLabel("全局开关只写入官方原生按需 Skill 文件（零污染配置文件）；反向委派期间自动临时放行当前项目，任务结束收回。")
        hnote.setProperty("subtle", "true")
        hnote.setWordWrap(True)
        hl.addWidget(hnote)

        self._local_agent_checks = {}
        self._local_agent_widgets = {}
        for ag_key, ag_title, ag_desc, supports_proj in LOCAL_AGENT_ROWS:
            row = QFrame()
            row.setProperty("role", "subcard")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(10, 7, 10, 7)
            rl.setSpacing(8)

            ln = QLabel(ag_title)
            ln.setMinimumWidth(92)
            ln.setStyleSheet("font-weight: 700;")
            rl.addWidget(ln)

            ls = QLabel("○ 检测中...")
            ls.setProperty("muted", "true")
            ls.setMinimumWidth(148)
            rl.addWidget(ls)

            ld = QLabel(ag_desc)
            ld.setProperty("subtle", "true")
            rl.addWidget(ld, 1)

            chk = QCheckBox("全局")
            chk.clicked.connect(lambda _=False, k=ag_key: self._toggle_global_agent_switch(k))
            rl.addWidget(chk)
            self._local_agent_checks[ag_key] = chk

            b_act = QPushButton("验证")
            b_act.setProperty("variant", "sky")
            b_act.setFixedHeight(25)
            b_act.setMinimumWidth(72)
            b_act.setEnabled(False)
            b_act.clicked.connect(lambda _=False, k=ag_key: self._handle_global_agent_action(k))
            rl.addWidget(b_act)

            b_open = QPushButton("看 Skill")
            b_open.setFixedHeight(25)
            b_open.setEnabled(False)
            b_open.clicked.connect(lambda _=False, k=ag_key: self._open_global_agent_rule(k))
            rl.addWidget(b_open)

            if supports_proj:
                b_proj = QPushButton("+ 单项目")
                b_proj.setFixedHeight(25)
                b_proj.clicked.connect(lambda _=False, k=ag_key: self._install_host_rule_ui(k, force_scope="project"))
                rl.addWidget(b_proj)
            else:
                lp = QLabel("仅全局")
                lp.setProperty("subtle", "true")
                lp.setMinimumWidth(68)
                lp.setAlignment(Qt.AlignmentFlag.AlignCenter)
                rl.addWidget(lp)

            self._local_agent_widgets[ag_key] = {
                "status": ls,
                "action_btn": b_act,
                "open_btn": b_open,
                "action_mode": "verify",
            }
            hl.addWidget(row)

        self.proj_hosts_box = QWidget()
        self.proj_hosts_box.setProperty("role", "flat")
        self.proj_hosts_lay = QVBoxLayout(self.proj_hosts_box)
        self.proj_hosts_lay.setContentsMargins(0, 4, 0, 0)
        self.proj_hosts_lay.setSpacing(4)
        self.proj_hosts_box.setVisible(False)
        hl.addWidget(self.proj_hosts_box)
        lay.addWidget(host_card)
        lay.addStretch(1)

        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

    # ------------------------------------------------------------------
    # Tab 3: 实时日志
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # Tab 4: 系统设置 V2 (6 Zero-Scroll Categories + Plain Language + Presets)
    # ------------------------------------------------------------------
    def _build_settings_tab(self, parent: QWidget) -> None:
        lay = QVBoxLayout(parent)
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(8)

        # Top one-click habit preset bar (never touches credentials/domains/folders/paths)
        top_bar = QFrame()
        top_bar.setProperty("role", "card")
        tl = QHBoxLayout(top_bar)
        tl.setContentsMargins(14, 10, 14, 10)
        tl.setSpacing(10)

        tc = QVBoxLayout()
        tc.setSpacing(2)
        lt = QLabel("一键选个使用习惯")
        lt.setProperty("section", "true")
        tc.addWidget(lt)
        self.lbl_scene_desc = QLabel(settings_presets.SCENE_PRESETS["daily"]["desc"])
        self.lbl_scene_desc.setProperty("muted", "true")
        tc.addWidget(self.lbl_scene_desc)
        tl.addLayout(tc, 1)

        self.opt_scene_preset = QComboBox()
        self.opt_scene_preset.setMinimumWidth(220)
        self.opt_scene_preset.addItems(
            [v["label"] for v in settings_presets.SCENE_PRESETS.values()] + [settings_presets.SCENE_CUSTOM_LABEL]
        )
        self.opt_scene_preset.currentTextChanged.connect(self._on_scene_preset_selected)
        tl.addWidget(self.opt_scene_preset)
        lay.addWidget(top_bar)

        # Body: left 6-category nav + right QStackedWidget
        body = QHBoxLayout()
        body.setSpacing(8)

        nav = QFrame()
        nav.setProperty("role", "card")
        nav.setFixedWidth(168)
        nl = QVBoxLayout(nav)
        nl.setContentsMargins(8, 10, 8, 10)
        nl.setSpacing(4)
        self._settings_nav_btns: dict[str, QPushButton] = {}
        for idx, (cat_key, cat_title, _cat_hint) in enumerate(settings_presets.SETTINGS_CATEGORIES):
            btn = QPushButton(cat_title)
            btn.setProperty("variant", "nav_active" if idx == 0 else "nav")
            btn.clicked.connect(lambda _=False, k=cat_key: self._switch_settings_category(k))
            nl.addWidget(btn)
            self._settings_nav_btns[cat_key] = btn
        nl.addStretch(1)
        tip = QLabel("所有设置都在这里\n改完点右下角保存")
        tip.setProperty("subtle", "true")
        nl.addWidget(tip)
        body.addWidget(nav)

        host = QFrame()
        host.setProperty("role", "panel")
        hl = QVBoxLayout(host)
        hl.setContentsMargins(0, 0, 0, 0)
        self.settings_stack = QStackedWidget()
        hl.addWidget(self.settings_stack)
        body.addWidget(host, 1)
        lay.addLayout(body, 1)

        self._settings_pages: dict[str, QWidget] = {}
        for cat_key, cat_title, cat_hint in settings_presets.SETTINGS_CATEGORIES:
            page = QWidget()
            page.setProperty("role", "flat")
            pl = QVBoxLayout(page)
            pl.setContentsMargins(18, 14, 18, 14)
            pl.setSpacing(10)
            ct = QLabel(cat_title)
            ct.setProperty("cat_title", "true")
            pl.addWidget(ct)
            ch = QLabel(cat_hint)
            ch.setProperty("muted", "true")
            pl.addWidget(ch)
            self._settings_pages[cat_key] = page
            self.settings_stack.addWidget(page)

        self._build_cat_conn(self._settings_pages["conn"].layout())
        self._build_cat_safety(self._settings_pages["safety"].layout())
        self._build_cat_delegate(self._settings_pages["delegate"].layout())
        self._build_cat_media(self._settings_pages["media"].layout())
        self._build_cat_beta(self._settings_pages["beta"].layout())
        self._build_cat_tools(self._settings_pages["tools"].layout())

        # Footer save bar
        footer = QFrame()
        footer.setProperty("role", "card")
        fl = QHBoxLayout(footer)
        fl.setContentsMargins(14, 8, 14, 8)
        self.lbl_dirty = QLabel("当前设置已生效")
        self.lbl_dirty.setProperty("muted", "true")
        fl.addWidget(self.lbl_dirty, 1)
        self.btn_save_hot = QPushButton("保存配置")
        self.btn_save_hot.setProperty("variant", "primary")
        self.btn_save_hot.setMinimumWidth(96)
        self.btn_save_hot.clicked.connect(lambda: self._save_cfg(False))
        fl.addWidget(self.btn_save_hot)
        self.btn_save_restart = QPushButton("保存并重启")
        self.btn_save_restart.setMinimumWidth(110)
        self.btn_save_restart.clicked.connect(lambda: self._save_cfg(True))
        fl.addWidget(self.btn_save_restart)
        lay.addWidget(footer)

    def _build_cat_conn(self, pl: QVBoxLayout) -> None:
        self._conn_force_chooser = False
        self.conn_stack = QStackedWidget()
        pl.addWidget(self.conn_stack, 1)

        # ---- View 0: Unconfigured / 3-Path Chooser ----
        p_choose = QWidget()
        p_choose.setProperty("role", "flat")
        cl = QVBoxLayout(p_choose)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(10)

        banner = QFrame()
        banner.setProperty("role", "subcard")
        bl = QHBoxLayout(banner)
        bl.setContentsMargins(12, 10, 12, 10)
        bl.setSpacing(8)
        self.lbl_conn_chooser_hdr = QLabel(
            "尚未打通公网连接 — Gemini 运行在云端，请任选下方一种免费方式把本机连出去（无需公网 IP，也不用改路由器）。"
        )
        self.lbl_conn_chooser_hdr.setWordWrap(True)
        self.lbl_conn_chooser_hdr.setStyleSheet("color: #e2e8f0; font-weight: 600;")
        bl.addWidget(self.lbl_conn_chooser_hdr, 1)
        self.btn_conn_back_from_chooser = QPushButton("← 返回当前连接")
        self.btn_conn_back_from_chooser.setVisible(False)
        self.btn_conn_back_from_chooser.clicked.connect(self._exit_conn_chooser)
        bl.addWidget(self.btn_conn_back_from_chooser)
        cl.addWidget(banner)

        cards_row = QHBoxLayout()
        cards_row.setSpacing(10)

        def _make_path_card(
            title: str,
            badge: str,
            badge_col: str,
            desc: str,
            btn_text: str,
            btn_variant: str,
            cb: Any,
        ) -> QFrame:
            card = QFrame()
            card.setProperty("role", "subcard")
            vl = QVBoxLayout(card)
            vl.setContentsMargins(12, 12, 12, 12)
            vl.setSpacing(6)
            lb = QLabel(badge)
            lb.setStyleSheet(f"color: {badge_col}; font-size: 11px; font-weight: 700;")
            vl.addWidget(lb)
            lt = QLabel(title)
            lt.setProperty("section", "true")
            lt.setWordWrap(True)
            vl.addWidget(lt)
            ld = QLabel(desc)
            ld.setProperty("muted", "true")
            ld.setWordWrap(True)
            vl.addWidget(ld, 1)
            btn = QPushButton(btn_text)
            btn.setProperty("variant", btn_variant)
            btn.setMinimumHeight(30)
            btn.clicked.connect(cb)
            vl.addWidget(btn)
            return card

        cards_row.addWidget(
            _make_path_card(
                "Tailscale 免费永久地址",
                "无域名推荐 · 永久固定",
                "#38bdf8",
                "官方免费送专属 https://xxx.ts.net 固定网址，重启电脑不变，程序自动检测引导。",
                "开始向导 →",
                "primary",
                self._open_tailscale_wizard,
            ),
            1,
        )
        cards_row.addWidget(
            _make_path_card(
                "Cloudflare 临时体验",
                "免注册 · 10 秒可用",
                "#fbbf24",
                "零账号立刻生成临时 HTTPS 网址试玩；电脑重启后地址会变，仅适合快速尝鲜。",
                "10 秒开启体验",
                "sky",
                self._open_quick_tunnel_wizard,
            ),
            1,
        )
        cards_row.addWidget(
            _make_path_card(
                "Cloudflare 域名全自动",
                "自有域名 · 零后台操作",
                "#22c55e",
                "浏览器点一下授权，程序自动创建隧道、绑定 DNS 并启动，不用进网页后台填表。",
                "全自动配置 →",
                "green",
                self._open_cf_auto_wizard,
            ),
            1,
        )
        cl.addLayout(cards_row)

        legacy_strip = QFrame()
        legacy_strip.setProperty("role", "itemcard")
        lsl = QHBoxLayout(legacy_strip)
        lsl.setContentsMargins(12, 8, 12, 8)
        lbl_ls = QLabel("已有旧版配置（Tunnel Token / 自定义反代域名）或想直接管理访问口令？")
        lbl_ls.setProperty("muted", "true")
        lsl.addWidget(lbl_ls, 1)
        self.btn_open_manual_from_unconf = QPushButton("老配置 / 手动填写 ▸")
        self.btn_open_manual_from_unconf.clicked.connect(lambda: self._show_conn_manual_view(True))
        lsl.addWidget(self.btn_open_manual_from_unconf)
        cl.addWidget(legacy_strip)
        cl.addStretch(1)
        self._conn_page_unconfigured = p_choose
        self.conn_stack.addWidget(p_choose)

        # ---- View 1: Configured Overview ----
        p_conf = QWidget()
        p_conf.setProperty("role", "flat")
        fl = QVBoxLayout(p_conf)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(10)

        # Card A: Read-only Endpoint Result Card
        ep_card = QFrame()
        ep_card.setProperty("role", "subcard")
        epl = QVBoxLayout(ep_card)
        epl.setContentsMargins(12, 10, 12, 10)
        epl.setSpacing(6)
        ep_hdr = QHBoxLayout()
        lbl_ep_t = QLabel("给 Gemini 填的连接地址")
        lbl_ep_t.setProperty("section", "true")
        ep_hdr.addWidget(lbl_ep_t)
        lbl_ep_s = QLabel("（自动拼好 · 只读，直接复制填进 Gemini 即可）")
        lbl_ep_s.setProperty("muted", "true")
        ep_hdr.addWidget(lbl_ep_s, 1)
        epl.addLayout(ep_hdr)

        ep_row = QHBoxLayout()
        ep_row.setSpacing(6)
        self.ent_endpoint = QLineEdit()
        self.ent_endpoint.setReadOnly(True)
        self.ent_endpoint.setPlaceholderText("尚未配置公网地址")
        self.ent_endpoint.setFont(QFont("Consolas", 10))
        ep_row.addWidget(self.ent_endpoint, 1)
        b_cp = QPushButton("复制地址")
        b_cp.setProperty("variant", "sky")
        b_cp.clicked.connect(self._copy_endpoint)
        ep_row.addWidget(b_cp)
        self.btn_test_conn = QPushButton("测试连通性")
        self.btn_test_conn.clicked.connect(self._test_public_connectivity)
        ep_row.addWidget(self.btn_test_conn)
        epl.addLayout(ep_row)

        self.lbl_conn_health = QLabel("")
        self.lbl_conn_health.setProperty("muted", "true")
        self.lbl_conn_health.setWordWrap(True)
        self.lbl_conn_health.setVisible(False)
        epl.addWidget(self.lbl_conn_health)

        self.conn_quick_warn = QFrame()
        self.conn_quick_warn.setProperty("role", "warnbanner")
        qwl = QHBoxLayout(self.conn_quick_warn)
        qwl.setContentsMargins(10, 6, 10, 6)
        qwl.setSpacing(8)
        lq = QLabel("⚠ 当前为临时体验地址：重启电脑后会变化，长期用建议切换永久方案。")
        lq.setStyleSheet("color: #ffedd5; font-size: 11px; font-weight: 600;")
        lq.setWordWrap(True)
        qwl.addWidget(lq, 1)
        b_up = QPushButton("升级为永久地址")
        b_up.setProperty("variant", "amber")
        b_up.clicked.connect(self._open_tailscale_wizard)
        qwl.addWidget(b_up)
        self.conn_quick_warn.setVisible(False)
        epl.addWidget(self.conn_quick_warn)
        fl.addWidget(ep_card)

        # Card B: Active Mode Status & Watchdog
        st_card = QFrame()
        st_card.setProperty("role", "subcard")
        stl = QVBoxLayout(st_card)
        stl.setContentsMargins(12, 10, 12, 10)
        stl.setSpacing(8)

        sr1 = QHBoxLayout()
        sr1.setSpacing(8)
        self.lbl_conn_mode_badge = QLabel("当前方式：未配置")
        self.lbl_conn_mode_badge.setProperty("section", "true")
        sr1.addWidget(self.lbl_conn_mode_badge, 1)
        self.lbl_conn_live_dot = QLabel("● 检测中")
        self.lbl_conn_live_dot.setStyleSheet("color: #94a3b8; font-weight: 700; font-size: 12px;")
        sr1.addWidget(self.lbl_conn_live_dot)
        stl.addLayout(sr1)

        sr2 = QHBoxLayout()
        sr2.setSpacing(6)
        b_sw = QPushButton("更换连接方式")
        b_sw.clicked.connect(self._show_conn_chooser)
        sr2.addWidget(b_sw)
        self.btn_conn_action = QPushButton("重连隧道")
        self.btn_conn_action.clicked.connect(self._reconnect_tunnel_manual)
        sr2.addWidget(self.btn_conn_action)
        b_disc = QPushButton("断开连接")
        b_disc.setProperty("variant", "danger")
        b_disc.clicked.connect(self._disconnect_current_tunnel)
        sr2.addWidget(b_disc)
        sr2.addStretch(1)
        stl.addLayout(sr2)

        self.chk_tunnel_watchdog = QCheckBox("网络断开时自动重连（立刻生效）")
        self.chk_tunnel_watchdog.setStyleSheet("font-weight: 700;")
        self.chk_tunnel_watchdog.clicked.connect(lambda: self._mark_dirty(restart=False))
        stl.addWidget(self.chk_tunnel_watchdog)
        self.lbl_conn_watchdog_note = QLabel(
            "换网络或公网突然打不开时，后台会自动帮你重启隧道并重连，不用手动点按钮；电脑本地服务不受影响。"
        )
        self.lbl_conn_watchdog_note.setProperty("muted", "true")
        self.lbl_conn_watchdog_note.setWordWrap(True)
        stl.addWidget(self.lbl_conn_watchdog_note)
        fl.addWidget(st_card)

        # Card C: Compact Security & Legacy Manual Config Strip
        sec_strip = QFrame()
        sec_strip.setProperty("role", "itemcard")
        scl = QHBoxLayout(sec_strip)
        scl.setContentsMargins(12, 8, 12, 8)
        scl.setSpacing(6)
        self.lbl_conn_bearer_mask = QLabel("访问口令：已自动保护连接")
        self.lbl_conn_bearer_mask.setProperty("muted", "true")
        scl.addWidget(self.lbl_conn_bearer_mask, 1)
        b_rg = QPushButton("换新口令")
        b_rg.clicked.connect(self._regen_bearer)
        scl.addWidget(b_rg)
        self.btn_open_manual_from_conf = QPushButton("老配置 / 手动填写 ▸")
        self.btn_open_manual_from_conf.clicked.connect(lambda: self._show_conn_manual_view(True))
        scl.addWidget(self.btn_open_manual_from_conf)
        fl.addWidget(sec_strip)
        fl.addStretch(1)
        self._conn_page_configured = p_conf
        self.conn_stack.addWidget(p_conf)

        # ---- View 2: Legacy / Manual Config Sub-View ----
        p_man = QWidget()
        p_man.setProperty("role", "flat")
        ml = QVBoxLayout(p_man)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(10)

        m_hdr = QHBoxLayout()
        m_hdr.setSpacing(8)
        self.btn_back_from_manual = QPushButton("← 返回连接概览")
        self.btn_back_from_manual.clicked.connect(lambda: self._show_conn_manual_view(False))
        m_hdr.addWidget(self.btn_back_from_manual)
        lm_t = QLabel("老配置 / 手动填写（兼容旧版与自定义反代）")
        lm_t.setProperty("section", "true")
        m_hdr.addWidget(lm_t, 1)
        self.lbl_manual_mode_hint = QLabel("")
        self.lbl_manual_mode_hint.setProperty("muted", "true")
        m_hdr.addWidget(self.lbl_manual_mode_hint)
        ml.addLayout(m_hdr)

        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(10)
        g.setColumnStretch(1, 1)

        g.addWidget(QLabel("你的公网访问地址"), 0, 0)
        self.ent_pub = QLineEdit()
        self.ent_pub.setPlaceholderText("https://your-host.example.com")
        self.ent_pub.textEdited.connect(lambda: self._mark_dirty(restart=True))
        self.ent_pub.editingFinished.connect(self._normalize_pub_input)
        g.addWidget(self.ent_pub, 0, 1, 1, 2)

        g.addWidget(QLabel("访问口令"), 1, 0)
        self.ent_bearer = QLineEdit()
        self.ent_bearer.setEchoMode(QLineEdit.EchoMode.Password)
        self.ent_bearer.textEdited.connect(lambda: self._mark_dirty(restart=True))
        g.addWidget(self.ent_bearer, 1, 1)
        br = QHBoxLayout()
        br.setSpacing(4)
        for text, cb in [("查看", self._toggle_bearer), ("复制", lambda: self._copy(self.ent_bearer.text())), ("换新", self._regen_bearer)]:
            b = QPushButton(text)
            b.clicked.connect(cb)
            br.addWidget(b)
        g.addLayout(br, 1, 2)

        g.addWidget(QLabel("隧道连接密钥"), 2, 0)
        self.ent_cf = QLineEdit()
        self.ent_cf.setEchoMode(QLineEdit.EchoMode.Password)
        self.ent_cf.setPlaceholderText("可粘贴 eyJ... 或完整 cloudflared service install 命令，自动提取")
        self.ent_cf.textEdited.connect(self._on_cf_token_edited)
        g.addWidget(self.ent_cf, 2, 1)
        b_cf = QPushButton("查看")
        b_cf.clicked.connect(self._toggle_cf)
        g.addWidget(b_cf, 2, 2)
        ml.addLayout(g)

        note = QLabel(
            "提示：支持直接粘贴完整的 cloudflared 安装命令，程序会自动提取密钥。\n"
            "修改「公网访问地址」「访问口令」或「隧道连接密钥」后，点右下角「保存并重启」生效。"
        )
        note.setProperty("subtle", "true")
        note.setWordWrap(True)
        ml.addWidget(note)
        ml.addStretch(1)
        self._conn_page_manual = p_man
        self.conn_stack.addWidget(p_man)

    def _show_conn_manual_view(self, show: bool) -> None:
        if show:
            self.conn_stack.setCurrentWidget(self._conn_page_manual)
        else:
            self._conn_force_chooser = False
            self._sync_conn_view_from_cfg(qt_core.read_cfg(), force_leave_manual=True)

    def _show_conn_chooser(self) -> None:
        self._conn_force_chooser = True
        self.btn_conn_back_from_chooser.setVisible(True)
        self.lbl_conn_chooser_hdr.setText("选择一种新的公网连接方式（切换时会自动清理旧隧道）：")
        self.conn_stack.setCurrentWidget(self._conn_page_unconfigured)

    def _exit_conn_chooser(self) -> None:
        self._conn_force_chooser = False
        self._sync_conn_view_from_cfg(qt_core.read_cfg())

    def _normalize_pub_input(self) -> None:
        raw = self.ent_pub.text().strip()
        if not raw:
            return
        norm = tunnel_manager.normalize_public_url(raw)
        if norm and norm != raw:
            self.ent_pub.setText(norm)

    def _on_cf_token_edited(self, text: str) -> None:
        cleaned = tunnel_manager.extract_cf_token(text)
        if cleaned and cleaned != text and (" " in text or "--token" in text or "install" in text.lower()):
            self.ent_cf.blockSignals(True)
            self.ent_cf.setText(cleaned)
            self.ent_cf.blockSignals(False)
            self._set_subtitle_flash("已自动从粘贴命令中提取 Cloudflare 隧道密钥", color="#22c55e", auto_restore_sec=4.0)
        self._mark_dirty(restart=True)

    def _sync_conn_view_from_cfg(self, cfg: dict[str, Any], *, force_leave_manual: bool = False) -> None:
        mode = tunnel_manager.infer_tunnel_mode(cfg)
        pub = str(cfg.get("public_url", "") or "").strip()
        tok = str(cfg.get("bearer_token", "") or "").strip()
        ep = f"{pub.rstrip('/')}/s/{tok}/mcp" if (pub and tok) else ""

        self.ent_endpoint.setText(ep)
        mode_lbl = tunnel_manager.TUNNEL_MODE_LABELS.get(mode, mode)
        self.lbl_manual_mode_hint.setText(f"当前模式：{mode_lbl}")
        self.lbl_conn_mode_badge.setText(f"{mode_lbl} · {pub}" if pub else f"当前方式：{mode_lbl}")
        self.conn_quick_warn.setVisible(mode == "cf_quick")

        if tok:
            masked = f"{tok[:6]}••••••{tok[-4:]}" if len(tok) > 12 else "••••••"
            self.lbl_conn_bearer_mask.setText(f"访问口令：{masked}（已自动拼入上方连接地址）")
        else:
            self.lbl_conn_bearer_mask.setText("访问口令：未设置（点右侧换新自动生成）")

        wd_supported = mode in ("cf_token", "cf_named_local")
        self.chk_tunnel_watchdog.setEnabled(wd_supported)
        if wd_supported:
            self.lbl_conn_watchdog_note.setText(
                "换网络或公网突然打不开时，后台会自动帮你重启隧道并重连，不用手动点按钮；电脑本地服务不受影响。"
            )
        elif mode == "tailscale_funnel":
            self.lbl_conn_watchdog_note.setText("Tailscale Funnel 由系统服务后台常驻维护，无需本地重连守护。")
        elif mode == "cf_quick":
            self.lbl_conn_watchdog_note.setText("临时体验隧道不自动重启（重启会更换网址导致 Gemini 断连）。")
        else:
            self.lbl_conn_watchdog_note.setText("当前使用外部自定义公网地址，由外部反代自行维护。")

        act_labels = {
            "cf_token": "重连隧道",
            "cf_named_local": "重连隧道",
            "cf_quick": "重启临时隧道",
            "tailscale_funnel": "检查 / 修复 Funnel",
            "custom_external": "测试连通性",
        }
        self.btn_conn_action.setText(act_labels.get(mode, "重连隧道"))

        if not force_leave_manual and self.conn_stack.currentWidget() is self._conn_page_manual:
            return
        if self._conn_force_chooser:
            return
        if mode == "unconfigured" or not pub:
            self.btn_conn_back_from_chooser.setVisible(False)
            self.lbl_conn_chooser_hdr.setText(
                "尚未打通公网连接 — Gemini 运行在云端，请任选下方一种免费方式把本机连出去（无需公网 IP，也不用改路由器）。"
            )
            self.conn_stack.setCurrentWidget(self._conn_page_unconfigured)
        else:
            self.conn_stack.setCurrentWidget(self._conn_page_configured)

    def _on_wizard_applied(self, _payload: dict[str, Any]) -> None:
        self._conn_force_chooser = False
        self._user_stopped = False
        self.lbl_conn_health.setVisible(False)
        self._load_cfg_to_ui()
        self.conn_stack.setCurrentWidget(self._conn_page_configured)
        threading.Thread(target=self._refresh_once, daemon=True).start()

    def _open_tailscale_wizard(self) -> None:
        dlg = qt_tunnel_wizards.TailscaleWizardDialog(self, self._ui, base_dir=BASE_DIR, on_applied=self._on_wizard_applied)
        dlg.exec()

    def _open_cf_auto_wizard(self) -> None:
        dlg = qt_tunnel_wizards.CloudflareAutoWizardDialog(self, self._ui, base_dir=BASE_DIR, on_applied=self._on_wizard_applied)
        dlg.exec()

    def _open_quick_tunnel_wizard(self) -> None:
        dlg = qt_tunnel_wizards.QuickTunnelDialog(self, self._ui, base_dir=BASE_DIR, on_applied=self._on_wizard_applied)
        dlg.exec()
        if getattr(dlg, "switch_to_tailscale", False):
            self._open_tailscale_wizard()

    def _test_public_connectivity(self) -> None:
        cfg = qt_core.read_cfg()
        pub = str(cfg.get("public_url", "") or "").strip()
        if not pub:
            self._set_subtitle_flash("尚未配置公网访问地址", color="#fbbf24")
            return
        self.btn_test_conn.setEnabled(False)
        self.btn_test_conn.setText("检测中...")
        self.lbl_conn_health.setVisible(True)
        self.lbl_conn_health.setStyleSheet("color: #38bdf8; font-size: 11px;")
        self.lbl_conn_health.setText(f"正在从公网探测 {pub}/health ...")

        def _worker() -> None:
            res = tunnel_manager.check_public_health(pub, timeout=8.0)
            ok = bool(res.get("ok"))
            msg = str(res.get("message_cn") or "")

            def _done() -> None:
                self.btn_test_conn.setEnabled(True)
                self.btn_test_conn.setText("测试连通性")
                col = "#22c55e" if ok else "#fbbf24"
                self.lbl_conn_health.setStyleSheet(f"color: {col}; font-size: 11px; font-weight: 600;")
                self.lbl_conn_health.setText(f"{'✓' if ok else '⚠'} {msg}")
                self._set_subtitle_flash(msg, color=col, auto_restore_sec=6.0)

            self._ui.call(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _disconnect_current_tunnel(self) -> None:
        cfg = qt_core.read_cfg()
        mode = tunnel_manager.infer_tunnel_mode(cfg)
        if mode == "unconfigured":
            return
        mode_lbl = tunnel_manager.TUNNEL_MODE_LABELS.get(mode, mode)
        ans = QMessageBox.question(
            self,
            "确认断开公网连接",
            f"确定断开当前的「{mode_lbl}」连接吗？\n断开后将停止对应的公网映射并回到连接方式选择页（本地 8767 服务不受影响）。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return

        def _worker() -> None:
            tunnel_manager.switch_tunnel_mode_cleanup(mode, "unconfigured", BASE_DIR)
            c = qt_core.read_cfg()
            c["tunnel_mode"] = "unconfigured"
            c["public_url"] = ""
            qt_core.write_cfg(c)
            qt_core.invalidate_cloudflared_cache()
            tunnel_manager.invalidate_tunnel_cache()

            def _done() -> None:
                self._conn_force_chooser = False
                self._load_cfg_to_ui()
                self._set_subtitle_flash("已断开公网连接，可随时重新选择连接方式", color="#fbbf24", auto_restore_sec=5.0)
                threading.Thread(target=self._refresh_once, daemon=True).start()

            self._ui.call(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _build_cat_safety(self, pl: QVBoxLayout) -> None:
        r0 = QHBoxLayout()
        lbl_r = QLabel("允许 AI 访问的文件夹")
        lbl_r.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        r0.addWidget(lbl_r)
        self.txt_roots = QPlainTextEdit()
        self.txt_roots.setFixedHeight(68)
        self.txt_roots.textChanged.connect(lambda: self._mark_dirty(restart=True))
        r0.addWidget(self.txt_roots, 1)
        b_add_r = QPushButton("+ 添加文件夹")
        b_add_r.setProperty("variant", "primary")
        b_add_r.clicked.connect(self._browse_add_root)
        r0.addWidget(b_add_r, 0, Qt.AlignmentFlag.AlignTop)
        pl.addLayout(r0)

        tp_card = QFrame()
        tp_card.setProperty("role", "subcard")
        tpl = QVBoxLayout(tp_card)
        tpl.setContentsMargins(12, 8, 12, 8)
        self.chk_auto_temp_pass = QCheckBox("自动允许正在做的项目文件夹（立刻生效）")
        self.chk_auto_temp_pass.setStyleSheet("font-weight: 700;")
        self.chk_auto_temp_pass.clicked.connect(lambda: self._mark_dirty(restart=False))
        tpl.addWidget(self.chk_auto_temp_pass)
        tpd = QLabel("只在你打开了某个 AI 工具的“全局开关”时生效：在那个项目里临时放行，干完活立刻收回；系统盘和密码文件永远不给碰。")
        tpd.setProperty("muted", "true")
        tpd.setWordWrap(True)
        tpl.addWidget(tpd)
        pl.addWidget(tp_card)

        l2r = QHBoxLayout()
        l2r.addWidget(QLabel("免弹窗可直接运行的程序"))
        self.opt_l2_preset = QComboBox()
        self.opt_l2_preset.setMinimumWidth(210)
        self.opt_l2_preset.addItems(list(settings_presets.L2_PRESETS.keys()) + [settings_presets.CUSTOM_LABEL])
        self.opt_l2_preset.currentTextChanged.connect(self._on_l2_preset_selected)
        l2r.addWidget(self.opt_l2_preset)
        l2h = QLabel("只在「白名单命令」档位生效")
        l2h.setProperty("subtle", "true")
        l2r.addWidget(l2h)
        l2r.addStretch(1)
        pl.addLayout(l2r)

        self._l2_custom_frame = QFrame()
        self._l2_custom_frame.setProperty("role", "subcard")
        l2cl = QVBoxLayout(self._l2_custom_frame)
        l2cl.setContentsMargins(10, 8, 10, 8)
        cg = QGridLayout()
        self._l2_checks: dict[str, QCheckBox] = {}
        for idx, tool in enumerate(COMMON_L2_TOOLS):
            cb = QCheckBox(settings_presets.TOOL_PLAIN_LABELS.get(tool, tool))
            cb.clicked.connect(lambda: self._mark_dirty(restart=False))
            self._l2_checks[tool] = cb
            cg.addWidget(cb, idx // 3, idx % 3)
        l2cl.addLayout(cg)
        self.ent_l2_extra = QLineEdit()
        self.ent_l2_extra.setPlaceholderText("还要加别的程序名？用逗号隔开，比如 godot, node")
        self.ent_l2_extra.textEdited.connect(lambda: self._mark_dirty(restart=False))
        l2cl.addWidget(self.ent_l2_extra)
        self._l2_custom_frame.setVisible(False)
        pl.addWidget(self._l2_custom_frame)

        lim = QHBoxLayout()
        lim.addWidget(QLabel("单次操作最多等"))
        self.opt_sync_timeout = QComboBox()
        self.opt_sync_timeout.addItems(list(settings_presets.SYNC_TIMEOUT_PRESETS.keys()) + [settings_presets.CUSTOM_LABEL])
        self.opt_sync_timeout.currentTextChanged.connect(self._on_sync_timeout_preset_selected)
        lim.addWidget(self.opt_sync_timeout)
        self.ent_timeout = QLineEdit()
        self.ent_timeout.setFixedWidth(56)
        self.ent_timeout.textEdited.connect(lambda: self._mark_dirty(restart=True))
        self.ent_timeout.setVisible(False)
        lim.addWidget(self.ent_timeout)

        lim.addSpacing(14)
        lim.addWidget(QLabel("每次最多回多少字"))
        self.opt_max_out = QComboBox()
        self.opt_max_out.addItems(list(settings_presets.OUTPUT_CHAR_PRESETS.keys()) + [settings_presets.CUSTOM_LABEL])
        self.opt_max_out.currentTextChanged.connect(self._on_max_out_preset_selected)
        lim.addWidget(self.opt_max_out)
        self.ent_max_out = QLineEdit()
        self.ent_max_out.setFixedWidth(68)
        self.ent_max_out.textEdited.connect(lambda: self._mark_dirty(restart=False))
        self.ent_max_out.setVisible(False)
        lim.addWidget(self.ent_max_out)
        lim.addStretch(1)
        pl.addLayout(lim)

        rr = QHBoxLayout()
        self.chk_redaction = QCheckBox("发给 Gemini 之前，自动遮住密码和密钥（推荐）")
        self.chk_redaction.clicked.connect(lambda: self._mark_dirty(restart=False))
        rr.addWidget(self.chk_redaction)
        rr.addStretch(1)
        self.btn_toggle_red_allow = QPushButton("▸ 展开例外文件夹")
        self.btn_toggle_red_allow.clicked.connect(self._toggle_redaction_allow_panel)
        rr.addWidget(self.btn_toggle_red_allow)
        pl.addLayout(rr)

        self._red_allow_frame = QFrame()
        self._red_allow_frame.setProperty("role", "subcard")
        ral = QVBoxLayout(self._red_allow_frame)
        ral.setContentsMargins(10, 8, 10, 8)
        ral.addWidget(QLabel("不用遮挡内容的文件夹（每行一个，一般留空就行）："))
        self.txt_redaction_allow = QPlainTextEdit()
        self.txt_redaction_allow.setFixedHeight(56)
        self.txt_redaction_allow.textChanged.connect(lambda: self._mark_dirty(restart=False))
        ral.addWidget(self.txt_redaction_allow)
        self._red_allow_frame.setVisible(False)
        pl.addWidget(self._red_allow_frame)
        pl.addStretch(1)

    def _build_cat_delegate(self, pl: QVBoxLayout) -> None:
        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(10)
        g.setColumnStretch(1, 1)

        g.addWidget(QLabel("平时怎么让 Gemini 帮忙"), 0, 0)
        self.opt_settings_session_preset = QComboBox()
        self.opt_settings_session_preset.setMinimumWidth(260)
        self.opt_settings_session_preset.addItems([v["label"] for v in settings_presets.SESSION_PRESET_PLAIN.values()])
        self.opt_settings_session_preset.currentTextChanged.connect(self._on_settings_session_preset_selected)
        g.addWidget(self.opt_settings_session_preset, 0, 1, Qt.AlignmentFlag.AlignLeft)
        self.lbl_settings_sp_desc = QLabel(settings_presets.SESSION_PRESET_PLAIN["balanced"]["desc"])
        self.lbl_settings_sp_desc.setProperty("muted", "true")
        self.lbl_settings_sp_desc.setWordWrap(True)
        g.addWidget(self.lbl_settings_sp_desc, 1, 1)

        g.addWidget(QLabel("优先用哪个 Gemini 模型"), 2, 0)
        self.opt_model_preset = QComboBox()
        self.opt_model_preset.setMinimumWidth(260)
        self.opt_model_preset.addItems(list(settings_presets.MODEL_ORDER_PRESETS.keys()) + [settings_presets.CUSTOM_LABEL])
        self.opt_model_preset.currentTextChanged.connect(self._on_model_preset_selected)
        g.addWidget(self.opt_model_preset, 2, 1, Qt.AlignmentFlag.AlignLeft)
        lmh = QLabel("前面那个忙不过来或用不了时，会自动换下一个。")
        lmh.setProperty("subtle", "true")
        g.addWidget(lmh, 3, 1)

        self.ent_model_cands = QLineEdit()
        self.ent_model_cands.setPlaceholderText("用逗号隔开，如: Neon, Helium, Carbon, Hydrogen, Auto")
        self.ent_model_cands.textEdited.connect(lambda: self._mark_dirty(restart=False))
        self.ent_model_cands.setVisible(False)
        g.addWidget(self.ent_model_cands, 4, 1)

        g.addWidget(QLabel("等多久算超时"), 5, 0)
        self.opt_delegate_timeout_preset = QComboBox()
        self.opt_delegate_timeout_preset.setMinimumWidth(260)
        self.opt_delegate_timeout_preset.addItems(list(settings_presets.DELEGATE_TIMEOUT_PRESETS.keys()) + [settings_presets.CUSTOM_LABEL])
        self.opt_delegate_timeout_preset.currentTextChanged.connect(self._on_delegate_timeout_preset_selected)
        g.addWidget(self.opt_delegate_timeout_preset, 5, 1, Qt.AlignmentFlag.AlignLeft)

        self._del_to_custom_frame = QFrame()
        self._del_to_custom_frame.setProperty("role", "subcard")
        dtl = QHBoxLayout(self._del_to_custom_frame)
        dtl.setContentsMargins(10, 8, 10, 8)
        dtl.addWidget(QLabel("等你点确认(秒):"))
        self.ent_human_grace = QLineEdit()
        self.ent_human_grace.setFixedWidth(56)
        self.ent_human_grace.textEdited.connect(lambda: self._mark_dirty(restart=False))
        dtl.addWidget(self.ent_human_grace)
        dtl.addWidget(QLabel("普通对话卡住(秒):"))
        self.ent_idle_timeout = QLineEdit()
        self.ent_idle_timeout.setFixedWidth(56)
        self.ent_idle_timeout.textEdited.connect(lambda: self._mark_dirty(restart=False))
        dtl.addWidget(self.ent_idle_timeout)
        dtl.addWidget(QLabel("复杂任务卡住(秒):"))
        self.ent_task_idle_timeout = QLineEdit()
        self.ent_task_idle_timeout.setFixedWidth(56)
        self.ent_task_idle_timeout.textEdited.connect(lambda: self._mark_dirty(restart=False))
        dtl.addWidget(self.ent_task_idle_timeout)
        dtl.addStretch(1)
        self._del_to_custom_frame.setVisible(False)
        g.addWidget(self._del_to_custom_frame, 6, 0, 1, 2)

        g.addWidget(QLabel("浏览器位置"), 7, 0)
        br = QHBoxLayout()
        self.ent_chrome_path = QLineEdit()
        self.ent_chrome_path.setPlaceholderText("留空就会自动找电脑里的 Chrome / Edge")
        self.ent_chrome_path.textEdited.connect(lambda: self._mark_dirty(restart=False))
        br.addWidget(self.ent_chrome_path, 1)
        b_chr = QPushButton("选择...")
        b_chr.clicked.connect(self._browse_chrome_path)
        br.addWidget(b_chr)
        g.addLayout(br, 7, 1)

        pl.addLayout(g)
        pl.addStretch(1)

    def _build_cat_media(self, pl: QVBoxLayout) -> None:
        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(10)
        g.setColumnStretch(1, 1)

        g.addWidget(QLabel("画出来的图默认存哪"), 0, 0)
        out_r = QHBoxLayout()
        self.ent_img_out_dir = QLineEdit()
        self.ent_img_out_dir.setPlaceholderText("留空就存在当前项目的 outputs/wincontrol_images/ 里")
        self.ent_img_out_dir.textEdited.connect(lambda: self._mark_dirty(restart=False))
        out_r.addWidget(self.ent_img_out_dir, 1)
        b_imgd = QPushButton("选择文件夹")
        b_imgd.clicked.connect(self._browse_img_out_dir)
        out_r.addWidget(b_imgd)
        g.addLayout(out_r, 0, 1)

        self.chk_img_full = QCheckBox("优先存高清原图（不要压缩小图）")
        self.chk_img_full.clicked.connect(lambda: self._mark_dirty(restart=False))
        g.addWidget(self.chk_img_full, 1, 1)

        g.addWidget(QLabel("画图的速度和防限制"), 2, 0)
        self.opt_img_pacing_preset = QComboBox()
        self.opt_img_pacing_preset.setMinimumWidth(260)
        self.opt_img_pacing_preset.addItems(list(settings_presets.IMAGE_PACING_PRESETS.keys()) + [settings_presets.CUSTOM_LABEL])
        self.opt_img_pacing_preset.currentTextChanged.connect(self._on_img_pacing_preset_selected)
        g.addWidget(self.opt_img_pacing_preset, 2, 1, Qt.AlignmentFlag.AlignLeft)

        self._img_custom_frame = QFrame()
        self._img_custom_frame.setProperty("role", "subcard")
        icl = QHBoxLayout(self._img_custom_frame)
        icl.setContentsMargins(10, 8, 10, 8)
        icl.addWidget(QLabel("等一张图最多(秒):"))
        self.ent_img_timeout = QLineEdit()
        self.ent_img_timeout.setFixedWidth(56)
        self.ent_img_timeout.textEdited.connect(lambda: self._mark_dirty(restart=False))
        icl.addWidget(self.ent_img_timeout)
        icl.addWidget(QLabel("全局间隔(秒):"))
        self.ent_media_stagger = QLineEdit()
        self.ent_media_stagger.setFixedWidth(48)
        self.ent_media_stagger.textEdited.connect(lambda: self._mark_dirty(restart=False))
        icl.addWidget(self.ent_media_stagger)
        icl.addWidget(QLabel("同账号间隔(秒):"))
        self.ent_media_acc_interval = QLineEdit()
        self.ent_media_acc_interval.setFixedWidth(48)
        self.ent_media_acc_interval.textEdited.connect(lambda: self._mark_dirty(restart=False))
        icl.addWidget(self.ent_media_acc_interval)
        icl.addStretch(1)
        self._img_custom_frame.setVisible(False)
        g.addWidget(self._img_custom_frame, 3, 0, 1, 2)

        g.addWidget(QLabel("怎么看懂截图和图片"), 4, 0)
        self.opt_vision = QComboBox()
        self.opt_vision.setMinimumWidth(260)
        self.opt_vision.addItems(list(VISION_MODES.values()))
        self.opt_vision.currentTextChanged.connect(self._on_vision_mode_changed)
        g.addWidget(self.opt_vision, 4, 1, Qt.AlignmentFlag.AlignLeft)

        self._vis_api_frame = QFrame()
        self._vis_api_frame.setProperty("role", "subcard")
        vg = QGridLayout(self._vis_api_frame)
        vg.setContentsMargins(10, 8, 10, 8)
        vg.setColumnStretch(1, 1)
        vg.addWidget(QLabel("服务地址"), 0, 0)
        self.ent_vis_url = QLineEdit()
        self.ent_vis_url.setPlaceholderText("如 http://127.0.0.1:11434/v1")
        self.ent_vis_url.textEdited.connect(lambda: self._mark_dirty(restart=False))
        vg.addWidget(self.ent_vis_url, 0, 1, 1, 2)

        vg.addWidget(QLabel("模型名字"), 1, 0)
        self.ent_vis_model = QLineEdit()
        self.ent_vis_model.setPlaceholderText("如 qwen2.5vl:7b 或 gemini-2.5-flash")
        self.ent_vis_model.textEdited.connect(lambda: self._mark_dirty(restart=False))
        vg.addWidget(self.ent_vis_model, 1, 1, 1, 2)

        vg.addWidget(QLabel("API Key"), 2, 0)
        self.ent_vis_key = QLineEdit()
        self.ent_vis_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ent_vis_key.setPlaceholderText("只有云端 Gemini 需要填，保存在你本机")
        self.ent_vis_key.textEdited.connect(lambda: self._mark_dirty(restart=False))
        vg.addWidget(self.ent_vis_key, 2, 1)
        b_vk = QPushButton("查看")
        b_vk.clicked.connect(self._toggle_vis_key)
        vg.addWidget(b_vk, 2, 2)
        self._vis_api_frame.setVisible(False)
        g.addWidget(self._vis_api_frame, 5, 0, 1, 2)

        pl.addLayout(g)
        pl.addStretch(1)

    def _build_cat_beta(self, pl: QVBoxLayout) -> None:
        card = QFrame()
        card.setProperty("role", "betacard")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 12, 14, 12)
        cl.setSpacing(8)

        self.chk_beta_loop = QCheckBox("开启「两边 AI 自动配合干活」（测试功能，默认关）")
        self.chk_beta_loop.setStyleSheet("font-size: 13px; font-weight: 700;")
        self.chk_beta_loop.clicked.connect(self._on_beta_loop_toggled)
        cl.addWidget(self.chk_beta_loop)

        bd = QLabel("支持两种分工：稳妥审查（网页只出主意，本地改代码）；省额主力（网页在独立副本直接改代码，电脑本地独立跑测试并锁住测试文件防改作弊）。关掉开关立刻停。")
        bd.setProperty("muted", "true")
        bd.setWordWrap(True)
        cl.addWidget(bd)

        rr = QHBoxLayout()
        rr.addWidget(QLabel("协作分工"))
        self.opt_beta_role_mode = QComboBox()
        self.opt_beta_role_mode.setMinimumWidth(290)
        self.opt_beta_role_mode.addItems(list(settings_presets.BETA_LOOP_ROLE_MODES.values()))
        self.opt_beta_role_mode.currentTextChanged.connect(lambda: self._mark_dirty(restart=False))
        rr.addWidget(self.opt_beta_role_mode)
        rr.addStretch(1)
        cl.addLayout(rr)

        pr = QHBoxLayout()
        pr.addWidget(QLabel("自动配合几轮"))
        self.opt_beta_preset = QComboBox()
        self.opt_beta_preset.setMinimumWidth(220)
        self.opt_beta_preset.addItems(list(settings_presets.BETA_LOOP_PRESETS.keys()) + [settings_presets.CUSTOM_LABEL])
        self.opt_beta_preset.currentTextChanged.connect(self._on_beta_preset_selected)
        pr.addWidget(self.opt_beta_preset)
        pr.addStretch(1)
        cl.addLayout(pr)

        self._beta_custom_frame = QWidget()
        self._beta_custom_frame.setProperty("role", "flat")
        bcl = QHBoxLayout(self._beta_custom_frame)
        bcl.setContentsMargins(0, 2, 0, 2)
        bcl.addWidget(QLabel("最多来回几轮(1-20):"))
        self.ent_beta_max_rounds = QLineEdit()
        self.ent_beta_max_rounds.setFixedWidth(50)
        self.ent_beta_max_rounds.textEdited.connect(lambda: self._mark_dirty(restart=False))
        bcl.addWidget(self.ent_beta_max_rounds)
        bcl.addSpacing(12)
        bcl.addWidget(QLabel("补充检查最多几轮(0-10):"))
        self.ent_beta_max_ev = QLineEdit()
        self.ent_beta_max_ev.setFixedWidth(50)
        self.ent_beta_max_ev.textEdited.connect(lambda: self._mark_dirty(restart=False))
        bcl.addWidget(self.ent_beta_max_ev)
        bcl.addStretch(1)
        self._beta_custom_frame.setVisible(False)
        cl.addWidget(self._beta_custom_frame)

        self.chk_beta_req_verify = QCheckBox("只有测试真的跑通了，才提前收工")
        self.chk_beta_req_verify.clicked.connect(lambda: self._mark_dirty(restart=False))
        cl.addWidget(self.chk_beta_req_verify)

        br = QHBoxLayout()
        self.btn_install_beta_skill = QPushButton("安装 / 更新口令")
        self.btn_install_beta_skill.setProperty("variant", "sky")
        self.btn_install_beta_skill.clicked.connect(self._install_beta_loop_skills)
        br.addWidget(self.btn_install_beta_skill)
        b_un = QPushButton("卸载口令")
        b_un.clicked.connect(self._uninstall_beta_loop_skills)
        br.addWidget(b_un)
        br.addStretch(1)
        cl.addLayout(br)
        pl.addWidget(card)

        how = QLabel("怎么用：1) 打开上面开关并点「保存配置」  2) 点「安装 / 更新口令」  3) 在你的 AI 软件里输入 /wincontrol-loop（Codex 里输入 $wincontrol-loop）。")
        how.setProperty("muted", "true")
        how.setWordWrap(True)
        pl.addWidget(how)
        pl.addStretch(1)

    def _build_cat_tools(self, pl: QVBoxLayout) -> None:
        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(10)
        g.setColumnStretch(1, 1)

        g.addWidget(QLabel("手机连接工具（ADB）"), 0, 0)
        self.ent_adb = QLineEdit()
        self.ent_adb.setPlaceholderText("不用连接手机就留空，会自动查找")
        self.ent_adb.textEdited.connect(lambda: self._mark_dirty(restart=False))
        g.addWidget(self.ent_adb, 0, 1)
        b_adb = QPushButton("选择...")
        b_adb.clicked.connect(self._browse_adb_path)
        g.addWidget(b_adb, 0, 2)

        g.addWidget(QLabel("快速搜文件工具（ripgrep）"), 1, 0)
        self.ent_rg = QLineEdit()
        self.ent_rg.setPlaceholderText("一般留空就行，会自动查找")
        self.ent_rg.textEdited.connect(lambda: self._mark_dirty(restart=True))
        g.addWidget(self.ent_rg, 1, 1)
        b_rg = QPushButton("选择...")
        b_rg.clicked.connect(self._browse_rg_path)
        g.addWidget(b_rg, 1, 2)
        pl.addLayout(g)

        dc = QFrame()
        dc.setProperty("role", "subcard")
        dcl = QVBoxLayout(dc)
        dcl.setContentsMargins(12, 10, 12, 10)
        ld = QLabel("快速打开常用文件夹")
        ld.setStyleSheet("font-weight: 700;")
        dcl.addWidget(ld)
        dr = QHBoxLayout()
        for text, sub in [
            ("打开模板文件夹", "user_skill_presets"),
            ("打开项目笔记", "workspaces"),
            ("打开专用浏览器数据", "profiles"),
        ]:
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, s=sub: self._open_local_appdata_dir(s))
            dr.addWidget(b)
        dr.addStretch(1)
        dcl.addLayout(dr)
        pl.addWidget(dc)

        ic = QFrame()
        ic.setProperty("role", "subcard")
        icl = QVBoxLayout(ic)
        icl.setContentsMargins(12, 10, 12, 10)
        self.lbl_tools_runtime_info = QLabel("当前本机服务地址：127.0.0.1:8767（只读）")
        self.lbl_tools_runtime_info.setProperty("muted", "true")
        icl.addWidget(self.lbl_tools_runtime_info)
        pl.addWidget(ic)
        pl.addStretch(1)

    # ------------------------------------------------------------------
    # Settings Navigation & Preset Sync
    # ------------------------------------------------------------------
    def _switch_settings_category(self, cat_key: str) -> None:
        if cat_key not in self._settings_pages:
            return
        self._settings_cur_cat = cat_key
        self.settings_stack.setCurrentWidget(self._settings_pages[cat_key])
        for k, btn in self._settings_nav_btns.items():
            qt_core.set_btn_variant(btn, "nav_active" if k == cat_key else "nav")

    def _jump_to_settings_category(self, cat_key: str) -> None:
        self._switch_main_tab("系统设置")
        self._switch_settings_category(cat_key)

    def _toggle_redaction_allow_panel(self) -> None:
        self._settings_extra_redaction_open = not self._settings_extra_redaction_open
        self._red_allow_frame.setVisible(self._settings_extra_redaction_open)
        self.btn_toggle_red_allow.setText("▾ 收起例外文件夹" if self._settings_extra_redaction_open else "▸ 展开例外文件夹")

    def _mark_dirty(self, restart: bool = False) -> None:
        if self._loading_cfg:
            return
        if restart:
            self._dirty_restart = True
        else:
            self._dirty_hot = True
        if self._dirty_restart:
            self.lbl_dirty.setText("你改了地址/口令/文件夹或工具位置，点「保存并重启」才会生效")
            self.lbl_dirty.setStyleSheet("color: #fbbf24; font-size: 12px;")
            qt_core.set_btn_variant(self.btn_save_restart, "sky")
        elif self._dirty_hot:
            self.lbl_dirty.setText("你改了设置，点「保存配置」就会生效")
            self.lbl_dirty.setStyleSheet("color: #38bdf8; font-size: 12px;")
            qt_core.set_btn_variant(self.btn_save_hot, "sky")
        self._refresh_scene_dropdown_from_ui()

    def _clear_dirty(self) -> None:
        self._dirty_restart = False
        self._dirty_hot = False
        self.lbl_dirty.setText("当前设置已生效")
        self.lbl_dirty.setStyleSheet("color: #94a3b8; font-size: 12px;")
        qt_core.set_btn_variant(self.btn_save_hot, "primary")
        qt_core.set_btn_variant(self.btn_save_restart, "")

    def _update_vision_api_visibility(self) -> None:
        code = VISION_LABEL_TO_CODE.get(self.opt_vision.currentText(), "ocr")
        self._vis_api_frame.setVisible(code in ("ollama", "gemini"))

    def _on_vision_mode_changed(self, _label: str) -> None:
        if self._loading_cfg:
            return
        code = VISION_LABEL_TO_CODE.get(self.opt_vision.currentText(), "ocr")
        if code == "ollama":
            if not self.ent_vis_url.text().strip() or "generativelanguage.googleapis.com" in self.ent_vis_url.text():
                self.ent_vis_url.setText("http://127.0.0.1:11434/v1")
                self.ent_vis_model.setText("qwen2.5vl:7b")
        elif code == "gemini":
            if not self.ent_vis_url.text().strip() or "11434" in self.ent_vis_url.text():
                self.ent_vis_url.setText("https://generativelanguage.googleapis.com/v1beta")
                self.ent_vis_model.setText("gemini-2.5-flash")
        self._update_vision_api_visibility()
        self._mark_dirty(restart=False)

    def _on_settings_session_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        key = next((k for k, v in settings_presets.SESSION_PRESET_PLAIN.items() if v["label"] == label), "balanced")
        self.lbl_settings_sp_desc.setText(settings_presets.SESSION_PRESET_PLAIN[key]["desc"])
        self._mark_dirty(restart=False)

    def _on_l2_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        if label == settings_presets.CUSTOM_LABEL:
            self._l2_custom_frame.setVisible(True)
            return
        tools = settings_presets.L2_PRESETS.get(label)
        if tools:
            tset = {x.lower() for x in tools}
            for t, cb in self._l2_checks.items():
                cb.setChecked(t in tset)
            self.ent_l2_extra.clear()
            self._l2_custom_frame.setVisible(False)
            self._mark_dirty(restart=False)

    def _on_sync_timeout_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        if label == settings_presets.CUSTOM_LABEL:
            self.ent_timeout.setVisible(True)
            return
        val = settings_presets.SYNC_TIMEOUT_PRESETS.get(label)
        if val is not None:
            self.ent_timeout.setText(str(val))
            self.ent_timeout.setVisible(False)
            self._mark_dirty(restart=True)

    def _on_max_out_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        if label == settings_presets.CUSTOM_LABEL:
            self.ent_max_out.setVisible(True)
            return
        val = settings_presets.OUTPUT_CHAR_PRESETS.get(label)
        if val is not None:
            self.ent_max_out.setText(str(val))
            self.ent_max_out.setVisible(False)
            self._mark_dirty(restart=False)

    def _on_model_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        if label == settings_presets.CUSTOM_LABEL:
            self.ent_model_cands.setVisible(True)
            return
        cands = settings_presets.MODEL_ORDER_PRESETS.get(label)
        if cands:
            self.ent_model_cands.setText(", ".join(cands))
            self.ent_model_cands.setVisible(False)
            self._mark_dirty(restart=False)

    def _on_delegate_timeout_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        if label == settings_presets.CUSTOM_LABEL:
            self._del_to_custom_frame.setVisible(True)
            return
        tup = settings_presets.DELEGATE_TIMEOUT_PRESETS.get(label)
        if tup:
            hg, it, tit = tup
            self.ent_human_grace.setText(str(hg))
            self.ent_idle_timeout.setText(str(it))
            self.ent_task_idle_timeout.setText(str(tit))
            self._del_to_custom_frame.setVisible(False)
            self._mark_dirty(restart=False)

    def _on_img_pacing_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        if label == settings_presets.CUSTOM_LABEL:
            self._img_custom_frame.setVisible(True)
            return
        tup = settings_presets.IMAGE_PACING_PRESETS.get(label)
        if tup:
            ito, gst, acci = tup
            self.ent_img_timeout.setText(str(ito))
            self.ent_media_stagger.setText(str(gst))
            self.ent_media_acc_interval.setText(str(acci))
            self._img_custom_frame.setVisible(False)
            self._mark_dirty(restart=False)

    def _on_beta_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        if label == settings_presets.CUSTOM_LABEL:
            self._beta_custom_frame.setVisible(True)
            return
        tup = settings_presets.BETA_LOOP_PRESETS.get(label)
        if tup:
            mr, me = tup
            self.ent_beta_max_rounds.setText(str(mr))
            self.ent_beta_max_ev.setText(str(me))
            self._beta_custom_frame.setVisible(False)
            self._mark_dirty(restart=False)

    def _collect_scene_values_from_ui(self) -> dict[str, Any]:
        def _si(ent: QLineEdit, fb: int) -> int:
            try:
                return int(ent.text().strip())
            except Exception:
                return fb

        return {
            "tunnel_watchdog_enabled": bool(self.chk_tunnel_watchdog.isChecked()),
            "auto_temp_pass": bool(self.chk_auto_temp_pass.isChecked()),
            "redaction_enabled": bool(self.chk_redaction.isChecked()),
            "max_sync_timeout_sec": _si(self.ent_timeout, 45),
            "max_output_chars": _si(self.ent_max_out, 8000),
            "human_grace_sec": _si(self.ent_human_grace, 120),
            "idle_timeout_sec": _si(self.ent_idle_timeout, 90),
            "task_idle_timeout_sec": _si(self.ent_task_idle_timeout, 150),
            "image_prefer_full_size": bool(self.chk_img_full.isChecked()),
            "image_timeout_sec": _si(self.ent_img_timeout, 180),
            "media_min_global_stagger_sec": _si(self.ent_media_stagger, 12),
            "media_min_account_interval_sec": _si(self.ent_media_acc_interval, 25),
        }

    def _refresh_scene_dropdown_from_ui(self) -> None:
        lbl = settings_presets.match_scene_preset(self._collect_scene_values_from_ui())
        self.opt_scene_preset.blockSignals(True)
        self.opt_scene_preset.setCurrentText(lbl)
        self.opt_scene_preset.blockSignals(False)
        key = settings_presets.find_scene_key_by_label(lbl)
        if key:
            self.lbl_scene_desc.setText(settings_presets.SCENE_PRESETS[key]["desc"])
        else:
            self.lbl_scene_desc.setText("当前是自定义组合；随时可以切回上面的推荐预设。")

    def _on_scene_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        key = settings_presets.find_scene_key_by_label(label)
        if not key:
            self.lbl_scene_desc.setText("当前是自定义组合；可以直接去左边分类里微调。")
            return
        vals = settings_presets.SCENE_PRESETS[key]["values"]
        need_restart = str(vals["max_sync_timeout_sec"]) != self.ent_timeout.text().strip()
        self._loading_cfg = True
        try:
            self.chk_tunnel_watchdog.setChecked(bool(vals["tunnel_watchdog_enabled"]))
            self.chk_auto_temp_pass.setChecked(bool(vals["auto_temp_pass"]))
            self.chk_redaction.setChecked(bool(vals["redaction_enabled"]))
            self.chk_img_full.setChecked(bool(vals["image_prefer_full_size"]))
            self.ent_timeout.setText(str(vals["max_sync_timeout_sec"]))
            self.ent_max_out.setText(str(vals["max_output_chars"]))
            self.ent_human_grace.setText(str(vals["human_grace_sec"]))
            self.ent_idle_timeout.setText(str(vals["idle_timeout_sec"]))
            self.ent_task_idle_timeout.setText(str(vals["task_idle_timeout_sec"]))
            self.ent_img_timeout.setText(str(vals["image_timeout_sec"]))
            self.ent_media_stagger.setText(str(vals["media_min_global_stagger_sec"]))
            self.ent_media_acc_interval.setText(str(vals["media_min_account_interval_sec"]))
            self._sync_module_preset_dropdowns_from_ui()
        finally:
            self._loading_cfg = False
        self.lbl_scene_desc.setText(settings_presets.SCENE_PRESETS[key]["desc"])
        self._mark_dirty(restart=need_restart)

    def _sync_module_preset_dropdowns_from_ui(self) -> None:
        def _si(ent: QLineEdit, fb: int) -> int:
            try:
                return int(ent.text().strip())
            except Exception:
                return fb

        def _set_combo(cb: QComboBox, text: str) -> None:
            cb.blockSignals(True)
            cb.setCurrentText(text)
            cb.blockSignals(False)

        sel_l2 = [t for t, cb in self._l2_checks.items() if cb.isChecked()]
        extras = [x.strip().lower() for x in self.ent_l2_extra.text().split(",") if x.strip()]
        l2_lbl = settings_presets.match_l2_preset(sel_l2 + extras)
        _set_combo(self.opt_l2_preset, l2_lbl)
        self._l2_custom_frame.setVisible(l2_lbl == settings_presets.CUSTOM_LABEL)

        st_lbl = settings_presets.match_numeric_preset(settings_presets.SYNC_TIMEOUT_PRESETS, _si(self.ent_timeout, 45))
        _set_combo(self.opt_sync_timeout, st_lbl)
        self.ent_timeout.setVisible(st_lbl == settings_presets.CUSTOM_LABEL)

        mo_lbl = settings_presets.match_numeric_preset(settings_presets.OUTPUT_CHAR_PRESETS, _si(self.ent_max_out, 8000))
        _set_combo(self.opt_max_out, mo_lbl)
        self.ent_max_out.setVisible(mo_lbl == settings_presets.CUSTOM_LABEL)

        cands = [x.strip() for x in self.ent_model_cands.text().split(",") if x.strip()]
        mc_lbl = settings_presets.match_model_preset(cands)
        _set_combo(self.opt_model_preset, mc_lbl)
        self.ent_model_cands.setVisible(mc_lbl == settings_presets.CUSTOM_LABEL)

        dt_lbl = settings_presets.match_tuple_preset(
            settings_presets.DELEGATE_TIMEOUT_PRESETS,
            (_si(self.ent_human_grace, 120), _si(self.ent_idle_timeout, 90), _si(self.ent_task_idle_timeout, 150)),
        )
        _set_combo(self.opt_delegate_timeout_preset, dt_lbl)
        self._del_to_custom_frame.setVisible(dt_lbl == settings_presets.CUSTOM_LABEL)

        im_lbl = settings_presets.match_tuple_preset(
            settings_presets.IMAGE_PACING_PRESETS,
            (_si(self.ent_img_timeout, 180), _si(self.ent_media_stagger, 12), _si(self.ent_media_acc_interval, 25)),
        )
        _set_combo(self.opt_img_pacing_preset, im_lbl)
        self._img_custom_frame.setVisible(im_lbl == settings_presets.CUSTOM_LABEL)

        bt_lbl = settings_presets.match_tuple_preset(
            settings_presets.BETA_LOOP_PRESETS,
            (_si(self.ent_beta_max_rounds, 3), _si(self.ent_beta_max_ev, 2)),
        )
        _set_combo(self.opt_beta_preset, bt_lbl)
        self._beta_custom_frame.setVisible(bt_lbl == settings_presets.CUSTOM_LABEL)

        self._update_vision_api_visibility()
        self._refresh_scene_dropdown_from_ui()

    # ------------------------------------------------------------------
    # Config Load / Save
    # ------------------------------------------------------------------
    def _load_cfg_to_ui(self) -> None:
        self._loading_cfg = True
        try:
            cfg = qt_core.read_cfg()
            pub = str(cfg.get("public_url", "")).strip()
            tok = str(cfg.get("bearer_token", ""))
            host = str(cfg.get("bind_host", "127.0.0.1"))
            port = int(cfg.get("bind_port", 8767))

            self.ent_bearer.setText(tok)
            self.ent_pub.setText(pub)
            self.ent_cf.setText(str(cfg.get("cloudflare_tunnel_token", "")))
            self.chk_tunnel_watchdog.setChecked(bool(cfg.get("tunnel_watchdog_enabled", True)))
            self._sync_conn_view_from_cfg(cfg)

            roots = cfg.get("allowed_roots", [str(cfg.get("default_root", r"D:\Google\Gemini_Web"))])
            self.txt_roots.setPlainText("\n".join(str(r) for r in roots))
            self.ent_timeout.setText(str(cfg.get("max_sync_timeout_sec", 45)))

            l2 = [str(x).strip().lower() for x in (cfg.get("l2_allowlist") or DEFAULT_L2) if str(x).strip()]
            l2_set = set(l2)
            for tool, cb in self._l2_checks.items():
                cb.setChecked(tool in l2_set)
            extras = [x for x in l2 if x not in self._l2_checks]
            self.ent_l2_extra.setText(", ".join(extras))

            self.ent_adb.setText(str(cfg.get("adb_path", "") or "").strip())
            self.ent_rg.setText(str(cfg.get("rg_path", "") or "").strip())

            v_prov = str(cfg.get("vision_provider", "ocr") or "ocr").strip().lower()
            if v_prov not in VISION_MODES:
                v_prov = "ocr"
            self.opt_vision.blockSignals(True)
            self.opt_vision.setCurrentText(VISION_MODES[v_prov])
            self.opt_vision.blockSignals(False)
            self.ent_vis_url.setText(str(cfg.get("vision_base_url", "") or "").strip())
            self.ent_vis_model.setText(str(cfg.get("vision_model", "") or "").strip())
            self.ent_vis_key.setText(str(cfg.get("vision_api_key", "") or "").strip())

            dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
            cur_preset = delegate_cli.normalize_session_preset(dcfg.get("default_session_preset"), allow_inherit=False)
            plain_sp = settings_presets.SESSION_PRESET_PLAIN[cur_preset]
            self.opt_settings_session_preset.blockSignals(True)
            self.opt_settings_session_preset.setCurrentText(plain_sp["label"])
            self.opt_settings_session_preset.blockSignals(False)
            self.lbl_settings_sp_desc.setText(plain_sp["desc"])
            self.lbl_acc_preset_status.setText(f"平时怎么让 Gemini 帮忙：{plain_sp['label']}")
            self.lbl_preset_desc.setText(plain_sp["desc"])

            self.chk_auto_temp_pass.setChecked(bool(dcfg.get("auto_temp_pass", True)))
            self.chk_redaction.setChecked(bool(dcfg.get("redaction_enabled", True)))
            red_allow = [str(x).strip() for x in (dcfg.get("redaction_allow_paths") or []) if str(x).strip()]
            self.txt_redaction_allow.setPlainText("\n".join(red_allow))

            self.ent_human_grace.setText(str(int(dcfg.get("human_grace_sec", 120) or 120)))
            self.ent_idle_timeout.setText(str(int(dcfg.get("idle_timeout_sec", 90) or 90)))
            self.ent_task_idle_timeout.setText(str(int(dcfg.get("task_idle_timeout_sec", 150) or 150)))
            self.ent_max_out.setText(str(int(cfg.get("max_output_chars", 8000) or 8000)))
            cands = dcfg.get("default_model_candidates") or ["Neon", "Helium", "Carbon", "Hydrogen", "Auto"]
            self.ent_model_cands.setText(", ".join(str(x) for x in cands if str(x).strip()))
            self.ent_chrome_path.setText(str(dcfg.get("chrome_path", "") or "").strip())
            self.ent_img_out_dir.setText(str(dcfg.get("image_output_dir", "") or "").strip())
            self.chk_img_full.setChecked(bool(dcfg.get("image_prefer_full_size", True)))
            self.ent_img_timeout.setText(str(int(dcfg.get("image_timeout_sec", 180) or 180)))
            self.ent_media_stagger.setText(str(int(dcfg.get("media_min_global_stagger_sec", 12) or 12)))
            self.ent_media_acc_interval.setText(str(int(dcfg.get("media_min_account_interval_sec", 25) or 25)))

            beta_on = bool(dcfg.get("beta_loop_enabled", False))
            self.chk_beta_loop.setChecked(beta_on)
            beta_role = str(dcfg.get("beta_loop_role_mode") or "web_readonly").strip().lower()
            if beta_role not in settings_presets.BETA_LOOP_ROLE_MODES:
                beta_role = "web_readonly"
            self.opt_beta_role_mode.setCurrentText(settings_presets.BETA_LOOP_ROLE_MODES[beta_role])
            self.ent_beta_max_rounds.setText(str(int(dcfg.get("beta_loop_max_rounds", 3) or 3)))
            ev_raw = dcfg.get("beta_loop_max_evidence_rounds")
            self.ent_beta_max_ev.setText(str(2 if ev_raw is None else int(ev_raw)))
            self.chk_beta_req_verify.setChecked(bool(dcfg.get("beta_loop_require_verify_exit_0", True)))
            self.btn_install_beta_skill.setEnabled(beta_on)

            def_root = str(cfg.get("default_root", "") or (roots[0] if roots else ""))
            self.lbl_tools_runtime_info.setText(
                f"当前本机服务地址：{host}:{port}（只读，如需换端口请改 config.json）\n默认工作文件夹：{def_root}"
            )

            self._sync_module_preset_dropdowns_from_ui()
            self.chk_approval.setChecked(bool(cfg.get("interactive_approval", True)))
            self._highlight_profile_ui(qt_core.get_profile(cfg))
            self._highlight_ui_mode_ui(qt_core.get_ui_mode(cfg))
            self._clear_dirty()
        finally:
            self._loading_cfg = False

    def _save_cfg(self, restart: bool = False) -> None:
        cfg = qt_core.read_cfg()
        old_mode = tunnel_manager.infer_tunnel_mode(cfg)
        pub_norm = tunnel_manager.normalize_public_url(self.ent_pub.text())
        cf_tok = tunnel_manager.extract_cf_token(self.ent_cf.text())
        cfg["public_url"] = pub_norm
        tok = self.ent_bearer.text().strip()
        if tok:
            cfg["bearer_token"] = tok
        cfg["cloudflare_tunnel_token"] = cf_tok
        cfg["tunnel_watchdog_enabled"] = bool(self.chk_tunnel_watchdog.isChecked())

        # Keep tunnel_mode consistent when user edits legacy/manual fields
        if len(cf_tok) > 10 and old_mode in ("unconfigured", "custom_external", "cf_token"):
            cfg["tunnel_mode"] = "cf_token"
        elif not cf_tok and pub_norm and old_mode in ("unconfigured", "cf_token"):
            cfg["tunnel_mode"] = "custom_external"
        elif not cf_tok and not pub_norm and old_mode in ("cf_token", "custom_external"):
            cfg["tunnel_mode"] = "unconfigured"

        roots = [x.strip() for x in self.txt_roots.toPlainText().splitlines() if x.strip()]
        if roots:
            cfg["allowed_roots"] = roots
            cfg["default_root"] = roots[0]

        try:
            cfg["max_sync_timeout_sec"] = max(5, min(int(self.ent_timeout.text().strip()), 60))
        except ValueError:
            pass

        selected_l2 = [t for t, cb in self._l2_checks.items() if cb.isChecked()]
        extras = [x.strip().lower() for x in self.ent_l2_extra.text().split(",") if x.strip()]
        merged_l2 = list(dict.fromkeys(selected_l2 + extras))
        if merged_l2:
            cfg["l2_allowlist"] = merged_l2

        cfg["adb_path"] = self.ent_adb.text().strip()
        cfg["rg_path"] = self.ent_rg.text().strip()
        cfg["vision_provider"] = VISION_LABEL_TO_CODE.get(self.opt_vision.currentText(), "ocr")
        cfg["vision_base_url"] = self.ent_vis_url.text().strip().rstrip("/")
        cfg["vision_model"] = self.ent_vis_model.text().strip()
        cfg["vision_api_key"] = self.ent_vis_key.text().strip()

        try:
            cfg["max_output_chars"] = max(2000, min(int(self.ent_max_out.text().strip()), 32000))
        except ValueError:
            pass

        dcfg = cfg.setdefault("delegate", {})
        sp_lbl = self.opt_settings_session_preset.currentText()
        sp_key = next((k for k, v in settings_presets.SESSION_PRESET_PLAIN.items() if v["label"] == sp_lbl), "balanced")
        dcfg["default_session_preset"] = sp_key
        dcfg["auto_temp_pass"] = bool(self.chk_auto_temp_pass.isChecked())
        dcfg["redaction_enabled"] = bool(self.chk_redaction.isChecked())
        dcfg["redaction_allow_paths"] = [x.strip() for x in self.txt_redaction_allow.toPlainText().splitlines() if x.strip()]
        try:
            dcfg["human_grace_sec"] = max(30, min(int(self.ent_human_grace.text().strip()), 600))
        except ValueError:
            pass
        try:
            dcfg["idle_timeout_sec"] = max(20, min(int(self.ent_idle_timeout.text().strip()), 600))
        except ValueError:
            pass
        try:
            dcfg["task_idle_timeout_sec"] = max(30, min(int(self.ent_task_idle_timeout.text().strip()), 900))
        except ValueError:
            pass
        cands_raw = [x.strip() for x in self.ent_model_cands.text().split(",") if x.strip()]
        if cands_raw:
            dcfg["default_model_candidates"] = cands_raw
        chrome_p = self.ent_chrome_path.text().strip()
        if chrome_p:
            dcfg["chrome_path"] = chrome_p
        else:
            dcfg.pop("chrome_path", None)
        img_out = self.ent_img_out_dir.text().strip()
        if img_out:
            dcfg["image_output_dir"] = img_out
        else:
            dcfg.pop("image_output_dir", None)
        dcfg["image_prefer_full_size"] = bool(self.chk_img_full.isChecked())
        try:
            dcfg["image_timeout_sec"] = max(45, min(int(self.ent_img_timeout.text().strip()), 600))
        except ValueError:
            pass
        try:
            dcfg["media_min_global_stagger_sec"] = max(0, min(int(self.ent_media_stagger.text().strip()), 120))
        except ValueError:
            pass
        try:
            dcfg["media_min_account_interval_sec"] = max(0, min(int(self.ent_media_acc_interval.text().strip()), 300))
        except ValueError:
            pass
        dcfg["beta_loop_enabled"] = bool(self.chk_beta_loop.isChecked())
        dcfg["beta_loop_role_mode"] = settings_presets.BETA_LOOP_ROLE_LABEL_TO_CODE.get(
            self.opt_beta_role_mode.currentText(), "web_readonly"
        )
        dcfg["beta_loop_require_verify_exit_0"] = bool(self.chk_beta_req_verify.isChecked())
        try:
            dcfg["beta_loop_max_rounds"] = max(1, min(int(self.ent_beta_max_rounds.text().strip()), 20))
        except ValueError:
            pass
        try:
            dcfg["beta_loop_max_evidence_rounds"] = max(0, min(int(self.ent_beta_max_ev.text().strip()), 10))
        except ValueError:
            pass

        qt_core.write_cfg(cfg)
        self._invalidate_delegate_cache()
        self._load_cfg_to_ui()
        self._set_subtitle_flash("设置已保存" + ("，正在重启服务..." if restart else ""), color="#22c55e")
        if restart:
            self._bg_action("restart")

    # ------------------------------------------------------------------
    # Browsers / Toggles / Profile & Remote Controls
    # ------------------------------------------------------------------
    def _browse_add_root(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择允许 AI 访问的文件夹")
        if not chosen:
            return
        norm = str(Path(chosen).resolve())
        existing = [x.strip() for x in self.txt_roots.toPlainText().splitlines() if x.strip()]
        if norm not in existing:
            existing.append(norm)
            self.txt_roots.setPlainText("\n".join(existing))
            self._mark_dirty(restart=True)

    def _browse_adb_path(self) -> None:
        fp, _ = QFileDialog.getOpenFileName(self, "选择 adb.exe", "", "ADB Executable (adb.exe);;All Executables (*.exe)")
        if fp:
            self.ent_adb.setText(str(Path(fp).resolve()))
            self._mark_dirty(restart=False)

    def _browse_rg_path(self) -> None:
        fp, _ = QFileDialog.getOpenFileName(self, "选择 rg.exe（快速搜文件工具）", "", "ripgrep (rg.exe);;All Executables (*.exe)")
        if fp:
            self.ent_rg.setText(str(Path(fp).resolve()))
            self._mark_dirty(restart=True)

    def _browse_chrome_path(self) -> None:
        fp, _ = QFileDialog.getOpenFileName(self, "选择 Chrome / Edge 浏览器可执行文件", "", "Browser (*.exe);;All Files (*.*)")
        if fp:
            self.ent_chrome_path.setText(str(Path(fp).resolve()))
            self._mark_dirty(restart=False)

    def _browse_img_out_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择生成图片默认保存的文件夹")
        if chosen:
            self.ent_img_out_dir.setText(str(Path(chosen).resolve()))
            self._mark_dirty(restart=False)

    def _open_local_appdata_dir(self, sub: str) -> None:
        base = Path(os.environ.get("LOCALAPPDATA", "") or (Path.home() / "AppData" / "Local")) / "WinControl_MCP" / sub
        try:
            base.mkdir(parents=True, exist_ok=True)
            os.startfile(str(base))
        except Exception as exc:
            QMessageBox.critical(self, "打开失败", f"无法打开目录 {base}：{exc}")

    def _toggle_bearer(self) -> None:
        self._show_bearer = not self._show_bearer
        self.ent_bearer.setEchoMode(QLineEdit.EchoMode.Normal if self._show_bearer else QLineEdit.EchoMode.Password)

    def _toggle_cf(self) -> None:
        self._show_cf = not self._show_cf
        self.ent_cf.setEchoMode(QLineEdit.EchoMode.Normal if self._show_cf else QLineEdit.EchoMode.Password)

    def _toggle_vis_key(self) -> None:
        self._show_vis_key = not self._show_vis_key
        self.ent_vis_key.setEchoMode(QLineEdit.EchoMode.Normal if self._show_vis_key else QLineEdit.EchoMode.Password)

    def _regen_bearer(self) -> None:
        cfg = qt_core.read_cfg()
        cfg["bearer_token"] = "wk_" + secrets.token_urlsafe(32)
        qt_core.write_cfg(cfg)
        self._load_cfg_to_ui()
        self._set_subtitle_flash("访问口令已换新，请点「保存并重启」并同步更新 Gemini 网页。", color="#fbbf24")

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

    def _highlight_profile_ui(self, code: str) -> None:
        for c, btn in self._prof_btns.items():
            qt_core.set_btn_variant(btn, "seg_active" if c == code else "seg")
        self.lbl_prof_hint.setText(PROFILE_HINTS.get(code, ""))

    def _highlight_ui_mode_ui(self, mode: str) -> None:
        for m, btn in self._ui_btns.items():
            qt_core.set_btn_variant(btn, "seg_active" if m == mode else "seg")

    def _set_profile(self, code: str) -> None:
        cfg = qt_core.read_cfg()
        cfg["security_profile"] = code
        cfg["read_only_mode"] = (code == "L0")
        cfg["l3_lease_until"] = 0
        qt_core.write_cfg(cfg)
        self._lease_deadline_mono = 0.0
        qt_core.internal_post("/_internal/security/profile", {"profile": code}, timeout=2.0)
        self._highlight_profile_ui(code)
        self._set_subtitle_flash(f"权限档位已热切换为: {PROFILES[code]}")
        threading.Thread(target=self._refresh_once, daemon=True).start()

    def _grant_lease(self, minutes: int) -> None:
        cfg = qt_core.read_cfg()
        if minutes > 0:
            cfg["l3_lease_until"] = time.time() + minutes * 60
            self._lease_deadline_mono = time.monotonic() + minutes * 60
            msg = f"已开启 L3 临时提权 {minutes} 分钟"
        else:
            cfg["l3_lease_until"] = 0
            self._lease_deadline_mono = 0.0
            msg = "已结束 L3 临时提权"
        qt_core.write_cfg(cfg)
        qt_core.internal_post("/_internal/security/lease", {"minutes": minutes}, timeout=2.0)
        self._set_subtitle_flash(msg)
        threading.Thread(target=self._refresh_once, daemon=True).start()

    def _set_ui_mode(self, mode: str) -> None:
        cfg = qt_core.read_cfg()
        cfg["ui_remote_mode"] = mode
        if mode != "control":
            cfg["ui_remote_lease_until"] = 0
            self._ui_lease_deadline_mono = 0.0
        qt_core.write_cfg(cfg)
        qt_core.internal_post("/_internal/security/ui_mode", {"mode": mode}, timeout=2.0)
        self._highlight_ui_mode_ui(mode)
        self._set_subtitle_flash(f"桌面遥控 (Remote) 已切换为: {UI_MODES[mode]}")
        threading.Thread(target=self._refresh_once, daemon=True).start()

    def _grant_ui_lease(self, minutes: int) -> None:
        cfg = qt_core.read_cfg()
        if minutes > 0:
            cfg["ui_remote_mode"] = "control"
            cfg["ui_remote_lease_until"] = time.time() + minutes * 60
            self._ui_lease_deadline_mono = time.monotonic() + minutes * 60
            msg = f"已开启桌面遥控 {minutes} 分钟"
        else:
            cfg["ui_remote_mode"] = "off"
            cfg["ui_remote_lease_until"] = 0
            self._ui_lease_deadline_mono = 0.0
            msg = "已急停关闭桌面遥控"
        qt_core.write_cfg(cfg)
        qt_core.internal_post("/_internal/security/ui_lease", {"minutes": minutes}, timeout=2.0)
        self._set_subtitle_flash(msg)
        threading.Thread(target=self._refresh_once, daemon=True).start()

    def _toggle_interactive_approval(self) -> None:
        cfg = qt_core.read_cfg()
        val = bool(self.chk_approval.isChecked())
        cfg["interactive_approval"] = val
        qt_core.write_cfg(cfg)
        self._set_subtitle_flash(f"提权弹窗审批已{'开启' if val else '关闭'}（热生效）")

    def _toggle_writes_paused(self) -> None:
        cur_paused = bool(self._last_state.get("writes_paused", qt_core.read_cfg().get("writes_paused", False)))
        target = not cur_paused

        def _worker() -> None:
            ok, _ = qt_core.internal_post("/_internal/security/pause", {"paused": target}, timeout=2.0)
            if not ok:
                try:
                    cfg = qt_core.read_cfg()
                    cfg["writes_paused"] = target
                    qt_core.write_cfg(cfg)
                except Exception as exc:
                    qt_core.log_warn("writes_paused_fallback", exc)
            self._refresh_once()

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_delegate_enabled(self, want: bool) -> None:
        cfg = qt_core.read_cfg()
        cfg.setdefault("delegate", {})["enabled"] = bool(want)
        qt_core.write_cfg(cfg)
        self.chk_delegate_home.setChecked(bool(want))
        self._set_subtitle_flash(f"省额委派模式已{'开启' if want else '关闭'}（免重启立即生效）")
        self._invalidate_delegate_cache()
        threading.Thread(target=self._refresh_once, daemon=True).start()

    def _on_beta_loop_toggled(self) -> None:
        val = bool(self.chk_beta_loop.isChecked())
        self.btn_install_beta_skill.setEnabled(val)
        self._mark_dirty(restart=False)

    def _install_beta_loop_skills(self) -> None:
        cli_bat = BASE_DIR / "wincontrol.bat"
        done: list[str] = []
        for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
            try:
                res = delegate_cli.install_beta_loop_skill(ag, cli_bat, scope="global")
                if res.get("ok"):
                    done.append(ag)
            except Exception:
                pass
        self._set_subtitle_flash(f"已安装 Beta 多轮配合口令到: {', '.join(done) or '无'}")
        self._refresh_delegate_async()

    def _uninstall_beta_loop_skills(self) -> None:
        removed: list[str] = []
        for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
            try:
                res = delegate_cli.uninstall_beta_loop_skill(ag, scope="global")
                if res.get("ok") and res.get("removed"):
                    removed.append(ag)
            except Exception:
                pass
        self._set_subtitle_flash(f"已卸载 Beta 口令: {', '.join(removed) or '无'}")
        self._refresh_delegate_async()

    def _active_beta_loop_id(self) -> str:
        loops = list((self._loops_snap or {}).get("loops") or [])
        for lp in loops:
            if isinstance(lp, dict) and str(lp.get("state") or "") in ("waiting_web", "waiting_local", "halted_needs_human"):
                return str(lp.get("loop_id") or "")
        return ""

    def _stop_active_beta_loop(self) -> None:
        lid = self._active_beta_loop_id()
        if not lid:
            return

        def _bg() -> None:
            try:
                gw = delegate_cli.GatewayClient(qt_core.read_cfg())
                ok, res = gw.loop_stop(lid, reason="stopped_from_tray")
                msg = f"已中止闭环 {lid}" if ok else f"中止闭环失败: {res.get('error', '')}"
                self._ui.call(lambda m=msg, c="#22c55e" if ok else "#fbbf24": self._set_subtitle_flash(m, color=c))
                self._refresh_once()
            except Exception as exc:
                self._ui.call(lambda e=exc: self._set_subtitle_flash(f"中止闭环异常: {e}", color="#fbbf24"))

        threading.Thread(target=_bg, daemon=True).start()

    def _on_btn_lease_click(self) -> None:
        rem = max(0, int(round(self._lease_deadline_mono - time.monotonic()))) if self._lease_deadline_mono > 0 else 0
        self._grant_lease(0 if rem > 0 else 15)

    def _on_btn_ui_lease_click(self) -> None:
        rem = max(0, int(round(self._ui_lease_deadline_mono - time.monotonic()))) if self._ui_lease_deadline_mono > 0 else 0
        self._grant_ui_lease(0 if rem > 0 else 15)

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
        self._set_subtitle_flash("正在单独重连 Cloudflare 隧道（不影响本地 8767 服务）...", color="#38bdf8", auto_restore_sec=0)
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
                        self._set_subtitle_flash("隧道已单独重连（本地 8767 服务未中断）", color="#22c55e", auto_restore_sec=6.0)
                    else:
                        self._set_subtitle_flash(f"隧道重连失败: {detail}", color="#fbbf24", auto_restore_sec=8.0)

                self._ui.call(_done)
                self._ui.call_later(200, lambda: threading.Thread(target=self._refresh_once, daemon=True).start())

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Dialogs & Accounts Actions
    # ------------------------------------------------------------------
    def _open_checkpoints_dialog(self) -> None:
        qt_dialogs.CheckpointsDialog(self, self._ui).exec()

    def _open_skills_manager(self, account_id: str = "") -> None:
        cfg = qt_core.read_cfg()
        accs = delegate_cli.get_accounts(cfg)
        chrome_path = str((cfg.get("delegate") or {}).get("chrome_path", "") or "")
        self._skills_dlg = skills_dialog.GeminiSkillsDialog(
            self,
            accounts=accs,
            initial_account_id=account_id,
            chrome_path=chrome_path,
            on_changed=self._refresh_delegate_async,
        )
        self._skills_dlg.show()

    def _open_account_editor(self, existing: dict[str, Any] | None) -> None:
        qt_dialogs.AccountEditorDialog(
            self,
            existing=existing,
            on_saved=lambda lbl: (self._set_subtitle_flash(f"已保存账号「{lbl}」"), self._refresh_delegate_async()),
        ).exec()

    def _delete_account(self, acc_id: str, label: str) -> None:
        ans = QMessageBox.question(self, "删除账号", f"确定从列表移除账号「{label}」吗？（不会删除你浏览器里的登录数据）")
        if ans != QMessageBox.StandardButton.Yes:
            return
        cfg = qt_core.read_cfg()
        dcfg = cfg.setdefault("delegate", {})
        accs = dcfg.get("accounts")
        if isinstance(accs, list):
            dcfg["accounts"] = [a for a in accs if not (isinstance(a, dict) and str(a.get("id")) == acc_id)]
            qt_core.write_cfg(cfg)
        self._set_subtitle_flash(f"已移除账号「{label}」")
        self._refresh_delegate_async()

    def _launch_account_login(self, acc: dict[str, Any]) -> None:
        cfg = qt_core.read_cfg()
        chrome_path = str((cfg.get("delegate") or {}).get("chrome_path", "") or "")
        bmode = str(acc.get("browser_mode", "managed_profile"))
        port = int(acc.get("cdp_port", 9222) or 9222)

        def _do() -> None:
            ok, msg = cdp_driver.launch_account_chrome(acc, chrome_path=chrome_path, visible=True)
            if not ok and bmode == "attach_existing":
                hint = (
                    f"主浏览器尚未开启本地调试端口 {port}。\n\n"
                    "你有两种简单选择：\n"
                    "1. 推荐：点击该账号的「编辑」，改为「独立专用浏览器」。\n"
                    f"2. 或者完全关闭主浏览器后，用参数 --remote-debugging-port={port} 重新启动主浏览器。"
                )
                self._ui.call(lambda h=hint: QMessageBox.information(self, "如何连接主浏览器", h))
            else:
                self._ui.call(lambda m=msg: self._set_subtitle_flash(m))
            time.sleep(1.0)
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()

    def _build_account_url(self, account: str, task: str = "") -> tuple[str, bool]:
        cfg = qt_core.read_cfg()
        pub = str(cfg.get("public_url", "")).strip().rstrip("/")
        host = str(cfg.get("bind_host", "127.0.0.1")).strip() or "127.0.0.1"
        port = int(cfg.get("bind_port", 8767))
        token = str(cfg.get("bearer_token", "")).strip()
        enc_acc = urllib.parse.quote(account, safe="")
        enc_task = urllib.parse.quote(task, safe="") if task else ""
        base = pub if pub else f"http://{host}:{port}"
        if token:
            url = f"{base}/s/{token}/a/{enc_acc}/t/{enc_task}/mcp" if enc_task else f"{base}/s/{token}/a/{enc_acc}/mcp"
        else:
            q = f"account={enc_acc}" + (f"&task={enc_task}" if enc_task else "")
            url = f"{base}/mcp?{q}"
        return url, bool(pub)

    def _copy_account_mcp_url(self, acc_id: str, label: str) -> None:
        url, has_pub = self._build_account_url(acc_id)
        QApplication.clipboard().setText(url)
        suffix = "" if has_pub else "（未配置公网地址，已复制本机地址）"
        self._set_subtitle_flash(f"已复制账号「{label}」专属 MCP URL 到剪贴板{suffix}")

    def _open_account_devmode_guide(self, acc: dict[str, Any]) -> None:
        url = cdp_driver.gemini_devmode_url(acc.get("authuser"))
        acc_id = str(acc.get("id", "default"))
        mcp_url, _ = self._build_account_url(acc_id)
        if mcp_url:
            QApplication.clipboard().setText(mcp_url)
        chrome_path = str((qt_core.read_cfg().get("delegate") or {}).get("chrome_path", "") or "")
        threading.Thread(
            target=lambda: cdp_driver.launch_account_chrome(acc, chrome_path=chrome_path, open_url=url, visible=True),
            daemon=True,
        ).start()
        guide = (
            f"已为你打开配置页：{url}\n"
            "且已自动复制该账号的专属 WinControl MCP 链接到剪贴板！\n\n"
            "绑定步骤（仅需 1 次）：\n"
            "1. 确认该 Google 账号已开启历史记录且为美区个人号、界面语言 English (US)。\n"
            "2. 在 Developer Mode 点「Add Custom MCP App」，协议选 Streamable HTTP。\n"
            "3. 名称填 WinControl（与账号编辑里的应用名一致），URL 直接 Ctrl+V 粘贴保存。\n"
            "4. 保存后在本页面点该账号的「编辑」勾选「已开启 Developer Mode」即可！"
        )
        QMessageBox.information(self, "如何绑定 Gemini Developer Mode", guide)

    def _open_account_url_dialog(self, prefill_account: str = "") -> None:
        qt_dialogs.AccountUrlDialog(
            self,
            build_url_fn=self._build_account_url,
            prefill_account=prefill_account,
            on_copied=lambda m: self._set_subtitle_flash(m),
        ).exec()

    def _open_bind_account_dialog(self, client_ids: list[str], cur_account: str = "", cur_task: str = "") -> None:
        qt_dialogs.BindAccountDialog(
            self,
            dispatcher=self._ui,
            client_ids=client_ids,
            cur_account=cur_account,
            cur_task=cur_task,
            on_done=lambda m: (self._set_subtitle_flash(m), setattr(self, "_clients_etag", ""), self._refresh_delegate_async()),
        ).exec()

    def _choose_other_agent_rule(self) -> None:
        qt_dialogs.OtherAgentDialog(
            self, on_pick=lambda c: self._install_host_rule_ui(c, force_scope="project")
        ).exec()

    def _install_host_rule_ui(self, agent: str, force_scope: str | None = None) -> None:
        scope = force_scope or "project"
        if scope == "global" and delegate_cli.global_rule_target(agent) is None:
            scope = "project"
        target = ""
        if scope == "project":
            init_dir = str(qt_core.read_cfg().get("default_root") or "")
            if not init_dir or not Path(init_dir).is_dir():
                init_dir = str(BASE_DIR.parent)
            target = QFileDialog.getExistingDirectory(self, f"选择要启用 {agent} 省额委派的代码项目文件夹", init_dir)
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
                    tip = f"已为 {agent} 安装全局原生 Skill v{delegate_cli.SKILL_VERSION}！\n位置：{loc}\n\n新开对话发送「{trig} 自检」即可验通。"
                else:
                    tip = f"已为 {agent} 完成单项目接入！\n目录：{target}\n新开对话即生效。"
                self._ui.call(lambda t=tip: (self._refresh_delegate_async(), QMessageBox.information(self, "接入成功", t)))
            else:
                self._ui.call(lambda: QMessageBox.critical(self, "接入失败", f"写入 {agent} 规则失败，请检查目录写权限。"))

        threading.Thread(target=_do, daemon=True).start()

    def _remove_host_rule_ui(self, agent: str, target_dir: str, scope: str = "project") -> None:
        scope_cn = "全局" if scope == "global" else "单项目"
        ans = QMessageBox.question(self, "无痕移除接入", f"确定移除 {agent} 的【{scope_cn}】接入吗？\n目录：{target_dir}")
        if ans != QMessageBox.StandardButton.Yes:
            return

        def _do() -> None:
            delegate_cli.remove_host_rule(agent, target_dir, scope=scope)
            self._ui.call(lambda: (self._set_subtitle_flash(f"已无痕移除 {agent}（{scope_cn}）接入"), self._refresh_delegate_async()))

        threading.Thread(target=_do, daemon=True).start()

    def _open_global_agent_rule(self, agent: str) -> None:
        gt = delegate_cli.global_rule_target(agent)
        if gt and gt[1].is_file():
            os.startfile(str(gt[1]))

    def _handle_global_agent_action(self, agent: str) -> None:
        wmap = self._local_agent_widgets.get(agent) or {}
        if str(wmap.get("action_mode") or "verify") == "upgrade":
            def _up() -> None:
                rc = delegate_cli.main(["install-rule", "--agent", agent, "--scope", "global", "--format", "json"])
                if rc == 0:
                    self._ui.call(lambda: self._set_subtitle_flash(f"已将 {agent} 升级至 v{delegate_cli.SKILL_VERSION} 原生 Skill"))
                else:
                    self._ui.call(lambda: QMessageBox.critical(self, "升级失败", f"升级 {agent} Skill 失败。"))
                self._invalidate_delegate_cache()
                self._refresh_once()

            threading.Thread(target=_up, daemon=True).start()
            return

        trig = delegate_cli.trigger_syntax_for_agent(agent)
        verify_prompt = f"{trig} 自检"
        QApplication.clipboard().setText(verify_prompt)
        self._set_subtitle_flash(f"已复制验证口令「{verify_prompt}」到剪贴板")
        QMessageBox.information(
            self,
            f"{agent} 双向实机验证",
            f"已复制验证口令：\n\n    {verify_prompt}\n\n在 {agent} 新开对话粘贴发送，跑通后状态灯会自动变绿。",
        )

    def _toggle_global_agent_switch(self, agent: str) -> None:
        want_on = bool(self._local_agent_checks[agent].isChecked())

        def _do() -> None:
            if want_on:
                rc = delegate_cli.main(["install-rule", "--agent", agent, "--scope", "global", "--format", "json"])
                if rc != 0:
                    self._ui.call(
                        lambda: (
                            self._local_agent_checks[agent].setChecked(False),
                            QMessageBox.critical(self, "接入失败", f"写入 {agent} 全局 Skill 失败，请检查目录写权限。"),
                        )
                    )
                    return
                trig = delegate_cli.trigger_syntax_for_agent(agent)
                self._ui.call(lambda t=trig: self._set_subtitle_flash(f"已安装 {agent} 原生 Skill（新开对话输入「{t} 自检」验通）"))
            else:
                gt = delegate_cli.global_rule_target(agent)
                delegate_cli.remove_host_rule(agent, gt[0] if gt else Path.home(), scope="global")
                self._ui.call(lambda: self._set_subtitle_flash(f"已无痕移除 {agent} 全局 Skill"))
            self._invalidate_delegate_cache()
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()

    def _claim_unclaimed_client(self, bucket: dict[str, Any], target_acc_label: str) -> None:
        client_ids = list(bucket.get("client_ids") or [])
        if not client_ids:
            cid = str(bucket.get("primary_client_id", "") or "")
            if cid:
                client_ids = [cid]
        gkey = str(bucket.get("group_key", "") or "").strip()
        if gkey.startswith("default:") and gkey not in client_ids:
            client_ids = [gkey] + client_ids
        if not client_ids:
            return

        def _do() -> None:
            ok, res = qt_core.internal_post(
                "/_internal/clients/alias",
                {"client_ids": client_ids, "account": target_acc_label, "task": ""},
                timeout=4.0,
            )
            self._invalidate_delegate_cache()
            if ok and res.get("ok"):
                self._ui.call(lambda: self._set_subtitle_flash(f"已将未认领连接归入账号「{target_acc_label}」"))
            else:
                err = str(res.get("error") or "未知错误")
                self._ui.call(lambda e=err: QMessageBox.critical(self, "归入失败", f"归入账号失败：{e}"))
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()

    def _clear_offline_clients(self) -> None:
        def _do() -> None:
            ok, res = qt_core.internal_post("/_internal/clients/clear", {}, timeout=1.5)
            msg = f"已清理 {int(res.get('removed', 0))} 条离线记录" if ok else f"清理失败: {res.get('error', '')}"
            self._ui.call(lambda m=msg: self._set_subtitle_flash(m))
            self._clients_etag = ""
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()

    def _focus_gemini_browser(self) -> None:
        if not cdp_driver.bring_chrome_window_to_front("Gemini"):
            cdp_driver.bring_chrome_window_to_front("Chrome")

    def _run_smoke_delegate_task(self) -> None:
        cfg = qt_core.read_cfg()
        if not bool((cfg.get("delegate") or {}).get("enabled", False)):
            ans = QMessageBox.question(self, "省额委派模式未开启", "当前「省额委派模式」处于关闭状态，是否立即开启并发送测试任务？")
            if ans != QMessageBox.StandardButton.Yes:
                return
            self._apply_delegate_enabled(True)
        probes = list(self._delegate_probe or [])
        if not any(p.get("cdp_reachable") or p.get("profile_initialized") for p in probes):
            QMessageBox.warning(self, "请先完成首次登录", "目前还没有已完成登录的账号，请先在「账号与接入」点「启动并登录」。")
            return
        cwd = str(cfg.get("default_root", str(BASE_DIR)))
        self._set_subtitle_flash("正在派发测试任务到 Gemini 网页端，请观察下方活动流...")

        def _do() -> None:
            delegate_cli.main([
                "delegate", "--host-agent", "控制台自测", "--cwd", cwd,
                "--task", "这是一条 WinControl 连通性测试任务：无需修改任何文件，请直接简短回复「WinControl 双工连通测试成功」并结束任务。",
                "--mode", "auto", "--detach", "--format", "json",
            ])
            time.sleep(0.6)
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()

    # ------------------------------------------------------------------
    # Rendering & Polling
    # ------------------------------------------------------------------
    def _invalidate_delegate_cache(self) -> None:
        self._last_delegate_hosts_sig = ""
        self._last_delegate_acc_sig = ""
        self._last_unclaimed_sig = ""
        self._last_activity_sig = ""

    def _refresh_delegate_async(self) -> None:
        self._invalidate_delegate_cache()
        threading.Thread(target=self._refresh_once, daemon=True).start()

    def _switch_activity_filter(self, f_code: str) -> None:
        self._activity_filter = f_code
        for c, btn in self._activity_filter_btns.items():
            qt_core.set_btn_variant(btn, "seg_active" if c == f_code else "seg")
        self._last_activity_sig = ""
        cfg = (self._last_state or {}).get("cfg") or qt_core.read_cfg()
        snap = (self._last_state or {}).get("clients_snap") or self._cached_clients_snap or {}
        self._render_activity_stream(cfg, snap, dict(self._delegate_snap))

    def _render_activity_stream(self, cfg: dict[str, Any], clients_snap: dict[str, Any], d_snap: dict[str, Any]) -> None:
        feed = ui_state.build_unified_activity_feed(
            cfg, clients_snap, d_snap, loops_snap=self._loops_snap, filter_kind=self._activity_filter, limit=30
        )
        self.btn_stop_beta_loop.setVisible(bool(self._active_beta_loop_id()))
        sig = json.dumps(
            [(self._activity_filter, it.get("kind"), it.get("badge"), it.get("source"), it.get("status"), it.get("title"), it.get("detail"), int(it.get("ts", 0))) for it in feed],
            sort_keys=True,
        )
        if sig == self._last_activity_sig:
            return
        self._last_activity_sig = sig

        sb = self.activity_box.verticalScrollBar()
        old_val = sb.value()

        if not feed:
            empty_map = {
                "all": "暂无实时活动记录。在 Gemini 网页端调用 WinControl 工具，或点上方「▶ 发测试任务」即可实时查看。",
                "forward": "当前「正向控本机」筛选下暂无记录。",
                "delegate": "当前「反向委派」筛选下暂无记录。",
            }
            doc_html = f'<div style="color:#94a3b8;padding:12px;">{html.escape(empty_map.get(self._activity_filter, empty_map["all"]))}</div>'
        else:
            parts: list[str] = []
            cur_yr = time.localtime().tm_year
            for idx, it in enumerate(feed):
                if idx > 0:
                    parts.append('<div style="border-top:1px solid #1e293b;margin:5px 0;"></div>')
                kind = str(it.get("kind", ""))
                if not bool(it.get("ok", True)):
                    bcol = "#f87171"
                elif kind == "forward":
                    bcol = "#38bdf8"
                elif it.get("downgraded"):
                    bcol = "#fbbf24"
                else:
                    bcol = "#4ade80"
                ts_val = float(it.get("ts", 0.0) or 0.0)
                if ts_val > 0:
                    lt = time.localtime(ts_val)
                    ts_str = time.strftime("%m-%d %H:%M:%S" if lt.tm_year == cur_yr else "%Y-%m-%d %H:%M:%S", lt)
                else:
                    ts_str = "--/-- --:--:--"
                line = (
                    f'<span style="color:#64748b;">[{ts_str}]</span> '
                    f'<span style="color:{bcol};font-weight:700;">[{html.escape(str(it["badge"]))}]</span> '
                    f'<span style="color:#e2e8f0;">{html.escape(str(it["source"]))} · {html.escape(str(it["status_cn"]))}</span>'
                )
                title_txt = str(it.get("title", "") or "").strip()
                detail_txt = str(it.get("detail", "") or "").strip()
                if title_txt:
                    line += f'<br><span style="color:#cbd5e1;">&nbsp;&nbsp;{html.escape(title_txt)}</span>'
                if detail_txt:
                    line += f'<br><span style="color:#64748b;">&nbsp;&nbsp;{html.escape(detail_txt)}</span>'
                parts.append(f'<div style="line-height:1.45;">{line}</div>')
            doc_html = "".join(parts)

        self.activity_box.setHtml(doc_html)
        if old_val > 0:
            sb.setValue(old_val)

    def _render_accounts_section(self, u_accs: list[dict[str, Any]]) -> None:
        sig = json.dumps(
            [(a["id"], a["label"], a["browser_mode"], a["cdp_port"], a["cdp_reachable"], a.get("standby_ready", False),
              a["mcp_ready"], a["downgrade_reason"], a["cooldown_sec"] // 10, a["cooldown_task_sec"] // 10,
              a["cooldown_chat_sec"] // 10, a["session_preset"], a["mcp_status"], a["mcp_tool_calls"],
              a["is_executing"], a.get("skills_count")) for a in u_accs],
            sort_keys=True,
        )
        if sig == self._last_delegate_acc_sig:
            return
        self._last_delegate_acc_sig = sig
        qt_core.clear_layout(self.acc_rows_lay)
        if not u_accs:
            lbl = QLabel("暂无已配置账号。点击右上角「+ 添加账号」添加一个专用浏览器账号即可同时使用正向控本机与反向省额委派。")
            lbl.setProperty("muted", "true")
            self.acc_rows_lay.addWidget(lbl)
            return
        for a in u_accs:
            acc_cfg = a["raw_account_cfg"]
            acc_id = a["id"]
            cdp_ok = bool(a["cdp_reachable"])
            standby_ok = bool(a.get("standby_ready", False))
            needs_login = (not cdp_ok) and (not standby_ok)

            card = QFrame()
            card.setProperty("role", "itemcard")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(10, 7, 10, 7)
            cl.setSpacing(3)

            r1 = QHBoxLayout()
            chan_txt = f"主浏览器 /u/{a['authuser']}" if a["browser_mode"] == "attach_existing" else f"专用浏览器 :{a['cdp_port']}"
            ln = QLabel(a["label"])
            ln.setStyleSheet("font-weight: 700;")
            r1.addWidget(ln)
            lc = QLabel(f"({chan_txt})")
            lc.setProperty("muted", "true")
            r1.addWidget(lc)
            r1.addStretch(1)

            b_open = QPushButton("启动并登录" if needs_login else "打开网页")
            if needs_login:
                b_open.setProperty("variant", "green")
            b_open.clicked.connect(lambda _=False, ac=acc_cfg: self._launch_account_login(ac))
            r1.addWidget(b_open)
            b_bind = QPushButton("绑定 MCP")
            b_bind.setProperty("variant", "sky")
            b_bind.clicked.connect(lambda _=False, ac=acc_cfg: self._open_account_devmode_guide(ac))
            r1.addWidget(b_bind)
            b_url = QPushButton("复制 URL")
            b_url.clicked.connect(lambda _=False, aid=acc_id, lb=a["label"]: self._copy_account_mcp_url(aid, lb))
            r1.addWidget(b_url)
            sk_cnt = a.get("skills_count")
            b_sk = QPushButton(f"Skills ({sk_cnt})" if isinstance(sk_cnt, int) else "Skills")
            b_sk.setProperty("variant", "teal")
            b_sk.clicked.connect(lambda _=False, aid=acc_id: self._open_skills_manager(aid))
            r1.addWidget(b_sk)
            b_ed = QPushButton("编辑")
            b_ed.clicked.connect(lambda _=False, ac=acc_cfg: self._open_account_editor(ac))
            r1.addWidget(b_ed)
            b_del = QPushButton("删除")
            b_del.setProperty("variant", "danger")
            b_del.clicked.connect(lambda _=False, aid=acc_id, lb=a["label"]: self._delete_account(aid, lb))
            r1.addWidget(b_del)
            cl.addLayout(r1)

            r2 = QHBoxLayout()
            if a["mcp_status"] == "executing":
                fwd_txt, fwd_col = f"● 正向 MCP：执行中 ({a['mcp_tool_calls']}次)", "#38bdf8"
            elif a["mcp_status"] == "active":
                fwd_txt, fwd_col = f"● 正向 MCP：在线活跃 ({a['mcp_tool_calls']}次)", "#4ade80"
            elif a["mcp_tool_calls"] > 0:
                fwd_txt, fwd_col = f"○ 正向 MCP：待机 (累计{a['mcp_tool_calls']}次)", "#94a3b8"
            else:
                fwd_txt, fwd_col = "○ 正向 MCP：待机", "#94a3b8"
            lf = QLabel(fwd_txt)
            lf.setStyleSheet(f"color: {fwd_col}; font-size: 11px;")
            r2.addWidget(lf)

            if cdp_ok and a["mcp_ready"]:
                rev_txt, rev_col = "  |  ● 反向委派：运行中 · 完整模式", "#4ade80"
            elif cdp_ok:
                rev_txt, rev_col = f"  |  ● 反向委派：运行中 · 简化模式 ({a['downgrade_short']})", "#fbbf24"
            elif standby_ok:
                mode_tag = "完整模式" if a["mcp_ready"] else "简化模式"
                rev_txt, rev_col = f"  |  ● 反向委派：待机就绪（自动拉起 · {mode_tag}）", "#38bdf8"
            elif a["browser_mode"] == "attach_existing":
                rev_txt, rev_col = "  |  ○ 反向委派：主浏览器未连上 CDP", "#f97316"
            else:
                rev_txt, rev_col = "  |  ○ 反向委派：待首次登录", "#f97316"
            if isinstance(a.get("skills_count"), int):
                rev_txt += f" · Skills: {a['skills_count']}"
            lr = QLabel(rev_txt)
            lr.setStyleSheet(f"color: {rev_col}; font-size: 11px;")
            r2.addWidget(lr)
            r2.addStretch(1)
            cl.addLayout(r2)
            self.acc_rows_lay.addWidget(card)

    def _render_unclaimed_banner(self, unified: dict[str, Any], u_accs: list[dict[str, Any]]) -> None:
        unclaimed = unified["unclaimed_clients"]
        sig = json.dumps(
            [(u.get("group_key"), u.get("account_name"), u.get("status"), u.get("tool_calls"), [a["label"] for a in u_accs]) for u in unclaimed],
            sort_keys=True,
        )
        if sig == self._last_unclaimed_sig:
            return
        self._last_unclaimed_sig = sig
        qt_core.clear_layout(self.unclaimed_lay)
        self.unclaimed_box.setVisible(bool(unclaimed))
        for u in unclaimed:
            row = QFrame()
            row.setProperty("role", "unclaimed")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(10, 5, 10, 5)
            lbl = QLabel(f"⚠ 未认领公网连接：{u.get('account_name', '未认领连接')}（调用 {int(u.get('tool_calls', 0) or 0)} 次）")
            lbl.setStyleSheet("color: #fbbf24; font-size: 11px;")
            rl.addWidget(lbl, 1)
            b_new = QPushButton("新建为账号")
            b_new.setFixedHeight(23)
            b_new.clicked.connect(lambda: self._open_account_editor(None))
            rl.addWidget(b_new)
            if u_accs:
                flbl = u_accs[0]["label"]
                b_cl = QPushButton(f"归入「{flbl}」")
                b_cl.setProperty("variant", "sky")
                b_cl.setFixedHeight(23)
                b_cl.clicked.connect(lambda _=False, b=u, lb=flbl: self._claim_unclaimed_client(b, lb))
                rl.addWidget(b_cl)
            self.unclaimed_lay.addWidget(row)

    def _render_local_agents_section(self, local_sum: dict[str, Any]) -> None:
        for ag_key, info in local_sum["global_rows"].items():
            chk = self._local_agent_checks.get(ag_key)
            wmap = self._local_agent_widgets.get(ag_key)
            if chk is not None and chk.isChecked() != bool(info["connected"]):
                chk.setChecked(bool(info["connected"]))
            if not wmap:
                continue
            lvl = str(info.get("status_level", "uninstalled"))
            txt = str(info.get("status_text", "未接入"))
            lbl_s: QLabel = wmap["status"]
            b_act: QPushButton = wmap["action_btn"]
            b_open: QPushButton = wmap["open_btn"]
            if lvl == "verified":
                lbl_s.setText(f"● {txt}")
                lbl_s.setStyleSheet("color: #4ade80; font-size: 11px;")
                b_open.setEnabled(True)
                wmap["action_mode"] = "verify"
                b_act.setText("验证")
                qt_core.set_btn_variant(b_act, "sky")
                b_act.setEnabled(True)
            elif lvl == "installed_unverified":
                lbl_s.setText(f"◐ {txt}")
                lbl_s.setStyleSheet("color: #38bdf8; font-size: 11px;")
                b_open.setEnabled(True)
                wmap["action_mode"] = "verify"
                b_act.setText("验证")
                qt_core.set_btn_variant(b_act, "sky")
                b_act.setEnabled(True)
            elif lvl == "needs_attention":
                lbl_s.setText(f"⚠ {txt}")
                lbl_s.setStyleSheet("color: #fbbf24; font-size: 11px;")
                b_open.setEnabled(True)
                wmap["action_mode"] = "upgrade"
                b_act.setText("升级迁移")
                qt_core.set_btn_variant(b_act, "amber")
                b_act.setEnabled(True)
            else:
                lbl_s.setText("○ 未接入" if info.get("host_detected", True) else "○ 未检测到客户端")
                lbl_s.setStyleSheet("color: #94a3b8; font-size: 11px;")
                b_open.setEnabled(False)
                wmap["action_mode"] = "verify"
                b_act.setText("验证")
                b_act.setEnabled(False)

    def _render_project_hosts_section(self, local_sum: dict[str, Any]) -> None:
        items = local_sum["project_items"]
        sig = json.dumps([(h.get("agent"), h.get("scope"), h.get("target_dir"), h.get("valid"), h.get("needs_upgrade"), h.get("status_text")) for h in items], sort_keys=True)
        if sig == self._last_delegate_hosts_sig:
            return
        self._last_delegate_hosts_sig = sig
        qt_core.clear_layout(self.proj_hosts_lay)
        self.proj_hosts_box.setVisible(bool(items))
        for h in items:
            row = QFrame()
            row.setProperty("role", "itemcard_alt")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(10, 4, 10, 4)
            is_v = bool(h.get("valid"))
            needs_up = bool(h.get("needs_upgrade"))
            col = "#fbbf24" if (is_v and needs_up) else ("#4ade80" if is_v else "#f97316")
            dot = "●" if is_v else "○"
            tdir = str(h.get("target_dir", ""))
            rpath = str(h.get("rule_path", ""))
            lbl = QLabel(f"{dot} [单项目] {str(h.get('agent', '')).capitalize()} · {tdir}  [{h.get('status_text', '')}]")
            lbl.setStyleSheet(f"color: {col}; font-size: 11px;")
            rl.addWidget(lbl, 1)
            if is_v and Path(rpath).is_file():
                bo = QPushButton("看规则")
                bo.setFixedHeight(22)
                bo.clicked.connect(lambda _=False, p=rpath: os.startfile(p))
                rl.addWidget(bo)
            b_rm = QPushButton("移除")
            b_rm.setProperty("variant", "danger")
            b_rm.setFixedHeight(22)
            b_rm.clicked.connect(lambda _=False, a=h["agent"], td=tdir, s=str(h.get("scope", "project")): self._remove_host_rule_ui(a, td, scope=s))
            rl.addWidget(b_rm)
            self.proj_hosts_lay.addWidget(row)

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
        if self.chk_delegate_home.isChecked() != del_enabled:
            self.chk_delegate_home.setChecked(del_enabled)

        # Human banner
        need_human = [t for t in (d_snap.get("tasks") or []) if isinstance(t, dict) and t.get("status") == "waiting_human"]
        self.human_banner.setVisible(bool(need_human))
        if need_human:
            self.lbl_human_banner.setText(f"⚠ 有 {len(need_human)} 个任务等待你在 Gemini 浏览器确认 (Allow/Deny 或登录)")

        clients_snap = st.get("clients_snap") or self._cached_clients_snap or {}
        unified = ui_state.build_unified_accounts(cfg, clients_snap, probes, d_snap)
        local_sum = ui_state.summarize_local_agents(hosts)
        cur_preset = delegate_cli.normalize_session_preset(dcfg.get("default_session_preset"), allow_inherit=False)

        # Clients pill
        u_accs = unified["accounts"]
        ready_n = sum(1 for a in u_accs if a.get("cdp_reachable") or a.get("standby_ready"))
        exec_n = sum(1 for a in u_accs if a.get("is_executing"))
        self.btn_clients_pill.setText(f"账号: {ready_n} 就绪 ({exec_n} 执行中)" if exec_n else f"账号: {ready_n} 就绪 (待机)")
        qt_core.set_btn_variant(self.btn_clients_pill, "teal" if ready_n > 0 else "")

        self.lbl_delegate_home_hint.setText(
            f"已就绪 {ready_n} 账号 · 已接入 {local_sum.get('connected_count', 0)} 项本地 AI"
            if del_enabled
            else "已关闭（点击开关免重启启用）"
        )

        if self._current_tab == "总览与控制":
            self._render_activity_stream(cfg, clients_snap, d_snap)
            return
        if self._current_tab != "账号与接入":
            return

        plain = settings_presets.SESSION_PRESET_PLAIN[cur_preset]
        self.lbl_acc_preset_status.setText(f"平时怎么让 Gemini 帮忙：{plain['label']}")
        self.lbl_preset_desc.setText(plain["desc"])
        self._render_accounts_section(u_accs)
        self._render_unclaimed_banner(unified, u_accs)
        self._render_local_agents_section(local_sum)
        self._render_project_hosts_section(local_sum)

    def _switch_log(self, src: str) -> None:
        self._log_src = src
        for c, b in self._log_btns.items():
            qt_core.set_btn_variant(b, "seg_active" if c == src else "seg")
        self._log_sig = None
        self._refresh_logs()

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
                self.lbl_log_meta.setText("0 B")
                content = "(暂无日志)"
            else:
                st = target.stat()
                sig = (self._log_src, int(st.st_size), int(st.st_mtime_ns))
                if sig == self._log_sig:
                    return
                self._log_sig = sig
                if st.st_size == 0:
                    self.lbl_log_meta.setText("0 B")
                    content = "(暂无日志)"
                else:
                    kb = st.st_size / 1024.0
                    self.lbl_log_meta.setText(f"{kb / 1024.0:.2f} MB · 末尾 120 行" if kb >= 1024.0 else f"{kb:.1f} KB · 末尾 120 行")
                    lines = self._read_log_tail(target)
                    if self._log_src == "cloudflared":
                        lines = [self._format_cf_line(ln) for ln in lines]
                    lines = [(ln[:500] + " ...[truncated]") if len(ln) > 500 else ln for ln in lines]
                    content = "\n".join(lines) or "(暂无日志)"
        except OSError:
            return

        self.txt_logs.setPlainText(content)
        if self.chk_autoscroll.isChecked():
            sb = self.txt_logs.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _render_lease_widgets(self) -> None:
        now_m = time.monotonic()
        rem_l3 = max(0, int(round(self._lease_deadline_mono - now_m))) if self._lease_deadline_mono > 0 else 0
        if rem_l3 > 0:
            m, s = divmod(rem_l3, 60)
            self.btn_lease.setText(f"结束租约({m}:{s:02d})")
            qt_core.set_btn_variant(self.btn_lease, "amber")
        else:
            self.btn_lease.setText("L3 临时 15分")
            qt_core.set_btn_variant(self.btn_lease, "teal")

        rem_ui = max(0, int(round(self._ui_lease_deadline_mono - now_m))) if self._ui_lease_deadline_mono > 0 else 0
        prof = str((self._last_state or {}).get("profile", "L1"))
        ui_mode = str((self._last_state or {}).get("ui_mode", "off"))
        del_tag = "ON" if self.chk_delegate_home.isChecked() else "OFF"
        if rem_ui > 0:
            um, us = divmod(rem_ui, 60)
            self.btn_ui_lease.setText(f"急停遥控({um}:{us:02d})")
            qt_core.set_btn_variant(self.btn_ui_lease, "danger")
            self.lbl_badge.setText(f"{prof} | 遥控 {um}:{us:02d} | 委派: {del_tag}")
            self.lbl_badge.setStyleSheet("color: #c084fc; font-weight: 700; font-size: 12px;")
        else:
            self.btn_ui_lease.setText("遥控 15分")
            qt_core.set_btn_variant(self.btn_ui_lease, "purple")
            self.lbl_badge.setText(f"{prof} | Remote: {ui_mode.upper()} | 委派: {del_tag}")
            col = "#38bdf8" if ui_mode == "off" else "#fbbf24"
            self.lbl_badge.setStyleSheet(f"color: {col}; font-weight: 700; font-size: 12px;")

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
        self.lbl_mcp.setText("MCP (8767): ● 在线" if st["mcp_ok"] else "MCP (8767): ● 离线")
        self.lbl_mcp.setStyleSheet(f"color: {'#22c55e' if st['mcp_ok'] else '#ef4444'}; font-weight: 700; font-size: 12px;")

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

        self.lbl_cf.setText(cf_txt)
        self.lbl_cf.setStyleSheet(f"color: {cf_col}; font-weight: 700; font-size: 12px;")
        if hasattr(self, "lbl_conn_live_dot"):
            self.lbl_conn_live_dot.setText(cf_txt)
            self.lbl_conn_live_dot.setStyleSheet(f"color: {cf_col}; font-weight: 700; font-size: 12px;")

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
            qt_core.set_btn_variant(self.btn_reconnect_tunnel, "amber" if need_attn else "")
            self.btn_reconnect_tunnel.setText(top_btn_labels.get(t_mode, "重连隧道"))

        self.btn_auto.setText("开机自启: 已开启" if st.get("autostart") else "开机自启: 未开启")
        paused = bool(st.get("writes_paused", False))
        self.btn_pause_writes.setText("已冻结写入" if paused else "暂停写入")
        qt_core.set_btn_variant(self.btn_pause_writes, "danger" if paused else "")

        cp_cnt = int(st.get("checkpoint_count", 0) or 0)
        self.btn_checkpoints.setText(f"文件撤回 / 快照 ({cp_cnt})" if cp_cnt > 0 else "文件撤回 / 快照")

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
            self._refresh_logs()

    def _check_approvals(self) -> None:
        if not APPROVAL_DIR.is_dir():
            return
        for f in APPROVAL_DIR.glob("apr_*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                req_id = str(data.get("id", f.stem))
                if data.get("status") != "pending" or req_id in self._active_approvals:
                    continue
                self._active_approvals.add(req_id)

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
        if (self._current_tab == "账号与接入") or (not self._delegate_probe) or ((now_m - self._last_cdp_probe_mono) >= 10.0):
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
        self._ui.call(lambda s=st, c=cfg, ds=d_snap_copy, pr=probes_now, hs=hosts_now: (self._apply_status_to_ui(s), self._render_unified_views(c, s, ds, pr, hs)))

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
                finally:
                    self._cf_healing = False
                    self._ui.call(
                        lambda: self._set_subtitle_flash(
                            "隧道已自动重连恢复（本地 8767 服务未中断）" if ok_h else "隧道自动重连未成功，稍后将按退避策略重试",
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


def main() -> int:
    if sys.stdout is None or sys.stderr is None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _tlog = qt_core.RotatingTextStream(LOG_DIR / "tray.log", max_bytes=2 * 1024 * 1024)
        if sys.stdout is None:
            sys.stdout = _tlog
        if sys.stderr is None:
            sys.stderr = _tlog

    if not qt_core.acquire_singleton():
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        (LOG_DIR / "show_window.flag").write_text("1", encoding="utf-8")
        return 0

    sys.excepthook = qt_core.log_ui_exception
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
