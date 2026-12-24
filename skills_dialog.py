"""WinControl_MCP — Native Qt 6 Gemini Web Skills Manager Dialog (zero WebView2 / zero WebEngine).

All Chrome CDP operations run on background worker threads and marshal
UI updates back to the Qt GUI thread via UiDispatcher signals.
"""

from __future__ import annotations

import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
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
import gemini_skills
import qt_core

CONFLICT_OPTIONS: dict[str, str] = {
    "跳过同名（保护现有，推荐）": "skip",
    "覆盖替换 (Replace skill)": "replace",
    "加 win- 前缀另存共存": "rename",
}


class GeminiSkillsDialog(QDialog):
    """Modeless/modal Qt 6 manager for Gemini Web native Skills across accounts."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        accounts: list[dict[str, Any]],
        initial_account_id: str = "",
        chrome_path: str = "",
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.accounts = [a for a in accounts if isinstance(a, dict)]
        self.chrome_path = chrome_path or ""
        self.on_changed = on_changed
        self._busy = False
        self._preset_checks: dict[str, QCheckBox] = {}
        self._current_tab = "installed"
        self._ui = qt_core.UiDispatcher(self)

        self.setWindowTitle("WinControl — Gemini Web Skills 管理器")
        self.setWindowIcon(qt_core.load_app_icon())
        self.resize(940, 680)
        self.setMinimumSize(820, 560)

        self._acc_label_to_obj: dict[str, dict[str, Any]] = {}
        for idx, acc in enumerate(self.accounts):
            lbl = str(acc.get("label") or acc.get("id") or f"账号#{idx + 1}")
            key = lbl
            n = 2
            while key in self._acc_label_to_obj:
                key = f"{lbl} ({n})"
                n += 1
            self._acc_label_to_obj[key] = acc

        init_key = next(iter(self._acc_label_to_obj.keys()), "")
        if initial_account_id:
            for k, v in self._acc_label_to_obj.items():
                if str(v.get("id", "")) == str(initial_account_id):
                    init_key = k
                    break
        self._selected_acc_key = init_key
        self._opt_conflict: QComboBox | None = None

        self._build_ui()
        self._render_active_view()
        qt_core.apply_win32_dark_titlebar(self)

    def _cur_account(self) -> dict[str, Any] | None:
        return self._acc_label_to_obj.get(self._selected_acc_key)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # Top account bar
        top = QFrame()
        top.setProperty("role", "card")
        tl = QHBoxLayout(top)
        tl.setContentsMargins(12, 8, 12, 8)
        tl.setSpacing(8)

        lbl_a = QLabel("目标 Gemini 账号:")
        lbl_a.setStyleSheet("font-weight: 700;")
        tl.addWidget(lbl_a)

        self.opt_acc = QComboBox()
        self.opt_acc.setMinimumWidth(210)
        acc_vals = list(self._acc_label_to_obj.keys()) or ["(暂无已配置账号)"]
        self.opt_acc.addItems(acc_vals)
        if self._selected_acc_key:
            self.opt_acc.setCurrentText(self._selected_acc_key)
        self.opt_acc.currentTextChanged.connect(self._on_account_changed)
        tl.addWidget(self.opt_acc)

        btn_sync = QPushButton("同步账号 Skills")
        btn_sync.setProperty("variant", "primary")
        btn_sync.clicked.connect(self._sync_current_account)
        tl.addWidget(btn_sync)

        btn_web = QPushButton("打开网页管理页")
        btn_web.clicked.connect(self._open_web_skills_page)
        tl.addWidget(btn_web)

        tl.addStretch(1)
        self.lbl_status = QLabel("就绪")
        self.lbl_status.setProperty("muted", "true")
        tl.addWidget(self.lbl_status)
        root.addWidget(top)

        # Explicit 2-button tab switcher
        nav = QHBoxLayout()
        nav.setSpacing(6)
        self.btn_tab_inst = QPushButton("账号已装 Skills")
        self.btn_tab_inst.setProperty("variant", "seg_active")
        self.btn_tab_inst.clicked.connect(lambda: self._on_tab_changed("installed"))
        nav.addWidget(self.btn_tab_inst)

        self.btn_tab_presets = QPushButton("预设 Skill 库（内置 + 自定义）")
        self.btn_tab_presets.setProperty("variant", "seg")
        self.btn_tab_presets.clicked.connect(lambda: self._on_tab_changed("presets"))
        nav.addWidget(self.btn_tab_presets)
        nav.addStretch(1)
        root.addLayout(nav)

        # Main body card
        body = QFrame()
        body.setProperty("role", "card")
        bl = QVBoxLayout(body)
        bl.setContentsMargins(10, 8, 10, 10)
        bl.setSpacing(6)

        self.toolbar_lay = QHBoxLayout()
        self.toolbar_lay.setSpacing(6)
        bl.addLayout(self.toolbar_lay)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll_inner = QWidget()
        self.scroll_inner.setProperty("role", "flat")
        self.list_lay = QVBoxLayout(self.scroll_inner)
        self.list_lay.setContentsMargins(4, 4, 4, 4)
        self.list_lay.setSpacing(6)
        self.list_lay.addStretch(1)
        self.scroll.setWidget(self.scroll_inner)
        bl.addWidget(self.scroll, 1)
        root.addWidget(body, 1)

    def _set_status(self, text: str, color: str = "#94a3b8") -> None:
        self.lbl_status.setText(text)
        self.lbl_status.setStyleSheet(f"color: {color}; font-size: 11px;")

    def _run_bg(self, label: str, fn: Callable[[], Any], on_done: Callable[[Any, Exception | None], None]) -> None:
        if self._busy:
            QMessageBox.information(self, "正在执行", "当前已有 Skill 操作在进行中，请稍候完成。")
            return
        self._busy = True
        self._set_status(label, "#38bdf8")

        def _worker() -> None:
            res: Any = None
            err: Exception | None = None
            try:
                res = fn()
            except Exception as exc:
                err = exc

            def _finish() -> None:
                self._busy = False
                if err is not None:
                    self._set_status(f"失败: {err}", "#f87171")
                on_done(res, err)
                if self.on_changed:
                    try:
                        self.on_changed()
                    except Exception:
                        pass

            self._ui.call(_finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_account_changed(self, sel: str) -> None:
        self._selected_acc_key = sel
        self._render_active_view()

    def _on_tab_changed(self, tab: str) -> None:
        self._current_tab = tab
        qt_core.set_btn_variant(self.btn_tab_inst, "seg_active" if tab == "installed" else "seg")
        qt_core.set_btn_variant(self.btn_tab_presets, "seg_active" if tab == "presets" else "seg")
        self._render_active_view()

    def _open_web_skills_page(self) -> None:
        acc = self._cur_account()
        if not acc:
            return
        url = cdp_driver.gemini_skills_url(acc.get("authuser"))
        threading.Thread(
            target=lambda: cdp_driver.launch_account_chrome(acc, chrome_path=self.chrome_path, open_url=url, visible=True),
            daemon=True,
        ).start()
        self._set_status(f"已打开 {url}", "#4ade80")

    def _sync_current_account(self) -> None:
        acc = self._cur_account()
        if not acc:
            return

        def _done(res: Any, err: Exception | None) -> None:
            if err:
                QMessageBox.critical(self, "同步失败", str(err))
                return
            cnt = len((res or {}).get("installed") or [])
            self._set_status(f"已同步：共 {cnt} 个已装 Skill", "#4ade80")
            self._render_active_view()

        self._run_bg(
            "正在通过 CDP 同步账号 Skills...",
            lambda: gemini_skills.list_account_skills(acc, chrome_path=self.chrome_path, use_cache=False),
            _done,
        )

    def _render_active_view(self) -> None:
        qt_core.clear_layout(self.toolbar_lay)
        qt_core.clear_layout(self.list_lay)
        if self._current_tab == "installed":
            self._render_account_skills_view()
        else:
            self._render_presets_view()
        self.list_lay.addStretch(1)

    def _render_account_skills_view(self) -> None:
        acc = self._cur_account()
        b_local = QPushButton("+ 从本地安装 (SKILL.md / 文件夹 / ZIP)")
        b_local.setProperty("variant", "green")
        b_local.clicked.connect(self._install_from_local_prompt)
        self.toolbar_lay.addWidget(b_local)

        b_new = QPushButton("+ 手动新建 Skill")
        b_new.setProperty("variant", "sky")
        b_new.clicked.connect(self._open_manual_create_dialog)
        self.toolbar_lay.addWidget(b_new)
        self.toolbar_lay.addStretch(1)

        if not acc:
            lbl = QLabel("尚未配置任何 Gemini 账号，请先在「账号与接入」添加账号。")
            lbl.setProperty("muted", "true")
            self.list_lay.addWidget(lbl)
            return

        cached = gemini_skills.get_cached_account_skills(str(acc.get("id", "")))
        if not cached:
            lbl = QLabel("该账号尚未同步过 Skills 列表。点击上方「同步账号 Skills」即可实时拉取。")
            lbl.setProperty("muted", "true")
            self.list_lay.addWidget(lbl)
            return

        fetched_at = float(cached.get("fetched_at", 0.0) or 0.0)
        ts_str = time.strftime("%H:%M:%S", time.localtime(fetched_at)) if fetched_at else "-"
        installed = list(cached.get("installed") or [])
        gallery = list(cached.get("gallery") or [])
        self._set_status(f"已装 {len(installed)} 个 · 上次同步 {ts_str}", "#94a3b8")

        if not installed:
            lbl = QLabel("该账号目前没有已安装的自定义 Skill。可切到「预设 Skill 库」一键安装。")
            lbl.setProperty("muted", "true")
            self.list_lay.addWidget(lbl)
        else:
            for item in installed:
                sname = str(item.get("name", ""))
                desc = str(item.get("description", ""))
                card = QFrame()
                card.setProperty("role", "itemcard")
                cl = QVBoxLayout(card)
                cl.setContentsMargins(10, 7, 10, 7)
                cl.setSpacing(4)

                r1 = QHBoxLayout()
                lbl_n = QLabel(sname)
                lbl_n.setStyleSheet("font-weight: 700;")
                r1.addWidget(lbl_n)
                r1.addStretch(1)

                b_view = QPushButton("查看内容")
                b_view.setProperty("variant", "sky")
                b_view.clicked.connect(lambda _=False, n=sname: self._inspect_skill_ui(n))
                r1.addWidget(b_view)

                b_exp = QPushButton("导出 ZIP")
                b_exp.clicked.connect(lambda _=False, n=sname: self._export_skill_ui(n))
                r1.addWidget(b_exp)

                b_pre = QPushButton("存为预设")
                b_pre.setProperty("variant", "teal")
                b_pre.clicked.connect(lambda _=False, n=sname: self._save_account_skill_as_preset(n))
                r1.addWidget(b_pre)

                if len(self.accounts) >= 2:
                    b_cl = QPushButton("克隆到他号")
                    b_cl.clicked.connect(lambda _=False, n=sname: self._clone_skill_ui(n))
                    r1.addWidget(b_cl)

                b_del = QPushButton("删除")
                b_del.setProperty("variant", "danger")
                b_del.clicked.connect(lambda _=False, n=sname: self._delete_skill_ui(n))
                r1.addWidget(b_del)
                cl.addLayout(r1)

                if desc:
                    ld = QLabel(desc[:220] + ("..." if len(desc) > 220 else ""))
                    ld.setProperty("muted", "true")
                    ld.setWordWrap(True)
                    cl.addWidget(ld)
                self.list_lay.addWidget(card)

        if gallery:
            gh = QLabel(f"官方推荐库（未安装 {len(gallery)} 个）")
            gh.setProperty("section", "true")
            self.list_lay.addWidget(gh)
            for g in gallery:
                gname = str(g.get("name", ""))
                gdesc = str(g.get("description", ""))
                row_f = QFrame()
                row_f.setProperty("role", "itemcard_alt")
                rl = QHBoxLayout(row_f)
                rl.setContentsMargins(10, 6, 10, 6)
                ln = QLabel(gname)
                ln.setStyleSheet("font-weight: 700;")
                rl.addWidget(ln)
                ld = QLabel(gdesc[:90])
                ld.setProperty("subtle", "true")
                rl.addWidget(ld, 1)
                b_add = QPushButton("+ 添加")
                b_add.setProperty("variant", "primary")
                b_add.clicked.connect(lambda _=False, n=gname: self._add_gallery_ui(n))
                rl.addWidget(b_add)
                self.list_lay.addWidget(row_f)

    def _render_presets_view(self) -> None:
        acc = self._cur_account()
        cached = gemini_skills.get_cached_account_skills(str(acc.get("id", ""))) if acc else None
        installed_names = {str(it.get("name", "")).lower() for it in (cached or {}).get("installed", [])}

        self.toolbar_lay.addWidget(QLabel("同名冲突策略:"))
        self._opt_conflict = QComboBox()
        self._opt_conflict.addItems(list(CONFLICT_OPTIONS.keys()))
        self._opt_conflict.setMinimumWidth(200)
        self.toolbar_lay.addWidget(self._opt_conflict)

        b_batch = QPushButton("批量安装所选")
        b_batch.setProperty("variant", "green")
        b_batch.clicked.connect(lambda: self._batch_install_presets(all_accounts=False))
        self.toolbar_lay.addWidget(b_batch)

        if len(self.accounts) >= 2:
            b_all = QPushButton("分发到全部账号")
            b_all.setProperty("variant", "sky")
            b_all.clicked.connect(lambda: self._batch_install_presets(all_accounts=True))
            self.toolbar_lay.addWidget(b_all)

        self.toolbar_lay.addStretch(1)
        b_imp = QPushButton("+ 导入到我的预设库")
        b_imp.clicked.connect(self._import_user_preset_ui)
        self.toolbar_lay.addWidget(b_imp)

        presets = gemini_skills.list_presets()
        self._preset_checks = {}
        groups = [
            ("WinControl 核心必装（兜底基座）", [p for p in presets if p["scope"] == "builtin" and p["category"] == "core"]),
            ("Antigravity 工作流套件（零污染版）", [p for p in presets if p["scope"] == "builtin" and p["category"] != "core"]),
            ("我的本机自定义预设", [p for p in presets if p["scope"] == "user"]),
        ]
        for g_title, items in groups:
            if not items:
                continue
            gh = QLabel(g_title)
            gh.setProperty("section", "true")
            self.list_lay.addWidget(gh)
            for pr in items:
                pid = pr["preset_id"]
                name = pr["name"]
                exists = name.lower() in installed_names

                card = QFrame()
                card.setProperty("role", "itemcard")
                cl = QVBoxLayout(card)
                cl.setContentsMargins(10, 7, 10, 7)
                cl.setSpacing(3)

                r1 = QHBoxLayout()
                chk = QCheckBox(f"{name}  ·  {pr['title_zh']}")
                chk.setChecked(pr["category"] == "core")
                chk.setStyleSheet("font-weight: 700;")
                self._preset_checks[pid] = chk
                r1.addWidget(chk)

                extra_cnt = int(pr.get("extra_file_count", 0) or 0)
                if extra_cnt:
                    le = QLabel(f"[含伴随文件: {', '.join(pr.get('extra_files', []))}]")
                    le.setStyleSheet("color: #38bdf8; font-size: 11px;")
                    r1.addWidget(le)
                r1.addStretch(1)

                st_txt, st_col = ("已存在同名", "#fbbf24") if exists else ("未安装", "#4ade80")
                ls = QLabel(st_txt)
                ls.setStyleSheet(f"color: {st_col}; font-weight: 700; font-size: 11px;")
                r1.addWidget(ls)

                b_prev = QPushButton("预览")
                b_prev.clicked.connect(lambda _=False, p=pr: self._preview_preset(p))
                r1.addWidget(b_prev)

                b_inst = QPushButton("安装")
                b_inst.setProperty("variant", "green")
                b_inst.clicked.connect(lambda _=False, p=pr: self._install_single_preset(p))
                r1.addWidget(b_inst)

                if pr["scope"] == "user":
                    b_rm = QPushButton("移除预设")
                    b_rm.setProperty("variant", "danger")
                    b_rm.clicked.connect(lambda _=False, n=name: self._delete_user_preset_ui(n))
                    r1.addWidget(b_rm)
                cl.addLayout(r1)

                lsum = QLabel(pr["summary_zh"])
                lsum.setProperty("muted", "true")
                lsum.setWordWrap(True)
                lsum.setContentsMargins(24, 0, 0, 0)
                cl.addWidget(lsum)
                self.list_lay.addWidget(card)

    def _show_text_modal(self, title: str, content: str) -> None:
        m = QDialog(self)
        m.setWindowTitle(title)
        m.setWindowIcon(qt_core.load_app_icon())
        m.resize(760, 560)
        lay = QVBoxLayout(m)
        tb = QPlainTextEdit()
        tb.setReadOnly(True)
        tb.setFont(QFont("Consolas", 10))
        tb.setPlainText(content)
        lay.addWidget(tb, 1)
        bar = QHBoxLayout()
        bar.addStretch(1)
        b_copy = QPushButton("复制全文")
        b_copy.setProperty("variant", "sky")
        b_copy.clicked.connect(lambda: QApplication.clipboard().setText(content))
        bar.addWidget(b_copy)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(m.accept)
        bar.addWidget(b_close)
        lay.addLayout(bar)
        qt_core.apply_win32_dark_titlebar(m)
        m.exec()

    def _preview_preset(self, pr: dict[str, Any]) -> None:
        try:
            pkg = gemini_skills.load_skill_source(Path(pr["path"]))
            text = pkg.raw_skill_md
            for k, v in sorted(pkg.extra_files.items()):
                text += f"\n\n{'=' * 20} 伴随文件: {k} {'=' * 20}\n" + v.decode("utf-8", errors="replace")
            self._show_text_modal(f"预设预览：{pkg.name}", text)
        except Exception as exc:
            QMessageBox.critical(self, "预览失败", str(exc))

    def _inspect_skill_ui(self, skill_name: str) -> None:
        acc = self._cur_account()
        if not acc:
            return

        def _done(res: Any, err: Exception | None) -> None:
            if err or not (res or {}).get("ok"):
                QMessageBox.critical(self, "读取失败", str(err or (res or {}).get("error")))
                return
            self._set_status(f"已读取「{skill_name}」", "#4ade80")
            self._show_text_modal(
                f"账号 Skill 详情：{skill_name}（附件: {', '.join(res.get('attached_files') or []) or '无'}）",
                str(res.get("skill_md", "")),
            )

        self._run_bg(
            f"正在只读拉取「{skill_name}」内容...",
            lambda: gemini_skills.inspect_account_skill(acc, skill_name, chrome_path=self.chrome_path),
            _done,
        )

    def _export_skill_ui(self, skill_name: str) -> None:
        acc = self._cur_account()
        if not acc:
            return
        dest = QFileDialog.getExistingDirectory(self, f"选择导出 {skill_name}.zip 的目标文件夹")
        if not dest:
            return

        def _done(res: Any, err: Exception | None) -> None:
            if err or not (res or {}).get("ok"):
                QMessageBox.critical(self, "导出失败", str(err or (res or {}).get("error")))
                return
            self._set_status(f"已导出 {res.get('zip_path')}", "#4ade80")
            QMessageBox.information(
                self, "导出成功", f"已保存至：\n{res.get('zip_path')}\n包内文件：{', '.join(res.get('entries') or [])}"
            )

        self._run_bg(
            f"正在导出「{skill_name}.zip」...",
            lambda: gemini_skills.export_account_skill_zip(acc, skill_name, dest, chrome_path=self.chrome_path),
            _done,
        )

    def _save_account_skill_as_preset(self, skill_name: str) -> None:
        acc = self._cur_account()
        if not acc:
            return

        def _do() -> dict[str, Any]:
            with tempfile.TemporaryDirectory(prefix="wc_preset_pull_") as td:
                ex = gemini_skills.export_account_skill_zip(acc, skill_name, td, chrome_path=self.chrome_path)
                if not ex.get("ok") or not ex.get("zip_path"):
                    raise RuntimeError(ex.get("error", "导出失败"))
                pkg = gemini_skills.load_skill_source(Path(ex["zip_path"]))
                return gemini_skills.save_user_preset(pkg, title_zh=f"{pkg.name} (来自 {acc.get('label', '')})")

        def _done(_res: Any, err: Exception | None) -> None:
            if err:
                QMessageBox.critical(self, "保存预设失败", str(err))
                return
            self._set_status(f"已沉淀为本机预设：{skill_name}", "#4ade80")
            QMessageBox.information(
                self, "保存成功", f"已将「{skill_name}」保存至本机自定义预设库，可在「预设 Skill 库」中随时分发给其他账号！"
            )

        self._run_bg(f"正在抽取「{skill_name}」保存为本机预设...", _do, _done)

    def _clone_skill_ui(self, skill_name: str) -> None:
        src = self._cur_account()
        if not src:
            return
        others = [a for a in self.accounts if str(a.get("id")) != str(src.get("id"))]
        if not others:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"克隆 Skill「{skill_name}」到其他账号")
        dlg.resize(420, 210)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("目标账号:"))
        omap = {str(a.get("label") or a.get("id")): a for a in others}
        opt_dst = QComboBox()
        opt_dst.addItems(list(omap.keys()))
        lay.addWidget(opt_dst)
        lay.addWidget(QLabel("若目标账号已有同名:"))
        opt_pol = QComboBox()
        opt_pol.addItems(list(CONFLICT_OPTIONS.keys()))
        lay.addWidget(opt_pol)
        lay.addStretch(1)

        def _go() -> None:
            dst = omap[opt_dst.currentText()]
            pol = CONFLICT_OPTIONS[opt_pol.currentText()]
            dlg.accept()
            self._run_bg(
                f"正在克隆「{skill_name}」→「{dst.get('label')}」...",
                lambda: gemini_skills.clone_skills_between_accounts(
                    src, dst, [skill_name], on_conflict=pol, chrome_path=self.chrome_path
                ),
                lambda res, err: (
                    QMessageBox.critical(self, "克隆失败", str(err))
                    if err
                    else (
                        self._set_status(f"克隆完成: {skill_name}", "#4ade80" if res.get("ok") else "#fbbf24"),
                        QMessageBox.information(self, "克隆结果", f"操作结果：{res.get('results')}"),
                    )
                ),
            )

        btn = QPushButton("开始克隆")
        btn.setProperty("variant", "green")
        btn.clicked.connect(_go)
        lay.addWidget(btn)
        qt_core.apply_win32_dark_titlebar(dlg)
        dlg.exec()

    def _delete_skill_ui(self, skill_name: str) -> None:
        acc = self._cur_account()
        if not acc:
            return
        ans = QMessageBox.question(
            self,
            "确认删除",
            f"确定从账号「{acc.get('label')}」删除 Skill「{skill_name}」吗？\n建议删除前先「导出 ZIP」备份。",
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._run_bg(
            f"正在删除「{skill_name}」...",
            lambda: gemini_skills.remove_account_skill(acc, skill_name, mode="delete", chrome_path=self.chrome_path),
            lambda res, err: (
                QMessageBox.critical(self, "删除失败", str(err or (res or {}).get("error")))
                if (err or not (res or {}).get("ok"))
                else (self._set_status(f"已删除「{skill_name}」", "#4ade80"), self._render_active_view())
            ),
        )

    def _add_gallery_ui(self, gallery_name: str) -> None:
        acc = self._cur_account()
        if not acc:
            return
        self._run_bg(
            f"正在添加官方 Skill「{gallery_name}」...",
            lambda: gemini_skills.install_gallery_skill(acc, gallery_name, chrome_path=self.chrome_path),
            lambda res, err: (
                QMessageBox.critical(self, "添加失败", str(err or (res or {}).get("error")))
                if (err or not (res or {}).get("ok"))
                else (self._set_status(f"已添加「{gallery_name}」", "#4ade80"), self._render_active_view())
            ),
        )

    def _install_from_local_prompt(self) -> None:
        acc = self._cur_account()
        if not acc:
            return
        fp, _ = QFileDialog.getOpenFileName(
            self, "选择 SKILL.md 或 .zip Skill 包（若要选文件夹请取消后选目录）", "", "Skill files (*.md *.zip);;All files (*.*)"
        )
        if not fp:
            fp = QFileDialog.getExistingDirectory(self, "或选择包含 SKILL.md 的 Skill 文件夹")
        if not fp:
            return
        try:
            pkg = gemini_skills.load_skill_source(Path(fp))
        except Exception as exc:
            QMessageBox.critical(self, "校验失败", str(exc))
            return
        self._run_bg(
            f"正在安装本地 Skill「{pkg.name}」...",
            lambda: gemini_skills.install_skill_to_account(acc, pkg, on_conflict="replace", chrome_path=self.chrome_path),
            lambda res, err: (
                QMessageBox.critical(self, "安装失败", str(err or (res or {}).get("error")))
                if (err or not (res or {}).get("ok"))
                else (self._set_status(f"已安装「{res.get('name')}」({res.get('action')})", "#4ade80"), self._render_active_view())
            ),
        )

    def _open_manual_create_dialog(self) -> None:
        acc = self._cur_account()
        if not acc:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("手动创建 Gemini Web Skill")
        dlg.resize(620, 520)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("Skill 名称（kebab-case，例如 my-helper）："))
        e_name = QLineEdit()
        e_name.setPlaceholderText("my-helper")
        lay.addWidget(e_name)
        lay.addWidget(QLabel("触发描述（Description）："))
        e_desc = QLineEdit()
        e_desc.setPlaceholderText("一句话说明何时触发及做什么")
        lay.addWidget(e_desc)
        lay.addWidget(QLabel("指令正文（Markdown Instructions）："))
        t_body = QPlainTextEdit()
        t_body.setFont(QFont("Consolas", 10))
        lay.addWidget(t_body, 1)

        def _submit() -> None:
            try:
                md = gemini_skills.render_skill_md(e_name.text(), e_desc.text(), t_body.toPlainText())
                pkg = gemini_skills.parse_skill_md(md)
            except Exception as exc:
                QMessageBox.critical(dlg, "填写有误", str(exc))
                return
            dlg.accept()
            self._run_bg(
                f"正在创建 Skill「{pkg.name}」...",
                lambda: gemini_skills.install_skill_to_account(acc, pkg, on_conflict="skip", chrome_path=self.chrome_path),
                lambda res, err: (
                    QMessageBox.critical(self, "创建失败", str(err or (res or {}).get("error")))
                    if (err or not (res or {}).get("ok"))
                    else (self._set_status(f"已创建「{res.get('name')}」", "#4ade80"), self._render_active_view())
                ),
            )

        bar = QHBoxLayout()
        bar.addStretch(1)
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(dlg.reject)
        bar.addWidget(b_cancel)
        b_ok = QPushButton("创建并安装")
        b_ok.setProperty("variant", "green")
        b_ok.clicked.connect(_submit)
        bar.addWidget(b_ok)
        lay.addLayout(bar)
        qt_core.apply_win32_dark_titlebar(dlg)
        dlg.exec()

    def _current_conflict_policy(self) -> str:
        if self._opt_conflict is None:
            return "skip"
        return CONFLICT_OPTIONS.get(self._opt_conflict.currentText(), "skip")

    def _install_single_preset(self, pr: dict[str, Any]) -> None:
        acc = self._cur_account()
        if not acc:
            return
        pol = self._current_conflict_policy()
        pkg = gemini_skills.load_skill_source(Path(pr["path"]))
        self._run_bg(
            f"正在安装预设「{pkg.name}」({pol})...",
            lambda: gemini_skills.install_skill_to_account(acc, pkg, on_conflict=pol, chrome_path=self.chrome_path),
            lambda res, err: (
                QMessageBox.critical(self, "安装失败", str(err or (res or {}).get("error")))
                if (err or not (res or {}).get("ok"))
                else (self._set_status(f"完成：{res.get('name')} ({res.get('action')})", "#4ade80"), self._render_active_view())
            ),
        )

    def _batch_install_presets(self, *, all_accounts: bool = False) -> None:
        selected = [pid for pid, chk in self._preset_checks.items() if chk.isChecked()]
        if not selected:
            QMessageBox.information(self, "未选择", "请先勾选至少一个要安装的预设 Skill。")
            return
        target_accs = self.accounts if all_accounts else ([self._cur_account()] if self._cur_account() else [])
        if not target_accs:
            return
        pol = self._current_conflict_policy()

        def _do() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            total = len(target_accs) * len(selected)
            done_n = 0
            for acc in target_accs:
                for pid in selected:
                    done_n += 1
                    pkg = gemini_skills.load_preset(pid)
                    self._ui.call(
                        lambda d=done_n, t=total, a=acc.get("label"), n=pkg.name: self._set_status(
                            f"批量安装 ({d}/{t}) {a}: {n}...", "#38bdf8"
                        )
                    )
                    r = gemini_skills.install_skill_to_account(acc, pkg, on_conflict=pol, chrome_path=self.chrome_path)
                    out.append({"account": acc.get("label"), "preset": pkg.name, **r})
            return out

        def _done(res: Any, err: Exception | None) -> None:
            if err:
                QMessageBox.critical(self, "批量安装失败", str(err))
                return
            rows = res or []
            ok_cnt = sum(1 for r in rows if r.get("ok"))
            skip_cnt = sum(1 for r in rows if r.get("action") == "skipped_existing")
            fail_cnt = len(rows) - ok_cnt
            self._set_status(f"批量完成：成功 {ok_cnt}（跳过 {skip_cnt}），失败 {fail_cnt}", "#4ade80" if fail_cnt == 0 else "#fbbf24")
            self._render_active_view()

        self._run_bg(f"准备批量安装 {len(selected)} 项预设...", _do, _done)

    def _import_user_preset_ui(self) -> None:
        fp, _ = QFileDialog.getOpenFileName(
            self, "选择要加入本机预设库的 SKILL.md 或 .zip", "", "Skill files (*.md *.zip);;All files (*.*)"
        )
        if not fp:
            fp = QFileDialog.getExistingDirectory(self, "或选择包含 SKILL.md 的文件夹")
        if not fp:
            return
        try:
            pkg = gemini_skills.load_skill_source(Path(fp))
            gemini_skills.save_user_preset(pkg)
            self._set_status(f"已加入我的预设库：{pkg.name}", "#4ade80")
            self._render_active_view()
        except Exception as exc:
            QMessageBox.critical(self, "导入失败", str(exc))

    def _delete_user_preset_ui(self, name: str) -> None:
        ans = QMessageBox.question(
            self, "移除自定义预设", f"确定从本机预设库移除「{name}」吗？（不会影响账号上已装的 Skill）"
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        gemini_skills.delete_user_preset(name)
        self._set_status(f"已移除预设：{name}", "#94a3b8")
        self._render_active_view()
