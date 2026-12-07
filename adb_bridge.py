"""Safe, non-blocking Android ADB bridge for WinControl_MCP v0.2.8.

Separates read-only Android diagnostics (devices, logcat -d, dumpsys, getprop,
uiautomator ui_tree, compressed screencap) from mutating/control actions
(tap, swipe, keyevent, text, pull, push, install, shell) so server.py can
enforce L0-L3 security profiles and desktop approval gates uniformly.
"""

from __future__ import annotations

import base64
import io
import os
import re
import shlex
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

from PIL import Image

BASE_DIR = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

READ_ONLY_ACTIONS = {"devices", "logcat", "dumpsys", "getprop", "ui_tree", "screen"}
WRITE_ACTIONS = {"tap", "swipe", "keyevent", "text", "pull", "push", "install", "shell"}

_SHELL_META_RE = re.compile(r"[;&|`$<>]")
_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")

DANGEROUS_ADB_SHELL_PATTERNS = [
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+/(?:\s|$|\*)"),
    re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.I),
    re.compile(r"\bdd\s+.*\bof=/dev/", re.I),
    re.compile(r"\breboot\s+(?:bootloader|recovery|edl|download)\b", re.I),
    re.compile(r"\b(?:wipe|format)\s+(?:data|system|vendor|boot)\b", re.I),
]

SU_SHELL_RE = re.compile(r"(?:^|\s|;|&|\||/)(?:su|magisk)(?:\s|$)")


def resolve_adb_exe(cfg: dict[str, Any] | None = None) -> str:
    """Resolve adb.exe from config, bundled bin/, PATH, or common SDK locations."""
    candidates: list[str] = []
    if cfg:
        explicit = str(cfg.get("adb_path", "") or "").strip()
        if explicit:
            candidates.append(explicit)
    candidates.append(str(BASE_DIR / "bin" / "adb.exe"))
    which_adb = shutil.which("adb")
    if which_adb:
        candidates.append(which_adb)
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.append(str(Path(local_app) / "Android" / "Sdk" / "platform-tools" / "adb.exe"))
    candidates.extend([
        r"C:\platform-tools\adb.exe",
        r"D:\platform-tools\adb.exe",
        r"D:\Google\Workspace\RootMyGalaxy\porting\tools\platform-tools\adb.exe",
    ])
    for cand in candidates:
        try:
            p = Path(cand)
            if p.is_file():
                return str(p)
        except Exception:
            continue
    return ""


def _run_adb(
    adb_exe: str,
    adb_args: list[str],
    serial: str = "",
    timeout_sec: int = 20,
    binary: bool = False,
) -> tuple[int, bytes | str, str]:
    cmd = [adb_exe]
    s = (serial or "").strip()
    if s:
        if _SHELL_META_RE.search(s) or any(c.isspace() for c in s):
            raise ValueError(f"Invalid ADB device serial: {serial!r}")
        cmd.extend(["-s", s])
    cmd.extend(adb_args)

    res = subprocess.run(
        cmd,
        capture_output=True,
        timeout=max(2, min(int(timeout_sec), 60)),
        creationflags=CREATE_NO_WINDOW,
    )
    err = res.stderr.decode("utf-8", errors="replace").strip()
    if binary:
        return res.returncode, res.stdout, err
    out = res.stdout.decode("utf-8", errors="replace").strip()
    return res.returncode, out, err


