"""WinControl_MCP v0.3.8 UI Rendering, Logs, Activity Filter & Settings Tests."""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import tray_app

PASS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    if not cond:
        raise AssertionError(f"FAIL [{name}]: {detail}")
    PASS += 1
    print(f"  [PASS] {name}")


def main() -> None:
    print("=== WinControl_MCP v0.3.8 UI Fixes Tests ===")
    src = (BASE_DIR / "tray_app.py").read_text(encoding="utf-8")

    # 1. WS_EX_COMPOSITED is disabled to eliminate Tk 8.6 scroll ghosting & CTkTextbox bleed-through
    check("no_active_ws_ex_composited_call", "_enable_win32_composited(self.root)" not in src)
    check("smooth_tabs_uses_grid_remove", "tframe.grid_remove()" in src)
    check("smooth_tabs_flushes_idletasks_in_freeze", "self.update_idletasks()" in src)

    # 2. Activity stream uses single-HWND CTkTextbox + explicit 3-button filter bar
    check("activity_box_single_hwnd", "self.activity_box = ctk.CTkTextbox(" in src)
    check("no_legacy_activity_scroll", "self.activity_scroll" not in src)
    check("explicit_activity_filter_btns", "self._activity_filter_btns" in src and "def _switch_activity_filter" in src)

    # 3. Logs tab forces repaint on enter, read-only toggle, and single-line truncation
    check("logs_force_sig_reset_on_tab_enter", 'if tab == "实时日志":' in src and "self._log_sig = None" in src)
    check("logs_readonly_toggle", 'self.txt_logs.configure(state="disabled")' in src)
    check("logs_long_line_cap", "len(ln) > 500" in src)

    # 4. Settings tab includes v0.3.x delegate governance & maintenance shortcuts
    check("settings_has_redaction", "self.var_redaction" in src)
    check("settings_has_human_grace", "self.ent_human_grace" in src)
    check("settings_has_max_out", "self.ent_max_out" in src)
    check("settings_has_model_cands", "self.ent_model_cands" in src)
    check("settings_has_chrome_path", "self.ent_chrome_path" in src and "def _browse_chrome_path" in src)
    check("settings_has_maint_shortcuts", 'self._open_local_appdata_dir("user_skill_presets")' in src)

    print(f"\nALL {PASS} v0.3.8 CHECKS PASSED!")


if __name__ == "__main__":
    main()
