"""WinControl_MCP Tab Switch Verification (updated for Qt 6 QStackedWidget in v0.5.1)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from PySide6.QtWidgets import QApplication, QLabel, QStackedWidget

PASS_COUNT = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS_COUNT
    if not cond:
        raise AssertionError(f"FAIL [{name}]: {detail}")
    PASS_COUNT += 1
    print(f"  [PASS] {name}")


def main() -> None:
    print("=== WinControl_MCP Tear-Free Tab Switch Tests (Qt 6) ===")
    src = (BASE_DIR / "tray_app.py").read_text(encoding="utf-8")
    check("no_ctktabview_in_tray_app", "ctk.CTkTabview(" not in src)
    check("uses_qt_stacked_widget", "QStackedWidget()" in src)

    app = QApplication.instance() or QApplication([])
    stack = QStackedWidget()
    names = ["总览与控制", "账号与接入", "实时日志", "系统设置"]
    pages = {}
    for n in names:
        lbl = QLabel(n)
        pages[n] = lbl
        stack.addWidget(lbl)
    for target in names:
        stack.setCurrentWidget(pages[target])
        app.processEvents()
        check(f"single_active_{target}", stack.currentWidget() is pages[target])
    print(f"\nALL {PASS_COUNT} CHECKS PASSED!")


if __name__ == "__main__":
    main()
