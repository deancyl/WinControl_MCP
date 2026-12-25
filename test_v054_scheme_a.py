"""Unit & headless Qt 6 verification suite for WinControl_MCP v0.5.4 Scheme A fixes.

Covers all 6 items:
1. Accounts & Local AI Tools: global switch disables `+ 单项目` with tooltip, and
   redundant `[单项目]` rows display `[与全局重复 · 可安全移除]`.
2. Hot-write toggles: `chk_tunnel_watchdog` and `chk_auto_temp_pass` immediately
   persist to config.json on click without leaving dirty flags.
3. `_regen_bearer()`: preserves unsaved drafts on other tabs, updates bearer/endpoint
   in-place, and marks `_dirty_restart = True`.
4. Dynamic `bind_port`: top bar `lbl_mcp` and `_current_port()` reflect custom port
   (zero hardcoded 8767).
5. Manual view `_save_cfg()`: complete `tunnel_mode` transitions without breaking
   wizard modes when untouched.
6. `APP_VERSION` single source of truth across `tray_app` and `tunnel_manager`.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from PySide6.QtWidgets import QApplication, QLabel

import delegate_cli
import qt_core
import tray_app
import tunnel_manager


def _base_cfg(td: str, **overrides: object) -> dict:
    cfg: dict = {
        "bind_host": "127.0.0.1",
        "bind_port": 8767,
        "public_url": "https://demo.example.com",
        "bearer_token": "wk_initial_dummy_token_123456",
        "cloudflare_tunnel_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_dummy_cf_tok",
        "default_root": td,
        "allowed_roots": [td],
        "security_profile": "L1",
        "interactive_approval": True,
        "l2_allowlist": ["py", "python", "git", "rg"],
        "rg_path": r"C:\tools\rg.exe",
        "vision_provider": "ocr",
        "tunnel_watchdog_enabled": True,
        "max_sync_timeout_sec": 45,
        "max_output_chars": 8000,
        "delegate": {
            "enabled": False,
            "auto_temp_pass": True,
            "redaction_enabled": True,
            "redaction_allow_paths": [],
            "default_session_preset": "balanced",
            "accounts": [],
        },
    }
    cfg.update(overrides)
    return cfg


class TestSchemeAFixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _spawn_window(self, cfg: dict) -> tuple[tempfile.TemporaryDirectory, Path, tray_app.WinControlDesktopApp, Path]:
        td = tempfile.TemporaryDirectory()
        tmp_cfg = Path(td.name) / "config.json"
        tmp_cfg.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        old_cfg = qt_core.set_config_path_for_test(tmp_cfg)
        with mock.patch.object(tray_app.WinControlDesktopApp, "_start_tray"), \
             mock.patch.object(tray_app.WinControlDesktopApp, "_poll_loop"), \
             mock.patch.object(tray_app.WinControlDesktopApp, "_init_autostart_async"):
            win = tray_app.WinControlDesktopApp(start_minimized=True)
        self.app.processEvents()
        return td, tmp_cfg, win, old_cfg

    def _close_window(self, td: tempfile.TemporaryDirectory, win: tray_app.WinControlDesktopApp, old_cfg: Path) -> None:
        try:
            win._stop_event.set()
            win.close()
        finally:
            qt_core.set_config_path_for_test(old_cfg)
            td.cleanup()

    def test_1_global_disables_proj_btn_and_marks_duplicate_project_rows(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, _, win, old_cfg = self._spawn_window(_base_cfg(root_td))
            try:
                local_sum = {
                    "global_rows": {
                        "antigravity": {"connected": True, "status_level": "verified", "status_text": "已接入", "host_detected": True},
                        "codex": {"connected": False, "status_level": "uninstalled", "status_text": "未接入", "host_detected": True},
                    },
                    "project_items": [
                        {
                            "agent": "antigravity",
                            "scope": "project",
                            "target_dir": r"D:\Work\proj_a",
                            "rule_path": r"D:\Work\proj_a\.agent\rules\wincontrol-delegate.md",
                            "valid": True,
                            "needs_upgrade": False,
                            "status_text": "规则有效",
                        },
                        {
                            "agent": "cursor",
                            "scope": "project",
                            "target_dir": r"D:\Work\proj_b",
                            "rule_path": r"D:\Work\proj_b\.cursor\rules\wincontrol-delegate.mdc",
                            "valid": True,
                            "needs_upgrade": False,
                            "status_text": "规则有效",
                        },
                    ],
                }
                win._render_local_agents_section(local_sum)
                win._render_project_hosts_section(local_sum)
                self.app.processEvents()

                ag_btn = win._local_agent_widgets["antigravity"]["proj_btn"]
                cx_btn = win._local_agent_widgets["codex"]["proj_btn"]
                self.assertIsNotNone(ag_btn)
                self.assertIsNotNone(cx_btn)
                self.assertFalse(ag_btn.isEnabled())
                self.assertIn("已开启全局", ag_btn.toolTip())
                self.assertTrue(cx_btn.isEnabled())

                def _live_proj_labels() -> list[str]:
                    out: list[str] = []
                    for i in range(win.proj_hosts_lay.count()):
                        w = win.proj_hosts_lay.itemAt(i).widget()
                        if w is not None:
                            for lbl in w.findChildren(QLabel):
                                out.append(lbl.text())
                    return out

                labels = _live_proj_labels()
                ag_lbls = [t for t in labels if "Antigravity" in t]
                cur_lbls = [t for t in labels if "Cursor" in t]
                self.assertEqual(len(ag_lbls), 1)
                self.assertIn("与全局重复 · 可安全移除", ag_lbls[0])
                self.assertEqual(len(cur_lbls), 1)
                self.assertNotIn("与全局重复", cur_lbls[0])

                # Turning global off re-enables + 单项目 and removes duplicate tag
                local_sum["global_rows"]["antigravity"]["connected"] = False
                win._render_local_agents_section(local_sum)
                win._render_project_hosts_section(local_sum)
                self.app.processEvents()
                self.assertTrue(ag_btn.isEnabled())
                labels2 = _live_proj_labels()
                ag_lbls2 = [t for t in labels2 if "Antigravity" in t]
                self.assertEqual(len(ag_lbls2), 1)
                self.assertNotIn("与全局重复", ag_lbls2[0])
            finally:
                self._close_window(td, win, old_cfg)

    def test_2_instant_toggles_hot_write_without_dirty_flag(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, tmp_cfg, win, old_cfg = self._spawn_window(_base_cfg(root_td))
            try:
                self.assertFalse(win._dirty_hot)
                self.assertFalse(win._dirty_restart)

                win.chk_tunnel_watchdog.setChecked(False)
                win._on_tunnel_watchdog_toggled()
                saved1 = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertFalse(saved1["tunnel_watchdog_enabled"])
                self.assertFalse(win._dirty_hot)
                self.assertFalse(win._dirty_restart)

                win.chk_auto_temp_pass.setChecked(False)
                win._on_auto_temp_pass_toggled()
                saved2 = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertFalse(saved2["delegate"]["auto_temp_pass"])
                self.assertFalse(win._dirty_hot)
                self.assertFalse(win._dirty_restart)
            finally:
                self._close_window(td, win, old_cfg)

    def test_3_regen_bearer_preserves_other_drafts_and_marks_restart_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, tmp_cfg, win, old_cfg = self._spawn_window(_base_cfg(root_td))
            try:
                old_tok = win.ent_bearer.text()
                # Create unsaved draft in another tab
                win.ent_rg.setText(r"D:\unsaved\rg.exe")
                win._regen_bearer()
                self.app.processEvents()

                new_tok = win.ent_bearer.text()
                self.assertNotEqual(new_tok, old_tok)
                self.assertTrue(new_tok.startswith("wk_"))
                self.assertIn(new_tok, win.ent_endpoint.text())
                # Unsaved draft on other tab MUST survive
                self.assertEqual(win.ent_rg.text(), r"D:\unsaved\rg.exe")
                # Restart dirty state MUST be active
                self.assertTrue(win._dirty_restart)
                saved = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(saved["bearer_token"], new_tok)
            finally:
                self._close_window(td, win, old_cfg)

    def test_4_dynamic_bind_port_in_topbar_and_helper(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, _, win, old_cfg = self._spawn_window(_base_cfg(root_td, bind_port=9876))
            try:
                self.assertEqual(win._current_port(), 9876)
                self.assertIn("9876", win.lbl_mcp.text())
                self.assertNotIn("8767", win.lbl_mcp.text())

                win._apply_status_to_ui({"mcp_ok": True, "cf_ok": True, "cf_pids": [1], "autostart": False, "cfg": {"bind_port": 9876}})
                self.assertIn("MCP (9876): ● 在线", win.lbl_mcp.text())
            finally:
                self._close_window(td, win, old_cfg)

    def test_5_manual_save_tunnel_mode_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, tmp_cfg, win, old_cfg = self._spawn_window(_base_cfg(root_td, tunnel_mode="cf_token"))
            try:
                # Case A: cf_token -> clear token, keep public_url in manual view -> custom_external
                win._show_conn_manual_view(True)
                win.ent_cf.setText("")
                win.ent_pub.setText("https://custom.example.com")
                win._save_cfg(restart=False)
                saved = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(saved["tunnel_mode"], "custom_external")

                # Case B: tailscale_funnel untouched -> save from another tab preserves tailscale_funnel
                saved["tunnel_mode"] = "tailscale_funnel"
                saved["public_url"] = "https://pc.tail123.ts.net"
                saved["cloudflare_tunnel_token"] = ""
                tmp_cfg.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
                win._show_conn_manual_view(False)
                win._load_cfg_to_ui()
                win._save_cfg(restart=False)
                saved_b = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(saved_b["tunnel_mode"], "tailscale_funnel")

                # Case C: tailscale_funnel -> edit public_url in manual view -> custom_external
                win._show_conn_manual_view(True)
                win.ent_pub.setText("https://my-proxy.example.org")
                win._save_cfg(restart=False)
                saved_c = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(saved_c["tunnel_mode"], "custom_external")

                # Case D: clear both -> unconfigured
                win.ent_pub.setText("")
                win.ent_cf.setText("")
                win._save_cfg(restart=False)
                saved_d = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(saved_d["tunnel_mode"], "unconfigured")

                # Case E: enter cf token -> cf_token
                win.ent_pub.setText("https://cf.example.com")
                win.ent_cf.setText("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_new_tok")
                win._save_cfg(restart=False)
                saved_e = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(saved_e["tunnel_mode"], "cf_token")
            finally:
                self._close_window(td, win, old_cfg)

    def test_6_app_version_single_source_of_truth(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, _, win, old_cfg = self._spawn_window(_base_cfg(root_td))
            try:
                import runtime_common

                ver = delegate_cli.APP_VERSION
                self.assertEqual(ver, runtime_common.APP_VERSION)
                self.assertIn(f"v{ver}", win.windowTitle())
                self.assertIn(f"v{ver}", win._default_subtitle)
                self.assertEqual(tunnel_manager._APP_VERSION, ver)
            finally:
                self._close_window(td, win, old_cfg)


if __name__ == "__main__":
    unittest.main()
