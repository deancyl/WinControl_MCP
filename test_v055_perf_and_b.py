"""Unit & headless Qt 6 verification suite for WinControl_MCP v0.5.5 Wave 1 (Scheme B + Qt 6 Smoothness)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from PySide6.QtWidgets import QApplication, QMessageBox

import qt_core
import qt_dialogs
import qt_tunnel_wizards
import settings_presets
import tray_app


def _make_cfg(td: str, **overrides: object) -> dict:
    cfg: dict = {
        "bind_host": "127.0.0.1",
        "bind_port": 8767,
        "public_url": "https://demo.example.com",
        "bearer_token": "wk_test_token_dummy_123456",
        "cloudflare_tunnel_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_dummy_cf_tok",
        "tunnel_mode": "cf_token",
        "default_root": td,
        "allowed_roots": [td],
        "security_profile": "L1",
        "interactive_approval": True,
        "l2_allowlist": ["py", "python", "git", "rg"],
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
            "human_grace_sec": 120,
            "idle_timeout_sec": 90,
            "task_idle_timeout_sec": 150,
            "image_prefer_full_size": True,
            "image_timeout_sec": 180,
            "media_min_global_stagger_sec": 12,
            "media_min_account_interval_sec": 25,
            "beta_loop_enabled": False,
            "accounts": [],
        },
    }
    cfg.update(overrides)
    return cfg


class TestWave1SchemeBAndSmoothness(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _spawn(self, cfg: dict) -> tuple[tempfile.TemporaryDirectory, Path, tray_app.WinControlDesktopApp, Path]:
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

    def _teardown(self, td: tempfile.TemporaryDirectory, win: tray_app.WinControlDesktopApp, old_cfg: Path) -> None:
        try:
            win._stop_event.set()
            win.close()
        finally:
            qt_core.set_config_path_for_test(old_cfg)
            td.cleanup()

    def test_1_account_editor_plain_session_presets_and_dead_code_removed(self) -> None:
        self.assertFalse(hasattr(qt_dialogs, "BindAccountDialog"))
        self.assertFalse(hasattr(tray_app.WinControlDesktopApp, "_open_account_url_dialog"))
        self.assertFalse(hasattr(tray_app.WinControlDesktopApp, "_open_bind_account_dialog"))
        self.assertTrue(issubclass(qt_tunnel_wizards.QuickTunnelDialog, qt_tunnel_wizards._TunnelWizardMixin))
        self.assertTrue(issubclass(qt_tunnel_wizards.TailscaleWizardDialog, qt_tunnel_wizards._TunnelWizardMixin))
        self.assertTrue(issubclass(qt_tunnel_wizards.CloudflareAutoWizardDialog, qt_tunnel_wizards._TunnelWizardMixin))

        with tempfile.TemporaryDirectory() as root_td:
            td, _, win, old_cfg = self._spawn(_make_cfg(root_td))
            try:
                dlg = qt_dialogs.AccountEditorDialog(win, existing=None)
                items = [dlg.opt_ap.itemText(i) for i in range(dlg.opt_ap.count())]
                self.assertIn("跟随全局默认（推荐）", items)
                for pv in settings_presets.SESSION_PRESET_PLAIN.values():
                    self.assertIn(pv["label"], items)
                self.assertNotIn("WinControl", dlg.chk_dev.text())
                dlg.close()
            finally:
                self._teardown(td, win, old_cfg)

    def test_2_custom_external_hides_duplicate_action_and_tailscale_label_unified(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, _, win, old_cfg = self._spawn(_make_cfg(root_td, tunnel_mode="custom_external", cloudflare_tunnel_token=""))
            try:
                self.assertTrue(win.btn_conn_action.isHidden())
                win._sync_conn_view_from_cfg(_make_cfg(root_td, tunnel_mode="tailscale_funnel", cloudflare_tunnel_token=""))
                self.assertFalse(win.btn_conn_action.isHidden())
                self.assertEqual(win.btn_conn_action.text(), "检查 Funnel")
            finally:
                self._teardown(td, win, old_cfg)

    def test_3_scene_preset_roundtrip_clears_dirty_flag(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, _, win, old_cfg = self._spawn(_make_cfg(root_td))
            try:
                self.assertFalse(win._dirty_hot)
                self.assertFalse(win._dirty_restart)
                # Switch daily (45s) -> safe (30s) => needs restart
                win._on_scene_preset_selected(settings_presets.SCENE_PRESETS["safe"]["label"])
                self.assertTrue(win._dirty_restart)
                # Switch back to daily (45s) => matches disk cfg, clears dirty!
                win._on_scene_preset_selected(settings_presets.SCENE_PRESETS["daily"]["label"])
                self.assertFalse(win._dirty_restart)
                self.assertFalse(win._dirty_hot)
                self.assertIn("绝不改动网址、密钥或文件夹", win.lbl_scene_desc.text())
            finally:
                self._teardown(td, win, old_cfg)

    def test_4_beta_controls_disabled_when_off_and_dynamic_app_mention(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, _, win, old_cfg = self._spawn(_make_cfg(root_td))
            try:
                # Initially beta_loop_enabled=False -> all 6 controls disabled
                for w in (
                    win.opt_beta_role_mode,
                    win.opt_beta_preset,
                    win.ent_beta_max_rounds,
                    win.ent_beta_max_ev,
                    win.chk_beta_req_verify,
                    win.btn_install_beta_skill,
                ):
                    self.assertFalse(w.isEnabled())

                win.chk_beta_loop.setChecked(True)
                win._on_beta_loop_toggled()
                for w in (
                    win.opt_beta_role_mode,
                    win.opt_beta_preset,
                    win.ent_beta_max_rounds,
                    win.ent_beta_max_ev,
                    win.chk_beta_req_verify,
                    win.btn_install_beta_skill,
                ):
                    self.assertTrue(w.isEnabled())

                # Dynamic app_mention in Developer Mode guide
                captured: list[str] = []
                with mock.patch.object(QMessageBox, "information", side_effect=lambda _p, _t, body: captured.append(body)), \
                     mock.patch("tray_app.cdp_driver.launch_account_chrome"):
                    win._open_account_devmode_guide({"id": "acc_1", "authuser": 0, "app_mention": "@MyCustomMCP"})
                self.assertEqual(len(captured), 1)
                self.assertIn("名称填 MyCustomMCP", captured[0])
                self.assertNotIn("名称填 WinControl", captured[0])
            finally:
                self._teardown(td, win, old_cfg)

    def test_5_security_buttons_post_async_off_main_thread(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, _, win, old_cfg = self._spawn(_make_cfg(root_td))
            try:
                main_tid = threading.get_ident()
                called_tids: list[int] = []
                ev = threading.Event()

                def _fake_post(path: str, payload: dict, timeout: float = 2.0):
                    called_tids.append(threading.get_ident())
                    ev.set()
                    return True, {}

                with mock.patch.object(qt_core, "internal_post", side_effect=_fake_post), \
                     mock.patch.object(win, "_refresh_once"):
                    win._set_profile("L2")
                    self.assertTrue(ev.wait(timeout=2.0))
                self.assertEqual(len(called_tids), 1)
                self.assertNotEqual(called_tids[0], main_tid)
            finally:
                self._teardown(td, win, old_cfg)

    def test_6_ui_cache_deduplicates_qss_and_approvals_cache_skips_reread(self) -> None:
        with tempfile.TemporaryDirectory() as root_td:
            td, _, win, old_cfg = self._spawn(_make_cfg(root_td))
            try:
                # 1) _set_qss_cached skips redundant style updates
                self.assertTrue(win._set_qss_cached("k_test", win.lbl_mcp, "color: #22c55e; font-size: 12px;"))
                self.assertFalse(win._set_qss_cached("k_test", win.lbl_mcp, "color: #22c55e; font-size: 12px;"))
                self.assertTrue(win._set_qss_cached("k_test", win.lbl_mcp, "color: #ef4444; font-size: 12px;"))

                # 2) _check_approvals skips re-reading unchanged non-pending files
                apr_dir = Path(root_td) / "approvals"
                apr_dir.mkdir(parents=True, exist_ok=True)
                apr_file = apr_dir / "apr_done1.json"
                apr_file.write_text(json.dumps({"id": "done1", "status": "deny"}), encoding="utf-8")

                orig_loads = json.loads
                loads_count = 0

                def _counting_loads(*args, **kwargs):
                    nonlocal loads_count
                    loads_count += 1
                    return orig_loads(*args, **kwargs)

                with mock.patch.object(tray_app, "APPROVAL_DIR", apr_dir), \
                     mock.patch("tray_app.json.loads", side_effect=_counting_loads):
                    win._check_approvals()
                    win._check_approvals()
                    win._check_approvals()
                self.assertEqual(loads_count, 1)
            finally:
                self._teardown(td, win, old_cfg)


if __name__ == "__main__":
    unittest.main()
