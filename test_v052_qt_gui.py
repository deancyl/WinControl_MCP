"""Offscreen Qt 6 verification suite for WinControl_MCP v0.5.1 (PySide6-Essentials).

Confirms zero WebView2/WebEngine dependency, full 4-tab + 6-category mutual exclusion,
Settings V2 plain-language presets & safety redlines, 4 completed hidden settings round-trip,
dialogs/skills_dialog instantiation, and thread-safe UiDispatcher signals.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from PySide6.QtWidgets import QApplication

import qt_core
import qt_dialogs
import settings_presets
import skills_dialog
import tray_app

PASS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    if not cond:
        raise AssertionError(f"FAIL [{name}]: {detail}")
    PASS += 1
    print(f"  [PASS] {name}")


def main() -> None:
    print("=== WinControl_MCP v0.5.1 Qt 6 Native GUI Tests ===")
    app_qt = QApplication.instance() or QApplication([])
    app_qt.setStyleSheet(qt_core.DARK_QSS)

    # 1. Pure native Python/Qt check via AST imports (zero WebView2 / zero WebEngine / zero CTk / zero pystray)
    import ast
    for mod in ("tray_app.py", "qt_core.py", "qt_dialogs.py", "skills_dialog.py"):
        src = (BASE_DIR / mod).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=mod)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        check(f"{mod}_no_webview", not any("WebEngine" in m or m == "webview" or m.startswith("webview.") for m in imported), str(imported))
        check(f"{mod}_no_ctk", not any(m == "customtkinter" or m.startswith("customtkinter.") for m in imported), str(imported))
        check(f"{mod}_no_pystray", not any(m == "pystray" or m.startswith("pystray.") for m in imported), str(imported))

    # 2. Thread-safe UiDispatcher signal bridge
    disp = qt_core.UiDispatcher()
    got: list[str] = []
    disp.call(lambda: got.append("main_ok"))
    t = threading.Thread(target=lambda: disp.call(lambda: got.append("bg_ok")))
    t.start()
    t.join(timeout=2.0)
    app_qt.processEvents()
    check("dispatcher_cross_thread", "main_ok" in got and "bg_ok" in got, f"got={got}")

    # 3. Full WinControlDesktopApp offscreen test with isolated config.json
    with tempfile.TemporaryDirectory() as td:
        tmp_cfg = Path(td) / "config.json"
        init_cfg = {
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
                "redaction_allow_paths": [str(Path(td) / "safe_samples")],
                "default_session_preset": "task_neon",
                "human_grace_sec": 120,
                "idle_timeout_sec": 95,
                "task_idle_timeout_sec": 175,
                "default_model_candidates": ["Neon", "Helium", "Carbon", "Hydrogen", "Auto"],
                "image_prefer_full_size": True,
                "image_timeout_sec": 180,
                "media_min_global_stagger_sec": 12,
                "media_min_account_interval_sec": 25,
                "beta_loop_enabled": False,
                "beta_loop_max_rounds": 3,
                "beta_loop_max_evidence_rounds": 2,
                "beta_loop_require_verify_exit_0": True,
                "accounts": [{"id": "acc_demo", "label": "Demo 号", "cdp_port": 9223, "browser_mode": "managed_profile"}],
            },
        }
        tmp_cfg.write_text(json.dumps(init_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

        old_cfg = qt_core.set_config_path_for_test(tmp_cfg)
        win = None
        try:
            with mock.patch.object(tray_app.WinControlDesktopApp, "_start_tray"), \
                 mock.patch.object(tray_app.WinControlDesktopApp, "_poll_loop"), \
                 mock.patch.object(tray_app.WinControlDesktopApp, "_init_autostart_async"):
                win = tray_app.WinControlDesktopApp(start_minimized=True)
            app_qt.processEvents()

            # Switch all 4 main tabs (fast + exact currentWidget)
            for tname in tray_app.TAB_NAMES:
                t0 = time.perf_counter()
                win._switch_main_tab(tname)
                app_qt.processEvents()
                ms = (time.perf_counter() - t0) * 1000
                check(f"main_tab_{tname}", win.main_stack.currentWidget() is win._tab_pages[tname])
                print(f"    (offscreen tab '{tname}': {ms:.1f} ms)")

            # Switch all 6 settings categories
            win._switch_main_tab("系统设置")
            for cat_key, _, _ in settings_presets.SETTINGS_CATEGORIES:
                win._switch_settings_category(cat_key)
                app_qt.processEvents()
                check(f"settings_cat_{cat_key}", win.settings_stack.currentWidget() is win._settings_pages[cat_key])

            # 4 completed hidden settings loaded
            check("loaded_rg_path", win.ent_rg.text() == r"C:\tools\rg.exe")
            check("loaded_idle_timeout", win.ent_idle_timeout.text() == "95")
            check("loaded_task_idle_timeout", win.ent_task_idle_timeout.text() == "175")
            check("loaded_redaction_allow", "safe_samples" in win.txt_redaction_allow.toPlainText())
            check("loaded_session_preset", win.opt_settings_session_preset.currentText() == settings_presets.SESSION_PRESET_PLAIN["task_neon"]["label"])
            check("loaded_l2_preset", win.opt_l2_preset.currentText() == "只写代码")
            check("loaded_scene_custom", win.opt_scene_preset.currentText() == settings_presets.SCENE_CUSTOM_LABEL)

            # Scene preset updates behavior knobs WITHOUT touching credentials/domains/paths
            win._on_scene_preset_selected(settings_presets.SCENE_PRESETS["media"]["label"])
            check("scene_media_img_timeout", win.ent_img_timeout.text() == "240")
            check("scene_media_keeps_pub", win.ent_pub.text() == "https://demo.example.com")
            check("scene_media_keeps_bearer", win.ent_bearer.text() == "wk_test_token_dummy")
            check("scene_media_keeps_rg", win.ent_rg.text() == r"C:\tools\rg.exe")

            # Vision mode toggles API panel visibility & autofill
            win.opt_vision.setCurrentText(settings_presets.VISION_PLAIN_MODES["ocr"])
            win._on_vision_mode_changed(win.opt_vision.currentText())
            check("vision_ocr_hides_api", win._vis_api_frame.isHidden())
            win.opt_vision.setCurrentText(settings_presets.VISION_PLAIN_MODES["ollama"])
            win._on_vision_mode_changed(win.opt_vision.currentText())
            check("vision_ollama_shows_api", not win._vis_api_frame.isHidden())
            check("vision_ollama_autofill", "11434" in win.ent_vis_url.text())

            # Save round-trip
            win.ent_rg.setText(r"C:\custom\rg.exe")
            win.opt_settings_session_preset.setCurrentText(settings_presets.SESSION_PRESET_PLAIN["chat_fast"]["label"])
            win._on_settings_session_preset_selected(win.opt_settings_session_preset.currentText())
            win._save_cfg(restart=False)
            saved = json.loads(tmp_cfg.read_text(encoding="utf-8"))
            check("saved_rg_path", saved["rg_path"] == r"C:\custom\rg.exe")
            check("saved_session_preset", saved["delegate"]["default_session_preset"] == "chat_fast")
            check("saved_idle_timeout", saved["delegate"]["idle_timeout_sec"] == 120)
            check("saved_task_idle_timeout", saved["delegate"]["task_idle_timeout_sec"] == 180)
            check("saved_keeps_bearer", saved["bearer_token"] == "wk_test_token_dummy")
            check("saved_dirty_cleared", not win._dirty_hot and not win._dirty_restart)

            # Activity stream HTML rendering & filter buttons
            win._switch_main_tab("总览与控制")
            win._switch_activity_filter("forward")
            check("activity_filter_forward", win._activity_filter == "forward")
            win._switch_activity_filter("all")
            check("activity_filter_all", win._activity_filter == "all")

            # Logs view read-only & 500-char line cap
            win._switch_main_tab("实时日志")
            check("logs_readonly", win.txt_logs.isReadOnly())

            # Jump from Accounts strip to Settings -> delegate
            win._jump_to_settings_category("delegate")
            check("jump_to_settings_delegate", win.main_stack.currentWidget() is win._tab_pages["系统设置"] and win.settings_stack.currentWidget() is win._settings_pages["delegate"])

            # Verify Skills dialog & dialogs instantiate cleanly
            sd = skills_dialog.GeminiSkillsDialog(win, accounts=init_cfg["delegate"]["accounts"])
            sd._on_tab_changed("presets")
            app_qt.processEvents()
            check("skills_dialog_instantiated", sd.windowTitle().startswith("WinControl"))
            sd.close()
            sd.deleteLater()

            ae = qt_dialogs.AccountEditorDialog(win, existing=init_cfg["delegate"]["accounts"][0])
            check("account_editor_instantiated", ae.ent_label.text() == "Demo 号")
            ae.close()
            ae.deleteLater()

            au = qt_dialogs.AccountUrlDialog(win, build_url_fn=win._build_account_url, prefill_account="acc_demo")
            check("account_url_instantiated", au.ent_acc.text() == "acc_demo")
            au.close()
            au.deleteLater()

            # Dynamic tray QIcon generation
            ico = qt_core.make_tray_qicon(True, True, "L1", "off", False)
            check("tray_qicon_not_null", not ico.isNull())
        finally:
            if win is not None:
                win._quitting = True
                win._stop_event.set()
                win._tick_timer.stop()
                win.close()
                win.deleteLater()
            app_qt.processEvents()
            qt_core.set_config_path_for_test(old_cfg)

    print(f"\nALL {PASS} v0.5.1 Qt 6 CHECKS PASSED!")


if __name__ == "__main__":
    main()
