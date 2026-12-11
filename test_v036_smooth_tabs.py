"""WinControl_MCP v0.3.6 Tear-Free SmoothTabContainer Test Suite."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import customtkinter as ctk
import tray_app

PASS_COUNT = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS_COUNT
    if not cond:
        raise AssertionError(f"FAIL [{name}]: {detail}")
    PASS_COUNT += 1
    print(f"  [PASS] {name}")


def main() -> None:
    print("=== WinControl_MCP v0.3.6 Tear-Free Tab Switch Tests ===")

    # 1. Static guard: tray_app.py no longer uses CTkTabview
    src = (BASE_DIR / "tray_app.py").read_text(encoding="utf-8")
    check("no_ctktabview_in_tray_app", "ctk.CTkTabview(" not in src)
    check("uses_smooth_tab_container", "SmoothTabContainer(self.root" in src)

    # 2. _win32_freeze_redraw always unfreezes even if body raises
    calls: list[tuple[int, int]] = []

    class FakeW:
        def winfo_id(self) -> int:
            return 123456

    fake_u32 = mock.MagicMock()
    fake_u32.GetAncestor.return_value = 999999
    fake_u32.SendMessageW.side_effect = lambda h, msg, wp, lp: calls.append((msg, wp)) or 0
    with mock.patch("tray_app.ctypes.windll.user32", fake_u32):
        try:
            with tray_app._win32_freeze_redraw(FakeW()):
                raise RuntimeError("boom")
        except RuntimeError:
            pass
    check("freeze_redraw_always_restores_on_exception", calls == [(0x000B, 0), (0x000B, 1)], f"calls={calls}")
    check("freeze_redraw_flushes_redrawwindow", fake_u32.RedrawWindow.called)

    # 3. Live offscreen Tk test of SmoothTabContainer 4-tab switching (offscreen place, 0 overlap, idempotent)
    root = ctk.CTk()
    root.withdraw()
    try:
        cb_hits: list[str] = []
        tabs = tray_app.SmoothTabContainer(root, corner_radius=10, command=lambda: cb_hits.append(tabs.get()))
        tabs.pack(fill="both", expand=True)
        names = ["总览与控制", "账号与接入", "实时日志", "系统设置"]
        frames = {n: tabs.add(n) for n in names}
        root.update_idletasks()

        def _onscreen_tabs() -> list[str]:
            return [n for n in names if str(frames[n].place_info().get("x", "")) == "0"]

        check("initial_tab_is_first", tabs.get() == "总览与控制")
        check("only_first_tab_onscreen_initially", _onscreen_tabs() == ["总览与控制"])

        # Switch across all 4 tabs and verify strict single-tab onscreen (0ms overlap, no unmap)
        for target in ("账号与接入", "实时日志", "系统设置", "总览与控制"):
            tabs.set(target)
            on = _onscreen_tabs()
            check(f"single_onscreen_on_{target}", on == [target], f"onscreen={on}")

        # Idempotent re-select does not schedule redundant callback
        root.update()
        cb_before = len(cb_hits)
        tabs.set("总览与控制")
        root.update()
        check("idempotent_same_tab_noop", len(cb_hits) == cb_before, f"before={cb_before} after={len(cb_hits)}")
        check("deferred_callback_fired", len(cb_hits) >= 1)
    finally:
        root.destroy()

    print(f"\nALL {PASS_COUNT} CHECKS PASSED!")


if __name__ == "__main__":
    main()
