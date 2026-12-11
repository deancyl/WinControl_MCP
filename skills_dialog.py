"""WinControl_MCP v0.3.5 — Native Desktop Gemini Web Skills Manager Dialog.

Isolated CustomTkinter Toplevel window so `tray_app.py` stays lean.
All Chrome CDP operations run on background worker threads and marshal
UI updates back via `self.win.after(0, ...)` (zero UI freeze).
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Any, Callable

import customtkinter as ctk

import cdp_driver
import gemini_skills


CONFLICT_OPTIONS: dict[str, str] = {
    "跳过同名（保护现有，推荐）": "skip",
    "覆盖替换 (Replace skill)": "replace",
    "加 win- 前缀另存共存": "rename",
}


class GeminiSkillsDialog:
    """Modal/modeless desktop manager for Gemini Web native Skills across accounts."""

    def __init__(
        self,
        parent: ctk.CTk,
        *,
        accounts: list[dict[str, Any]],
        initial_account_id: str = "",
        chrome_path: str = "",
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        self.parent = parent
        self.accounts = [a for a in accounts if isinstance(a, dict)]
        self.chrome_path = chrome_path or ""
        self.on_changed = on_changed
        self._busy = False
        self._preset_vars: dict[str, ctk.BooleanVar] = {}
        self._current_tab = "账号已装 Skills"

        self.win = ctk.CTkToplevel(parent)
        self.win.title("WinControl — Gemini Web Skills 管理器 (v0.3.5)")
        self.win.geometry("940x680")
        self.win.minsize(820, 560)
        self.win.transient(parent)
        self.win.configure(fg_color="#0f172a")

        self._acc_label_to_obj: dict[str, dict[str, Any]] = {}
        for idx, acc in enumerate(self.accounts):
            lbl = str(acc.get("label") or acc.get("id") or f"账号#{idx+1}")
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
        self._build_ui()
        self._render_active_view()

    def _cur_account(self) -> dict[str, Any] | None:
        return self._acc_label_to_obj.get(self._selected_acc_key)

    def _build_ui(self) -> None:
        self.win.grid_columnconfigure(0, weight=1)
        self.win.grid_rowconfigure(2, weight=1)

        # Row 0: Top Account Bar
        top = ctk.CTkFrame(self.win, corner_radius=8, fg_color="#111827", border_width=1, border_color="#1f2937")
        top.grid(row=0, column=0, padx=12, pady=(10, 6), sticky="ew")

        ctk.CTkLabel(top, text="目标 Gemini 账号:", font=ctk.CTkFont(size=12, weight="bold")).pack(side="left", padx=(12, 6), pady=8)
        acc_vals = list(self._acc_label_to_obj.keys()) or ["(暂无已配置账号)"]
        self.opt_acc = ctk.CTkOptionMenu(
            top,
            values=acc_vals,
            width=210,
            height=28,
            command=self._on_account_changed,
        )
        if self._selected_acc_key:
            self.opt_acc.set(self._selected_acc_key)
        self.opt_acc.pack(side="left", padx=(0, 8), pady=8)

        self.btn_sync = ctk.CTkButton(
            top, text="🔄 同步账号 Skills", width=128, height=28, fg_color="#1d4ed8", hover_color="#1e40af", command=self._sync_current_account
        )
        self.btn_sync.pack(side="left", padx=4, pady=8)

        ctk.CTkButton(
            top, text="🌐 打开网页管理页", width=124, height=28, fg_color="#334155", hover_color="#475569", command=self._open_web_skills_page
        ).pack(side="left", padx=4, pady=8)

        self.lbl_status = ctk.CTkLabel(top, text="就绪", text_color="#94a3b8", font=ctk.CTkFont(size=11))
        self.lbl_status.pack(side="right", padx=12)

        # Row 1: Segmented View Switcher
        nav = ctk.CTkFrame(self.win, fg_color="transparent")
        nav.grid(row=1, column=0, padx=12, pady=(0, 6), sticky="ew")
        self.seg = ctk.CTkSegmentedButton(
            nav,
            values=["账号已装 Skills", "预设 Skill 库（内置 + 自定义）"],
            command=self._on_tab_changed,
        )
        self.seg.set(self._current_tab)
        self.seg.pack(side="left")

        # Row 2: Main Content Container
        self.body = ctk.CTkFrame(self.win, corner_radius=8, fg_color="#111827", border_width=1, border_color="#1f2937")
        self.body.grid(row=2, column=0, padx=12, pady=(0, 10), sticky="nsew")
        self.body.grid_columnconfigure(0, weight=1)
        self.body.grid_rowconfigure(1, weight=1)

        self.toolbar = ctk.CTkFrame(self.body, fg_color="transparent")
        self.toolbar.grid(row=0, column=0, padx=10, pady=(8, 4), sticky="ew")

        self.scroll = ctk.CTkScrollableFrame(self.body, corner_radius=6, fg_color="#0b1220")
        self.scroll.grid(row=1, column=0, padx=10, pady=(2, 10), sticky="nsew")

    def _set_status(self, text: str, color: str = "#94a3b8") -> None:
        try:
            self.lbl_status.configure(text=text, text_color=color)
        except Exception:
            pass

    def _run_bg(self, label: str, fn: Callable[[], Any], on_done: Callable[[Any, Exception | None], None]) -> None:
        if self._busy:
            messagebox.showinfo("正在执行", "当前已有 Skill 操作在进行中，请稍候完成。", parent=self.win)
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

            try:
                self.win.after(0, _finish)
            except Exception:
                self._busy = False

        threading.Thread(target=_worker, daemon=True).start()

    def _on_account_changed(self, sel: str) -> None:
        self._selected_acc_key = sel
        self._render_active_view()

    def _on_tab_changed(self, tab: str) -> None:
        self._current_tab = tab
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

        def _do() -> dict[str, Any]:
            return gemini_skills.list_account_skills(acc, chrome_path=self.chrome_path, use_cache=False)

        def _done(res: Any, err: Exception | None) -> None:
            if err:
                messagebox.showerror("同步失败", str(err), parent=self.win)
                return
            cnt = len((res or {}).get("installed") or [])
            self._set_status(f"已同步：共 {cnt} 个已装 Skill", "#4ade80")
            self._render_active_view()

        self._run_bg("正在通过 CDP 同步账号 Skills...", _do, _done)

    def _render_active_view(self) -> None:
        for w in self.toolbar.winfo_children():
            w.destroy()
        for w in self.scroll.winfo_children():
            w.destroy()

        if self._current_tab == "账号已装 Skills":
            self._render_account_skills_view()
        else:
            self._render_presets_view()

    def _render_account_skills_view(self) -> None:
        acc = self._cur_account()
        ctk.CTkButton(
            self.toolbar,
            text="+ 从本地安装 (SKILL.md / 文件夹 / ZIP)",
            width=230,
            height=26,
            fg_color="#15803d",
            hover_color="#166534",
            command=self._install_from_local_prompt,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            self.toolbar,
            text="+ 手动新建 Skill",
            width=124,
            height=26,
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._open_manual_create_dialog,
        ).pack(side="left", padx=4)

        if not acc:
            ctk.CTkLabel(self.scroll, text="尚未配置任何 Gemini 账号，请先在「账号与接入」添加账号。", text_color="#94a3b8").pack(pady=30)
            return

        cached = gemini_skills.get_cached_account_skills(str(acc.get("id", "")))
        if not cached:
            ctk.CTkLabel(
                self.scroll,
                text="该账号尚未同步过 Skills 列表。点击上方「🔄 同步账号 Skills」即可实时拉取。",
                text_color="#94a3b8",
            ).pack(pady=36)
            return

        fetched_at = float(cached.get("fetched_at", 0.0) or 0.0)
        ts_str = time.strftime("%H:%M:%S", time.localtime(fetched_at)) if fetched_at else "-"
        installed = list(cached.get("installed") or [])
        gallery = list(cached.get("gallery") or [])
        self._set_status(f"已装 {len(installed)} 个 · 上次同步 {ts_str}", "#94a3b8")

        if not installed:
            ctk.CTkLabel(self.scroll, text="该账号目前没有已安装的自定义 Skill。可切到「预设 Skill 库」一键安装。", text_color="#94a3b8").pack(pady=24)
        else:
            for item in installed:
                sname = str(item.get("name", ""))
                desc = str(item.get("description", ""))
                card = ctk.CTkFrame(self.scroll, corner_radius=6, fg_color="#1e293b")
                card.pack(fill="x", padx=4, pady=3)

                r1 = ctk.CTkFrame(card, fg_color="transparent")
                r1.pack(fill="x", padx=10, pady=(6, 2))
                ctk.CTkLabel(r1, text=sname, font=ctk.CTkFont(size=12, weight="bold")).pack(side="left")

                ctk.CTkButton(
                    r1, text="删除", width=46, height=22, fg_color="#7f1d1d", hover_color="#991b1b",
                    font=ctk.CTkFont(size=11), command=lambda n=sname: self._delete_skill_ui(n),
                ).pack(side="right", padx=(4, 0))
                if len(self.accounts) >= 2:
                    ctk.CTkButton(
                        r1, text="克隆到他号", width=76, height=22, fg_color="#334155", hover_color="#475569",
                        font=ctk.CTkFont(size=11), command=lambda n=sname: self._clone_skill_ui(n),
                    ).pack(side="right", padx=3)
                ctk.CTkButton(
                    r1, text="存为预设", width=66, height=22, fg_color="#0f766e", hover_color="#115e59",
                    font=ctk.CTkFont(size=11), command=lambda n=sname: self._save_account_skill_as_preset(n),
                ).pack(side="right", padx=3)
                ctk.CTkButton(
                    r1, text="导出 ZIP", width=66, height=22, fg_color="#334155", hover_color="#475569",
                    font=ctk.CTkFont(size=11), command=lambda n=sname: self._export_skill_ui(n),
                ).pack(side="right", padx=3)
                ctk.CTkButton(
                    r1, text="查看内容", width=66, height=22, fg_color="#0284c7", hover_color="#0369a1",
                    font=ctk.CTkFont(size=11), command=lambda n=sname: self._inspect_skill_ui(n),
                ).pack(side="right", padx=3)

                if desc:
                    ctk.CTkLabel(
                        card, text=desc[:220] + ("..." if len(desc) > 220 else ""),
                        text_color="#94a3b8", font=ctk.CTkFont(size=11), anchor="w", justify="left", wraplength=820,
                    ).pack(fill="x", padx=10, pady=(0, 6))

        if gallery:
            ctk.CTkLabel(
                self.scroll,
                text=f"官方推荐库（未安装 {len(gallery)} 个）",
                text_color="#94a3b8",
                font=ctk.CTkFont(size=12, weight="bold"),
                anchor="w",
            ).pack(fill="x", padx=6, pady=(12, 4))
            for g in gallery:
                gname = str(g.get("name", ""))
                gdesc = str(g.get("description", ""))
                row = ctk.CTkFrame(self.scroll, corner_radius=6, fg_color="#172033")
                row.pack(fill="x", padx=4, pady=2)
                ctk.CTkLabel(row, text=gname, font=ctk.CTkFont(size=11, weight="bold")).pack(side="left", padx=10, pady=6)
                ctk.CTkLabel(row, text=gdesc[:90], text_color="#64748b", font=ctk.CTkFont(size=10)).pack(side="left", padx=4)
                ctk.CTkButton(
                    row, text="+ 添加", width=60, height=22, fg_color="#1d4ed8",
                    font=ctk.CTkFont(size=11), command=lambda n=gname: self._add_gallery_ui(n),
                ).pack(side="right", padx=8, pady=5)

    def _render_presets_view(self) -> None:
        acc = self._cur_account()
        cached = gemini_skills.get_cached_account_skills(str(acc.get("id", ""))) if acc else None
        installed_names = {str(it.get("name", "")).lower() for it in (cached or {}).get("installed", [])}

        ctk.CTkLabel(self.toolbar, text="同名冲突策略:", font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 4))
        self.opt_conflict = ctk.CTkOptionMenu(self.toolbar, values=list(CONFLICT_OPTIONS.keys()), width=200, height=26)
        self.opt_conflict.set(list(CONFLICT_OPTIONS.keys())[0])
        self.opt_conflict.pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            self.toolbar, text="批量安装所选", width=104, height=26, fg_color="#15803d", hover_color="#166534",
            command=lambda: self._batch_install_presets(all_accounts=False),
        ).pack(side="left", padx=3)
        if len(self.accounts) >= 2:
            ctk.CTkButton(
                self.toolbar, text="分发到全部账号", width=112, height=26, fg_color="#0284c7", hover_color="#0369a1",
                command=lambda: self._batch_install_presets(all_accounts=True),
            ).pack(side="left", padx=3)
        ctk.CTkButton(
            self.toolbar, text="+ 导入到我的预设库", width=136, height=26, fg_color="#334155", hover_color="#475569",
            command=self._import_user_preset_ui,
        ).pack(side="right", padx=2)

        presets = gemini_skills.list_presets()
        self._preset_vars = {}
        groups = [
            ("⭐ WinControl 核心必装（兜底基座）", [p for p in presets if p["scope"] == "builtin" and p["category"] == "core"]),
            ("🧭 Antigravity 工作流套件（Draft v3 双 .md 零污染版）", [p for p in presets if p["scope"] == "builtin" and p["category"] != "core"]),
            ("📦 我的本机自定义预设", [p for p in presets if p["scope"] == "user"]),
        ]
        for g_title, items in groups:
            if not items:
                continue
            ctk.CTkLabel(self.scroll, text=g_title, font=ctk.CTkFont(size=12, weight="bold"), anchor="w").pack(fill="x", padx=6, pady=(8, 3))
            for pr in items:
                pid = pr["preset_id"]
                name = pr["name"]
                var = ctk.BooleanVar(value=(pr["category"] == "core"))
                self._preset_vars[pid] = var
                exists = name.lower() in installed_names

                card = ctk.CTkFrame(self.scroll, corner_radius=6, fg_color="#1e293b")
                card.pack(fill="x", padx=4, pady=3)
                r1 = ctk.CTkFrame(card, fg_color="transparent")
                r1.pack(fill="x", padx=8, pady=(6, 2))
                ctk.CTkCheckBox(r1, text="", variable=var, width=22).pack(side="left", padx=(2, 4))
                ctk.CTkLabel(r1, text=f"{name}  ·  {pr['title_zh']}", font=ctk.CTkFont(size=12, weight="bold")).pack(side="left")

                extra_cnt = int(pr.get("extra_file_count", 0) or 0)
                if extra_cnt:
                    ctk.CTkLabel(r1, text=f"  [含伴随文件: {', '.join(pr.get('extra_files', []))}]", text_color="#38bdf8", font=ctk.CTkFont(size=10)).pack(side="left")

                st_txt, st_col = ("已存在同名", "#fbbf24") if exists else ("未安装", "#4ade80")
                ctk.CTkLabel(r1, text=st_txt, text_color=st_col, font=ctk.CTkFont(size=11, weight="bold")).pack(side="right", padx=8)

                if pr["scope"] == "user":
                    ctk.CTkButton(
                        r1, text="移除预设", width=64, height=22, fg_color="#7f1d1d", font=ctk.CTkFont(size=11),
                        command=lambda n=name: self._delete_user_preset_ui(n),
                    ).pack(side="right", padx=2)
                ctk.CTkButton(
                    r1, text="安装", width=56, height=22, fg_color="#15803d", font=ctk.CTkFont(size=11),
                    command=lambda p=pr: self._install_single_preset(p),
                ).pack(side="right", padx=3)
                ctk.CTkButton(
                    r1, text="预览", width=52, height=22, fg_color="#334155", font=ctk.CTkFont(size=11),
                    command=lambda p=pr: self._preview_preset(p),
                ).pack(side="right", padx=3)

                ctk.CTkLabel(
                    card, text=pr["summary_zh"], text_color="#94a3b8", font=ctk.CTkFont(size=11),
                    anchor="w", justify="left", wraplength=820,
                ).pack(fill="x", padx=34, pady=(0, 6))

    # --- Actions ---

    def _show_text_modal(self, title: str, content: str) -> None:
        m = ctk.CTkToplevel(self.win)
        m.title(title)
        m.geometry("760x560")
        m.transient(self.win)
        tb = ctk.CTkTextbox(m, font=ctk.CTkFont(family="Consolas", size=11))
        tb.pack(fill="both", expand=True, padx=12, pady=(12, 6))
        tb.insert("1.0", content)
        tb.configure(state="disabled")
        bar = ctk.CTkFrame(m, fg_color="transparent")
        bar.pack(fill="x", padx=12, pady=(0, 10))
        ctk.CTkButton(
            bar, text="复制全文", width=90, fg_color="#0284c7",
            command=lambda: (m.clipboard_clear(), m.clipboard_append(content)),
        ).pack(side="right", padx=4)
        ctk.CTkButton(bar, text="关闭", width=74, fg_color="#334155", command=m.destroy).pack(side="right")

    def _preview_preset(self, pr: dict[str, Any]) -> None:
        try:
            pkg = gemini_skills.load_skill_source(Path(pr["path"]))
            text = pkg.raw_skill_md
            for k, v in sorted(pkg.extra_files.items()):
                text += f"\n\n{'='*20} 伴随文件: {k} {'='*20}\n" + v.decode("utf-8", errors="replace")
            self._show_text_modal(f"预设预览：{pkg.name}", text)
        except Exception as exc:
            messagebox.showerror("预览失败", str(exc), parent=self.win)

    def _inspect_skill_ui(self, skill_name: str) -> None:
        acc = self._cur_account()
        if not acc:
            return
        self._run_bg(
            f"正在只读拉取「{skill_name}」内容...",
            lambda: gemini_skills.inspect_account_skill(acc, skill_name, chrome_path=self.chrome_path),
            lambda res, err: (
                messagebox.showerror("读取失败", str(err or (res or {}).get("error")), parent=self.win)
                if (err or not (res or {}).get("ok"))
                else (
                    self._set_status(f"已读取「{skill_name}」", "#4ade80"),
                    self._show_text_modal(
                        f"账号 Skill 详情：{skill_name}（附件: {', '.join(res.get('attached_files') or []) or '无'}）",
                        str(res.get("skill_md", "")),
                    ),
                )
            ),
        )

    def _export_skill_ui(self, skill_name: str) -> None:
        acc = self._cur_account()
        if not acc:
            return
        dest = filedialog.askdirectory(title=f"选择导出 {skill_name}.zip 的目标文件夹", parent=self.win)
        if not dest:
            return
        self._run_bg(
            f"正在导出「{skill_name}.zip」...",
            lambda: gemini_skills.export_account_skill_zip(acc, skill_name, dest, chrome_path=self.chrome_path),
            lambda res, err: (
                messagebox.showerror("导出失败", str(err or (res or {}).get("error")), parent=self.win)
                if (err or not (res or {}).get("ok"))
                else (
                    self._set_status(f"已导出 {res.get('zip_path')}", "#4ade80"),
                    messagebox.showinfo("导出成功", f"已保存至：\n{res.get('zip_path')}\n包内文件：{', '.join(res.get('entries') or [])}", parent=self.win),
                )
            ),
        )

    def _save_account_skill_as_preset(self, skill_name: str) -> None:
        acc = self._cur_account()
        if not acc:
            return

        def _do() -> dict[str, Any]:
            import tempfile
            with tempfile.TemporaryDirectory(prefix="wc_preset_pull_") as td:
                ex = gemini_skills.export_account_skill_zip(acc, skill_name, td, chrome_path=self.chrome_path)
                if not ex.get("ok") or not ex.get("zip_path"):
                    raise RuntimeError(ex.get("error", "导出失败"))
                pkg = gemini_skills.load_skill_source(Path(ex["zip_path"]))
                return gemini_skills.save_user_preset(pkg, title_zh=f"{pkg.name} (来自 {acc.get('label', '')})")

        def _done(res: Any, err: Exception | None) -> None:
            if err:
                messagebox.showerror("保存预设失败", str(err), parent=self.win)
                return
            self._set_status(f"已沉淀为本机预设：{skill_name}", "#4ade80")
            messagebox.showinfo("保存成功", f"已将「{skill_name}」保存至本机自定义预设库，可在「预设 Skill 库」中随时分发给其他账号！", parent=self.win)

        self._run_bg(f"正在抽取「{skill_name}」保存为本机预设...", _do, _done)

    def _clone_skill_ui(self, skill_name: str) -> None:
        src = self._cur_account()
        if not src:
            return
        others = [a for a in self.accounts if str(a.get("id")) != str(src.get("id"))]
        if not others:
            return
        dlg = ctk.CTkToplevel(self.win)
        dlg.title(f"克隆 Skill「{skill_name}」到其他账号")
        dlg.geometry("420x210")
        dlg.transient(self.win)
        dlg.grab_set()
        ctk.CTkLabel(dlg, text="目标账号:", anchor="w").pack(fill="x", padx=16, pady=(14, 2))
        omap = {str(a.get("label") or a.get("id")): a for a in others}
        opt_dst = ctk.CTkOptionMenu(dlg, values=list(omap.keys()))
        opt_dst.pack(fill="x", padx=16, pady=(0, 8))
        ctk.CTkLabel(dlg, text="若目标账号已有同名:", anchor="w").pack(fill="x", padx=16, pady=(4, 2))
        opt_pol = ctk.CTkOptionMenu(dlg, values=list(CONFLICT_OPTIONS.keys()))
        opt_pol.pack(fill="x", padx=16, pady=(0, 12))

        def _go() -> None:
            dst = omap[opt_dst.get()]
            pol = CONFLICT_OPTIONS[opt_pol.get()]
            dlg.destroy()
            self._run_bg(
                f"正在克隆「{skill_name}」→「{dst.get('label')}」...",
                lambda: gemini_skills.clone_skills_between_accounts(src, dst, [skill_name], on_conflict=pol, chrome_path=self.chrome_path),
                lambda res, err: (
                    messagebox.showerror("克隆失败", str(err), parent=self.win)
                    if err
                    else (
                        self._set_status(f"克隆完成: {skill_name}", "#4ade80" if res.get("ok") else "#fbbf24"),
                        messagebox.showinfo("克隆结果", f"操作结果：{res.get('results')}", parent=self.win),
                    )
                ),
            )

        ctk.CTkButton(dlg, text="开始克隆", fg_color="#15803d", command=_go).pack(pady=4)

    def _delete_skill_ui(self, skill_name: str) -> None:
        acc = self._cur_account()
        if not acc:
            return
        if not messagebox.askyesno("确认删除", f"确定从账号「{acc.get('label')}」删除 Skill「{skill_name}」吗？\n建议删除前先「导出 ZIP」备份。", parent=self.win):
            return
        self._run_bg(
            f"正在删除「{skill_name}」...",
            lambda: gemini_skills.remove_account_skill(acc, skill_name, mode="delete", chrome_path=self.chrome_path),
            lambda res, err: (
                messagebox.showerror("删除失败", str(err or (res or {}).get("error")), parent=self.win)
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
                messagebox.showerror("添加失败", str(err or (res or {}).get("error")), parent=self.win)
                if (err or not (res or {}).get("ok"))
                else (self._set_status(f"已添加「{gallery_name}」", "#4ade80"), self._render_active_view())
            ),
        )

    def _install_from_local_prompt(self) -> None:
        acc = self._cur_account()
        if not acc:
            return
        fp = filedialog.askopenfilename(
            title="选择 SKILL.md 或 .zip Skill 包（若要选文件夹请取消后选目录）",
            filetypes=[("Skill files", "*.md *.zip"), ("All files", "*.*")],
            parent=self.win,
        )
        if not fp:
            fp = filedialog.askdirectory(title="或选择包含 SKILL.md 的 Skill 文件夹", parent=self.win)
        if not fp:
            return
        try:
            pkg = gemini_skills.load_skill_source(Path(fp))
        except Exception as exc:
            messagebox.showerror("校验失败", str(exc), parent=self.win)
            return
        self._run_bg(
            f"正在安装本地 Skill「{pkg.name}」...",
            lambda: gemini_skills.install_skill_to_account(acc, pkg, on_conflict="replace", chrome_path=self.chrome_path),
            lambda res, err: (
                messagebox.showerror("安装失败", str(err or (res or {}).get("error")), parent=self.win)
                if (err or not (res or {}).get("ok"))
                else (self._set_status(f"已安装「{res.get('name')}」({res.get('action')})", "#4ade80"), self._render_active_view())
            ),
        )

    def _open_manual_create_dialog(self) -> None:
        acc = self._cur_account()
        if not acc:
            return
        dlg = ctk.CTkToplevel(self.win)
        dlg.title("手动创建 Gemini Web Skill")
        dlg.geometry("620x520")
        dlg.transient(self.win)
        dlg.grab_set()
        ctk.CTkLabel(dlg, text="Skill 名称（kebab-case，例如 my-helper）：", anchor="w").pack(fill="x", padx=16, pady=(12, 2))
        e_name = ctk.CTkEntry(dlg, placeholder_text="my-helper")
        e_name.pack(fill="x", padx=16, pady=(0, 8))
        ctk.CTkLabel(dlg, text="触发描述（Description）：", anchor="w").pack(fill="x", padx=16, pady=(2, 2))
        e_desc = ctk.CTkEntry(dlg, placeholder_text="一句话说明何时触发及做什么")
        e_desc.pack(fill="x", padx=16, pady=(0, 8))
        ctk.CTkLabel(dlg, text="指令正文（Markdown Instructions）：", anchor="w").pack(fill="x", padx=16, pady=(2, 2))
        t_body = ctk.CTkTextbox(dlg, font=ctk.CTkFont(family="Consolas", size=11))
        t_body.pack(fill="both", expand=True, padx=16, pady=(0, 10))

        def _submit() -> None:
            try:
                md = gemini_skills.render_skill_md(e_name.get(), e_desc.get(), t_body.get("1.0", "end"))
                pkg = gemini_skills.parse_skill_md(md)
            except Exception as exc:
                messagebox.showerror("填写有误", str(exc), parent=dlg)
                return
            dlg.destroy()
            self._run_bg(
                f"正在创建 Skill「{pkg.name}」...",
                lambda: gemini_skills.install_skill_to_account(acc, pkg, on_conflict="skip", chrome_path=self.chrome_path),
                lambda res, err: (
                    messagebox.showerror("创建失败", str(err or (res or {}).get("error")), parent=self.win)
                    if (err or not (res or {}).get("ok"))
                    else (self._set_status(f"已创建「{res.get('name')}」", "#4ade80"), self._render_active_view())
                ),
            )

        bar = ctk.CTkFrame(dlg, fg_color="transparent")
        bar.pack(fill="x", padx=16, pady=(0, 12))
        ctk.CTkButton(bar, text="取消", width=80, fg_color="#334155", command=dlg.destroy).pack(side="right", padx=(6, 0))
        ctk.CTkButton(bar, text="创建并安装", width=110, fg_color="#15803d", command=_submit).pack(side="right")

    def _install_single_preset(self, pr: dict[str, Any]) -> None:
        acc = self._cur_account()
        if not acc:
            return
        pol = CONFLICT_OPTIONS.get(self.opt_conflict.get(), "skip")
        pkg = gemini_skills.load_skill_source(Path(pr["path"]))
        self._run_bg(
            f"正在安装预设「{pkg.name}」({pol})...",
            lambda: gemini_skills.install_skill_to_account(acc, pkg, on_conflict=pol, chrome_path=self.chrome_path),
            lambda res, err: (
                messagebox.showerror("安装失败", str(err or (res or {}).get("error")), parent=self.win)
                if (err or not (res or {}).get("ok"))
                else (
                    self._set_status(f"完成：{res.get('name')} ({res.get('action')})", "#4ade80"),
                    self._render_active_view(),
                )
            ),
        )

    def _batch_install_presets(self, *, all_accounts: bool = False) -> None:
        selected = [pid for pid, var in self._preset_vars.items() if var.get()]
        if not selected:
            messagebox.showinfo("未选择", "请先勾选至少一个要安装的预设 Skill。", parent=self.win)
            return
        target_accs = self.accounts if all_accounts else ([self._cur_account()] if self._cur_account() else [])
        if not target_accs:
            return
        pol = CONFLICT_OPTIONS.get(self.opt_conflict.get(), "skip")

        def _do() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            total = len(target_accs) * len(selected)
            done_n = 0
            for acc in target_accs:
                for pid in selected:
                    done_n += 1
                    pkg = gemini_skills.load_preset(pid)
                    try:
                        self.win.after(0, lambda d=done_n, t=total, a=acc.get("label"), n=pkg.name: self._set_status(f"批量安装 ({d}/{t}) {a}: {n}...", "#38bdf8"))
                    except Exception:
                        pass
                    r = gemini_skills.install_skill_to_account(acc, pkg, on_conflict=pol, chrome_path=self.chrome_path)
                    out.append({"account": acc.get("label"), "preset": pkg.name, **r})
            return out

        def _done(res: Any, err: Exception | None) -> None:
            if err:
                messagebox.showerror("批量安装失败", str(err), parent=self.win)
                return
            rows = res or []
            ok_cnt = sum(1 for r in rows if r.get("ok"))
            skip_cnt = sum(1 for r in rows if r.get("action") == "skipped_existing")
            fail_cnt = len(rows) - ok_cnt
            self._set_status(f"批量完成：成功 {ok_cnt}（跳过 {skip_cnt}），失败 {fail_cnt}", "#4ade80" if fail_cnt == 0 else "#fbbf24")
            self._render_active_view()

        self._run_bg(f"准备批量安装 {len(selected)} 项预设...", _do, _done)

    def _import_user_preset_ui(self) -> None:
        fp = filedialog.askopenfilename(
            title="选择要加入本机预设库的 SKILL.md 或 .zip",
            filetypes=[("Skill files", "*.md *.zip"), ("All files", "*.*")],
            parent=self.win,
        )
        if not fp:
            fp = filedialog.askdirectory(title="或选择包含 SKILL.md 的文件夹", parent=self.win)
        if not fp:
            return
        try:
            pkg = gemini_skills.load_skill_source(Path(fp))
            gemini_skills.save_user_preset(pkg)
            self._set_status(f"已加入我的预设库：{pkg.name}", "#4ade80")
            self._render_active_view()
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc), parent=self.win)

    def _delete_user_preset_ui(self, name: str) -> None:
        if not messagebox.askyesno("移除自定义预设", f"确定从本机预设库移除「{name}」吗？（不会影响账号上已装的 Skill）", parent=self.win):
            return
        gemini_skills.delete_user_preset(name)
        self._set_status(f"已移除预设：{name}", "#94a3b8")
        self._render_active_view()
