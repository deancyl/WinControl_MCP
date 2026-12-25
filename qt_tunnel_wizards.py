"""Pure Qt 6 (PySide6) native setup wizards for WinControl_MCP v0.5.4 connection paths.

Provides three beginner-friendly, zero-jargon native dialogs:
- CloudflareAutoWizardDialog: 100% CLI-automated local-managed Named Tunnel (zero Zero Trust dashboard clicks)
- TailscaleWizardDialog: Guided auto-detect Tailscale Funnel setup (free permanent *.ts.net HTTPS URL)
- QuickTunnelDialog: 10-second ephemeral trycloudflare.com trial with HTTP 429 fallback
"""

from __future__ import annotations

import os
import platform
import re
import secrets
import threading
import webbrowser
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

import qt_core
import tunnel_manager


def _build_endpoint_preview(public_url: str, bearer_token: str) -> str:
    pub = tunnel_manager.normalize_public_url(public_url)
    tok = str(bearer_token or "").strip()
    if pub and tok:
        return f"{pub}/s/{tok}/mcp"
    return ""


def _ensure_bearer_token(cfg: dict[str, Any]) -> str:
    tok = str(cfg.get("bearer_token", "") or "").strip()
    if not tok:
        tok = "wk_" + secrets.token_urlsafe(32)
        cfg["bearer_token"] = tok
    return tok


def _open_url_safe(url: str) -> None:
    u = str(url or "").strip()
    if not u:
        return
    try:
        webbrowser.open(u)
    except Exception:
        try:
            os.startfile(u)
        except Exception:
            pass


def _make_endpoint_card(parent: QWidget) -> tuple[QFrame, QLineEdit, QPushButton, QLabel]:
    card = QFrame(parent)
    card.setProperty("role", "subcard")
    lay = QVBoxLayout(card)
    lay.setContentsMargins(12, 10, 12, 10)
    lay.setSpacing(6)

    lbl = QLabel("给 Gemini 填的连接地址（已自动生成，只读）")
    lbl.setProperty("section", "true")
    lay.addWidget(lbl)

    row = QHBoxLayout()
    row.setSpacing(8)
    ent = QLineEdit()
    ent.setReadOnly(True)
    ent.setFont(QFont("Consolas", 10))
    row.addWidget(ent, 1)

    btn_cp = QPushButton("复制地址")
    btn_cp.setProperty("variant", "sky")
    btn_cp.setMinimumWidth(88)
    row.addWidget(btn_cp)
    lay.addLayout(row)

    health_lbl = QLabel("")
    health_lbl.setWordWrap(True)
    health_lbl.setProperty("muted", "true")
    lay.addWidget(health_lbl)
    return card, ent, btn_cp, health_lbl


# ===========================================================================
# 1. Cloudflare Quick Tunnel Dialog (10s zero-account trial)
# ===========================================================================