def inspect_adb_ui_tree(adb_exe: str, serial: str = "", limit: int = 80, timeout_sec: int = 20) -> str:
    remote_tmp = "/data/local/tmp/_wc_ui.xml"
    rc, out, err = _run_adb(adb_exe, ["shell", "uiautomator", "dump", remote_tmp], serial=serial, timeout_sec=timeout_sec)
    if rc != 0:
        return f"Error (rc={rc}) running uiautomator dump: {err or out}"
    rc2, xml_raw, err2 = _run_adb(adb_exe, ["exec-out", "cat", remote_tmp], serial=serial, timeout_sec=timeout_sec, binary=True)
    if rc2 != 0 or not isinstance(xml_raw, (bytes, bytearray)):
        return f"Error (rc={rc2}) reading UI XML: {err2}"
    xml_text = xml_raw.decode("utf-8", errors="replace").strip()
    idx = xml_text.find("<?xml")
    if idx < 0:
        idx = xml_text.find("<hierarchy")
    if idx > 0:
        xml_text = xml_text[idx:]
    try:
        root = ET.fromstring(xml_text)
    except Exception as exc:
        return f"Error parsing UI XML: {exc}\nRaw head: {xml_text[:300]}"

    cap = max(10, min(int(limit), 200))
    lines = ["Android UI Tree:"]
    count = 0
    for elem in root.iter("node"):
        if count >= cap:
            break
        txt = (elem.attrib.get("text") or "").strip().replace("\n", " ")[:60]
        desc = (elem.attrib.get("content-desc") or "").strip().replace("\n", " ")[:50]
        rid = (elem.attrib.get("resource-id") or "").strip()
        if "/" in rid:
            rid = rid.split("/", 1)[1]
        cls = (elem.attrib.get("class") or "").rsplit(".", 1)[-1]
        bounds = elem.attrib.get("bounds") or ""
        clickable = elem.attrib.get("clickable") == "true"
        scrollable = elem.attrib.get("scrollable") == "true"
        checked = elem.attrib.get("checked") == "true"
        if not (txt or desc or rid or clickable or scrollable):
            continue
        m = _BOUNDS_RE.search(bounds)
        center_s = ""
        if m:
            x1, y1, x2, y2 = map(int, m.groups())
            center_s = f" center=({(x1 + x2) // 2},{(y1 + y2) // 2})"
        flags = [f for f, cond in (("click", clickable), ("scroll", scrollable), ("checked", checked)) if cond]
        fstr = f" [{','.join(flags)}]" if flags else ""
        parts = [f"[{count}] {cls or 'Node'}"]
        if txt:
            parts.append(f'text="{txt}"')
        if desc:
            parts.append(f'desc="{desc}"')
        if rid:
            parts.append(f"id={rid}")
        lines.append(" ".join(parts) + f"{center_s} bounds={bounds}{fstr}")
        count += 1

    if count == 0:
        lines.append("(No UI nodes discovered; screen may be secure/FLAG_SECURE or off.)")
    return "\n".join(lines)


def capture_adb_screen(
    adb_exe: str,
    serial: str = "",
    max_width: int = 1080,
    quality: int = 75,
    fmt: str = "jpeg",
    save_file: Path | None = None,
    timeout_sec: int = 20,
) -> tuple[str, str, str]:
    rc, raw, err = _run_adb(adb_exe, ["exec-out", "screencap", "-p"], serial=serial, timeout_sec=timeout_sec, binary=True)
    if rc != 0 or not isinstance(raw, (bytes, bytearray)) or raw[:4] != b"\x89PNG":
        raise RuntimeError(f"ADB screencap failed (rc={rc}): {err or 'invalid PNG output (device offline or FLAG_SECURE?)'}")

    img = Image.open(io.BytesIO(raw))
    orig_w, orig_h = img.size
    mw = max(320, min(int(max_width), 1920))
    if orig_w > mw or orig_h > mw:
        ratio = min(mw / float(orig_w), mw / float(orig_h))
        img = img.resize((max(1, int(round(orig_w * ratio))), max(1, int(round(orig_h * ratio)))), Image.Resampling.LANCZOS)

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

    out_bytes = buf.getvalue()
    if save_file is not None:
        save_file.parent.mkdir(parents=True, exist_ok=True)
        save_file.write_bytes(out_bytes)

    b64 = base64.b64encode(out_bytes).decode("ascii")
    meta = (
        f"adb_screen orig=[{orig_w}, {orig_h}] image_size=[{out_w}, {out_h}] "
        f"format={mime} bytes={len(out_bytes)}"
    )
    return meta, b64, mime


def _split_safe_args(args_str: str) -> list[str]:
    s = (args_str or "").strip()
    if not s:
        return []
    if _SHELL_META_RE.search(s):
        raise ValueError("Shell metacharacters (;|&`$><) are forbidden in structured ADB arguments.")
    return shlex.split(s, posix=True)


