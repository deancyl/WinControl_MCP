"""Control & Overview Tab mixin for WinControl_MCP Qt 6 native desktop console."""

from __future__ import annotations

import html
import json
import threading
import time
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import delegate_cli
import qt_core
import qt_dialogs
import ui_state

PROFILES = qt_core.PROFILES
PROFILE_HINTS = qt_core.PROFILE_HINTS
UI_MODES = qt_core.UI_MODES


class ControlTabMixin:
    """Builds and updates the Overview & Control tab (security profiles, leases, activity stream)."""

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
        b_ws.setToolTip("打开默认工作文件夹（可在「系统设置 → 辅助工具」查看路径）")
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


    def _highlight_profile_ui(self, code: str) -> None:
        for c, btn in self._prof_btns.items():
            self._set_btn_variant_cached(f"prof_{c}", btn, "seg_active" if c == code else "seg")
        self._set_text_cached("prof_hint", self.lbl_prof_hint, PROFILE_HINTS.get(code, ""))


    def _highlight_ui_mode_ui(self, mode: str) -> None:
        for m, btn in self._ui_btns.items():
            self._set_btn_variant_cached(f"uim_{m}", btn, "seg_active" if m == mode else "seg")


    def _set_profile(self, code: str) -> None:
        cfg = qt_core.read_cfg()
        cfg["security_profile"] = code
        cfg["read_only_mode"] = (code == "L0")
        cfg["l3_lease_until"] = 0
        qt_core.write_cfg(cfg)
        self._lease_deadline_mono = 0.0
        self._highlight_profile_ui(code)
        self._set_subtitle_flash(f"权限档位已热切换为: {PROFILES[code]}")
        self._post_internal_async("/_internal/security/profile", {"profile": code})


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
        self._set_subtitle_flash(msg)
        self._post_internal_async("/_internal/security/lease", {"minutes": minutes})


    def _set_ui_mode(self, mode: str) -> None:
        cfg = qt_core.read_cfg()
        cfg["ui_remote_mode"] = mode
        if mode != "control":
            cfg["ui_remote_lease_until"] = 0
            self._ui_lease_deadline_mono = 0.0
        qt_core.write_cfg(cfg)
        self._highlight_ui_mode_ui(mode)
        self._set_subtitle_flash(f"桌面遥控 (Remote) 已切换为: {UI_MODES[mode]}")
        self._post_internal_async("/_internal/security/ui_mode", {"mode": mode})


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
        self._set_subtitle_flash(msg)
        self._post_internal_async("/_internal/security/ui_lease", {"minutes": minutes})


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


    def _open_checkpoints_dialog(self) -> None:
        qt_dialogs.CheckpointsDialog(self, self._ui).exec()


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


    def _render_lease_widgets(self) -> None:
        now_m = time.monotonic()
        rem_l3 = max(0, int(round(self._lease_deadline_mono - now_m))) if self._lease_deadline_mono > 0 else 0
        if rem_l3 > 0:
            m, s = divmod(rem_l3, 60)
            self._set_text_cached("btn_lease", self.btn_lease, f"结束租约({m}:{s:02d})")
            self._set_btn_variant_cached("btn_lease", self.btn_lease, "amber")
        else:
            self._set_text_cached("btn_lease", self.btn_lease, "L3 临时 15分")
            self._set_btn_variant_cached("btn_lease", self.btn_lease, "teal")

        rem_ui = max(0, int(round(self._ui_lease_deadline_mono - now_m))) if self._ui_lease_deadline_mono > 0 else 0
        prof = str((self._last_state or {}).get("profile", "L1"))
        ui_mode = str((self._last_state or {}).get("ui_mode", "off"))
        del_tag = "ON" if self.chk_delegate_home.isChecked() else "OFF"
        if rem_ui > 0:
            um, us = divmod(rem_ui, 60)
            self._set_text_cached("btn_ui_lease", self.btn_ui_lease, f"急停遥控({um}:{us:02d})")
            self._set_btn_variant_cached("btn_ui_lease", self.btn_ui_lease, "danger")
            self._set_text_cached("lbl_badge", self.lbl_badge, f"{prof} | 遥控 {um}:{us:02d} | 委派: {del_tag}")
            self._set_qss_cached("lbl_badge", self.lbl_badge, "color: #c084fc; font-weight: 700; font-size: 12px;")
        else:
            self._set_text_cached("btn_ui_lease", self.btn_ui_lease, "遥控 15分")
            self._set_btn_variant_cached("btn_ui_lease", self.btn_ui_lease, "purple")
            self._set_text_cached("lbl_badge", self.lbl_badge, f"{prof} | Remote: {ui_mode.upper()} | 委派: {del_tag}")
            col = "#38bdf8" if ui_mode == "off" else "#fbbf24"
            self._set_qss_cached("lbl_badge", self.lbl_badge, f"color: {col}; font-weight: 700; font-size: 12px;")

