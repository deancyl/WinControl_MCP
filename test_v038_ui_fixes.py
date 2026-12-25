"""WinControl_MCP UI Rendering, Logs, Activity Filter & Settings Tests (updated for Qt 6)."""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

PASS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    if not cond:
        raise AssertionError(f"FAIL [{name}]: {detail}")
    PASS += 1
    print(f"  [PASS] {name}")


def main() -> None:
    print("=== WinControl_MCP UI Fixes & Settings Parity Tests (Qt 6) ===")
    src = "\n".join(
        (BASE_DIR / fn).read_text(encoding="utf-8")
        for fn in ("tray_app.py", "qt_tab_control.py", "qt_tab_accounts.py", "qt_tab_settings.py")
    )

    # 1. No legacy Tk/CTk WS_EX_COMPOSITED or CTkScrollableFrame hacks
    check("no_ws_ex_composited", "WS_EX_COMPOSITED" not in src)
    check("no_ctk_scrollable_frame", "CTkScrollableFrame" not in src)
    check("uses_qt_stacked_widget", "self.main_stack = QStackedWidget()" in src)

    # 2. Activity stream single read-only control + explicit 3-button filter bar
    check("activity_box_qt", "self.activity_box = QTextEdit()" in src and "self.activity_box.setReadOnly(True)" in src)
    check("explicit_activity_filter_btns", "self._activity_filter_btns" in src and "def _switch_activity_filter" in src)

    # 3. Logs tab forces repaint on enter, read-only, and single-line truncation
    check("logs_force_sig_reset_on_tab_enter", 'if name == "实时日志":' in src and "self._log_sig = None" in src)
    check("logs_readonly", "self.txt_logs.setReadOnly(True)" in src)
    check("logs_long_line_cap", "len(ln) > 500" in src)

    # 4. Settings tab includes v0.3.x ~ v0.5.1 delegate governance & maintenance shortcuts
    check("settings_has_redaction", "self.chk_redaction" in src)
    check("settings_has_human_grace", "self.ent_human_grace" in src)
    check("settings_has_max_out", "self.ent_max_out" in src)
    check("settings_has_model_cands", "self.ent_model_cands" in src)
    check("settings_has_chrome_path", "self.ent_chrome_path" in src and "def _browse_chrome_path" in src)
    check("settings_has_rg_path", "self.ent_rg" in src and "def _browse_rg_path" in src)
    check("settings_has_maint_shortcuts", '"user_skill_presets"' in src)

    print(f"\nALL {PASS} UI CHECKS PASSED!")


if __name__ == "__main__":
    main()
