"""Settings V2 (6-Category) Tab mixin for WinControl_MCP Qt 6 native desktop console."""

from __future__ import annotations

import os
import secrets
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

import delegate_cli
import qt_core
import qt_tunnel_wizards
import settings_presets
import tunnel_manager

BASE_DIR = qt_core.BASE_DIR
DEFAULT_L2 = qt_core.DEFAULT_L2
COMMON_L2_TOOLS = qt_core.COMMON_L2_TOOLS
VISION_MODES = qt_core.VISION_MODES
VISION_LABEL_TO_CODE = qt_core.VISION_LABEL_TO_CODE


class SettingsTabMixin:
    """Builds and manages the 6-category Settings V2 tab, presets, wizards, and config I/O."""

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
        self.chk_tunnel_watchdog.clicked.connect(self._on_tunnel_watchdog_toggled)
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
            "tailscale_funnel": "检查 Funnel",
            "custom_external": "测试连通性",
        }
        self.btn_conn_action.setText(act_labels.get(mode, "重连隧道"))
        self.btn_conn_action.setVisible(mode != "custom_external")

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
            f"确定断开当前的「{mode_lbl}」连接吗？\n断开后将停止对应的公网映射并回到连接方式选择页（本地 {self._current_port()} 服务不受影响）。",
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
        safe_scope_hint = QLabel(
            "边界说明：本页唯一控制「允许 Gemini 读写哪些目录」；「账号与接入」里的本地 AI 接入只管触发规则，不授予目录读写权限。"
        )
        safe_scope_hint.setProperty("subtle", "true")
        safe_scope_hint.setWordWrap(True)
        pl.addWidget(safe_scope_hint)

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
        self.chk_auto_temp_pass.clicked.connect(self._on_auto_temp_pass_toggled)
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
        ral.addWidget(QLabel("敏感文件名豁免规则（fnmatch 通配符，每行一条，如 *.env 或 demo/*；仅豁免文件名拦截，不豁免文件内文本脱敏，一般留空）："))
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

        g.addWidget(QLabel("默认执行方式"), 0, 0)
        self.opt_settings_session_preset = QComboBox()
        self.opt_settings_session_preset.setMinimumWidth(360)
        self.opt_settings_session_preset.addItems([v["label"] for v in settings_presets.SESSION_PRESET_PLAIN.values()])
        self.opt_settings_session_preset.currentTextChanged.connect(self._on_settings_session_preset_selected)
        g.addWidget(self.opt_settings_session_preset, 0, 1, Qt.AlignmentFlag.AlignLeft)
        self.lbl_settings_sp_desc = QLabel(settings_presets.SESSION_PRESET_PLAIN["balanced"]["desc"])
        self.lbl_settings_sp_desc.setProperty("muted", "true")
        self.lbl_settings_sp_desc.setWordWrap(True)
        g.addWidget(self.lbl_settings_sp_desc, 1, 1)

        g.addWidget(QLabel("优先用哪个 Gemini 模型"), 2, 0)
        self.opt_model_preset = QComboBox()
        self.opt_model_preset.setMinimumWidth(380)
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
        self.opt_delegate_timeout_preset.setMinimumWidth(360)
        self.opt_delegate_timeout_preset.addItems(list(settings_presets.DELEGATE_TIMEOUT_PRESETS.keys()) + [settings_presets.CUSTOM_LABEL])
        self.opt_delegate_timeout_preset.currentTextChanged.connect(self._on_delegate_timeout_preset_selected)
        g.addWidget(self.opt_delegate_timeout_preset, 5, 1, Qt.AlignmentFlag.AlignLeft)
        lth = QLabel("页面长时间无新输出时判卡住；人工登录/验证宽限分别为 120s / 240s / 60s。")
        lth.setProperty("subtle", "true")
        lth.setWordWrap(True)
        g.addWidget(lth, 6, 1)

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
        g.addWidget(self._del_to_custom_frame, 7, 0, 1, 2)

        g.addWidget(QLabel("浏览器位置"), 8, 0)
        br = QHBoxLayout()
        self.ent_chrome_path = QLineEdit()
        self.ent_chrome_path.setPlaceholderText("留空就会自动找电脑里的 Chrome / Edge")
        self.ent_chrome_path.textEdited.connect(lambda: self._mark_dirty(restart=False))
        br.addWidget(self.ent_chrome_path, 1)
        b_chr = QPushButton("选择...")
        b_chr.clicked.connect(self._browse_chrome_path)
        br.addWidget(b_chr)
        g.addLayout(br, 8, 1)

        g.addWidget(QLabel("防风控与热复用"), 9, 0)
        pg = QHBoxLayout()
        pg.addWidget(QLabel("连续任务最小间隔(秒):"))
        self.ent_min_task_interval = QLineEdit()
        self.ent_min_task_interval.setFixedWidth(56)
        self.ent_min_task_interval.setPlaceholderText("25")
        self.ent_min_task_interval.textEdited.connect(lambda: self._mark_dirty(restart=False))
        pg.addWidget(self.ent_min_task_interval)
        self.chk_reuse_idle_tab = QCheckBox("复用空闲 Gemini 标签页（页内点新对话，减少整页冷加载）")
        self.chk_reuse_idle_tab.clicked.connect(lambda: self._mark_dirty(restart=False))
        pg.addWidget(self.chk_reuse_idle_tab)
        pg.addStretch(1)
        g.addLayout(pg, 9, 1)
        lpg = QLabel("批量连续执行时自动间隔防触发人机验证（填 0 关闭，单次任务不等待）；并发多任务自动开独立页不串话。")
        lpg.setProperty("subtle", "true")
        lpg.setWordWrap(True)
        g.addWidget(lpg, 10, 1)

        pl.addLayout(g)
        pl.addStretch(1)


    def _build_cat_media(self, pl: QVBoxLayout) -> None:
        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(5)
        g.setColumnStretch(1, 1)

        g.addWidget(QLabel("画图用哪个引擎"), 0, 0)
        img_eng_col = QVBoxLayout()
        img_eng_col.setSpacing(2)
        self.opt_image_engine = QComboBox()
        self.opt_image_engine.setMinimumWidth(380)
        self.opt_image_engine.addItems(list(settings_presets.IMAGE_ENGINE_PRESETS.values()))
        self.opt_image_engine.currentTextChanged.connect(self._on_image_engine_changed)
        img_eng_col.addWidget(self.opt_image_engine, 0, Qt.AlignmentFlag.AlignLeft)
        lbl_img_eng_hint = QLabel("续聊改图（/wincontrol-resume）自动走 Gemini 网页版，保证原会话上下文连续。")
        lbl_img_eng_hint.setProperty("muted", "true")
        lbl_img_eng_hint.setWordWrap(True)
        img_eng_col.addWidget(lbl_img_eng_hint)
        g.addLayout(img_eng_col, 0, 1)

        g.addWidget(QLabel("画出来的图默认存哪"), 1, 0)
        out_r = QHBoxLayout()
        self.ent_img_out_dir = QLineEdit()
        self.ent_img_out_dir.setPlaceholderText("留空就存在当前项目的 outputs/wincontrol_images/ 里")
        self.ent_img_out_dir.textEdited.connect(lambda: self._mark_dirty(restart=False))
        out_r.addWidget(self.ent_img_out_dir, 1)
        b_imgd = QPushButton("选择文件夹")
        b_imgd.clicked.connect(self._browse_img_out_dir)
        out_r.addWidget(b_imgd)
        g.addLayout(out_r, 1, 1)

        g.addWidget(QLabel("画图的速度和防限制"), 2, 0)
        pace_r = QHBoxLayout()
        pace_r.setSpacing(12)
        self.opt_img_pacing_preset = QComboBox()
        self.opt_img_pacing_preset.setMinimumWidth(280)
        self.opt_img_pacing_preset.addItems(list(settings_presets.IMAGE_PACING_PRESETS.keys()) + [settings_presets.CUSTOM_LABEL])
        self.opt_img_pacing_preset.currentTextChanged.connect(self._on_img_pacing_preset_selected)
        pace_r.addWidget(self.opt_img_pacing_preset)
        self.chk_img_full = QCheckBox("优先存高清原图（不要压缩小图）")
        self.chk_img_full.clicked.connect(lambda: self._mark_dirty(restart=False))
        pace_r.addWidget(self.chk_img_full)
        pace_r.addStretch(1)
        g.addLayout(pace_r, 2, 1)

        g.addWidget(QLabel("批量与质量"), 3, 0)
        omni_r = QHBoxLayout()
        omni_r.setSpacing(12)
        self.chk_img_min_px_guard = QCheckBox("拦截 <1024px 模糊缩略图并自动重试")
        self.chk_img_min_px_guard.clicked.connect(lambda: self._mark_dirty(restart=False))
        omni_r.addWidget(self.chk_img_min_px_guard)
        self.chk_flow_batch_reuse = QCheckBox("批量出图复用单个后台 Flow 标签页")
        self.chk_flow_batch_reuse.clicked.connect(lambda: self._mark_dirty(restart=False))
        omni_r.addWidget(self.chk_flow_batch_reuse)
        omni_r.addStretch(1)
        g.addLayout(omni_r, 3, 1)

        self._img_custom_frame = QFrame()
        self._img_custom_frame.setProperty("role", "subcard")
        icl = QHBoxLayout(self._img_custom_frame)
        icl.setContentsMargins(10, 6, 10, 6)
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
        g.addWidget(self._img_custom_frame, 4, 0, 1, 2)

        g.addWidget(QLabel("生视频用哪个引擎"), 5, 0)
        self.opt_video_engine = QComboBox()
        self.opt_video_engine.setMinimumWidth(380)
        self.opt_video_engine.addItems(list(settings_presets.VIDEO_ENGINE_PRESETS.values()))
        self.opt_video_engine.currentTextChanged.connect(self._on_video_engine_changed)
        g.addWidget(self.opt_video_engine, 5, 1, Qt.AlignmentFlag.AlignLeft)

        self._flow_video_frame = QFrame()
        self._flow_video_frame.setProperty("role", "subcard")
        fvl = QVBoxLayout(self._flow_video_frame)
        fvl.setContentsMargins(10, 6, 10, 6)
        fvl.setSpacing(6)

        fv_r0 = QHBoxLayout()
        fv_r0.setSpacing(8)
        fv_r0.addWidget(QLabel("默认视频模型"))
        self.opt_flow_video_model = QComboBox()
        self.opt_flow_video_model.setMinimumWidth(340)
        self.opt_flow_video_model.addItems(list(settings_presets.FLOW_VIDEO_MODEL_PRESETS.values()))
        self.opt_flow_video_model.currentTextChanged.connect(lambda _t: (None if self._loading_cfg else self._mark_dirty(restart=False)))
        fv_r0.addWidget(self.opt_flow_video_model)
        fv_r0.addStretch(1)
        fvl.addLayout(fv_r0)

        fv_r1 = QHBoxLayout()
        fv_r1.setSpacing(8)
        fv_r1.addWidget(QLabel("单次最多允许消耗积分"))
        self.ent_flow_video_max_credits = QLineEdit()
        self.ent_flow_video_max_credits.setFixedWidth(64)
        self.ent_flow_video_max_credits.setPlaceholderText("30")
        self.ent_flow_video_max_credits.textEdited.connect(lambda: self._mark_dirty(restart=False))
        fv_r1.addWidget(self.ent_flow_video_max_credits)
        lbl_cred_range = QLabel("范围 1–500（默认 30）")
        lbl_cred_range.setProperty("muted", "true")
        fv_r1.addWidget(lbl_cred_range)
        fv_r1.addSpacing(10)
        self.chk_flow_video_confirm = QCheckBox("每次扣分前必须显式确认（推荐防误烧）")
        self.chk_flow_video_confirm.clicked.connect(lambda: self._mark_dirty(restart=False))
        fv_r1.addWidget(self.chk_flow_video_confirm)
        fv_r1.addStretch(1)
        fvl.addLayout(fv_r1)

        lbl_flow_warn = QLabel("⚠ 提示：实际扣分以 flow.google.com 页面实时显示为准；生成失败或重试也可能扣分，请谨慎设置单次上限。")
        lbl_flow_warn.setStyleSheet("color: #fbbf24; font-size: 11px; font-weight: 600;")
        lbl_flow_warn.setWordWrap(True)
        lbl_flow_warn.setMinimumHeight(18)
        fvl.addWidget(lbl_flow_warn)

        self._flow_video_frame.setVisible(False)
        g.addWidget(self._flow_video_frame, 6, 0, 1, 2)

        g.addWidget(QLabel("怎么看懂截图和图片"), 7, 0)
        self.opt_vision = QComboBox()
        self.opt_vision.setMinimumWidth(260)
        self.opt_vision.addItems(list(VISION_MODES.values()))
        self.opt_vision.currentTextChanged.connect(self._on_vision_mode_changed)
        g.addWidget(self.opt_vision, 7, 1, Qt.AlignmentFlag.AlignLeft)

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
        g.addWidget(self._vis_api_frame, 8, 0, 1, 2)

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
        self.lbl_tools_runtime_info = QLabel(f"当前本机服务地址：127.0.0.1:{self._current_port()}（只读）")
        self.lbl_tools_runtime_info.setProperty("muted", "true")
        icl.addWidget(self.lbl_tools_runtime_info)
        pl.addWidget(ic)
        pl.addStretch(1)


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


    def _update_flow_video_visibility(self) -> None:
        code = settings_presets.VIDEO_ENGINE_LABEL_TO_CODE.get(self.opt_video_engine.currentText(), "gemini_web_first")
        self._flow_video_frame.setVisible(code == "flow")


    def _on_image_engine_changed(self, _label: str) -> None:
        if self._loading_cfg:
            return
        self._mark_dirty(restart=False)


    def _on_video_engine_changed(self, _label: str) -> None:
        if self._loading_cfg:
            return
        self._update_flow_video_visibility()
        self._mark_dirty(restart=False)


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
            "image_min_px": 1024 if self.chk_img_min_px_guard.isChecked() else 0,
            "image_degraded_retry": 1 if self.chk_img_min_px_guard.isChecked() else 0,
            "flow_batch_reuse_tab": bool(self.chk_flow_batch_reuse.isChecked()),
        }


    def _refresh_scene_dropdown_from_ui(self) -> None:
        lbl = settings_presets.match_scene_preset(self._collect_scene_values_from_ui())
        self.opt_scene_preset.blockSignals(True)
        self.opt_scene_preset.setCurrentText(lbl)
        self.opt_scene_preset.blockSignals(False)
        key = settings_presets.find_scene_key_by_label(lbl)
        if key:
            self.lbl_scene_desc.setText(f"{settings_presets.SCENE_PRESETS[key]['desc']}（只调整习惯项，绝不改动网址、密钥或文件夹）")
        else:
            self.lbl_scene_desc.setText("当前是自定义组合；随时可以切回上面的推荐预设（绝不改动网址、密钥或文件夹）。")


    def _on_scene_preset_selected(self, label: str) -> None:
        if self._loading_cfg:
            return
        key = settings_presets.find_scene_key_by_label(label)
        if not key:
            self.lbl_scene_desc.setText("当前是自定义组合；可以直接去左边分类里微调（绝不改动网址、密钥或文件夹）。")
            return
        vals = settings_presets.SCENE_PRESETS[key]["values"]
        disk_cfg = qt_core.read_cfg()
        disk_dcfg = disk_cfg.get("delegate") if isinstance(disk_cfg.get("delegate"), dict) else {}
        disk_scene = {
            "tunnel_watchdog_enabled": bool(disk_cfg.get("tunnel_watchdog_enabled", True)),
            "auto_temp_pass": bool(disk_dcfg.get("auto_temp_pass", True)),
            "redaction_enabled": bool(disk_dcfg.get("redaction_enabled", True)),
            "max_sync_timeout_sec": int(disk_cfg.get("max_sync_timeout_sec", 45) or 45),
            "max_output_chars": int(disk_cfg.get("max_output_chars", 8000) or 8000),
            "human_grace_sec": int(disk_dcfg.get("human_grace_sec", 120) or 120),
            "idle_timeout_sec": int(disk_dcfg.get("idle_timeout_sec", 90) or 90),
            "task_idle_timeout_sec": int(disk_dcfg.get("task_idle_timeout_sec", 150) or 150),
            "image_prefer_full_size": bool(disk_dcfg.get("image_prefer_full_size", True)),
            "image_timeout_sec": int(disk_dcfg.get("image_timeout_sec", 180) or 180),
            "media_min_global_stagger_sec": int(disk_dcfg.get("media_min_global_stagger_sec", 12) or 12),
            "media_min_account_interval_sec": int(disk_dcfg.get("media_min_account_interval_sec", 25) or 25),
            "image_min_px": int(disk_dcfg.get("image_min_px", 0) or 0),
            "image_degraded_retry": int(disk_dcfg.get("image_degraded_retry", 0) or 0),
            "flow_batch_reuse_tab": bool(disk_dcfg.get("flow_batch_reuse_tab", True)),
        }
        need_restart = int(vals["max_sync_timeout_sec"]) != int(disk_scene["max_sync_timeout_sec"])
        self._loading_cfg = True
        try:
            self.chk_tunnel_watchdog.setChecked(bool(vals["tunnel_watchdog_enabled"]))
            self.chk_auto_temp_pass.setChecked(bool(vals["auto_temp_pass"]))
            self.chk_redaction.setChecked(bool(vals["redaction_enabled"]))
            self.chk_img_full.setChecked(bool(vals["image_prefer_full_size"]))
            self.chk_img_min_px_guard.setChecked(int(vals["image_min_px"]) >= 1024 or int(vals["image_degraded_retry"]) > 0)
            self.chk_flow_batch_reuse.setChecked(bool(vals["flow_batch_reuse_tab"]))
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
        self.lbl_scene_desc.setText(f"{settings_presets.SCENE_PRESETS[key]['desc']}（只调整习惯项，绝不改动网址、密钥或文件夹）")
        if all(vals.get(k) == disk_scene.get(k) for k in vals):
            self._clear_dirty()
        else:
            self._dirty_restart = False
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
        self._update_flow_video_visibility()
        self._refresh_scene_dropdown_from_ui()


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
            try:
                raw_min_iv = dcfg.get("min_task_interval_sec", 25)
                min_iv_val = max(0, min(int(raw_min_iv if raw_min_iv is not None else 25), 300))
            except (TypeError, ValueError):
                min_iv_val = 25
            self.ent_min_task_interval.setText(str(min_iv_val))
            self.chk_reuse_idle_tab.setChecked(bool(dcfg.get("reuse_idle_tab", True)))
            img_eng = str(dcfg.get("image_engine") or "flow_first").strip().lower()
            if img_eng not in settings_presets.IMAGE_ENGINE_PRESETS:
                img_eng = "flow_first"
            self.opt_image_engine.blockSignals(True)
            self.opt_image_engine.setCurrentText(settings_presets.IMAGE_ENGINE_PRESETS[img_eng])
            self.opt_image_engine.blockSignals(False)

            vid_eng = str(dcfg.get("video_engine") or "gemini_web_first").strip().lower()
            if vid_eng not in settings_presets.VIDEO_ENGINE_PRESETS:
                vid_eng = "gemini_web_first"
            self.opt_video_engine.blockSignals(True)
            self.opt_video_engine.setCurrentText(settings_presets.VIDEO_ENGINE_PRESETS[vid_eng])
            self.opt_video_engine.blockSignals(False)

            fv_model = str(dcfg.get("flow_video_model") or "veo_3_1_lite").strip().lower()
            if fv_model not in settings_presets.FLOW_VIDEO_MODEL_PRESETS:
                fv_model = "veo_3_1_lite"
            self.opt_flow_video_model.blockSignals(True)
            self.opt_flow_video_model.setCurrentText(settings_presets.FLOW_VIDEO_MODEL_PRESETS[fv_model])
            self.opt_flow_video_model.blockSignals(False)

            try:
                fv_max = max(1, min(int(dcfg.get("flow_video_max_credits", 30) or 30), 500))
            except (TypeError, ValueError):
                fv_max = 30
            self.ent_flow_video_max_credits.setText(str(fv_max))
            self.chk_flow_video_confirm.setChecked(bool(dcfg.get("flow_video_confirm_before_spend", True)))

            self.ent_img_out_dir.setText(str(dcfg.get("image_output_dir", "") or "").strip())
            self.chk_img_full.setChecked(bool(dcfg.get("image_prefer_full_size", True)))
            self.chk_img_min_px_guard.setChecked(
                int(dcfg.get("image_min_px", 0) or 0) >= 1024
                or int(dcfg.get("image_degraded_retry", 0) or 0) > 0
            )
            self.chk_flow_batch_reuse.setChecked(bool(dcfg.get("flow_batch_reuse_tab", True)))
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
            self._sync_beta_controls_enabled(beta_on)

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
        old_pub = tunnel_manager.normalize_public_url(str(cfg.get("public_url", "") or ""))
        old_cf_tok = tunnel_manager.extract_cf_token(str(cfg.get("cloudflare_tunnel_token", "") or ""))
        pub_norm = tunnel_manager.normalize_public_url(self.ent_pub.text())
        cf_tok = tunnel_manager.extract_cf_token(self.ent_cf.text())
        cfg["public_url"] = pub_norm
        tok = self.ent_bearer.text().strip()
        if tok:
            cfg["bearer_token"] = tok
        cfg["cloudflare_tunnel_token"] = cf_tok
        cfg["tunnel_watchdog_enabled"] = bool(self.chk_tunnel_watchdog.isChecked())

        # Keep tunnel_mode consistent when user edits legacy/manual fields
        in_manual = bool(hasattr(self, "conn_stack") and self.conn_stack.currentWidget() is self._conn_page_manual)
        manual_changed = (pub_norm != old_pub) or (cf_tok != old_cf_tok)
        if in_manual or manual_changed:
            if len(cf_tok) > 10:
                cfg["tunnel_mode"] = "cf_token"
            elif pub_norm:
                if old_mode in ("unconfigured", "cf_token", "custom_external") or (pub_norm != old_pub):
                    cfg["tunnel_mode"] = "custom_external"
            else:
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
        try:
            dcfg["min_task_interval_sec"] = max(0, min(int(self.ent_min_task_interval.text().strip()), 300))
        except ValueError:
            pass
        dcfg["reuse_idle_tab"] = bool(self.chk_reuse_idle_tab.isChecked())
        dcfg["image_engine"] = settings_presets.IMAGE_ENGINE_LABEL_TO_CODE.get(
            self.opt_image_engine.currentText(), "flow_first"
        )
        dcfg["video_engine"] = settings_presets.VIDEO_ENGINE_LABEL_TO_CODE.get(
            self.opt_video_engine.currentText(), "gemini_web_first"
        )
        dcfg["flow_video_model"] = settings_presets.FLOW_VIDEO_MODEL_LABEL_TO_CODE.get(
            self.opt_flow_video_model.currentText(), "veo_3_1_lite"
        )
        try:
            dcfg["flow_video_max_credits"] = max(1, min(int(self.ent_flow_video_max_credits.text().strip()), 500))
        except ValueError:
            dcfg["flow_video_max_credits"] = 30
        dcfg["flow_video_confirm_before_spend"] = bool(self.chk_flow_video_confirm.isChecked())

        img_out = self.ent_img_out_dir.text().strip()
        if img_out:
            dcfg["image_output_dir"] = img_out
        else:
            dcfg.pop("image_output_dir", None)
        dcfg["image_prefer_full_size"] = bool(self.chk_img_full.isChecked())
        dcfg["image_min_px"] = 1024 if self.chk_img_min_px_guard.isChecked() else 0
        dcfg["image_degraded_retry"] = 1 if self.chk_img_min_px_guard.isChecked() else 0
        dcfg["flow_batch_reuse_tab"] = bool(self.chk_flow_batch_reuse.isChecked())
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


    def _on_tunnel_watchdog_toggled(self) -> None:
        if self._loading_cfg:
            return
        val = bool(self.chk_tunnel_watchdog.isChecked())
        cfg = qt_core.read_cfg()
        cfg["tunnel_watchdog_enabled"] = val
        qt_core.write_cfg(cfg)
        self._refresh_scene_dropdown_from_ui()
        self._set_subtitle_flash(f"网络断开时自动重连已{'开启' if val else '关闭'}（已立刻生效）", color="#22c55e")


    def _on_auto_temp_pass_toggled(self) -> None:
        if self._loading_cfg:
            return
        val = bool(self.chk_auto_temp_pass.isChecked())
        cfg = qt_core.read_cfg()
        cfg.setdefault("delegate", {})["auto_temp_pass"] = val
        qt_core.write_cfg(cfg)
        self._refresh_scene_dropdown_from_ui()
        self._set_subtitle_flash(f"自动允许正在做的项目文件夹已{'开启' if val else '关闭'}（已立刻生效）", color="#22c55e")


    def _regen_bearer(self) -> None:
        cfg = qt_core.read_cfg()
        new_tok = "wk_" + secrets.token_urlsafe(32)
        cfg["bearer_token"] = new_tok
        qt_core.write_cfg(cfg)

        self.ent_bearer.blockSignals(True)
        self.ent_bearer.setText(new_tok)
        self.ent_bearer.blockSignals(False)

        pub = tunnel_manager.normalize_public_url(self.ent_pub.text().strip() or str(cfg.get("public_url", "") or ""))
        self.ent_endpoint.setText(f"{pub}/s/{new_tok}/mcp" if pub else "")
        masked = f"{new_tok[:6]}••••••{new_tok[-4:]}" if len(new_tok) > 12 else "••••••"
        self.lbl_conn_bearer_mask.setText(f"访问口令：{masked}（已自动拼入上方连接地址）")
        self._mark_dirty(restart=True)
        self._set_subtitle_flash("访问口令已换新，请点「保存并重启」使服务生效并同步更新 Gemini 网页。", color="#fbbf24")


    def _sync_beta_controls_enabled(self, enabled: bool) -> None:
        on = bool(enabled)
        for w in (
            self.opt_beta_role_mode,
            self.opt_beta_preset,
            self.ent_beta_max_rounds,
            self.ent_beta_max_ev,
            self.chk_beta_req_verify,
            self.btn_install_beta_skill,
        ):
            w.setEnabled(on)


    def _on_beta_loop_toggled(self) -> None:
        val = bool(self.chk_beta_loop.isChecked())
        self._sync_beta_controls_enabled(val)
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

