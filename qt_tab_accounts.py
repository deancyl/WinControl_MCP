"""Accounts & Local AI Tools Tab mixin for WinControl_MCP Qt 6 native desktop console."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import cdp_driver
import delegate_cli
import qt_core
import qt_dialogs
import settings_presets
import skills_dialog

BASE_DIR = qt_core.BASE_DIR

LOCAL_AGENT_ROWS: list[tuple[str, str, str, bool]] = [
    ("antigravity", "Antigravity", "全局 Skill ~/.gemini/config/skills/wincontrol/", True),
    ("codex", "Codex CLI", "全局 Skill ~/.agents/skills/wincontrol/", True),
    ("claude", "Claude Code", "全局 Skill ~/.claude/skills/wincontrol/", True),
    ("trae", "TRAE CN", "全局 Skill ~/.trae-cn/skills/wincontrol/", True),
    ("workbuddy", "WorkBuddy", "全局 Skill ~/.workbuddy/skills/wincontrol/", False),
]


class AccountsTabMixin:
    """Builds and updates the Accounts & Local AI Tools tab."""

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
        self._last_upgradeable_count = 0
        self.btn_upgrade_all_skills = QPushButton("同步全部 Skill")
        self.btn_upgrade_all_skills.setEnabled(False)
        self.btn_upgrade_all_skills.setToolTip("一键将所有已接入的本地 AI 客户端（含全局与单项目）升级/同步至最新 Skill 版本")
        self.btn_upgrade_all_skills.clicked.connect(self._upgrade_all_connected_skills)
        hh.addWidget(self.btn_upgrade_all_skills)
        b_oth = QPushButton("+ Cursor / 其他（单项目）")
        b_oth.clicked.connect(self._choose_other_agent_rule)
        hh.addWidget(b_oth)
        hl.addLayout(hh)

        hnote = QLabel(
            "边界说明：本区只管写入「触发规则文件」（让本地 AI 知道如何调用 WinControl），不授予目录读写权限；"
            "单项目仅在未开全局或使用 Cursor 时需要。允许 Gemini 读写哪些目录请在「系统设置 → 文件夹与安全」管理。"
        )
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

            b_proj: QPushButton | None = None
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
                "proj_btn": b_proj,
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


    def _set_default_account(self, acc_id: str, label: str) -> None:
        cfg = qt_core.read_cfg()
        dcfg = cfg.setdefault("delegate", {})
        dcfg["default_account"] = acc_id
        qt_core.write_cfg(cfg)
        self._set_subtitle_flash(f"已将「{label}」设为默认账号（立刻生效）")
        self._refresh_delegate_async()


    def _delete_account(self, acc_id: str, label: str) -> None:
        ans = QMessageBox.question(self, "删除账号", f"确定从列表移除账号「{label}」吗？（不会删除你浏览器里的登录数据）")
        if ans != QMessageBox.StandardButton.Yes:
            return
        cfg = qt_core.read_cfg()
        dcfg = cfg.setdefault("delegate", {})
        accs = dcfg.get("accounts")
        if isinstance(accs, list):
            dcfg["accounts"] = [a for a in accs if not (isinstance(a, dict) and str(a.get("id")) == acc_id)]
            if str(dcfg.get("default_account") or "") == acc_id:
                dcfg.pop("default_account", None)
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
        app_name = str(acc.get("app_mention") or "WinControl").strip().lstrip("@") or "WinControl"
        guide = (
            f"已为你打开配置页：{url}\n"
            "且已自动复制该账号的专属 WinControl MCP 链接到剪贴板！\n\n"
            "绑定步骤（仅需 1 次）：\n"
            "1. 确认该 Google 账号已开启历史记录且为美区个人号、界面语言 English (US)。\n"
            "2. 在 Developer Mode 点「Add Custom MCP App」，协议选 Streamable HTTP。\n"
            f"3. 名称填 {app_name}（与账号编辑里的应用名一致），URL 直接 Ctrl+V 粘贴保存。\n"
            "4. 保存后在本页面点该账号的「编辑」勾选「已开启 Developer Mode」即可！"
        )
        QMessageBox.information(self, "如何绑定 Gemini Developer Mode", guide)


    def _choose_other_agent_rule(self) -> None:
        qt_dialogs.OtherAgentDialog(
            self, on_pick=lambda c: self._install_host_rule_ui(c, force_scope="project")
        ).exec()


    def _run_install_rule_subprocess(self, cli_args: list[str]) -> tuple[int, dict[str, Any]]:
        """Execute `delegate_cli.py install-rule ...` in a fresh subprocess so in-app upgrades always use latest on-disk code."""
        cmd = [sys.executable, str(BASE_DIR / "delegate_cli.py"), *cli_args]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
                timeout=30,
            )
            payload: dict[str, Any] = {}
            raw = (proc.stdout or "").strip()
            if raw:
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        payload = obj
                except Exception:
                    payload = {}
            return int(proc.returncode), payload
        except OSError:
            rc = delegate_cli.main(cli_args)
            return int(rc), {}


    def _upgrade_all_connected_skills(self) -> None:
        force = int(getattr(self, "_last_upgradeable_count", 0) or 0) <= 0
        self._set_subtitle_flash("正在批量升级/同步所有已接入的本地 AI 客户端 Skill...")

        def _do() -> None:
            cli_args = ["install-rule", "--all-connected", *(["--force"] if force else []), "--format", "json"]
            rc, res = self._run_install_rule_subprocess(cli_args)
            ver = str(res.get("latest_version") or delegate_cli.SKILL_VERSION)
            up_n = int(res.get("upgraded_count", 0) or 0)
            fail_n = int(res.get("failed_count", 0) or 0)
            if rc == 0 and fail_n == 0:
                msg = (
                    f"已一键升级/同步 {up_n} 个本地 AI 客户端至 v{ver}"
                    if up_n > 0
                    else f"全部已接入客户端已是最新 v{ver}"
                )
                self._ui.call(lambda m=msg: self._set_subtitle_flash(m))
            else:
                self._ui.call(
                    lambda: QMessageBox.warning(
                        self,
                        "批量升级部分失败",
                        f"已升级 {up_n} 项，失败 {fail_n} 项（目标版本 v{ver}），请检查对应目录写权限。",
                    )
                )
            self._invalidate_delegate_cache()
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()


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
            rc, res = self._run_install_rule_subprocess(argv)
            ver = str(res.get("skill_version") or delegate_cli.SKILL_VERSION)
            if rc == 0:
                if scope == "global":
                    gt = delegate_cli.global_rule_target(agent)
                    loc = str(gt[1]) if gt else "全局目录"
                    trig = delegate_cli.trigger_syntax_for_agent(agent)
                    tip = f"已为 {agent} 安装全局原生 Skill v{ver}！\n位置：{loc}\n\n新开对话发送「{trig} 自检」即可验通。"
                else:
                    tip = f"已为 {agent} 完成单项目接入！\n目录：{target}\n新开对话即生效。"
                self._ui.call(lambda t=tip: (self._refresh_delegate_async(), QMessageBox.information(self, "接入成功", t)))
            else:
                self._ui.call(lambda: QMessageBox.critical(self, "接入失败", f"写入 {agent} 规则失败，请检查目录写权限。"))

        threading.Thread(target=_do, daemon=True).start()


    def _upgrade_project_host_rule(self, agent: str, target_dir: str) -> None:
        def _do() -> None:
            argv = ["install-rule", "--agent", agent, "--scope", "project", "--target", target_dir, "--format", "json"]
            rc, res = self._run_install_rule_subprocess(argv)
            ver = str(res.get("skill_version") or delegate_cli.SKILL_VERSION)
            if rc == 0:
                self._ui.call(lambda: self._set_subtitle_flash(f"已将单项目 {agent} 规则升级至 v{ver}"))
            else:
                self._ui.call(lambda: QMessageBox.critical(self, "升级失败", f"升级 {agent} 单项目规则失败。"))
            self._invalidate_delegate_cache()
            self._refresh_once()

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
                rc, res = self._run_install_rule_subprocess(["install-rule", "--agent", agent, "--scope", "global", "--format", "json"])
                ver = str(res.get("skill_version") or delegate_cli.SKILL_VERSION)
                if rc == 0:
                    self._ui.call(lambda: self._set_subtitle_flash(f"已将 {agent} 升级至 v{ver} 原生 Skill"))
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
                rc, _ = self._run_install_rule_subprocess(["install-rule", "--agent", agent, "--scope", "global", "--format", "json"])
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
        cfg = qt_core.read_cfg()
        dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        accs = [a for a in (dcfg.get("accounts") or []) if isinstance(a, dict)]
        acc_port: dict[str, int] = {}
        for a in accs:
            aid = str(a.get("id") or "").strip()
            try:
                p = int(a.get("cdp_port") or 0)
            except Exception:
                p = 0
            if aid and p > 0:
                acc_port[aid] = p

        ports: list[int] = []
        for aid in getattr(self, "_human_banner_accounts", []) or []:
            p = acc_port.get(str(aid).strip())
            if p and p not in ports:
                ports.append(p)
        for a in accs:
            try:
                p = int(a.get("cdp_port") or 0)
            except Exception:
                p = 0
            if p > 0 and p not in ports:
                ports.append(p)

        def _do() -> None:
            for p in ports:
                try:
                    if cdp_driver.restore_chrome_window(p, wait_page_sec=0.3, timeout=1.5):
                        return
                except Exception:
                    continue
            if not cdp_driver.bring_chrome_window_to_front("Gemini"):
                cdp_driver.bring_chrome_window_to_front("Chrome")

        threading.Thread(target=_do, daemon=True).start()


    def _mark_human_resolved(self) -> None:
        tids = list(getattr(self, "_human_banner_task_ids", []) or [])
        accs = list(getattr(self, "_human_banner_accounts", []) or [])
        if hasattr(self, "_dismissed_human_task_ids"):
            self._dismissed_human_task_ids.update(tids)
        if hasattr(self, "human_banner"):
            self.human_banner.setVisible(False)

        def _do() -> None:
            for aid in accs:
                try:
                    qt_core.internal_post("/_internal/delegate/cooldown", {"action": "clear", "account_id": aid}, timeout=2.5)
                except Exception:
                    pass
            self._ui.call(lambda: self._set_subtitle_flash("已清除账号人工冷却，可以继续任务"))
            self._refresh_once()

        threading.Thread(target=_do, daemon=True).start()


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


    def _invalidate_delegate_cache(self) -> None:
        self._last_delegate_hosts_sig = ""
        self._last_delegate_acc_sig = ""
        self._last_unclaimed_sig = ""
        self._last_activity_sig = ""


    def _refresh_delegate_async(self) -> None:
        self._invalidate_delegate_cache()
        threading.Thread(target=self._refresh_once, daemon=True).start()


    def _render_accounts_section(self, u_accs: list[dict[str, Any]]) -> None:
        cfg_def = str((qt_core.read_cfg().get("delegate") or {}).get("default_account") or "").strip()
        eff_default_id = cfg_def if any(a["id"] == cfg_def for a in u_accs) else (u_accs[0]["id"] if u_accs else "")
        sig = json.dumps(
            [(a["id"], a["label"], a["browser_mode"], a["cdp_port"], a["cdp_reachable"], a.get("standby_ready", False),
              a["mcp_ready"], a["downgrade_reason"], a["cooldown_sec"] // 10, a["cooldown_task_sec"] // 10,
              a["cooldown_chat_sec"] // 10, a["session_preset"], a["mcp_status"], a["mcp_tool_calls"],
              a["is_executing"], a.get("skills_count"), eff_default_id) for a in u_accs],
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
            is_default = (acc_id == eff_default_id)
            if is_default:
                l_def = QLabel("★ 默认")
                l_def.setStyleSheet(
                    "color: #4ade80; font-weight: 700; padding: 1px 6px; "
                    "border: 1px solid #166534; border-radius: 8px;"
                )
                r1.addWidget(l_def)
            r1.addStretch(1)

            if not is_default:
                b_def = QPushButton("设为默认")
                b_def.clicked.connect(lambda _=False, aid=acc_id, lb=a["label"]: self._set_default_account(aid, lb))
                r1.addWidget(b_def)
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
        grows = local_sum.get("global_rows") or {}
        up_cnt = int(local_sum.get("upgradeable_count", 0) or 0)
        tot_cnt = int(local_sum.get("total_valid", 0) or 0)
        sig = json.dumps(
            {
                "up": up_cnt,
                "tot": tot_cnt,
                "rows": [
                    (
                        k,
                        bool(v.get("connected")),
                        str(v.get("status_level", "")),
                        str(v.get("status_text", "")),
                        bool(v.get("host_detected", True)),
                    )
                    for k, v in sorted(grows.items())
                ],
            },
            sort_keys=True,
        )
        if sig == self._last_local_agents_sig:
            return
        self._last_local_agents_sig = sig
        self._last_upgradeable_count = up_cnt
        btn_all = getattr(self, "btn_upgrade_all_skills", None)
        if btn_all is not None:
            if up_cnt > 0:
                self._set_enabled_cached("ag_up_all", btn_all, True)
                self._set_text_cached("ag_up_all", btn_all, f"一键升级全部 ({up_cnt})")
                self._set_btn_variant_cached("ag_up_all", btn_all, "amber")
                btn_all.setToolTip("一键将所有已接入的本地 AI 客户端（含全局与单项目）升级至最新 Skill 版本")
            elif tot_cnt > 0:
                self._set_enabled_cached("ag_up_all", btn_all, True)
                self._set_text_cached("ag_up_all", btn_all, "同步全部 Skill")
                self._set_btn_variant_cached("ag_up_all", btn_all, "")
                btn_all.setToolTip("将所有已接入的本地 AI 客户端重新同步为当前最新 Skill 模板")
            else:
                self._set_enabled_cached("ag_up_all", btn_all, False)
                self._set_text_cached("ag_up_all", btn_all, "同步全部 Skill")
                self._set_btn_variant_cached("ag_up_all", btn_all, "")
        for ag_key, info in grows.items():
            chk = self._local_agent_checks.get(ag_key)
            wmap = self._local_agent_widgets.get(ag_key)
            if chk is not None and chk.isChecked() != bool(info["connected"]):
                chk.setChecked(bool(info["connected"]))
            if not wmap:
                continue
            connected = bool(info["connected"])
            b_proj: QPushButton | None = wmap.get("proj_btn")
            if b_proj is not None:
                self._set_enabled_cached(f"ag_proj_{ag_key}", b_proj, not connected)
                b_proj.setToolTip(
                    "已开启全局，所有项目自动可用，无需单独添加" if connected else "仅为指定单个项目目录写入触发规则"
                )
            lvl = str(info.get("status_level", "uninstalled"))
            txt = str(info.get("status_text", "未接入"))
            lbl_s: QLabel = wmap["status"]
            b_act: QPushButton = wmap["action_btn"]
            b_open: QPushButton = wmap["open_btn"]
            if lvl == "verified":
                self._set_text_cached(f"ag_st_{ag_key}", lbl_s, f"● {txt}")
                self._set_qss_cached(f"ag_st_{ag_key}", lbl_s, "color: #4ade80; font-size: 11px;")
                self._set_enabled_cached(f"ag_op_{ag_key}", b_open, True)
                wmap["action_mode"] = "verify"
                self._set_text_cached(f"ag_ac_{ag_key}", b_act, "验证")
                self._set_btn_variant_cached(f"ag_ac_{ag_key}", b_act, "sky")
                self._set_enabled_cached(f"ag_ac_{ag_key}", b_act, True)
            elif lvl == "installed_unverified":
                self._set_text_cached(f"ag_st_{ag_key}", lbl_s, f"◐ {txt}")
                self._set_qss_cached(f"ag_st_{ag_key}", lbl_s, "color: #38bdf8; font-size: 11px;")
                self._set_enabled_cached(f"ag_op_{ag_key}", b_open, True)
                wmap["action_mode"] = "verify"
                self._set_text_cached(f"ag_ac_{ag_key}", b_act, "验证")
                self._set_btn_variant_cached(f"ag_ac_{ag_key}", b_act, "sky")
                self._set_enabled_cached(f"ag_ac_{ag_key}", b_act, True)
            elif lvl == "needs_attention":
                self._set_text_cached(f"ag_st_{ag_key}", lbl_s, f"⚠ {txt}")
                self._set_qss_cached(f"ag_st_{ag_key}", lbl_s, "color: #fbbf24; font-size: 11px;")
                self._set_enabled_cached(f"ag_op_{ag_key}", b_open, True)
                wmap["action_mode"] = "upgrade"
                self._set_text_cached(f"ag_ac_{ag_key}", b_act, "升级迁移")
                self._set_btn_variant_cached(f"ag_ac_{ag_key}", b_act, "amber")
                self._set_enabled_cached(f"ag_ac_{ag_key}", b_act, True)
            else:
                self._set_text_cached(f"ag_st_{ag_key}", lbl_s, "○ 未接入" if info.get("host_detected", True) else "○ 未检测到客户端")
                self._set_qss_cached(f"ag_st_{ag_key}", lbl_s, "color: #94a3b8; font-size: 11px;")
                self._set_enabled_cached(f"ag_op_{ag_key}", b_open, False)
                wmap["action_mode"] = "verify"
                self._set_text_cached(f"ag_ac_{ag_key}", b_act, "验证")
                self._set_enabled_cached(f"ag_ac_{ag_key}", b_act, False)


    def _render_project_hosts_section(self, local_sum: dict[str, Any]) -> None:
        items = local_sum["project_items"]
        global_connected = {
            str(k).strip().lower()
            for k, v in (local_sum.get("global_rows") or {}).items()
            if isinstance(v, dict) and bool(v.get("connected"))
        }
        sig = json.dumps(
            [
                (
                    h.get("agent"),
                    h.get("scope"),
                    h.get("target_dir"),
                    h.get("valid"),
                    h.get("needs_upgrade"),
                    h.get("status_text"),
                    str(h.get("agent", "")).strip().lower() in global_connected,
                )
                for h in items
            ],
            sort_keys=True,
        )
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
            is_dup = str(h.get("agent", "")).strip().lower() in global_connected
            col = "#fbbf24" if (is_dup or (is_v and needs_up)) else ("#4ade80" if is_v else "#f97316")
            dot = "●" if is_v else "○"
            tdir = str(h.get("target_dir", ""))
            rpath = str(h.get("rule_path", ""))
            dup_tag = "  [与全局重复 · 可安全移除]" if is_dup else ""
            lbl = QLabel(f"{dot} [单项目] {str(h.get('agent', '')).capitalize()} · {tdir}  [{h.get('status_text', '')}]{dup_tag}")
            lbl.setStyleSheet(f"color: {col}; font-size: 11px;")
            if is_dup:
                lbl.setToolTip("该工具已开启全局开关，所有项目均已自动可用，此单项目规则冗余，点击右侧「移除」即可安全清理（不影响文件夹权限）")
            rl.addWidget(lbl, 1)
            if is_v and needs_up and not is_dup:
                b_up = QPushButton("升级")
                b_up.setProperty("variant", "amber")
                b_up.setFixedHeight(22)
                b_up.clicked.connect(lambda _=False, a=h["agent"], td=tdir: self._upgrade_project_host_rule(a, td))
                rl.addWidget(b_up)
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

