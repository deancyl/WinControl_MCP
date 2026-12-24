"""Native Qt 6 modal/modeless dialogs for WinControl_MCP console."""

from __future__ import annotations

import datetime
import json
import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import cdp_driver
import delegate_cli
import fs_atomic
import qt_core

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]


class ApprovalDialog(QDialog):
    """Topmost 30s countdown security approval prompt."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        req_file: Path,
        data: dict[str, Any],
        on_done: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.req_file = req_file
        self.req_id = str(data.get("id", req_file.stem))
        self.tool = str(data.get("tool", "win_exec"))
        self.created_at = float(data.get("created_at", time.time()))
        self._on_done = on_done
        self._decided = False

        if winsound is not None:
            try:
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except Exception:
                pass

        self.setWindowTitle("WinControl MCP 安全审批请求")
        self.setWindowIcon(qt_core.load_app_icon())
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.resize(560, 320)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(8)

        lbl_t = QLabel(f"远程客户端请求执行提权操作: {self.tool}")
        lbl_t.setStyleSheet("font-size: 14px; font-weight: 700; color: #fbbf24;")
        lay.addWidget(lbl_t)

        client_lbl = str(data.get("client", "") or "").strip()
        if client_lbl:
            lbl_c = QLabel(f"来源客户端: {client_lbl}")
            lbl_c.setStyleSheet("font-size: 12px; font-weight: 700; color: #38bdf8;")
            lay.addWidget(lbl_c)

        box = QPlainTextEdit()
        box.setReadOnly(True)
        box.setFont(QFont("Consolas", 10))
        box.setPlainText(str(data.get("detail", "")))
        lay.addWidget(box, 1)

        self.lbl_cd = QLabel("请在 30 秒内确认（超时自动拒绝）")
        self.lbl_cd.setProperty("muted", "true")
        lay.addWidget(self.lbl_cd)

        row = QHBoxLayout()
        btn_allow = QPushButton("允许本次")
        btn_allow.setProperty("variant", "green")
        btn_allow.clicked.connect(lambda: self._decide("allow_once"))
        row.addWidget(btn_allow)

        if self.tool == "win_ui_act":
            btn_lease = QPushButton("允许并开遥控 15分钟")
            btn_lease.setProperty("variant", "purple")
            btn_lease.clicked.connect(lambda: self._decide("allow_ui_lease_15m"))
        else:
            btn_lease = QPushButton("允许并开 L3 15分钟")
            btn_lease.setProperty("variant", "sky")
            btn_lease.clicked.connect(lambda: self._decide("allow_lease_15m"))
        row.addWidget(btn_lease)
        row.addStretch(1)

        btn_deny = QPushButton("拒绝")
        btn_deny.setProperty("variant", "danger")
        btn_deny.clicked.connect(lambda: self._decide("deny"))
        row.addWidget(btn_deny)
        lay.addLayout(row)

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        qt_core.apply_win32_dark_titlebar(self)
        QTimer.singleShot(120, lambda: qt_core.force_window_topmost(self))

    def _decide(self, decision: str) -> None:
        if self._decided:
            return
        self._decided = True
        self._timer.stop()
        try:
            if self.req_file.is_file():
                cur = json.loads(self.req_file.read_text(encoding="utf-8"))
                cur["status"] = decision
                fs_atomic.atomic_write_json(self.req_file, cur, indent=None, retries=3)
        except Exception as exc:
            qt_core.log_warn(f"approval_decide:{self.req_id}", exc)
        if self._on_done:
            self._on_done(self.req_id)
        self.accept()

    def _tick(self) -> None:
        rem = int(30 - (time.time() - self.created_at))
        if rem <= 0 or not self.req_file.is_file():
            self._timer.stop()
            if not self._decided:
                self._decided = True
                if self._on_done:
                    self._on_done(self.req_id)
                self.reject()
            return
        self.lbl_cd.setText(f"请在 {rem} 秒内确认（超时自动拒绝）")

    def closeEvent(self, event: Any) -> None:
        if not self._decided:
            self._decide("deny")
        super().closeEvent(event)


class CheckpointsDialog(QDialog):
    """File auto-snapshot list, diff viewer, and one-click restore dialog."""

    def __init__(self, parent: QWidget | None, dispatcher: qt_core.UiDispatcher) -> None:
        super().__init__(parent)
        self._ui = dispatcher
        self.setWindowTitle("文件自动快照与一键撤回")
        self.setWindowIcon(qt_core.load_app_icon())
        self.resize(780, 520)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        top = QHBoxLayout()
        self.lbl_info = QLabel("正在加载最近文件修改快照...")
        self.lbl_info.setProperty("section", "true")
        top.addWidget(self.lbl_info, 1)
        btn_ref = QPushButton("刷新")
        btn_ref.clicked.connect(self.load_rows)
        top.addWidget(btn_ref)
        lay.addLayout(top)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll_inner = QWidget()
        self.scroll_inner.setProperty("role", "flat")
        self.rows_lay = QVBoxLayout(self.scroll_inner)
        self.rows_lay.setContentsMargins(4, 4, 4, 4)
        self.rows_lay.setSpacing(6)
        self.rows_lay.addStretch(1)
        self.scroll.setWidget(self.scroll_inner)
        lay.addWidget(self.scroll, 1)

        self.lbl_msg = QLabel("")
        self.lbl_msg.setProperty("muted", "true")
        lay.addWidget(self.lbl_msg)

        qt_core.apply_win32_dark_titlebar(self)
        self.load_rows()

    def load_rows(self) -> None:
        def _w() -> None:
            ok, res = qt_core.internal_get("/_internal/checkpoints", timeout=3.0)
            if ok and res.get("ok"):
                rows = list(res.get("checkpoints") or [])
                self._ui.call(lambda r=rows: self._render_rows(r, ""))
            else:
                err = str(res.get("error", "服务未响应"))
                self._ui.call(lambda e=err: self._render_rows([], e))

        threading.Thread(target=_w, daemon=True).start()

    def _render_rows(self, rows: list[dict[str, Any]], err: str = "") -> None:
        if not self.isVisible() and not self.windowTitle():
            return
        qt_core.clear_layout(self.rows_lay)
        if err:
            self.lbl_info.setText("无法读取快照（请先确认 MCP 服务在线）")
            lbl = QLabel(err)
            lbl.setStyleSheet("color: #f87171;")
            self.rows_lay.addWidget(lbl)
            self.rows_lay.addStretch(1)
            return

        self.lbl_info.setText(f"最近文件修改快照（共 {len(rows)} 条 · 自动保留最近 80 条）")
        if not rows:
            lbl = QLabel("暂无快照记录。AI 使用 win_edit 或 win_write 修改文件前会自动留存快照。")
            lbl.setProperty("muted", "true")
            self.rows_lay.addWidget(lbl)
            self.rows_lay.addStretch(1)
            return

        for r in rows:
            card = QFrame()
            card.setProperty("role", "itemcard")
            cl = QHBoxLayout(card)
            cl.setContentsMargins(10, 8, 10, 8)

            info_col = QVBoxLayout()
            dp = str(r.get("display_path", "") or r.get("path", ""))
            lbl_p = QLabel(dp)
            lbl_p.setStyleSheet("font-size: 13px; font-weight: 700;")
            info_col.addWidget(lbl_p)

            ts = datetime.datetime.fromtimestamp(float(r.get("created_at", 0) or 0)).strftime("%m-%d %H:%M:%S")
            kind = "修改" if r.get("existed", True) else "新建"
            cli = f" · 账号: {r['client']}" if r.get("client") else ""
            lbl_m = QLabel(f"{ts} · {r.get('action', '')} ({kind}) · {r.get('before_size', 0)}B → {r.get('after_size', 0)}B{cli}")
            lbl_m.setProperty("muted", "true")
            info_col.addWidget(lbl_m)
            cl.addLayout(info_col, 1)

            cp_id = str(r.get("id", ""))
            btn_diff = QPushButton("看 Diff")
            btn_diff.clicked.connect(lambda _=False, cid=cp_id, p=dp: self._show_diff(cid, p))
            cl.addWidget(btn_diff)

            btn_res = QPushButton("一键恢复")
            btn_res.setProperty("variant", "teal")
            btn_res.clicked.connect(lambda _=False, cid=cp_id, p=dp: self._do_restore(cid, p, False))
            cl.addWidget(btn_res)
            self.rows_lay.addWidget(card)
        self.rows_lay.addStretch(1)

    def _show_diff(self, cp_id: str, title_path: str) -> None:
        def _w() -> None:
            ok, res = qt_core.internal_post("/_internal/checkpoints/diff", {"id": cp_id}, timeout=4.0)
            txt = str(res.get("diff", "")) if ok else f"获取 Diff 失败：{res.get('error', '服务未在线')}"

            def _pop() -> None:
                dw = QDialog(self)
                dw.setWindowTitle(f"改动对比 Diff - {title_path}")
                dw.setWindowIcon(qt_core.load_app_icon())
                dw.resize(760, 480)
                dl = QVBoxLayout(dw)
                tb = QPlainTextEdit()
                tb.setReadOnly(True)
                tb.setFont(QFont("Consolas", 10))
                tb.setPlainText(txt)
                dl.addWidget(tb)
                qt_core.apply_win32_dark_titlebar(dw)
                dw.exec()

            self._ui.call(_pop)

        threading.Thread(target=_w, daemon=True).start()

    def _do_restore(self, cp_id: str, title_path: str, force: bool = False) -> None:
        self.lbl_msg.setText(f"正在恢复 {title_path} ...")
        self.lbl_msg.setStyleSheet("color: #38bdf8;")

        def _w() -> None:
            ok, res = qt_core.internal_post("/_internal/checkpoints/restore", {"id": cp_id, "force": force}, timeout=5.0)

            def _done() -> None:
                if ok and res.get("ok"):
                    self.lbl_msg.setText(f"✓ {res.get('message', '已恢复')}")
                    self.lbl_msg.setStyleSheet("color: #4ade80;")
                    self.load_rows()
                elif res.get("conflict"):
                    self.lbl_msg.setText("⚠ 检测到并发改动，请确认是否强制覆盖")
                    self.lbl_msg.setStyleSheet("color: #fbbf24;")
                    ans = QMessageBox.warning(
                        self,
                        "检测到并发改动",
                        f"文件 {title_path} 在该快照之后又被改动过。\n确认要强制覆盖回快照 {cp_id} 吗？",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No,
                    )
                    if ans == QMessageBox.StandardButton.Yes:
                        self._do_restore(cp_id, title_path, force=True)
                else:
                    self.lbl_msg.setText(f"✗ 恢复失败：{res.get('error', '未知错误')}")
                    self.lbl_msg.setStyleSheet("color: #f87171;")

            self._ui.call(_done)

        threading.Thread(target=_w, daemon=True).start()


class AccountEditorDialog(QDialog):
    """Add or edit a Gemini account slot."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        existing: dict[str, Any] | None = None,
        on_saved: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.existing = existing
        self._on_saved = on_saved

        self.setWindowTitle("编辑 Gemini 账号" if existing else "添加 Gemini 账号")
        self.setWindowIcon(qt_core.load_app_icon())
        self.resize(500, 490)
        self.setMinimumSize(450, 440)

        cfg = qt_core.read_cfg()
        accs = delegate_cli.get_accounts(cfg)
        used_ports = {int(a.get("cdp_port", 9222) or 9222) for a in accs}
        self._next_port = 9223
        while self._next_port in used_ports:
            self._next_port += 1

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(8)

        lay.addWidget(QLabel("账号备注名（方便你自己区分）"))
        self.ent_label = QLineEdit(str((existing or {}).get("label", f"Gemini 专用号 #{len(accs) + 1}")))
        self.ent_label.setPlaceholderText("例如：我的美区 Pro 号")
        lay.addWidget(self.ent_label)

        lay.addWidget(QLabel("浏览器方式（新手强烈建议选「独立专用浏览器」）"))
        self._mode_map = {
            "独立专用浏览器（推荐，不干扰日常上网）": "managed_profile",
            "复用主浏览器指定槽位（需主浏览器开启调试端口）": "attach_existing",
        }
        rev_mode = {v: k for k, v in self._mode_map.items()}
        self.opt_mode = QComboBox()
        self.opt_mode.addItems(list(self._mode_map.keys()))
        cur_m = rev_mode.get(str((existing or {}).get("browser_mode", "managed_profile")), next(iter(self._mode_map)))
        self.opt_mode.setCurrentText(cur_m)
        lay.addWidget(self.opt_mode)

        row_np = QHBoxLayout()
        col_u = QVBoxLayout()
        col_u.addWidget(QLabel("Google 账号槽位号 (/u/N)"))
        self.ent_u = QLineEdit(str((existing or {}).get("authuser", 0)))
        col_u.addWidget(self.ent_u)
        col_p = QVBoxLayout()
        col_p.addWidget(QLabel("本地调试端口 (默认 9222+)"))
        self.ent_port = QLineEdit(str((existing or {}).get("cdp_port", self._next_port)))
        col_p.addWidget(self.ent_port)
        row_np.addLayout(col_u)
        row_np.addLayout(col_p)
        lay.addLayout(row_np)

        lay.addWidget(QLabel("你在 Gemini Developer Mode 里填的应用名（不含 @）"))
        self.ent_app = QLineEdit(str((existing or {}).get("app_mention", "WinControl")))
        self.ent_app.setPlaceholderText("例如：WinControl")
        lay.addWidget(self.ent_app)

        lay.addWidget(QLabel("本账号策略覆写（可选，默认跟随全局策略档位）"))
        self._ap_map = {"跟随全局默认（推荐）": "inherit"}
        for pk, pv in delegate_cli.SESSION_PRESETS.items():
            self._ap_map[pv["label"]] = pk
        rev_ap = {v: k for k, v in self._ap_map.items()}
        self.opt_ap = QComboBox()
        self.opt_ap.addItems(list(self._ap_map.keys()))
        cur_ap = delegate_cli.normalize_session_preset((existing or {}).get("session_preset"), allow_inherit=True)
        self.opt_ap.setCurrentText(rev_ap.get(cur_ap, "跟随全局默认（推荐）"))
        lay.addWidget(self.opt_ap)

        self.chk_dev = QCheckBox("此账号已在 Gemini 网页端开启 Developer Mode 并绑定了 WinControl")
        self.chk_dev.setChecked(bool((existing or {}).get("devmode_enabled", False)))
        lay.addWidget(self.chk_dev)
        lay.addStretch(1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btn_save = QPushButton("保存")
        btn_save.setProperty("variant", "primary")
        btn_save.setMinimumWidth(104)
        btn_save.clicked.connect(self._save)
        btns.addWidget(btn_save)
        lay.addLayout(btns)
        qt_core.apply_win32_dark_titlebar(self)

    def _save(self) -> None:
        label = self.ent_label.text().strip() or "Gemini 账号"
        bmode = self._mode_map.get(self.opt_mode.currentText(), "managed_profile")
        try:
            authuser = max(0, int(self.ent_u.text().strip() or "0"))
            port = max(1024, min(65535, int(self.ent_port.text().strip() or str(self._next_port))))
        except ValueError:
            QMessageBox.critical(self, "填写有误", "槽位号和端口必须是数字。")
            return
        app_name = self.ent_app.text().strip().lstrip("@")
        sel_ap = self._ap_map.get(self.opt_ap.currentText(), "inherit")

        c_now = qt_core.read_cfg()
        dcfg = c_now.setdefault("delegate", {})
        cur_list = dcfg.get("accounts")
        if not isinstance(cur_list, list) or not cur_list:
            cur_list = delegate_cli.get_accounts(c_now)
            dcfg["accounts"] = cur_list

        if self.existing:
            acc_id = str(self.existing.get("id", "default"))
            for item in cur_list:
                if isinstance(item, dict) and str(item.get("id")) == acc_id:
                    item.update({
                        "label": label,
                        "browser_mode": bmode,
                        "authuser": authuser,
                        "cdp_port": port,
                        "app_mention": app_name,
                        "devmode_enabled": bool(self.chk_dev.isChecked()),
                        "session_preset": sel_ap,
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
                "devmode_enabled": bool(self.chk_dev.isChecked()),
                "session_preset": sel_ap,
            }
            if bmode == "managed_profile":
                new_acc["user_data_dir"] = str(cdp_driver.default_profiles_dir() / acc_id)
            cur_list.append(new_acc)
        try:
            qt_core.write_cfg(c_now)
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", f"写入 config.json 失败：{exc}")
            return
        if self._on_saved:
            self._on_saved(label)
        self.accept()


class AccountUrlDialog(QDialog):
    """Generate and copy a per-account/task MCP endpoint URL."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        build_url_fn: Callable[[str, str], tuple[str, bool]],
        prefill_account: str = "",
        on_copied: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._build_url = build_url_fn
        self._on_copied = on_copied
        self.setWindowTitle("生成 Gemini 账号专属 MCP URL")
        self.setWindowIcon(qt_core.load_app_icon())
        self.setFixedSize(460, 260)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(6)

        hdr = QLabel("按 Gemini Web 账号生成专属接入地址")
        hdr.setStyleSheet("font-size: 14px; font-weight: 700;")
        lay.addWidget(hdr)
        desc = QLabel("同一账号下新建多个 Task 时，填写相同的“账号名”+不同“用途”，控制台会自动归类在同一账号卡片下。")
        desc.setProperty("muted", "true")
        desc.setWordWrap(True)
        lay.addWidget(desc)

        lay.addWidget(QLabel("Gemini 账号名称（必填，如 主号 / 工作号 / alice@gmail）："))
        self.ent_acc = QLineEdit(prefill_account)
        self.ent_acc.setPlaceholderText("例如：主号")
        lay.addWidget(self.ent_acc)

        lay.addWidget(QLabel("任务 / 用途备注（可选，如 手机调试 / 代码助手）："))
        self.ent_task = QLineEdit()
        self.ent_task.setPlaceholderText("留空则直接作为该账号通用入口")
        lay.addWidget(self.ent_task)
        lay.addStretch(1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(self.reject)
        btns.addWidget(b_cancel)
        b_copy = QPushButton("生成并复制 URL")
        b_copy.setProperty("variant", "sky")
        b_copy.clicked.connect(self._do_copy)
        btns.addWidget(b_copy)
        lay.addLayout(btns)
        qt_core.apply_win32_dark_titlebar(self)
        (self.ent_task if prefill_account else self.ent_acc).setFocus()

    def _do_copy(self) -> None:
        acc = re.sub(r"[\x00-\x1f\x7f/\\]+", "", self.ent_acc.text().strip())[:32]
        tsk = re.sub(r"[\x00-\x1f\x7f/\\]+", "", self.ent_task.text().strip())[:32]
        if not acc:
            self.ent_acc.setFocus()
            return
        url, has_pub = self._build_url(acc, tsk)
        QApplication.clipboard().setText(url)
        tag = f"{acc} / {tsk}" if tsk else acc
        suffix = "" if has_pub else "（未配置公网地址，已生成本地地址）"
        if self._on_copied:
            self._on_copied(f"已复制账号专属 URL [{tag}] 到剪贴板{suffix}")
        self.accept()


class BindAccountDialog(QDialog):
    """Bind or edit client alias / Gemini account name."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        dispatcher: qt_core.UiDispatcher,
        client_ids: list[str],
        cur_account: str = "",
        cur_task: str = "",
        on_done: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._ui = dispatcher
        self._client_ids = client_ids
        self._cur_account = cur_account
        self._on_done = on_done
        self.setWindowTitle("绑定 / 修改 Gemini 账号名")
        self.setWindowIcon(qt_core.load_app_icon())
        self.setFixedSize(460, 260)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(6)

        hdr = QLabel("为当前连接绑定 Gemini 账号备注（本地持久化，重启不丢失）")
        hdr.setStyleSheet("font-size: 13px; font-weight: 700;")
        lay.addWidget(hdr)
        desc = QLabel("老连接无需去网页改 URL；若多个连接绑定同一账号名，它们会自动合并展示在同一个账号分组下。")
        desc.setProperty("muted", "true")
        desc.setWordWrap(True)
        lay.addWidget(desc)

        lay.addWidget(QLabel("Gemini 账号名（如 主号 / 副号 / 工作号）："))
        self.ent_acc = QLineEdit(cur_account)
        self.ent_acc.setPlaceholderText("输入账号名称（留空则取消绑定）")
        lay.addWidget(self.ent_acc)

        lay.addWidget(QLabel("任务 / 用途备注（可选，如 手机调试 / 日常问答）："))
        self.ent_task = QLineEdit(cur_task)
        self.ent_task.setPlaceholderText("可选备注")
        lay.addWidget(self.ent_task)
        lay.addStretch(1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(self.reject)
        btns.addWidget(b_cancel)
        b_save = QPushButton("保存绑定")
        b_save.setProperty("variant", "sky")
        b_save.clicked.connect(self._do_save)
        btns.addWidget(b_save)
        lay.addLayout(btns)
        qt_core.apply_win32_dark_titlebar(self)
        self.ent_acc.setFocus()

    def _do_save(self) -> None:
        acc = re.sub(r"[\x00-\x1f\x7f/\\]+", "", self.ent_acc.text().strip())[:32]
        tsk = re.sub(r"[\x00-\x1f\x7f/\\]+", "", self.ent_task.text().strip())[:32]
        self.accept()

        def _worker() -> None:
            ok, res = qt_core.internal_post(
                "/_internal/clients/alias",
                {"client_ids": self._client_ids, "account": acc, "task": tsk},
                timeout=2.5,
            )
            if ok:
                msg = f"已绑定账号名: {acc}" if acc else "已取消账号绑定"
                if acc and not self._cur_account:
                    msg += "（提示：通用入口换 IP 会回落默认卡，建议复制账号专属 URL）"
            else:
                msg = f"绑定失败: {res.get('error', '未知错误')}"
            if self._on_done:
                self._ui.call(lambda m=msg: self._on_done(m))

        threading.Thread(target=_worker, daemon=True).start()


class OtherAgentDialog(QDialog):
    """Picker for single-project Cursor / generic host rules."""

    def __init__(self, parent: QWidget | None, on_pick: Callable[[str], None]) -> None:
        super().__init__(parent)
        self.setWindowTitle("选择要接入的其他本地 AI 工具")
        self.setWindowIcon(qt_core.load_app_icon())
        self.setFixedSize(360, 165)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)
        lbl = QLabel("Cursor / 通用工具仅支持「单项目」接入，点击后选择代码文件夹：")
        lbl.setWordWrap(True)
        lay.addWidget(lbl)
        for text, code in [("Cursor (写入 .cursor/rules)", "cursor"), ("其他通用工具 (生成 WINCONTROL_DELEGATE.md)", "generic")]:
            btn = QPushButton(text)
            btn.setProperty("variant", "primary")
            btn.setMinimumHeight(32)
            btn.clicked.connect(lambda _=False, c=code: (self.accept(), on_pick(c)))
            lay.addWidget(btn)
        qt_core.apply_win32_dark_titlebar(self)