class QuickTunnelDialog(QDialog):
    """10-second ephemeral Cloudflare Quick Tunnel launcher with HTTP 429 handling."""

    def __init__(
        self,
        parent: QWidget | None,
        dispatcher: qt_core.UiDispatcher,
        *,
        base_dir: Path | str | None = None,
        on_applied: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._ui = dispatcher
        self._base_dir = Path(base_dir) if base_dir is not None else qt_core.BASE_DIR
        self._on_applied = on_applied
        self._cancel_event = threading.Event()
        self._running = False
        self.switch_to_tailscale = False
        self.result_payload: dict[str, Any] = {}

        self.setWindowTitle("Cloudflare 10 秒临时体验")
        self.setWindowIcon(qt_core.load_app_icon())
        self.setModal(True)
        self.resize(560, 320)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        title = QLabel("Cloudflare 临时体验通道（免注册 · 10 秒可用）")
        title.setProperty("cat_title", "true")
        lay.addWidget(title)

        self.lbl_status = QLabel("准备申请临时公网 HTTPS 地址...")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setStyleSheet("color: #38bdf8; font-weight: 600;")
        lay.addWidget(self.lbl_status)

        self.warn_box = QFrame()
        self.warn_box.setProperty("role", "warnbanner")
        wl = QVBoxLayout(self.warn_box)
        wl.setContentsMargins(12, 8, 12, 8)
        self.lbl_warn = QLabel(
            "⚠ 提醒：临时体验网址在电脑重启或关闭隧道后会变化，届时需要重新复制到 Gemini；\n"
            "长期日常使用，推荐改用免费的「Tailscale 永久地址」或「自有域名全自动」。"
        )
        self.lbl_warn.setWordWrap(True)
        self.lbl_warn.setStyleSheet("color: #ffedd5; font-size: 11px;")
        wl.addWidget(self.lbl_warn)
        lay.addWidget(self.warn_box)

        self.ep_card, self.ent_ep, self.btn_copy_ep, self.lbl_health = _make_endpoint_card(self)
        self.ep_card.setVisible(False)
        self.btn_copy_ep.clicked.connect(self._copy_ep)
        lay.addWidget(self.ep_card)

        lay.addStretch(1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_switch_ts = QPushButton("改用 Tailscale 免费永久地址")
        self.btn_switch_ts.setProperty("variant", "primary")
        self.btn_switch_ts.setVisible(False)
        self.btn_switch_ts.clicked.connect(self._choose_tailscale)
        btn_row.addWidget(self.btn_switch_ts)

        self.btn_retry = QPushButton("重试")
        self.btn_retry.setVisible(False)
        self.btn_retry.clicked.connect(self._start_worker)
        btn_row.addWidget(self.btn_retry)

        btn_row.addStretch(1)

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self._on_cancel)
        btn_row.addWidget(self.btn_cancel)

        self.btn_done = QPushButton("复制并完成")
        self.btn_done.setProperty("variant", "green")
        self.btn_done.setVisible(False)
        self.btn_done.clicked.connect(self._finish_and_copy)
        btn_row.addWidget(self.btn_done)
        lay.addLayout(btn_row)

        qt_core.apply_win32_dark_titlebar(self)
        self._start_worker()

    def _start_worker(self) -> None:
        if self._running:
            return
        self._running = True
        self._cancel_event.clear()
        self.btn_retry.setVisible(False)
        self.btn_switch_ts.setVisible(False)
        self.btn_done.setVisible(False)
        self.ep_card.setVisible(False)
        self.lbl_status.setStyleSheet("color: #38bdf8; font-weight: 600;")
        self.lbl_status.setText("正在连接 Cloudflare 申请临时体验地址（约 3~10 秒）...")

        def _worker() -> None:
            try:
                cfg = qt_core.read_cfg()
                old_mode = tunnel_manager.infer_tunnel_mode(cfg)
                bind_host = str(cfg.get("bind_host", "127.0.0.1") or "127.0.0.1")
                bind_port = int(cfg.get("bind_port", 8767) or 8767)

                if old_mode != "cf_quick":
                    tunnel_manager.switch_tunnel_mode_cleanup(old_mode, "cf_quick", self._base_dir)

                res = tunnel_manager.start_cf_quick_tunnel(
                    self._base_dir,
                    bind_port=bind_port,
                    bind_host=bind_host,
                    timeout=30.0,
                    cancel_event=self._cancel_event,
                    progress_cb=lambda msg: self._ui.call(lambda m=msg: self.lbl_status.setText(m)),
                )
                if not res.get("ok"):
                    err = str(res.get("error") or "启动临时隧道失败")
                    rate_limited = bool(res.get("rate_limited", False))
                    cancelled = bool(res.get("cancelled", False))
                    self._ui.call(lambda: self._on_failed(err, rate_limited=rate_limited, cancelled=cancelled))
                    return

                pub_url = str(res["url"])
                cfg = qt_core.read_cfg()
                tok = _ensure_bearer_token(cfg)
                cfg["tunnel_mode"] = "cf_quick"
                cfg["public_url"] = pub_url
                meta = cfg.get("tunnel_meta") if isinstance(cfg.get("tunnel_meta"), dict) else {}
                meta["quick_pid"] = int(res.get("pid", 0) or 0)
                cfg["tunnel_meta"] = meta
                qt_core.write_cfg(cfg)
                qt_core.invalidate_cloudflared_cache()
                tunnel_manager.invalidate_tunnel_cache()

                ep = _build_endpoint_preview(pub_url, tok)
                self.result_payload = {"mode": "cf_quick", "public_url": pub_url, "endpoint": ep}
                self._ui.call(lambda: self._on_success(pub_url, ep))

                # Async health probe (non-blocking)
                h = tunnel_manager.check_public_health(pub_url, timeout=8.0)
                h_ok = bool(h.get("ok"))
                h_msg = str(h.get("message_cn") or "")
                self._ui.call(lambda: self._set_health(h_ok, h_msg))
            except Exception as exc:
                msg = str(exc)[:240]
                self._ui.call(lambda: self._on_failed(msg, rate_limited=False, cancelled=False))
            finally:
                self._running = False

        threading.Thread(target=_worker, daemon=True).start()

    def _on_failed(self, err: str, *, rate_limited: bool, cancelled: bool) -> None:
        if cancelled:
            self.reject()
            return
        self.lbl_status.setStyleSheet("color: #f59e0b; font-weight: 700;")
        self.lbl_status.setText(f"未启动成功：{err}")
        self.btn_retry.setVisible(True)
        self.btn_switch_ts.setVisible(True)
        if rate_limited:
            self.lbl_warn.setText(
                "💡 检测到共享代理或当前网络出口触发了 Cloudflare 临时隧道限流 (HTTP 429)。\n"
                "推荐直接切换「Tailscale 免费永久地址」，不仅不限流，而且重启电脑地址不变！"
            )

    def _on_success(self, pub_url: str, ep: str) -> None:
        self.lbl_status.setStyleSheet("color: #22c55e; font-weight: 700;")
        self.lbl_status.setText(f"已生成临时体验地址：{pub_url}")
        self.ent_ep.setText(ep)
        self.lbl_health.setText("正在验证公网连通性...")
        self.ep_card.setVisible(True)
        self.btn_done.setVisible(True)
        self.btn_cancel.setText("关闭")
        if self._on_applied:
            self._on_applied(dict(self.result_payload))

    def _set_health(self, ok: bool, msg: str) -> None:
        col = "#22c55e" if ok else "#fbbf24"
        self.lbl_health.setStyleSheet(f"color: {col}; font-size: 11px; font-weight: 600;")
        self.lbl_health.setText(f"连通性检测：{msg}")

    def _copy_ep(self) -> None:
        txt = self.ent_ep.text().strip()
        if txt:
            QApplication.clipboard().setText(txt)
            self.btn_copy_ep.setText("已复制 ✓")

    def _finish_and_copy(self) -> None:
        self._copy_ep()
        self.accept()

    def _choose_tailscale(self) -> None:
        self._cancel_event.set()
        self.switch_to_tailscale = True
        self.reject()

    def _on_cancel(self) -> None:
        self._cancel_event.set()
        if self.result_payload:
            self.accept()
        else:
            self.reject()

    def closeEvent(self, event: Any) -> None:
        self._cancel_event.set()
        super().closeEvent(event)


# ===========================================================================
# 2. Tailscale Funnel Guided Wizard (free permanent *.ts.net URL)
# ===========================================================================

class TailscaleWizardDialog(QDialog):
    """Step-by-step auto-detect wizard for Tailscale Funnel (zero custom domain)."""

    def __init__(
        self,
        parent: QWidget | None,
        dispatcher: qt_core.UiDispatcher,
        *,
        base_dir: Path | str | None = None,
        on_applied: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._ui = dispatcher
        self._base_dir = Path(base_dir) if base_dir is not None else qt_core.BASE_DIR
        self._on_applied = on_applied
        self._busy = False
        self._consent_url = ""
        self._auth_url = ""
        self.result_payload: dict[str, Any] = {}

        self.setWindowTitle("Tailscale 免费永久地址向导")
        self.setWindowIcon(qt_core.load_app_icon())
        self.setModal(True)
        self.resize(600, 410)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        title = QLabel("Tailscale 免费永久地址（无需域名 · 重启不变）")
        title.setProperty("cat_title", "true")
        lay.addWidget(title)

        sub = QLabel("程序会自动检查你的电脑状态，缺哪一步就引导你点哪一步，全程免费。")
        sub.setProperty("muted", "true")
        sub.setWordWrap(True)
        lay.addWidget(sub)

        # Checklist card
        check_card = QFrame()
        check_card.setProperty("role", "subcard")
        cl = QVBoxLayout(check_card)
        cl.setContentsMargins(12, 10, 12, 10)
        cl.setSpacing(6)
        self.lbl_s1 = QLabel("○ 1. 检测 Tailscale 客户端安装")
        self.lbl_s2 = QLabel("○ 2. 检测账号登录状态")
        self.lbl_s3 = QLabel("○ 3. 检测 MagicDNS 与自动 HTTPS 证书")
        self.lbl_s4 = QLabel("○ 4. 开启公网映射（Funnel）并获取永久网址")
        for lbl in (self.lbl_s1, self.lbl_s2, self.lbl_s3, self.lbl_s4):
            lbl.setWordWrap(True)
            cl.addWidget(lbl)
        lay.addWidget(check_card)

        # Action guidance box
        self.guide_card = QFrame()
        self.guide_card.setProperty("role", "itemcard")
        gl = QVBoxLayout(self.guide_card)
        gl.setContentsMargins(12, 10, 12, 10)
        gl.setSpacing(8)
        self.lbl_guide = QLabel("正在自动检测本机 Tailscale 状态...")
        self.lbl_guide.setWordWrap(True)
        gl.addWidget(self.lbl_guide)

        act_row = QHBoxLayout()
        act_row.setSpacing(8)
        self.btn_guide_action = QPushButton("")
        self.btn_guide_action.setProperty("variant", "primary")
        self.btn_guide_action.setVisible(False)
        self.btn_guide_action.clicked.connect(self._on_guide_action)
        act_row.addWidget(self.btn_guide_action)

        self.btn_recheck = QPushButton("重新检测")
        self.btn_recheck.clicked.connect(self._run_detect)
        act_row.addWidget(self.btn_recheck)

        self.btn_enable_funnel = QPushButton("一键开启永久地址")
        self.btn_enable_funnel.setProperty("variant", "green")
        self.btn_enable_funnel.setVisible(False)
        self.btn_enable_funnel.clicked.connect(self._run_enable_funnel)
        act_row.addWidget(self.btn_enable_funnel)
        act_row.addStretch(1)
        gl.addLayout(act_row)
        lay.addWidget(self.guide_card)

        self.ep_card, self.ent_ep, self.btn_copy_ep, self.lbl_health = _make_endpoint_card(self)
        self.ep_card.setVisible(False)
        self.btn_copy_ep.clicked.connect(self._copy_ep)
        lay.addWidget(self.ep_card)

        lay.addStretch(1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.reject)
        footer.addWidget(self.btn_close)
        self.btn_done = QPushButton("复制并完成")
        self.btn_done.setProperty("variant", "green")
        self.btn_done.setVisible(False)
        self.btn_done.clicked.connect(self._finish_and_copy)
        footer.addWidget(self.btn_done)
        lay.addLayout(footer)

        self._guide_action_url = ""
        qt_core.apply_win32_dark_titlebar(self)
        self._run_detect()

    def _set_step(self, lbl: QLabel, state: str, text: str) -> None:
        icons = {"ok": ("●", "#22c55e"), "warn": ("▲", "#fbbf24"), "err": ("✕", "#ef4444"), "wait": ("○", "#94a3b8")}
        ico, col = icons.get(state, ("○", "#94a3b8"))
        lbl.setText(f"{ico} {text}")
        lbl.setStyleSheet(f"color: {col}; font-weight: {'700' if state in ('ok', 'warn', 'err') else '400'};")

    def _run_detect(self) -> None:
        if self._busy:
            return
        self._busy = True
        self.btn_recheck.setEnabled(False)
        self.btn_enable_funnel.setVisible(False)
        self.btn_guide_action.setVisible(False)
        self.lbl_guide.setText("正在自动检测本机 Tailscale 状态...")

        def _worker() -> None:
            try:
                cfg = qt_core.read_cfg()
                port = int(cfg.get("bind_port", 8767) or 8767)
                st = tunnel_manager.detect_tailscale_state(use_cache=False, bind_port=port)
                self._ui.call(lambda: self._render_state(st, port))
            except Exception as exc:
                msg = str(exc)[:240]
                self._ui.call(lambda: self._on_detect_error(msg))
            finally:
                self._busy = False
                self._ui.call(lambda: self.btn_recheck.setEnabled(True))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_detect_error(self, msg: str) -> None:
        self.lbl_guide.setText(f"检测出错：{msg}")

    def _render_state(self, st: dict[str, Any], port: int) -> None:
        if not st.get("installed"):
            self._set_step(self.lbl_s1, "warn", "1. 未检测到 Tailscale 客户端")
            self._set_step(self.lbl_s2, "wait", "2. 等待安装并登录 Tailscale")
            self._set_step(self.lbl_s3, "wait", "3. 检测 MagicDNS 与自动 HTTPS 证书")
            self._set_step(self.lbl_s4, "wait", "4. 开启公网映射（Funnel）")
            self.lbl_guide.setText(
                "请先下载安装 Tailscale Windows 客户端（免费，用 Google 或 GitHub 账号即可登录），装好后点「重新检测」。"
            )
            self._guide_action_url = "https://tailscale.com/download/windows"
            self.btn_guide_action.setText("打开官网下载 Tailscale")
            self.btn_guide_action.setVisible(True)
            return

        self._set_step(self.lbl_s1, "ok", "1. 已安装 Tailscale 客户端")

        if not st.get("running"):
            self._set_step(self.lbl_s2, "warn", f"2. Tailscale 未登录或未启动（状态：{st.get('backend_state') or '未运行'}）")
            self._set_step(self.lbl_s3, "wait", "3. 检测 MagicDNS 与自动 HTTPS 证书")
            self._set_step(self.lbl_s4, "wait", "4. 开启公网映射（Funnel）")
            auth_url = str(st.get("auth_url") or "").strip()
            if auth_url:
                self._guide_action_url = auth_url
                self.btn_guide_action.setText("去浏览器登录 Tailscale")
                self.btn_guide_action.setVisible(True)
                self.lbl_guide.setText("请点击左侧按钮在浏览器完成 Tailscale 登录，完成后点「重新检测」。")
            else:
                self.lbl_guide.setText("请先在桌面右下角任务栏打开 Tailscale 图标并登录账号，然后点「重新检测」。")
            return

        dns_name = str(st.get("dns_name") or "").strip()
        self._set_step(self.lbl_s2, "ok", f"2. 已登录 Tailscale（设备域名：{dns_name or '已就绪'}）")

        magic_ok = bool(st.get("magic_dns_enabled"))
        https_ok = bool(st.get("https_enabled"))
        if not (magic_ok and https_ok):
            missing = []
            if not magic_ok:
                missing.append("MagicDNS")
            if not https_ok:
                missing.append("HTTPS Certificates")
            self._set_step(self.lbl_s3, "warn", f"3. 需要在 Tailscale 网页后台开启：{'、'.join(missing)}")
            self._set_step(self.lbl_s4, "wait", "4. 开启公网映射（Funnel）")
            self._guide_action_url = "https://login.tailscale.com/admin/dns"
            self.btn_guide_action.setText("打开 Tailscale DNS 设置")
            self.btn_guide_action.setVisible(True)
            self.lbl_guide.setText(
                "在打开的网页里确认开启 MagicDNS，并往下找到 HTTPS Certificates 点「Enable HTTPS」，完成后回这里点「重新检测」。"
            )
            return

        self._set_step(self.lbl_s3, "ok", "3. MagicDNS 与自动 HTTPS 证书已就绪")

        funnel = st.get("funnel") if isinstance(st.get("funnel"), dict) else {}
        if funnel.get("active") and funnel.get("public_url"):
            pub_url = str(funnel["public_url"])
            self._set_step(self.lbl_s4, "ok", f"4. Funnel 公网映射已开启：{pub_url}")
            self._apply_tailscale_config(pub_url)
            return

        self._set_step(self.lbl_s4, "warn", f"4. 尚未把本机 {port} 端口映射到公网")
        self.lbl_guide.setText("前置条件已全部通过！点击下方「一键开启永久地址」，程序会自动帮你配置好并设为开机保持。")
        self.btn_enable_funnel.setVisible(True)

    def _run_enable_funnel(self) -> None:
        if self._busy:
            return
        self._busy = True
        self.btn_enable_funnel.setEnabled(False)
        self.btn_recheck.setEnabled(False)
        self.lbl_guide.setText("正在执行 tailscale funnel --bg --yes，请稍候...")

        def _worker() -> None:
            try:
                cfg = qt_core.read_cfg()
                port = int(cfg.get("bind_port", 8767) or 8767)
                res = tunnel_manager.enable_tailscale_funnel(bind_port=port, timeout=30.0)
                self._ui.call(lambda: self._on_enable_done(res))
            except Exception as exc:
                msg = str(exc)[:240]
                self._ui.call(lambda: self._on_enable_done({"ok": False, "error": msg, "needs_consent_url": "", "public_url": ""}))
            finally:
                self._busy = False
                self._ui.call(lambda: (self.btn_enable_funnel.setEnabled(True), self.btn_recheck.setEnabled(True)))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_enable_done(self, res: dict[str, Any]) -> None:
        consent = str(res.get("needs_consent_url") or "").strip()
        if consent:
            self._set_step(self.lbl_s4, "warn", "4. 首次使用需要在浏览器点一下授权开启 Funnel")
            self._guide_action_url = consent
            self.btn_guide_action.setText("在浏览器一键开启 Funnel 权限")
            self.btn_guide_action.setVisible(True)
            self.btn_enable_funnel.setText("我已点允许，继续开启")
            self.btn_enable_funnel.setVisible(True)
            self.lbl_guide.setText("Tailscale 要求首次开启 Funnel 时在网页点一次确认按钮。点完后回来点「我已点允许，继续开启」。")
            return
        if not res.get("ok") or not res.get("public_url"):
            err = str(res.get("error") or "开启 Funnel 失败")
            self._set_step(self.lbl_s4, "err", f"4. 开启失败：{err}")
            self.lbl_guide.setText(f"开启未成功：{err}。可检查 Tailscale 客户端后点「重新检测」。")
            self.btn_enable_funnel.setVisible(True)
            return

        pub_url = str(res["public_url"])
        self._set_step(self.lbl_s4, "ok", f"4. Funnel 公网映射已开启：{pub_url}")
        self._apply_tailscale_config(pub_url)

    def _apply_tailscale_config(self, pub_url: str) -> None:
        cfg = qt_core.read_cfg()
        old_mode = tunnel_manager.infer_tunnel_mode(cfg)
        if old_mode != "tailscale_funnel":
            tunnel_manager.switch_tunnel_mode_cleanup(old_mode, "tailscale_funnel", self._base_dir)
        tok = _ensure_bearer_token(cfg)
        cfg["tunnel_mode"] = "tailscale_funnel"
        cfg["public_url"] = tunnel_manager.normalize_public_url(pub_url)
        qt_core.write_cfg(cfg)
        qt_core.invalidate_cloudflared_cache()
        tunnel_manager.invalidate_tunnel_cache()

        ep = _build_endpoint_preview(cfg["public_url"], tok)
        self.result_payload = {"mode": "tailscale_funnel", "public_url": cfg["public_url"], "endpoint": ep}
        self.btn_enable_funnel.setVisible(False)
        self.btn_guide_action.setVisible(False)
        self.lbl_guide.setText("已保存为默认连接方式！下面就是给 Gemini 填的永久连接地址，重启电脑不变。")
        self.ent_ep.setText(ep)
        self.lbl_health.setText("正在验证公网连通性...")
        self.ep_card.setVisible(True)
        self.btn_done.setVisible(True)
        if self._on_applied:
            self._on_applied(dict(self.result_payload))

        def _probe() -> None:
            h = tunnel_manager.check_public_health(cfg["public_url"], timeout=8.0)
            col = "#22c55e" if h.get("ok") else "#fbbf24"
            msg = str(h.get("message_cn") or "")
            self._ui.call(lambda: (
                self.lbl_health.setStyleSheet(f"color: {col}; font-size: 11px; font-weight: 600;"),
                self.lbl_health.setText(f"连通性检测：{msg}"),
            ))

        threading.Thread(target=_probe, daemon=True).start()

    def _on_guide_action(self) -> None:
        _open_url_safe(self._guide_action_url)

    def _copy_ep(self) -> None:
        txt = self.ent_ep.text().strip()
        if txt:
            QApplication.clipboard().setText(txt)
            self.btn_copy_ep.setText("已复制 ✓")

    def _finish_and_copy(self) -> None:
        self._copy_ep()
        self.accept()


# ===========================================================================
# 3. Cloudflare Domain Full-Auto Wizard (cf_named_local, ZERO dashboard clicks)
# ===========================================================================

class CloudflareAutoWizardDialog(QDialog):
    """Step-by-step automated Cloudflare Named Tunnel wizard (zero Zero Trust UI clicks)."""

    def __init__(
        self,
        parent: QWidget | None,
        dispatcher: qt_core.UiDispatcher,
        *,
        base_dir: Path | str | None = None,
        on_applied: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._ui = dispatcher
        self._base_dir = Path(base_dir) if base_dir is not None else qt_core.BASE_DIR
        self._on_applied = on_applied
        self._cancel_event = threading.Event()
        self._busy = False
        self.result_payload: dict[str, Any] = {}

        self.setWindowTitle("Cloudflare 域名全自动配置向导")
        self.setWindowIcon(qt_core.load_app_icon())
        self.setModal(True)
        self.resize(600, 410)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        title = QLabel("Cloudflare 域名全自动配置（零后台操作）")
        title.setProperty("cat_title", "true")
        lay.addWidget(title)

        self.lbl_step_hdr = QLabel("第 1 步 / 共 3 步：在浏览器授权你的 Cloudflare 域名")
        self.lbl_step_hdr.setStyleSheet("color: #38bdf8; font-weight: 700;")
        lay.addWidget(self.lbl_step_hdr)

        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)

        # --- Page 0: Browser Login ---
        p0 = QWidget()
        p0.setProperty("role", "flat")
        l0 = QVBoxLayout(p0)
        l0.setContentsMargins(0, 4, 0, 4)
        l0.setSpacing(10)

        d0 = QLabel(
            "前提：你已经有一个托管在 Cloudflare 上的域名（免费计划即可）。\n\n"
            "点击下方按钮后会自动打开浏览器：\n"
            "1. 登录你的 Cloudflare 账号\n"
            "2. 选中你想使用的域名，点「Authorize（授权）」\n"
            "3. 看到授权成功页面后，这里会自动跳到下一步！"
        )
        d0.setWordWrap(True)
        l0.addWidget(d0)

        self.lbl_login_status = QLabel("")
        self.lbl_login_status.setWordWrap(True)
        self.lbl_login_status.setProperty("muted", "true")
        l0.addWidget(self.lbl_login_status)

        r0 = QHBoxLayout()
        self.btn_login = QPushButton("打开浏览器授权 Cloudflare")
        self.btn_login.setProperty("variant", "primary")
        self.btn_login.clicked.connect(self._start_login)
        r0.addWidget(self.btn_login)

        self.btn_skip_login = QPushButton("已有授权缓存，直接下一步 →")
        self.btn_skip_login.setVisible(tunnel_manager.cf_cert_path(self._base_dir).is_file())
        self.btn_skip_login.clicked.connect(lambda: self._go_step(1))
        r0.addWidget(self.btn_skip_login)
        r0.addStretch(1)
        l0.addLayout(r0)
        l0.addStretch(1)
        self.stack.addWidget(p0)

        # --- Page 1: Enter Domain ---
        p1 = QWidget()
        p1.setProperty("role", "flat")
        l1 = QVBoxLayout(p1)
        l1.setContentsMargins(0, 4, 0, 4)
        l1.setSpacing(10)

        d1 = QLabel(
            "请输入你想绑定的完整访问域名（包含子域名，例如 win.example.com）：\n"
            "程序会自动创建隧道、写好 DNS 记录并启动连接，完全不用进 Zero Trust 后台！"
        )
        d1.setWordWrap(True)
        l1.addWidget(d1)

        self.ent_domain = QLineEdit()
        self.ent_domain.setPlaceholderText("例如：win.yourdomain.com")
        self.ent_domain.setFont(QFont("Consolas", 11))
        l1.addWidget(self.ent_domain)

        self.lbl_dom_err = QLabel("")
        self.lbl_dom_err.setWordWrap(True)
        self.lbl_dom_err.setStyleSheet("color: #fbbf24; font-size: 11px;")
        l1.addWidget(self.lbl_dom_err)

        r1 = QHBoxLayout()
        btn_back0 = QPushButton("← 重新授权")
        btn_back0.clicked.connect(lambda: self._go_step(0))
        r1.addWidget(btn_back0)
        r1.addStretch(1)
        self.btn_run_auto = QPushButton("开始全自动配置 →")
        self.btn_run_auto.setProperty("variant", "green")
        self.btn_run_auto.clicked.connect(self._start_auto_provision)
        r1.addWidget(self.btn_run_auto)
        l1.addLayout(r1)
        l1.addStretch(1)
        self.stack.addWidget(p1)

        # --- Page 2: Progress & Finish ---
        p2 = QWidget()
        p2.setProperty("role", "flat")
        l2 = QVBoxLayout(p2)
        l2.setContentsMargins(0, 4, 0, 4)
        l2.setSpacing(8)

        prog_card = QFrame()
        prog_card.setProperty("role", "subcard")
        pl = QVBoxLayout(prog_card)
        pl.setContentsMargins(12, 10, 12, 10)
        pl.setSpacing(5)
        self.lbl_p1 = QLabel("○ 1. 创建或复用 Cloudflare 隧道")
        self.lbl_p2 = QLabel("○ 2. 自动绑定 DNS 域名记录")
        self.lbl_p3 = QLabel("○ 3. 生成并校验本地隧道配置")
        self.lbl_p4 = QLabel("○ 4. 启动隧道并验证公网连通性")
        for lbl in (self.lbl_p1, self.lbl_p2, self.lbl_p3, self.lbl_p4):
            lbl.setWordWrap(True)
            pl.addWidget(lbl)
        l2.addWidget(prog_card)

        self.lbl_auto_msg = QLabel("")
        self.lbl_auto_msg.setWordWrap(True)
        self.lbl_auto_msg.setProperty("muted", "true")
        l2.addWidget(self.lbl_auto_msg)

        self.ep_card, self.ent_ep, self.btn_copy_ep, self.lbl_health = _make_endpoint_card(p2)
        self.ep_card.setVisible(False)
        self.btn_copy_ep.clicked.connect(self._copy_ep)
        l2.addWidget(self.ep_card)
        l2.addStretch(1)
        self.stack.addWidget(p2)

        # Footer
        footer = QHBoxLayout()
        self.btn_back_domain = QPushButton("← 修改域名")
        self.btn_back_domain.setVisible(False)
        self.btn_back_domain.clicked.connect(lambda: self._go_step(1))
        footer.addWidget(self.btn_back_domain)
        footer.addStretch(1)

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self._on_cancel)
        footer.addWidget(self.btn_cancel)

        self.btn_done = QPushButton("复制并完成")
        self.btn_done.setProperty("variant", "green")
        self.btn_done.setVisible(False)
        self.btn_done.clicked.connect(self._finish_and_copy)
        footer.addWidget(self.btn_done)
        lay.addLayout(footer)

        qt_core.apply_win32_dark_titlebar(self)

    def _go_step(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)
        headers = {
            0: "第 1 步 / 共 3 步：在浏览器授权你的 Cloudflare 域名",
            1: "第 2 步 / 共 3 步：填写要绑定的访问域名",
            2: "第 3 步 / 共 3 步：全自动创建隧道并打通公网",
        }
        self.lbl_step_hdr.setText(headers.get(idx, ""))
        self.btn_back_domain.setVisible(False)
        if idx == 1:
            self.ent_domain.setFocus()

    def _set_p(self, lbl: QLabel, state: str, text: str) -> None:
        icons = {"ok": ("●", "#22c55e"), "run": ("◌", "#38bdf8"), "err": ("✕", "#ef4444"), "wait": ("○", "#94a3b8")}
        ico, col = icons.get(state, ("○", "#94a3b8"))
        lbl.setText(f"{ico} {text}")
        lbl.setStyleSheet(f"color: {col}; font-weight: {'700' if state in ('ok', 'run', 'err') else '400'};")

    def _start_login(self) -> None:
        if self._busy:
            return
        self._busy = True
        self._cancel_event.clear()
        self.btn_login.setEnabled(False)
        self.lbl_login_status.setStyleSheet("color: #38bdf8; font-weight: 600;")
        self.lbl_login_status.setText("正在打开浏览器等待 Cloudflare 授权（可随时点右下角取消）...")

        def _worker() -> None:
            try:
                res = tunnel_manager.run_cf_login(
                    self._base_dir,
                    cancel_event=self._cancel_event,
                    timeout=180.0,
                    progress_cb=lambda m: self._ui.call(lambda txt=m: self.lbl_login_status.setText(txt)),
                )
                self._ui.call(lambda: self._on_login_done(res))
            except Exception as exc:
                msg = str(exc)[:240]
                self._ui.call(lambda: self._on_login_done({"ok": False, "error": msg}))
            finally:
                self._busy = False
                self._ui.call(lambda: self.btn_login.setEnabled(True))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_login_done(self, res: dict[str, Any]) -> None:
        if res.get("cancelled"):
            self.lbl_login_status.setStyleSheet("color: #94a3b8;")
            self.lbl_login_status.setText("已取消授权。")
            return
        if not res.get("ok"):
            err = str(res.get("error") or "授权未完成")
            self.lbl_login_status.setStyleSheet("color: #fbbf24; font-weight: 600;")
            self.lbl_login_status.setText(f"未授权成功：{err}")
            return
        self.lbl_login_status.setStyleSheet("color: #22c55e; font-weight: 700;")
        self.lbl_login_status.setText("授权成功！")
        self.btn_skip_login.setVisible(True)
        self._go_step(1)

    def _start_auto_provision(self) -> None:
        raw_dom = self.ent_domain.text().strip()
        clean_dom = re.sub(r"^https?://", "", tunnel_manager.normalize_public_url(raw_dom), flags=re.IGNORECASE).strip("/")
        if not clean_dom or "." not in clean_dom or " " in clean_dom or "/" in clean_dom:
            self.lbl_dom_err.setText("请输入有效的完整域名（例如 win.example.com，不要带路径或空格）。")
            return
        self.lbl_dom_err.setText("")
        self._go_step(2)
        self._run_provision_worker(clean_dom, overwrite_dns=False)

    def _run_provision_worker(self, hostname: str, *, overwrite_dns: bool) -> None:
        if self._busy:
            return
        self._busy = True
        self.btn_done.setVisible(False)
        self.btn_back_domain.setVisible(False)
        self.ep_card.setVisible(False)
        self._set_p(self.lbl_p1, "run", "1. 正在创建或复用 Cloudflare 隧道...")
        self._set_p(self.lbl_p2, "wait", "2. 自动绑定 DNS 域名记录")
        self._set_p(self.lbl_p3, "wait", "3. 生成并校验本地隧道配置")
        self._set_p(self.lbl_p4, "wait", "4. 启动隧道并验证公网连通性")
        self.lbl_auto_msg.setText("")

        def _worker() -> None:
            try:
                cfg = qt_core.read_cfg()
                old_mode = tunnel_manager.infer_tunnel_mode(cfg)
                bind_host = str(cfg.get("bind_host", "127.0.0.1") or "127.0.0.1")
                bind_port = int(cfg.get("bind_port", 8767) or 8767)
                pc_slug = re.sub(r"[^a-zA-Z0-9-]", "-", platform.node() or "pc").strip("-").lower() or "pc"
                tunnel_name = f"wincontrol-{pc_slug[:24]}"

                # 1. Create or reuse tunnel
                r1 = tunnel_manager.create_or_reuse_cf_tunnel(self._base_dir, tunnel_name)
                if not r1.get("ok"):
                    err = str(r1.get("error") or "创建隧道失败")
                    self._ui.call(lambda: self._fail_step(self.lbl_p1, f"1. 创建隧道失败：{err}"))
                    return
                tid = str(r1["tunnel_id"])
                cred_file = str(r1["credentials_file"])
                self._ui.call(lambda: (
                    self._set_p(self.lbl_p1, "ok", f"1. 隧道已就绪（{r1.get('name', tunnel_name)}）"),
                    self._set_p(self.lbl_p2, "run", f"2. 正在绑定域名 {hostname}..."),
                ))

                # 2. Route DNS (never silently overwrite CNAME conflict)
                r2 = tunnel_manager.route_cf_dns(self._base_dir, tid, hostname, overwrite=overwrite_dns)
                if not r2.get("ok"):
                    if r2.get("conflict") and not overwrite_dns:
                        self._ui.call(lambda: self._ask_overwrite_dns(hostname))
                        return
                    err = str(r2.get("error") or "绑定 DNS 失败")
                    self._ui.call(lambda: self._fail_step(self.lbl_p2, f"2. 绑定 DNS 失败：{err}"))
                    return
                self._ui.call(lambda: (
                    self._set_p(self.lbl_p2, "ok", f"2. 已绑定域名 {hostname}"),
                    self._set_p(self.lbl_p3, "run", "3. 正在生成并校验本地隧道配置..."),
                ))

                # 3. Write & validate config.yml
                r3 = tunnel_manager.write_and_validate_cf_config(
                    self._base_dir,
                    tid,
                    hostname,
                    bind_host=bind_host,
                    bind_port=bind_port,
                    credentials_file=cred_file,
                )
                if not r3.get("ok"):
                    err = str(r3.get("error") or "配置校验失败")
                    self._ui.call(lambda: self._fail_step(self.lbl_p3, f"3. 本地配置校验失败：{err}"))
                    return
                cfg_path = str(r3["config_path"])
                self._ui.call(lambda: (
                    self._set_p(self.lbl_p3, "ok", "3. 本地隧道配置已生成并通过校验"),
                    self._set_p(self.lbl_p4, "run", "4. 正在启动隧道并验证公网连通性..."),
                ))

                # 4. Cleanup old mode, save config, launch cf_named_local
                tunnel_manager.switch_tunnel_mode_cleanup(old_mode, "cf_named_local", self._base_dir)
                tunnel_manager.kill_cloudflared_by_kind(self._base_dir, kind="named")

                r4 = tunnel_manager.start_cf_named_local(self._base_dir, tid, config_path=cfg_path)
                if not r4.get("ok"):
                    err = str(r4.get("error") or "启动隧道进程失败")
                    self._ui.call(lambda: self._fail_step(self.lbl_p4, f"4. 启动失败：{err}"))
                    return

                pub_url = f"https://{hostname}"
                cfg = qt_core.read_cfg()
                tok = _ensure_bearer_token(cfg)
                cfg["tunnel_mode"] = "cf_named_local"
                cfg["public_url"] = pub_url
                meta = cfg.get("tunnel_meta") if isinstance(cfg.get("tunnel_meta"), dict) else {}
                meta["cf_tunnel_id"] = tid
                meta["cf_tunnel_name"] = str(r1.get("name") or tunnel_name)
                meta["cf_config_path"] = cfg_path
                meta["cf_hostname"] = hostname
                cfg["tunnel_meta"] = meta
                qt_core.write_cfg(cfg)
                qt_core.invalidate_cloudflared_cache()
                tunnel_manager.invalidate_tunnel_cache()

                ep = _build_endpoint_preview(pub_url, tok)
                self.result_payload = {"mode": "cf_named_local", "public_url": pub_url, "endpoint": ep}
                self._ui.call(lambda: self._on_provision_success(pub_url, ep))

                h = tunnel_manager.check_public_health(pub_url, timeout=10.0)
                col = "#22c55e" if h.get("ok") else "#fbbf24"
                msg = str(h.get("message_cn") or "")
                self._ui.call(lambda: (
                    self.lbl_health.setStyleSheet(f"color: {col}; font-size: 11px; font-weight: 600;"),
                    self.lbl_health.setText(f"连通性检测：{msg}"),
                ))
            except Exception as exc:
                msg = str(exc)[:240]
                self._ui.call(lambda: self._fail_step(self.lbl_p4, f"配置过程异常：{msg}"))
            finally:
                self._busy = False

        threading.Thread(target=_worker, daemon=True).start()

    def _ask_overwrite_dns(self, hostname: str) -> None:
        self._busy = False
        ans = QMessageBox.question(
            self,
            "确认覆盖已有 DNS 记录",
            f"域名 {hostname} 在 Cloudflare 中已存在解析记录。\n是否覆盖该记录并指向本机 WinControl 隧道？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._run_provision_worker(hostname, overwrite_dns=True)
        else:
            self._fail_step(self.lbl_p2, f"2. 已取消覆盖 {hostname} 的现有解析记录，可返回换一个子域名")

    def _fail_step(self, lbl: QLabel, msg: str) -> None:
        self._set_p(lbl, "err", msg)
        self.lbl_auto_msg.setStyleSheet("color: #fbbf24; font-size: 11px;")
        self.lbl_auto_msg.setText("请检查域名是否属于刚刚授权的 Cloudflare 站点，然后点击「修改域名」重试。")
        self.btn_back_domain.setVisible(True)

    def _on_provision_success(self, pub_url: str, ep: str) -> None:
        self._set_p(self.lbl_p4, "ok", f"4. 隧道已启动：{pub_url}")
        self.lbl_auto_msg.setStyleSheet("color: #22c55e; font-weight: 700;")
        self.lbl_auto_msg.setText("全部完成！首次 DNS 生效可能需要 5~20 秒，以后开机将自动重连。")
        self.ent_ep.setText(ep)
        self.lbl_health.setText("正在验证公网连通性...")
        self.ep_card.setVisible(True)
        self.btn_done.setVisible(True)
        self.btn_cancel.setText("关闭")
        if self._on_applied:
            self._on_applied(dict(self.result_payload))

    def _copy_ep(self) -> None:
        txt = self.ent_ep.text().strip()
        if txt:
            QApplication.clipboard().setText(txt)
            self.btn_copy_ep.setText("已复制 ✓")

    def _finish_and_copy(self) -> None:
        self._copy_ep()
        self.accept()

    def _on_cancel(self) -> None:
        self._cancel_event.set()
        if self.result_payload:
            self.accept()
        else:
            self.reject()

    def closeEvent(self, event: Any) -> None:
        self._cancel_event.set()
        super().closeEvent(event)
