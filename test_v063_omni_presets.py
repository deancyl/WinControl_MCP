"""v0.6.3 tests for omni_media scene preset, FORBIDDEN_SCENE_KEYS guard, and Qt settings wiring."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import qt_core
import settings_presets
import tray_app


class TestOmniMediaPresetSchema(unittest.TestCase):
    def test_omni_media_present_and_complete(self) -> None:
        self.assertIn("omni_media", settings_presets.SCENE_PRESETS)
        info = settings_presets.SCENE_PRESETS["omni_media"]
        self.assertEqual(info["label"], "全能多媒体模式（长文 + 批量原图）")
        self.assertIn("后台静默", info["desc"])
        self.assertIn("模糊缩略图", info["desc"])

        vals = info["values"]
        self.assertEqual(vals["max_sync_timeout_sec"], 60)
        self.assertEqual(vals["max_output_chars"], 16000)
        self.assertEqual(vals["human_grace_sec"], 180)
        self.assertEqual(vals["idle_timeout_sec"], 150)
        self.assertEqual(vals["task_idle_timeout_sec"], 240)
        self.assertTrue(vals["image_prefer_full_size"])
        self.assertEqual(vals["image_timeout_sec"], 240)
        self.assertEqual(vals["image_min_px"], 1024)
        self.assertEqual(vals["image_degraded_retry"], 1)
        self.assertTrue(vals["flow_batch_reuse_tab"])

    def test_all_presets_share_keys_and_respect_forbidden(self) -> None:
        expected_keys = set(settings_presets.SCENE_PRESETS["daily"]["values"].keys())
        self.assertTrue({"image_min_px", "image_degraded_retry", "flow_batch_reuse_tab"}.issubset(expected_keys))
        for key, info in settings_presets.SCENE_PRESETS.items():
            vals = info["values"]
            self.assertEqual(set(vals.keys()), expected_keys, f"preset {key} key mismatch")
            overlap = set(vals.keys()) & set(settings_presets.FORBIDDEN_SCENE_KEYS)
            self.assertEqual(overlap, set(), f"preset {key} touches forbidden keys: {overlap}")
            self.assertEqual(settings_presets.match_scene_preset(vals), info["label"])
            self.assertEqual(settings_presets.find_scene_key_by_label(info["label"]), key)
            if key != "omni_media":
                self.assertEqual(vals["image_min_px"], 0)
                self.assertEqual(vals["image_degraded_retry"], 0)
            self.assertTrue(vals["flow_batch_reuse_tab"])

        custom = dict(settings_presets.SCENE_PRESETS["omni_media"]["values"])
        custom["image_min_px"] = 512
        self.assertEqual(settings_presets.match_scene_preset(custom), settings_presets.SCENE_CUSTOM_LABEL)


class TestOmniMediaQtSettings(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _make_base_cfg(self, td: str) -> dict:
        return {
            "bind_host": "127.0.0.1",
            "bind_port": 8767,
            "public_url": "https://demo.example.com",
            "bearer_token": "wk_test_token_dummy",
            "cloudflare_tunnel_token": "cf_dummy_tok",
            "default_root": td,
            "allowed_roots": [td],
            "security_profile": "L1",
            "interactive_approval": True,
            "l2_allowlist": ["py", "python", "git", "rg"],
            "rg_path": r"C:\tools\rg.exe",
            "adb_path": "",
            "vision_provider": "ocr",
            "tunnel_watchdog_enabled": True,
            "max_sync_timeout_sec": 45,
            "max_output_chars": 8000,
            "delegate": {
                "enabled": False,
                "auto_temp_pass": True,
                "redaction_enabled": True,
                "default_session_preset": "task_neon",
                "human_grace_sec": 120,
                "idle_timeout_sec": 90,
                "task_idle_timeout_sec": 150,
                "default_model_candidates": ["Neon", "Helium", "Carbon", "Hydrogen", "Auto"],
                "image_prefer_full_size": True,
                "image_timeout_sec": 180,
                "media_min_global_stagger_sec": 12,
                "media_min_account_interval_sec": 25,
                "accounts": [{"id": "acc_demo", "label": "Demo", "cdp_port": 9223, "browser_mode": "managed_profile"}],
            },
        }

    def test_select_omni_media_updates_ui_and_preserves_protected_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_cfg = Path(td) / "config.json"
            tmp_cfg.write_text(json.dumps(self._make_base_cfg(td), ensure_ascii=False, indent=2), encoding="utf-8")
            old_cfg = qt_core.set_config_path_for_test(tmp_cfg)
            win = None
            try:
                with mock.patch.object(tray_app.WinControlDesktopApp, "_start_tray"), \
                     mock.patch.object(tray_app.WinControlDesktopApp, "_poll_loop"), \
                     mock.patch.object(tray_app.WinControlDesktopApp, "_init_autostart_async"):
                    win = tray_app.WinControlDesktopApp(start_minimized=True)
                self._app.processEvents()

                # Legacy config defaults: min_px guard off, flow_batch_reuse on
                self.assertFalse(win.chk_img_min_px_guard.isChecked())
                self.assertTrue(win.chk_flow_batch_reuse.isChecked())
                self.assertEqual(
                    win.opt_scene_preset.currentText(),
                    settings_presets.SCENE_PRESETS["daily"]["label"],
                )

                # Switch to omni_media preset
                omni_lbl = settings_presets.SCENE_PRESETS["omni_media"]["label"]
                win._on_scene_preset_selected(omni_lbl)
                self.assertTrue(win.chk_img_min_px_guard.isChecked())
                self.assertTrue(win.chk_flow_batch_reuse.isChecked())
                self.assertEqual(win.ent_max_out.text(), "16000")
                self.assertEqual(win.ent_timeout.text(), "60")
                self.assertEqual(win.ent_human_grace.text(), "180")
                self.assertEqual(win.ent_idle_timeout.text(), "150")
                self.assertEqual(win.ent_task_idle_timeout.text(), "240")
                self.assertEqual(win.ent_img_timeout.text(), "240")

                # Protected fields untouched
                self.assertEqual(win.ent_pub.text(), "https://demo.example.com")
                self.assertEqual(win.ent_bearer.text(), "wk_test_token_dummy")
                self.assertEqual(win.ent_rg.text(), r"C:\tools\rg.exe")

                # Save and verify persisted values & reload round-trip
                win.chk_flow_batch_reuse.setChecked(False)
                win._save_cfg()
                saved = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                sdcfg = saved["delegate"]
                self.assertEqual(sdcfg["image_min_px"], 1024)
                self.assertEqual(sdcfg["image_degraded_retry"], 1)
                self.assertFalse(sdcfg["flow_batch_reuse_tab"])

                # Switch back to daily and verify guard turns off, reuse turns on
                win._on_scene_preset_selected(settings_presets.SCENE_PRESETS["daily"]["label"])
                self.assertFalse(win.chk_img_min_px_guard.isChecked())
                self.assertTrue(win.chk_flow_batch_reuse.isChecked())
            finally:
                if win is not None:
                    win.close()
                qt_core.set_config_path_for_test(old_cfg)


if __name__ == "__main__":
    unittest.main()
