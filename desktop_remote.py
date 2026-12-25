"""Dual-track Windows Desktop Remote engine for WinControl_MCP v0.2.3.

Track A (Primary, low-token): Structured window & UIAutomation control tree inspection.
Track B (Fallback, on-demand): Window-first compressed JPEG/PNG screen capture + server-side
coordinate mapping (`screen` / `image` / `norm1000`) and DPI-aware SendInput execution.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wintypes
import io
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil
import uiautomation as uia
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image, ImageGrab

# ---------------------------------------------------------------------------
# DPI Awareness (must be set once so GetWindowRect / ImageGrab / SendInput align)
# ---------------------------------------------------------------------------
def _init_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_init_dpi_awareness()

# ---------------------------------------------------------------------------
# Hard Security & Privacy Blocklist
# ---------------------------------------------------------------------------
SENSITIVE_PROCESSES = {
    "1password.exe",
    "bitwarden.exe",
    "keepass.exe",
    "keepassxc.exe",
    "enpass.exe",
    "dashlane.exe",
    "credentialuibroker.exe",
    "consent.exe",
    "logonui.exe",
    "mstsc.exe",
}

SELF_PROTECTED_TITLES = (
    "wincontrol mcp 控制台",
    "wincontrol mcp 原生控制台",
    "wincontrol mcp 安全审批请求",
)

# Recent capture metadata cache for lossless server-side `image` / `norm1000` mapping
@dataclass
class CaptureMeta:
    capture_id: str
    screen_bbox: tuple[int, int, int, int]
    image_size: tuple[int, int]
    created_at: float


_CAPTURES: dict[str, CaptureMeta] = {}
_CAPTURES_LOCK = threading.Lock()


@dataclass
class ElementMeta:
    element_id: str
    hwnd: int
    runtime_id: tuple[int, ...]
    name: str
    automation_id: str
    control_type: str
    rect: tuple[int, int, int, int]
    patterns: tuple[str, ...]
    created_at: float


_ELEMENTS: dict[str, ElementMeta] = {}
_ELEMENTS_LOCK = threading.Lock()
_ELEMENT_SEQ = 0
_ELEMENT_TTL_SEC = 180.0


def _record_element(
    hwnd: int,
    runtime_id: tuple[int, ...],
    name: str,
    automation_id: str,
    control_type: str,
    rect: tuple[int, int, int, int],
    patterns: tuple[str, ...],
) -> str:
    global _ELEMENT_SEQ
    now = time.time()
    with _ELEMENTS_LOCK:
        _ELEMENT_SEQ = (_ELEMENT_SEQ % 99999) + 1
        eid = f"e{_ELEMENT_SEQ}"
        _ELEMENTS[eid] = ElementMeta(eid, hwnd, runtime_id, name, automation_id, control_type, rect, patterns, now)
        if len(_ELEMENTS) > 256:
            expired = [k for k, v in _ELEMENTS.items() if (now - v.created_at) > _ELEMENT_TTL_SEC]
            for k in expired:
                _ELEMENTS.pop(k, None)
            if len(_ELEMENTS) > 256:
                oldest = sorted(_ELEMENTS.values(), key=lambda e: e.created_at)[: len(_ELEMENTS) - 192]
                for e in oldest:
                    _ELEMENTS.pop(e.element_id, None)
    return eid


def _get_element(eid: str) -> ElementMeta | None:
    clean = (eid or "").strip().lstrip("[").rstrip("]").lower()
    if not clean:
        return None
    now = time.time()
    with _ELEMENTS_LOCK:
        meta = _ELEMENTS.get(clean)
        if meta and (now - meta.created_at) > _ELEMENT_TTL_SEC:
            _ELEMENTS.pop(clean, None)
            return None
        return meta


def _record_capture(bbox: tuple[int, int, int, int], img_size: tuple[int, int]) -> str:
    cid = f"cap_{uuid.uuid4().hex[:8]}"
    now = time.time()
    with _CAPTURES_LOCK:
        _CAPTURES[cid] = CaptureMeta(cid, bbox, img_size, now)
        if len(_CAPTURES) > 32:
            oldest = sorted(_CAPTURES.values(), key=lambda c: c.created_at)[: len(_CAPTURES) - 24]
            for c in oldest:
                _CAPTURES.pop(c.capture_id, None)
    return cid


def _get_capture(cid: str) -> CaptureMeta | None:
    with _CAPTURES_LOCK:
        return _CAPTURES.get(cid)


# ---------------------------------------------------------------------------
# Window Enumeration & Sensitive Guard
# ---------------------------------------------------------------------------
_PID_NAME_CACHE: dict[int, tuple[float, str]] = {}
_PID_NAME_CACHE_LOCK = threading.Lock()


def _proc_name_for_pid(pid: int) -> str:
    now = time.monotonic()
    with _PID_NAME_CACHE_LOCK:
        cached = _PID_NAME_CACHE.get(pid)
        if cached and (now - cached[0]) < 3.0:
            return cached[1]
    try:
        name = psutil.Process(pid).name().lower()
    except psutil.AccessDenied:
        name = "<access_denied>"
    except Exception:
        name = ""
    with _PID_NAME_CACHE_LOCK:
        if len(_PID_NAME_CACHE) > 256:
            _PID_NAME_CACHE.clear()
        _PID_NAME_CACHE[pid] = (now, name)
    return name


def _check_window_allowed(hwnd: int) -> None:
    if not hwnd or not win32gui.IsWindow(hwnd):
        raise ValueError(f"Invalid window handle: {hwnd}")
    title = (win32gui.GetWindowText(hwnd) or "").strip()
    tl = title.lower()
    if any(p in tl for p in SELF_PROTECTED_TITLES):
        raise PermissionError("Access denied: WinControl_MCP security/console windows are protected.")
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    if pid and pid == os.getpid():
        raise PermissionError("Access denied: WinControl_MCP own process windows are protected.")
    pname = _proc_name_for_pid(pid)
    if pname in SENSITIVE_PROCESSES:
        raise PermissionError(f"Access denied: sensitive process '{pname}' is blocked.")


def _check_foreground_allowed() -> None:
    fg = win32gui.GetForegroundWindow()
    if fg:
        _check_window_allowed(fg)


def _window_info(hwnd: int, fg_hwnd: int) -> dict[str, Any] | None:
    if not win32gui.IsWindowVisible(hwnd):
        return None
    title = (win32gui.GetWindowText(hwnd) or "").strip()
    if not title:
        return None
    try:
        rect = win32gui.GetWindowRect(hwnd)
    except Exception:
        return None
    w = rect[2] - rect[0]
    h = rect[3] - rect[1]
    if w <= 1 or h <= 1:
        return None
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    pname = _proc_name_for_pid(pid)
    state = "minimized" if win32gui.IsIconic(hwnd) else ("maximized" if ctypes.windll.user32.IsZoomed(hwnd) else "normal")
    return {
        "hwnd": hwnd,
        "pid": pid,
        "process": pname or "unknown",
        "title": title[:140],
        "rect": list(rect),
        "state": state,
        "foreground": hwnd == fg_hwnd,
        "protected": (pname in SENSITIVE_PROCESSES) or any(p in title.lower() for p in SELF_PROTECTED_TITLES),
    }


def resolve_window(hwnd: int = 0, title_contains: str = "") -> int:
    if hwnd:
        if not win32gui.IsWindow(hwnd):
            raise ValueError(f"Window hwnd={hwnd} does not exist.")
        _check_window_allowed(hwnd)
        return hwnd

    q = (title_contains or "").strip().lower()
    if q:
        fg = win32gui.GetForegroundWindow()
        matches: list[dict[str, Any]] = []

        def _cb(h: int, _: Any) -> bool:
            info = _window_info(h, fg)
            if info and q in info["title"].lower():
                matches.append(info)
            return True

        win32gui.EnumWindows(_cb, None)
        if not matches:
            raise ValueError(f"No visible window matching title_contains='{title_contains}'.")
        # Prefer foreground or non-minimized match
        matches.sort(key=lambda m: (not m["foreground"], m["state"] == "minimized"))
        chosen = int(matches[0]["hwnd"])
        _check_window_allowed(chosen)
        return chosen

    fg = win32gui.GetForegroundWindow()
    if not fg:
        raise ValueError("No foreground window found.")
    _check_window_allowed(fg)
    return fg


def inspect_windows(limit: int = 40) -> str:
    fg = win32gui.GetForegroundWindow()
    items: list[dict[str, Any]] = []

    def _cb(h: int, _: Any) -> bool:
        info = _window_info(h, fg)
        if info:
            items.append(info)
        return True

    win32gui.EnumWindows(_cb, None)
    items.sort(key=lambda m: (not m["foreground"], m["state"] == "minimized", m["process"]))
    items = items[: max(1, min(limit, 80))]
    lines = [f"Visible windows ({len(items)}):"]
    for it in items:
        fg_tag = " [FG]" if it["foreground"] else ""
        prot_tag = " [PROTECTED]" if it["protected"] else ""
        l, t, r, b = it["rect"]
        lines.append(
            f"hwnd={it['hwnd']} | {it['process']} | {it['state']}{fg_tag}{prot_tag} | "
            f"rect=({l},{t},{r},{b}) | \"{it['title']}\""
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Track A: UIAutomation Structured Control Tree
# ---------------------------------------------------------------------------
def inspect_ui_tree(hwnd: int = 0, title_contains: str = "", max_depth: int = 3, limit: int = 60) -> str:
    target_hwnd = resolve_window(hwnd=hwnd, title_contains=title_contains)
    depth_cap = max(1, min(int(max_depth), 6))
    node_cap = max(10, min(int(limit), 150))

    lines: list[str] = []
    with uia.UIAutomationInitializerInThread():
        root = uia.ControlFromHandle(target_hwnd)
        if not root:
            return f"Error: UIAutomation could not attach to hwnd={target_hwnd}."

        title = (win32gui.GetWindowText(target_hwnd) or "")[:100]
        lines.append(f"UI Tree for hwnd={target_hwnd} (\"{title}\", max_depth={depth_cap}, limit={node_cap}):")

        count = 0
        _PATTERN_PROPS = (
            ("invoke", uia.PropertyId.IsInvokePatternAvailableProperty),
            ("toggle", uia.PropertyId.IsTogglePatternAvailableProperty),
            ("value", uia.PropertyId.IsValuePatternAvailableProperty),
            ("select", uia.PropertyId.IsSelectionItemPatternAvailableProperty),
            ("expand", uia.PropertyId.IsExpandCollapsePatternAvailableProperty),
            ("scroll", uia.PropertyId.IsScrollPatternAvailableProperty),
        )

        def _detect_patterns(ctrl: uia.Control) -> tuple[str, ...]:
            found: list[str] = []
            for pname, pid in _PATTERN_PROPS:
                try:
                    if ctrl.GetPropertyValue(pid):
                        found.append(pname)
                except Exception:
                    pass
            return tuple(found)

        def _walk(ctrl: uia.Control, depth: int) -> None:
            nonlocal count
            if count >= node_cap or depth > depth_cap:
                return
            try:
                ctype = (ctrl.ControlTypeName or "").replace("Control", "")
                name = (ctrl.Name or "").strip().replace("\n", " ")[:70]
                aid = (ctrl.AutomationId or "").strip()[:40]
                rect = ctrl.BoundingRectangle
                has_box = rect and rect.width() > 0 and rect.height() > 0
                is_useful = bool(name or aid) or depth <= 1
                if is_useful and has_box:
                    cx = (rect.left + rect.right) // 2
                    cy = (rect.top + rect.bottom) // 2
                    indent = "  " * depth
                    flags: list[str] = []
                    try:
                        if not ctrl.IsEnabled:
                            flags.append("disabled")
                    except Exception:
                        pass
                    patterns = _detect_patterns(ctrl)
                    try:
                        rid = tuple(int(v) for v in (ctrl.GetRuntimeId() or ()))
                    except Exception:
                        rid = ()
                    eid = _record_element(
                        target_hwnd,
                        rid,
                        name,
                        aid,
                        ctype,
                        (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                        patterns,
                    )
                    fstr = f" [{','.join(flags)}]" if flags else ""
                    pstr = f" patterns={','.join(patterns)}" if patterns else ""
                    aid_s = f" id={aid}" if aid else ""
                    name_s = f' "{name}"' if name else ""
                    lines.append(
                        f"{indent}[{eid}] {ctype}{name_s}{aid_s}{pstr} "
                        f"center=({cx},{cy}) rect=({rect.left},{rect.top},{rect.right},{rect.bottom}){fstr}"
                    )
                    count += 1
                if depth < depth_cap and count < node_cap:
                    for ch in ctrl.GetChildren():
                        _walk(ch, depth + 1)
                        if count >= node_cap:
                            break
            except Exception:
                return

        _walk(root, 0)

    if len(lines) == 1:
        lines.append("(No named UIA controls discovered; this window may be custom-rendered — use win_ui_screen.)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Track B: On-demand Window-First Compressed Screen Capture
# ---------------------------------------------------------------------------
def _virtual_screen_bbox() -> tuple[int, int, int, int]:
    u32 = ctypes.windll.user32
    l = u32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    t = u32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
    w = u32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
    h = u32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
    return (l, t, l + w, t + h)


def _primary_screen_bbox() -> tuple[int, int, int, int]:
    u32 = ctypes.windll.user32
    return (0, 0, u32.GetSystemMetrics(0), u32.GetSystemMetrics(1))


def _is_blank_or_black_frame(img: Image.Image) -> bool:
    try:
        small = img.convert("L").resize((48, 48), Image.Resampling.BILINEAR)
        lo, hi = small.getextrema()
        return (hi - lo) < 4
    except Exception:
        return False


def _capture_window_printwindow(hwnd: int) -> Image.Image | None:
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    if w <= 1 or h <= 1:
        return None
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    if not hwnd_dc:
        return None
    mfc_dc = None
    save_dc = None
    bmp = None
    old_bmp = None
    try:
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        old_bmp = save_dc.SelectObject(bmp)
        ok = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 2)  # PW_RENDERFULLCONTENT
        if not ok:
            ok = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 0)
        if not ok:
            return None
        bmp_bits = bmp.GetBitmapBits(True)
        return Image.frombuffer("RGB", (w, h), bmp_bits, "raw", "BGRX", 0, 1).copy()
    except Exception:
        return None
    finally:
        if save_dc is not None and old_bmp is not None:
            try:
                save_dc.SelectObject(old_bmp)
            except Exception:
                pass
        if bmp is not None:
            try:
                win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
        if save_dc is not None:
            try:
                save_dc.DeleteDC()
            except Exception:
                pass
        if mfc_dc is not None:
            try:
                mfc_dc.DeleteDC()
            except Exception:
                pass
        try:
            win32gui.ReleaseDC(hwnd, hwnd_dc)
        except Exception:
            pass


def capture_screen(
    hwnd: int = 0,
    title_contains: str = "",
    max_width: int = 1280,
    quality: int = 75,
    fmt: str = "jpeg",
    save_file: Path | None = None,
    capture_mode: str = "auto",
) -> tuple[str, str, str]:
    """Capture target window (preferred) or primary screen. Returns (meta_text, b64_data, mime_type)."""
    _check_foreground_allowed()

    cm = (capture_mode or "auto").strip().lower()
    if cm not in {"auto", "background", "screen"}:
        raise ValueError(f"Unsupported capture_mode '{capture_mode}'. Expected auto|background|screen.")

    target_desc = "primary_screen"
    img: Image.Image | None = None
    capture_backend = "screen"

    if hwnd or (title_contains or "").strip():
        target_hwnd = resolve_window(hwnd=hwnd, title_contains=title_contains)
        is_iconic = bool(win32gui.IsIconic(target_hwnd))
        if is_iconic and cm != "background":
            win32gui.ShowWindow(target_hwnd, win32con.SW_RESTORE)
            time.sleep(0.15)
            is_iconic = False
        l, t, r, b = win32gui.GetWindowRect(target_hwnd)
        vl, vt, vr, vb = _virtual_screen_bbox()
        bbox = (max(vl, l), max(vt, t), min(vr, r), min(vb, b))
        target_desc = f"window hwnd={target_hwnd} title=\"{(win32gui.GetWindowText(target_hwnd) or '')[:80]}\""

        if cm in {"auto", "background"} and not is_iconic and (r - l) > 1 and (b - t) > 1:
            pw_img = _capture_window_printwindow(target_hwnd)
            if pw_img is not None and not _is_blank_or_black_frame(pw_img):
                img = pw_img
                bbox = (l, t, r, b)
                capture_backend = "printwindow"
            elif cm == "background":
                raise RuntimeError(
                    "PrintWindow returned a blank/black frame (window may be minimized or hardware-accelerated); "
                    "retry with capture_mode='auto' or 'screen'."
                )
            else:
                capture_backend = "screen_fallback"

        if img is None:
            if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
                raise ValueError("Target window has empty visible bounding box.")
            img = ImageGrab.grab(bbox=bbox, all_screens=True)
    else:
        if cm == "background":
            raise ValueError("capture_mode='background' requires hwnd or title_contains.")
        bbox = _primary_screen_bbox()
        img = ImageGrab.grab(bbox=bbox, all_screens=True)

    orig_w, orig_h = img.size

    mw = max(320, min(int(max_width), 1920))
    if orig_w > mw or orig_h > mw:
        ratio = min(mw / float(orig_w), mw / float(orig_h))
        new_size = (max(1, int(round(orig_w * ratio))), max(1, int(round(orig_h * ratio))))
        img = img.resize(new_size, Image.Resampling.LANCZOS)

    out_w, out_h = img.size
    fmt_l = (fmt or "jpeg").strip().lower()
    buf = io.BytesIO()
    if fmt_l == "png":
        img.save(buf, format="PNG", optimize=True)
        mime = "image/png"
    else:
        q = max(40, min(int(quality), 92))
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.save(buf, format="JPEG", quality=q, optimize=True)
        mime = "image/jpeg"

    raw_bytes = buf.getvalue()
    if save_file is not None:
        save_file.parent.mkdir(parents=True, exist_ok=True)
        save_file.write_bytes(raw_bytes)

    cid = _record_capture(bbox, (out_w, out_h))
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    meta = (
        f"capture_id={cid} target={target_desc} capture_backend={capture_backend}\n"
        f"screen_bbox={list(bbox)} image_size=[{out_w}, {out_h}] format={mime} bytes={len(raw_bytes)}\n"
        f"Tip: Pass coord_space='image', capture_id='{cid}' (or coord_space='norm1000') to win_ui_act for exact click mapping."
    )
    return meta, b64, mime


# ---------------------------------------------------------------------------
# Win32 SendInput Keyboard & Mouse Primitives (x64-safe union layout)
# ---------------------------------------------------------------------------
PUL = ctypes.POINTER(ctypes.c_ulong)


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", PUL),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", PUL),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800

VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "lwin": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "bs": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
}
for _i in range(1, 13):
    VK_MAP[f"f{_i}"] = 0x6F + _i


def _send_inputs(items: list[_INPUT]) -> int:
    if not items:
        return 0
    arr = (_INPUT * len(items))(*items)
    sent = int(ctypes.windll.user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT)) or 0)
    if sent != len(items):
        try:
            err = int(ctypes.windll.kernel32.GetLastError() or 0)
        except Exception:
            err = -1
        sys.stderr.write(f"[desktop_remote] WARN: SendInput sent {sent}/{len(items)} events (last_error={err})\n")
    return sent


def _release_modifiers() -> None:
    items = []
    for vk in (0x11, 0x12, 0x10, 0x5B, 0x5C):
        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.union.ki = _KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, None)
        items.append(inp)
    _send_inputs(items)


def _send_unicode_text(text: str) -> None:
    for ch in text:
        if ch == "\r":
            continue
        if ch == "\n":
            kd = _INPUT(type=INPUT_KEYBOARD)
            kd.union.ki = _KEYBDINPUT(0x0D, 0, 0, 0, None)
            ku = _INPUT(type=INPUT_KEYBOARD)
            ku.union.ki = _KEYBDINPUT(0x0D, 0, KEYEVENTF_KEYUP, 0, None)
            _send_inputs([kd, ku])
            continue
        # Encode as UTF-16LE pairs to support BMP + supplementary chars
        encoded = ch.encode("utf-16-le")
        for i in range(0, len(encoded), 2):
            code_unit = int.from_bytes(encoded[i : i + 2], "little")
            kd = _INPUT(type=INPUT_KEYBOARD)
            kd.union.ki = _KEYBDINPUT(0, code_unit, KEYEVENTF_UNICODE, 0, None)
            ku = _INPUT(type=INPUT_KEYBOARD)
            ku.union.ki = _KEYBDINPUT(0, code_unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, None)
            _send_inputs([kd, ku])


def _send_hotkey(keys_str: str) -> None:
    parts = [p.strip().lower() for p in (keys_str or "").split("+") if p.strip()]
    if not parts:
        raise ValueError("keys cannot be empty for hotkey")
    vks: list[int] = []
    for p in parts:
        if p in VK_MAP:
            vks.append(VK_MAP[p])
        elif len(p) == 1 and ("a" <= p <= "z" or "0" <= p <= "9"):
            vks.append(ord(p.upper()))
        else:
            raise ValueError(f"Unsupported key in hotkey: '{p}'")

    try:
        downs = []
        for vk in vks:
            inp = _INPUT(type=INPUT_KEYBOARD)
            inp.union.ki = _KEYBDINPUT(vk, 0, 0, 0, None)
            downs.append(inp)
        _send_inputs(downs)
        time.sleep(0.03)
        ups = []
        for vk in reversed(vks):
            inp = _INPUT(type=INPUT_KEYBOARD)
            inp.union.ki = _KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, None)
            ups.append(inp)
        _send_inputs(ups)
    finally:
        _release_modifiers()


def _focus_hwnd(hwnd: int) -> None:
    _check_window_allowed(hwnd)
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    user32 = ctypes.windll.user32
    try:
        win32gui.SetForegroundWindow(hwnd)
        if win32gui.GetForegroundWindow() == hwnd:
            time.sleep(0.08)
            return
    except Exception:
        pass

    # Fallback 1: AttachThreadInput avoids injecting bare Alt keystrokes (safer for IME / menu bars).
    cur_tid = int(ctypes.windll.kernel32.GetCurrentThreadId() or 0)
    fg_hwnd = win32gui.GetForegroundWindow()
    fg_tid = int(user32.GetWindowThreadProcessId(fg_hwnd, None) or 0) if fg_hwnd else 0
    attached_fg = False
    try:
        if fg_tid and cur_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            win32gui.BringWindowToTop(hwnd)
        except Exception:
            pass
        win32gui.SetForegroundWindow(hwnd)
        if win32gui.GetForegroundWindow() == hwnd:
            time.sleep(0.08)
            return
    except Exception as exc:
        sys.stderr.write(f"[desktop_remote] WARN: AttachThreadInput focus fallback failed for hwnd={hwnd}: {exc}\n")
    finally:
        if attached_fg:
            try:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
            except Exception:
                pass

    # Fallback 2: Paired Alt toggle strictly guarded with try/finally so KEYEVENTF_KEYUP always fires.
    alt_down = False
    try:
        user32.keybd_event(0x12, 0, 0, 0)
        alt_down = True
        time.sleep(0.01)
    except Exception as exc:
        sys.stderr.write(f"[desktop_remote] WARN: Alt keydown failed for hwnd={hwnd}: {exc}\n")
    finally:
        if alt_down:
            try:
                user32.keybd_event(0x12, 0, 2, 0)
            except Exception as exc:
                sys.stderr.write(f"[desktop_remote] WARN: Alt keyup failed for hwnd={hwnd}: {exc}\n")
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception as exc:
        sys.stderr.write(f"[desktop_remote] WARN: SetForegroundWindow after Alt toggle failed for hwnd={hwnd}: {exc}\n")
    time.sleep(0.08)


def _find_uia_control(
    hwnd: int,
    uia_name: str = "",
    runtime_id: tuple[int, ...] = (),
    automation_id: str = "",
) -> uia.Control | None:
    q_name = (uia_name or "").strip().lower()
    q_aid = (automation_id or "").strip().lower()
    with uia.UIAutomationInitializerInThread():
        root = uia.ControlFromHandle(hwnd)
        if not root:
            return None
        stack: list[tuple[uia.Control, int]] = [(root, 0)]
        visited = 0
        fallback_match: uia.Control | None = None
        while stack and visited < 350:
            ctrl, depth = stack.pop(0)
            visited += 1
            try:
                if runtime_id:
                    try:
                        rid = tuple(int(v) for v in (ctrl.GetRuntimeId() or ()))
                        if rid == runtime_id:
                            return ctrl
                    except (AttributeError, OSError, TypeError, ValueError):
                        pass
                name = (ctrl.Name or "").strip().lower()
                aid = (ctrl.AutomationId or "").strip().lower()
                if q_aid and aid == q_aid:
                    return ctrl
                if q_name:
                    if q_name == name or q_name == aid:
                        return ctrl
                    if fallback_match is None and name and q_name in name:
                        fallback_match = ctrl
                if depth < 6:
                    for ch in ctrl.GetChildren():
                        stack.append((ch, depth + 1))
            except Exception:
                continue
        return fallback_match


def _find_uia_center(hwnd: int, uia_name: str) -> tuple[int, int]:
    ctrl = _find_uia_control(hwnd, uia_name=uia_name)
    if ctrl is not None:
        r = ctrl.BoundingRectangle
        if r and r.width() > 0 and r.height() > 0:
            return ((r.left + r.right) // 2, (r.top + r.bottom) // 2)
    raise ValueError(f"UI element '{uia_name}' not found in hwnd={hwnd}")


def _try_uia_pattern_action(
    hwnd: int,
    act: str,
    element_meta: ElementMeta | None,
    uia_name: str,
    text: str,
    delta: int,
) -> tuple[bool, str]:
    """Attempt non-focus-stealing UIA pattern execution inside UIAutomationInitializerInThread."""
    with uia.UIAutomationInitializerInThread():
        ctrl = _find_uia_control(
            hwnd,
            uia_name=uia_name or (element_meta.name if element_meta else ""),
            runtime_id=element_meta.runtime_id if element_meta else (),
            automation_id=element_meta.automation_id if element_meta else "",
        )
        if ctrl is None:
            return False, ""

        if act in {"click", "uia_invoke"}:
            if ctrl.GetPropertyValue(uia.PropertyId.IsInvokePatternAvailableProperty):
                ctrl.GetInvokePattern().Invoke()
                return True, "uia_invoke"
            if ctrl.GetPropertyValue(uia.PropertyId.IsTogglePatternAvailableProperty):
                ctrl.GetTogglePattern().Toggle()
                return True, "uia_toggle"
            if ctrl.GetPropertyValue(uia.PropertyId.IsSelectionItemPatternAvailableProperty):
                ctrl.GetSelectionItemPattern().Select()
                return True, "uia_select"
            if ctrl.GetPropertyValue(uia.PropertyId.IsExpandCollapsePatternAvailableProperty):
                ec = ctrl.GetExpandCollapsePattern()
                st = ec.CurrentExpandCollapseState
                if st == uia.ExpandCollapseState.Collapsed:
                    ec.Expand()
                else:
                    ec.Collapse()
                return True, "uia_expand_collapse"
            return False, ""

        if act in {"type", "set_value"}:
            if ctrl.GetPropertyValue(uia.PropertyId.IsValuePatternAvailableProperty):
                ctrl.GetValuePattern().SetValue(text)
                return True, "uia_value"
            return False, ""

        if act == "scroll":
            if ctrl.GetPropertyValue(uia.PropertyId.IsScrollPatternAvailableProperty):
                sp = ctrl.GetScrollPattern()
                v_amt = uia.ScrollAmount.LargeDecrement if (delta or -360) > 0 else uia.ScrollAmount.LargeIncrement
                sp.Scroll(uia.ScrollAmount.NoAmount, v_amt)
                return True, "uia_scroll"
            return False, ""

    return False, ""


def _post_message_action(hwnd: int, act: str, cx: int, cy: int, delta: int) -> str:
    """Send background window mouse/wheel message via PostMessageW without stealing focus."""
    _check_window_allowed(hwnd)
    pt = wintypes.POINT(cx, cy)
    if not ctypes.windll.user32.ScreenToClient(hwnd, ctypes.byref(pt)):
        raise RuntimeError(f"ScreenToClient failed for hwnd={hwnd}")
    lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
    post = ctypes.windll.user32.PostMessageW
    if act == "click":
        post(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
        post(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
        return f"Posted background left click at client=({pt.x},{pt.y}) screen=({cx},{cy}) on hwnd={hwnd} (backend=post_message)."
    if act == "double_click":
        post(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
        post(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
        time.sleep(0.04)
        post(hwnd, win32con.WM_LBUTTONDBLCLK, win32con.MK_LBUTTON, lparam)
        post(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
        return f"Posted background double-click at client=({pt.x},{pt.y}) on hwnd={hwnd} (backend=post_message)."
    if act == "right_click":
        post(hwnd, win32con.WM_RBUTTONDOWN, win32con.MK_RBUTTON, lparam)
        post(hwnd, win32con.WM_RBUTTONUP, 0, lparam)
        return f"Posted background right click at client=({pt.x},{pt.y}) on hwnd={hwnd} (backend=post_message)."
    if act == "scroll":
        wheel = int(delta) if delta else -360
        wparam = ((wheel & 0xFFFF) << 16)
        screen_lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
        post(hwnd, win32con.WM_MOUSEWHEEL, wparam, screen_lparam)
        return f"Posted background scroll delta={wheel} at ({cx},{cy}) on hwnd={hwnd} (backend=post_message)."
    raise ValueError(f"Action '{act}' is not supported in strict background PostMessage mode.")


def _resolve_coordinates(
    x: int | None,
    y: int | None,
    coord_space: str,
    capture_id: str,
    target_hwnd: int | None,
    uia_name: str,
) -> tuple[int, int]:
    if (uia_name or "").strip():
        if not target_hwnd:
            target_hwnd = resolve_window()
        cx, cy = _find_uia_center(target_hwnd, uia_name)
    else:
        if x is None or y is None:
            raise ValueError("Provide either (x, y) coordinates or uia_name.")
        cs = (coord_space or "screen").strip().lower()
        if cs == "screen":
            cx, cy = int(x), int(y)
        elif cs == "image":
            meta = _get_capture(capture_id) if capture_id else None
            if not meta:
                raise ValueError("coord_space='image' requires a valid capture_id from win_ui_screen.")
            sl, st, sr, sb = meta.screen_bbox
            iw, ih = meta.image_size
            cl_x = max(0.0, min(float(max(0, iw - 1)), float(x)))
            cl_y = max(0.0, min(float(max(0, ih - 1)), float(y)))
            cx = int(round(sl + (cl_x / max(1, iw)) * (sr - sl)))
            cy = int(round(st + (cl_y / max(1, ih)) * (sb - st)))
            if sr > sl:
                cx = max(sl, min(sr - 1, cx))
            if sb > st:
                cy = max(st, min(sb - 1, cy))
        elif cs == "norm1000":
            meta = _get_capture(capture_id) if capture_id else None
            if meta:
                sl, st, sr, sb = meta.screen_bbox
            elif target_hwnd:
                sl, st, sr, sb = win32gui.GetWindowRect(target_hwnd)
            else:
                sl, st, sr, sb = _primary_screen_bbox()
            cx = int(round(sl + (max(0.0, min(1000.0, float(x))) / 1000.0) * (sr - sl)))
            cy = int(round(st + (max(0.0, min(1000.0, float(y))) / 1000.0) * (sb - st)))
            if sr > sl:
                cx = max(sl, min(sr - 1, cx))
            if sb > st:
                cy = max(st, min(sb - 1, cy))
        else:
            raise ValueError(f"Unsupported coord_space: {coord_space}")

    vl, vt, vr, vb = _virtual_screen_bbox()
    if not (vl <= cx < vr and vt <= cy < vb):
        raise ValueError(f"Coordinates ({cx}, {cy}) outside virtual screen bounds ({vl},{vt},{vr},{vb}).")
    return cx, cy


def perform_ui_action(
    action: str,
    hwnd: int = 0,
    title_contains: str = "",
    x: int | None = None,
    y: int | None = None,
    coord_space: str = "screen",
    capture_id: str = "",
    uia_name: str = "",
    element_id: str = "",
    mode: str = "auto",
    text: str = "",
    keys: str = "",
    delta: int = 0,
) -> str:
    act = (action or "").strip().lower()
    valid = {"focus", "click", "double_click", "right_click", "move", "scroll", "type", "set_value", "uia_invoke", "hotkey"}
    if act not in valid:
        raise ValueError(f"Unknown action '{action}'. Expected one of {sorted(valid)}")

    exec_mode = (mode or "auto").strip().lower()
    if exec_mode not in {"auto", "background", "foreground"}:
        raise ValueError(f"Unsupported mode '{mode}'. Expected auto|background|foreground.")

    el_meta = _get_element(element_id) if (element_id or "").strip() else None
    if (element_id or "").strip() and el_meta is None:
        raise ValueError(f"Element '{element_id}' not found or expired; re-run win_ui_inspect(mode='tree').")
    if el_meta is not None:
        _check_window_allowed(el_meta.hwnd)

    target_hwnd: int | None = None
    if hwnd or (title_contains or "").strip():
        target_hwnd = resolve_window(hwnd=hwnd, title_contains=title_contains)
    elif el_meta is not None:
        target_hwnd = el_meta.hwnd
    else:
        _check_foreground_allowed()

    if act in {"type", "set_value"} and not text:
        raise ValueError(f"text cannot be empty for action='{act}'")

    # 1. Background / Auto UIA Pattern direct-drive (non-focus-stealing)
    if exec_mode != "foreground" and (el_meta is not None or (uia_name or "").strip()):
        if act in {"click", "uia_invoke", "type", "set_value", "scroll"}:
            eff_hwnd = target_hwnd or resolve_window()
            _check_window_allowed(eff_hwnd)
            handled, backend = _try_uia_pattern_action(eff_hwnd, act, el_meta, uia_name, text, delta)
            if handled:
                label = el_meta.element_id if el_meta else uia_name
                return f"Executed '{act}' on '{label}' in hwnd={eff_hwnd} (backend={backend}, background=true)."

    # 2. Strict background fallback via PostMessage (when mode='background')
    if exec_mode == "background":
        if act in {"click", "double_click", "right_click", "scroll"}:
            if el_meta is not None:
                l, t, r, b = el_meta.rect
                cx, cy = (l + r) // 2, (t + b) // 2
            else:
                cx, cy = _resolve_coordinates(x, y, coord_space, capture_id, target_hwnd, uia_name)
            eff_hwnd = target_hwnd or win32gui.WindowFromPoint((cx, cy))
            if not eff_hwnd:
                raise ValueError("Could not resolve target window handle for background PostMessage.")
            _check_window_allowed(eff_hwnd)
            return _post_message_action(eff_hwnd, act, cx, cy, delta)
        raise ValueError(
            f"Action '{act}' could not run in strict background mode (no matching UIA Pattern); "
            "use mode='auto' or mode='foreground'."
        )

    # 3. Foreground fallback (auto/foreground): focus + SendInput
    if target_hwnd:
        _focus_hwnd(target_hwnd)

    if act == "focus":
        h = target_hwnd or resolve_window()
        _focus_hwnd(h)
        return f"Focused hwnd={h} title=\"{(win32gui.GetWindowText(h) or '')[:80]}\" (backend=foreground)"

    if act in {"type", "set_value"}:
        _send_unicode_text(text)
        return f"Typed {len(text)} character(s) via Unicode SendInput (backend=sendinput_fg)."

    if act == "hotkey":
        _send_hotkey(keys)
        return f"Sent hotkey '{keys}' (backend=sendinput_fg)."

    if el_meta is not None and x is None and y is None and not (uia_name or "").strip():
        l, t, r, b = el_meta.rect
        cx, cy = (l + r) // 2, (t + b) // 2
    else:
        cx, cy = _resolve_coordinates(x, y, coord_space, capture_id, target_hwnd, uia_name)
    ctypes.windll.user32.SetCursorPos(cx, cy)
    time.sleep(0.02)

    if act == "move":
        return f"Moved cursor to ({cx}, {cy}) (backend=sendinput_fg)."

    if act == "scroll":
        wheel = int(delta) if delta else -360
        inp = _INPUT(type=INPUT_MOUSE)
        inp.union.mi = _MOUSEINPUT(0, 0, wintypes.DWORD(wheel & 0xFFFFFFFF), MOUSEEVENTF_WHEEL, 0, None)
        _send_inputs([inp])
        return f"Scrolled delta={wheel} at ({cx}, {cy}) (backend=sendinput_fg)."

    def _mouse_click(down_flag: int, up_flag: int) -> None:
        d = _INPUT(type=INPUT_MOUSE)
        d.union.mi = _MOUSEINPUT(0, 0, 0, down_flag, 0, None)
        u = _INPUT(type=INPUT_MOUSE)
        u.union.mi = _MOUSEINPUT(0, 0, 0, up_flag, 0, None)
        _send_inputs([d, u])

    if act in {"click", "uia_invoke"}:
        _mouse_click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
        return f"Clicked left at ({cx}, {cy}) (backend=sendinput_fg)."
    if act == "double_click":
        _mouse_click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
        time.sleep(0.05)
        _mouse_click(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
        return f"Double-clicked left at ({cx}, {cy}) (backend=sendinput_fg)."
    if act == "right_click":
        _mouse_click(MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)
        return f"Clicked right at ({cx}, {cy}) (backend=sendinput_fg)."

    return f"Action '{act}' completed."


def send_toast_notification(title: str, message: str) -> str:
    """Show a non-blocking Windows desktop Toast notification (CREATE_NO_WINDOW, env-passed text)."""
    import os
    import subprocess

    t = (title or "WinControl MCP").strip()[:100]
    m = (message or "").strip()[:300]
    if not m:
        return "Error: notification message cannot be empty."

    ps_script = (
        "$t = [System.Security.SecurityElement]::Escape($env:WC_TOAST_T); "
        "$m = [System.Security.SecurityElement]::Escape($env:WC_TOAST_M); "
        "try { "
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "$xml.LoadXml(\"<toast><visual><binding template='ToastText02'><text id='1'>$t</text><text id='2'>$m</text></binding></visual></toast>\"); "
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml; "
        "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'; "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast); "
        "Write-Output 'TOAST_OK' "
        "} catch { Write-Output ('TOAST_ERR: ' + $_.Exception.Message) }"
    )
    env = os.environ.copy()
    env["WC_TOAST_T"] = t
    env["WC_TOAST_M"] = m
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8,
        env=env,
        creationflags=0x08000000,
    )
    out = (res.stdout or res.stderr or "").strip()
    if "TOAST_OK" in out:
        return f"Notification sent: {t} — {m[:80]}"
    return f"Notification attempted ({out[:160]})"