def execute_adb_text(
    adb_exe: str,
    action: str,
    serial: str = "",
    args: str = "",
    local_path: str = "",
    remote_path: str = "",
    timeout_sec: int = 20,
    safe_path_fn: Callable[[str], Path] | None = None,
) -> str:
    act = (action or "").strip().lower()

    if act == "devices":
        rc, out, err = _run_adb(adb_exe, ["devices", "-l"], timeout_sec=timeout_sec)
        return out if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "logcat":
        toks = _split_safe_args(args)
        for t in toks:
            if t in {"-c", "--clear", "-f", "-r", "-n"} or t.startswith("-f"):
                raise ValueError(f"Flag '{t}' is not allowed in read-only logcat.")
        if "-d" not in toks:
            toks = ["-d"] + toks
        if "-t" not in toks and not any(t.startswith("-t") for t in toks):
            toks.extend(["-t", "400"])
        rc, out, err = _run_adb(adb_exe, ["logcat"] + toks, serial=serial, timeout_sec=timeout_sec)
        return (out or "(empty logcat)") if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "dumpsys":
        toks = _split_safe_args(args)
        rc, out, err = _run_adb(adb_exe, ["shell", "dumpsys"] + toks, serial=serial, timeout_sec=timeout_sec)
        return (out or "(empty dumpsys)") if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "getprop":
        toks = _split_safe_args(args)
        rc, out, err = _run_adb(adb_exe, ["shell", "getprop"] + toks, serial=serial, timeout_sec=timeout_sec)
        return (out or "(empty getprop)") if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "ui_tree":
        lim = 80
        if (args or "").strip().isdigit():
            lim = int(args.strip())
        return inspect_adb_ui_tree(adb_exe, serial=serial, limit=lim, timeout_sec=timeout_sec)

    if act == "tap":
        toks = _split_safe_args(args)
        if len(toks) != 2:
            raise ValueError("action='tap' requires args='<x> <y>'")
        x, y = int(toks[0]), int(toks[1])
        rc, out, err = _run_adb(adb_exe, ["shell", "input", "tap", str(x), str(y)], serial=serial, timeout_sec=timeout_sec)
        return f"Tapped ({x}, {y})." if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "swipe":
        toks = _split_safe_args(args)
        if len(toks) not in {4, 5}:
            raise ValueError("action='swipe' requires args='<x1> <y1> <x2> <y2> [duration_ms]'")
        nums = [str(int(t)) for t in toks]
        rc, out, err = _run_adb(adb_exe, ["shell", "input", "swipe"] + nums, serial=serial, timeout_sec=timeout_sec)
        return f"Swiped {' '.join(nums)}." if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "keyevent":
        toks = _split_safe_args(args)
        if len(toks) != 1:
            raise ValueError("action='keyevent' requires args='<KEYCODE_OR_INT>'")
        rc, out, err = _run_adb(adb_exe, ["shell", "input", "keyevent", toks[0]], serial=serial, timeout_sec=timeout_sec)
        return f"Sent keyevent {toks[0]}." if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "text":
        raw_txt = args or ""
        if not raw_txt:
            raise ValueError("action='text' requires non-empty args")
        escaped = raw_txt.replace(" ", "%s")
        if _SHELL_META_RE.search(escaped):
            raise ValueError("Shell metacharacters are not allowed in adb input text.")
        rc, out, err = _run_adb(adb_exe, ["shell", "input", "text", escaped], serial=serial, timeout_sec=timeout_sec)
        return f"Typed {len(raw_txt)} char(s) to Android." if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "pull":
        if not (remote_path or "").strip() or not (local_path or "").strip():
            raise ValueError("action='pull' requires both remote_path and local_path")
        if safe_path_fn is None:
            raise RuntimeError("safe_path_fn is required for file transfer")
        dest = safe_path_fn(local_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        rc, out, err = _run_adb(adb_exe, ["pull", remote_path.strip(), str(dest)], serial=serial, timeout_sec=timeout_sec)
        return f"Pulled {remote_path} -> {dest.name}\n{out}" if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "push":
        if not (local_path or "").strip() or not (remote_path or "").strip():
            raise ValueError("action='push' requires both local_path and remote_path")
        if safe_path_fn is None:
            raise RuntimeError("safe_path_fn is required for file transfer")
        src = safe_path_fn(local_path)
        if not src.is_file():
            return f"Local file not found: {local_path}"
        rc, out, err = _run_adb(adb_exe, ["push", str(src), remote_path.strip()], serial=serial, timeout_sec=timeout_sec)
        return f"Pushed {src.name} -> {remote_path}\n{out}" if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "install":
        if not (local_path or "").strip():
            raise ValueError("action='install' requires local_path (.apk inside workspace)")
        if safe_path_fn is None:
            raise RuntimeError("safe_path_fn is required for install")
        apk = safe_path_fn(local_path)
        if not apk.is_file():
            return f"APK not found: {local_path}"
        rc, out, err = _run_adb(adb_exe, ["install", "-r", str(apk)], serial=serial, timeout_sec=max(30, timeout_sec))
        return f"Installed {apk.name}\n{out}" if rc == 0 else f"Error (rc={rc}): {err or out}"

    if act == "shell":
        sh_cmd = (args or "").strip()
        if not sh_cmd:
            raise ValueError("action='shell' requires args='<android_shell_command>'")
        for pat in DANGEROUS_ADB_SHELL_PATTERNS:
            if pat.search(sh_cmd):
                raise PermissionError("Blocked: potentially destructive Android shell command detected.")
        rc, out, err = _run_adb(adb_exe, ["shell", sh_cmd], serial=serial, timeout_sec=timeout_sec)
        combined = out if not err else (f"{out}\n[stderr]\n{err}" if out else f"[stderr]\n{err}")
        return f"(exit={rc})\n{combined}".strip()

    raise ValueError(
        f"Unknown adb action '{action}'. Expected one of "
        f"{sorted(READ_ONLY_ACTIONS | WRITE_ACTIONS)}."
    )
