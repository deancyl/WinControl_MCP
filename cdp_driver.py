"""WinControl_MCP v0.3.0 — Zero-Dependency Pure-Python Chrome CDP Driver & Multi-Account Pool.

Supports:
1. Managed isolated Chrome profiles (`%LOCALAPPDATA%\\WinControl_MCP\\profiles\\<id>`)
2. Attaching to an existing main browser with an explicit Google account slot
   (e.g. `authuser=7` -> `https://gemini.google.com/u/7/app` and `/u/7/devmode`)
   without touching any of the user's other tabs.
3. Hardened Gemini Web DOM interaction:
   - HTML-safe nonce delimiters `[[[WC_RESULT_<nonce>]]]` / `[[[END_WC_RESULT_<nonce>]]]`
   - Inner `message-content` / `.model-response-text` precedence over outer `model-response`
   - Disabled/upsell model option filtering & multi-candidate fallback
   - Native file/image attachment via CDP FileChooser interception with `naturalWidth > 0` wait
   - Inline `<remy-confirmation-card-v2>` approval detection + tray grace-wait callback
"""

from __future__ import annotations

import base64
import io
import json
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import fs_atomic

import redaction

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

CHROME_CANDIDATES: tuple[str, ...] = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

# Priority order places inner content containers before outer `model-response`
RESPONSE_CONTAINER_SELECTORS: tuple[str, ...] = (
    "message-content",
    "[data-test-id='message-content']",
    ".model-response-text",
    "model-response",
    "[data-test-id='model-response']",
)

IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
MAX_ATTACH_BYTES = 20 * 1024 * 1024  # 20 MiB fail-closed cap


def result_delimiters(nonce: str) -> tuple[str, str]:
    """Plain-text HTML/Markdown-safe delimiters that Gemini Web will never strip."""
    return f"[[[WC_RESULT_{nonce}]]]", f"[[[END_WC_RESULT_{nonce}]]]"


def extract_nonce_result(text: str, nonce: str) -> str | None:
    start_tag, end_tag = result_delimiters(nonce)
    s_idx = text.find(start_tag)
    if s_idx < 0:
        return None
    body_start = s_idx + len(start_tag)
    e_idx = text.find(end_tag, body_start)
    if e_idx < 0:
        return None
    return text[body_start:e_idx].strip()


def gemini_app_url(authuser: int | None = None) -> str:
    if authuser is not None and int(authuser) >= 0:
        return f"https://gemini.google.com/u/{int(authuser)}/app"
    return "https://gemini.google.com/app"


def gemini_devmode_url(authuser: int | None = None) -> str:
    if authuser is not None and int(authuser) >= 0:
        return f"https://gemini.google.com/u/{int(authuser)}/devmode"
    return "https://gemini.google.com/devmode"


def gemini_skills_url(authuser: int | None = None) -> str:
    if authuser is not None and int(authuser) >= 0:
        return f"https://gemini.google.com/u/{int(authuser)}/customize/skills"
    return "https://gemini.google.com/customize/skills"


def find_chrome_executable(custom_path: str = "") -> str:
    if custom_path and Path(custom_path).is_file():
        return str(Path(custom_path))
    for cand in CHROME_CANDIDATES:
        if cand and Path(cand).is_file():
            return cand
    return ""


def default_profiles_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
    return Path(local_app) / "WinControl_MCP" / "profiles"


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get_json(url: str, timeout: float = 3.0) -> Any:
    req = urllib.request.Request(url, method="GET")
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _http_put_json(url: str, timeout: float = 4.0) -> Any:
    req = urllib.request.Request(url, method="PUT")
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def is_cdp_reachable(port: int, host: str = "127.0.0.1", timeout: float = 0.8) -> tuple[bool, dict[str, Any]]:
    try:
        # Fast TCP pre-check (0.2s) so unopened ports on Windows never stall tray polling for 2s
        with socket.create_connection((host, int(port)), timeout=min(0.2, float(timeout))):
            pass
    except OSError:
        return False, {}
    try:
        info = _http_get_json(f"http://{host}:{int(port)}/json/version", timeout=timeout)
        return isinstance(info, dict) and bool(info.get("webSocketDebuggerUrl")), info if isinstance(info, dict) else {}
    except Exception:
        return False, {}


def is_account_profile_initialized(account: dict[str, Any]) -> bool:
    """Return True if a managed_profile account already has an initialized Chrome profile on disk (standby-ready)."""
    browser_mode = str(account.get("browser_mode", "managed_profile") or "managed_profile")
    if browser_mode != "managed_profile":
        return False
    acc_id = re.sub(r"[^a-zA-Z0-9_\-]", "_", str(account.get("id", "default") or "default"))
    user_data_dir = Path(str(account.get("user_data_dir", "") or (default_profiles_dir() / acc_id)))
    default_dir = user_data_dir / "Default"
    if not default_dir.is_dir():
        return False
    return (
        (default_dir / "Preferences").is_file()
        or (default_dir / "Network" / "Cookies").is_file()
        or (default_dir / "Cookies").is_file()
    )


def launch_account_chrome(
    account: dict[str, Any],
    *,
    chrome_path: str = "",
    open_url: str = "",
    visible: bool = True,
) -> tuple[bool, str]:
    """Launch Chrome for a managed profile or open a DevMode config window."""
    exe = find_chrome_executable(chrome_path)
    if not exe:
        return False, "未找到本机 Chrome 或 Edge 可执行文件，请在设置中指定浏览器路径。"

    port = int(account.get("cdp_port", 9222) or 9222)
    authuser = account.get("authuser")
    target_url = open_url or gemini_app_url(authuser)
    browser_mode = str(account.get("browser_mode", "managed_profile") or "managed_profile")

    if browser_mode == "attach_existing":
        ok_cdp, _ = is_cdp_reachable(port)
        if ok_cdp:
            # Open a new tab via CDP without disturbing existing tabs
            try:
                enc = urllib.parse.quote(target_url, safe=":/?&=%")
                _http_put_json(f"http://127.0.0.1:{port}/json/new?{enc}", timeout=4.0)
                return True, f"已在主浏览器 (CDP:{port}) 打开 {target_url}"
            except Exception as exc:
                return False, f"通过 CDP:{port} 打开标签页失败: {exc}"
        # If main browser has no CDP port open yet, just open URL for manual config if visible
        if visible:
            subprocess.Popen([exe, target_url], close_fds=True)
            return True, (
                f"已在主浏览器打开 {target_url}。注意：若需自动化委派，请以 "
                f"`--remote-debugging-port={port}` 启动浏览器或改用「托管独立 Profile」模式。"
            )
        return False, f"主浏览器未在端口 {port} 开启 CDP 远程调试。"

    acc_id = re.sub(r"[^a-zA-Z0-9_\-]", "_", str(account.get("id", "default") or "default"))
    user_data_dir = str(account.get("user_data_dir", "") or (default_profiles_dir() / acc_id))
    Path(user_data_dir).mkdir(parents=True, exist_ok=True)

    ok_cdp, _ = is_cdp_reachable(port)
    if ok_cdp:
        if open_url:
            try:
                enc = urllib.parse.quote(open_url, safe=":/?&=%")
                _http_put_json(f"http://127.0.0.1:{port}/json/new?{enc}", timeout=4.0)
            except Exception:
                pass
        return True, f"托管 Chrome (CDP:{port}) 已运行"

    cmd = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        target_url,
    ]
    if not visible:
        cmd.insert(-1, "--start-minimized")
    popen_kwargs: dict[str, Any] = {"close_fds": True}
    if os.name == "nt":
        _det = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        _grp = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        _brk = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        popen_kwargs["creationflags"] = _det | _grp | _brk
    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except OSError:
        if os.name == "nt" and "creationflags" in popen_kwargs:
            # Restricted Job objects may deny CREATE_BREAKAWAY_FROM_JOB; retry without it
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
            proc = subprocess.Popen(cmd, **popen_kwargs)
        else:
            raise

    deadline = time.time() + 12.0
    exited_at: float | None = None
    exit_rc: int | None = None
    while time.time() < deadline:
        ok, _ = is_cdp_reachable(port, timeout=1.0)
        if ok:
            return True, f"托管 Chrome (CDP:{port}) 启动就绪"
        rc = proc.poll()
        if rc is not None:
            exit_rc = rc
            if exited_at is None:
                exited_at = time.time()
            # Chrome may hand off to an existing process and exit 0, or crash immediately in a sandbox.
            # Give a short grace window (1.8s) for handoff before failing fast with an accurate cause.
            if (rc != 0 and (time.time() - exited_at) >= 0.6) or (time.time() - exited_at) >= 1.8:
                if rc != 0:
                    return (
                        False,
                        f"托管 Chrome 启动后立即退出 (exit={rc})，可能被当前 IDE/沙箱拦截或 Profile 目录不可写（CDP:{port} 未就绪）。",
                    )
                return (
                    False,
                    f"托管 Chrome 进程已退出 (exit=0) 但 CDP:{port} 未监听（可能已有未开启调试端口的同 Profile 实例，或被当前沙箱拦截）。",
                )
        time.sleep(0.3)
    if exit_rc is not None:
        return (
            False,
            f"托管 Chrome 进程已退出 (exit={exit_rc}) 且 CDP:{port} 未就绪（可能被沙箱拦截或存在冲突实例）。",
        )
    return False, f"Chrome 已拉起但等待 CDP:{port} 超时（请确认端口未被占用或浏览器启动过慢）。"


def bring_chrome_window_to_front(title_hint: str = "Gemini") -> bool:
    """Bring the matching Chrome/Edge window to foreground on Windows."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        found: list[int] = []
        hint_l = (title_hint or "gemini").lower()

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.lower()
            if hint_l in title and ("chrome" in title or "edge" in title or "gemini" in title):
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(_enum_cb, 0)
        if not found:
            return False
        hwnd = found[0]
        SW_RESTORE = 9
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Pure-Python RFC 6455 WebSocket Client (Loopback CDP Only, Zero Dependencies)
# ---------------------------------------------------------------------------
def _xor_ws_mask(payload: bytes, mask: bytes) -> bytes:
    """Fast stdlib XOR masking for RFC 6455 frames using big-integer arithmetic."""
    n = len(payload)
    if n == 0:
        return b""
    full_mask = (mask * ((n // 4) + 1))[:n]
    return (
        int.from_bytes(payload, "big") ^ int.from_bytes(full_mask, "big")
    ).to_bytes(n, "big")


class MiniWSClient:
    """Minimal synchronous RFC 6455 client for local Chrome CDP WebSockets."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise ValueError(f"Only local ws:// CDP URLs are supported, got: {ws_url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(handshake)

        # Read HTTP upgrade response headers
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket handshake closed unexpectedly")
            self._buf.extend(chunk)
        hdr_end = self._buf.index(b"\r\n\r\n") + 4
        hdr_text = self._buf[:hdr_end].decode("latin-1", errors="replace")
        del self._buf[:hdr_end]
        if "101" not in hdr_text.splitlines()[0]:
            raise ConnectionError(f"CDP WebSocket handshake failed: {hdr_text.splitlines()[0]}")

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("CDP WebSocket connection closed")
            self._buf.extend(chunk)
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x81])  # FIN + text frame
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        self._sock.sendall(bytes(header) + _xor_ws_mask(payload, mask))

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x8A, 0x80 | len(payload)]) + mask
        self._sock.sendall(bytes(header) + _xor_ws_mask(payload, mask))

    def recv_text(self, timeout: float = 10.0) -> str:
        self._sock.settimeout(timeout)
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked and payload:
                payload = _xor_ws_mask(payload, mask_key)

            if opcode == 0x8:  # CLOSE
                raise ConnectionError("CDP WebSocket closed by peer")
            if opcode == 0x9:  # PING
                self._send_pong(payload[:125])
                continue
            if opcode == 0xA:  # PONG
                continue
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass


_MAX_CDP_EVENTS = 2000


class CdpClient:
    """High-level synchronous CDP command/event client."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        self.ws = MiniWSClient(ws_url, timeout=timeout)
        self._next_id = 1
        self.events: list[dict[str, Any]] = []
        self._mouse_x: float = 0.0
        self._mouse_y: float = 0.0
        self._has_mouse_pos: bool = False

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            msg["params"] = params
        self.ws.send_text(json.dumps(msg))

        deadline = time.time() + timeout
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                raise TimeoutError(f"CDP command timed out: {method}")
            raw = self.ws.recv_text(timeout=rem)
            data = json.loads(raw)
            if data.get("id") == req_id:
                if "error" in data:
                    raise RuntimeError(f"CDP error in {method}: {data['error']}")
                return data.get("result", {})
            if "method" in data:
                self.events.append(data)
                if len(self.events) > _MAX_CDP_EVENTS:
                    del self.events[: len(self.events) - _MAX_CDP_EVENTS]

    def eval_js(self, expr: str, *, await_promise: bool = True, timeout: float = 10.0) -> Any:
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def mouse_move(self, x: float, y: float, *, steps: int = 1, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        """Trusted CDP mouse move with optional multi-step human-like trajectory."""
        tx, ty = float(x), float(y)
        n_steps = max(1, int(steps or 1))
        if n_steps > 1 and self._has_mouse_pos:
            sx, sy = self._mouse_x, self._mouse_y
            for i in range(1, n_steps + 1):
                t = i / n_steps
                # Smoothstep easing for natural cursor acceleration/deceleration
                ease = t * t * (3.0 - 2.0 * t)
                cx = sx + (tx - sx) * ease
                cy = sy + (ty - sy) * ease
                self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy}, timeout=10.0)
                if i < n_steps:
                    sleep_fn(random.uniform(0.008, 0.018))
        else:
            try:
                self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": tx, "y": ty}, timeout=10.0)
            except TimeoutError:
                sleep_fn(0.15)
                self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": tx, "y": ty}, timeout=10.0)
        self._mouse_x, self._mouse_y = tx, ty
        self._has_mouse_pos = True

    def human_move_and_click(
        self,
        x: float,
        y: float,
        *,
        box: dict[str, float] | None = None,
        steps: int | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """Compliant human-paced trajectory move + natural in-box offset click (no instant 0ms teleport)."""
        tx, ty = float(x), float(y)
        if isinstance(box, dict) and float(box.get("width", 0) or 0) > 6 and float(box.get("height", 0) or 0) > 6:
            bx = float(box.get("x", tx))
            by = float(box.get("y", ty))
            bw = float(box["width"])
            bh = float(box["height"])
            tx = bx + random.uniform(max(2.0, bw * 0.25), max(2.1, bw * 0.75))
            ty = by + random.uniform(max(2.0, bh * 0.25), max(2.1, bh * 0.75))
        else:
            tx += random.uniform(-1.5, 1.5)
            ty += random.uniform(-1.5, 1.5)
        n_steps = int(steps) if steps is not None else random.randint(5, 9)
        if not self._has_mouse_pos:
            self._mouse_x = max(10.0, tx - random.uniform(40.0, 120.0))
            self._mouse_y = max(10.0, ty - random.uniform(25.0, 90.0))
            self._has_mouse_pos = True
        self.mouse_move(tx, ty, steps=n_steps, sleep_fn=sleep_fn)
        sleep_fn(random.uniform(0.06, 0.14))
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": tx, "y": ty, "button": "left", "clickCount": 1},
            timeout=10.0,
        )
        sleep_fn(random.uniform(0.025, 0.055))
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": tx, "y": ty, "button": "left", "clickCount": 1},
            timeout=10.0,
        )

    def mouse_click(self, x: float, y: float) -> None:
        """Trusted CDP mouse click using natural trajectory pacing."""
        self.human_move_and_click(x, y)

    def press_key(self, key: str, code: str = "", windows_vk: int = 0, modifiers: int = 0) -> None:
        base: dict[str, Any] = {"key": key}
        if code:
            base["code"] = code
        if windows_vk:
            base["windowsVirtualKeyCode"] = windows_vk
        if modifiers:
            base["modifiers"] = int(modifiers)
        down_params = {"type": "keyDown", **base}
        if key == "Enter":
            down_params["text"] = "\r"
            down_params["unmodifiedText"] = "\r"
        down_sent = False
        try:
            self.send("Input.dispatchKeyEvent", down_params, timeout=5.0)
            down_sent = True
        finally:
            if down_sent:
                try:
                    self.send("Input.dispatchKeyEvent", {"type": "keyUp", **base}, timeout=5.0)
                except Exception as exc:
                    sys.stderr.write(f"[cdp_driver] WARN: keyUp failed for key={key!r}: {exc}\n")

    def press_shift_enter(self) -> None:
        """Insert a soft newline inside Gemini Web rich-textarea without submitting."""
        self.press_key("Enter", "Enter", 13, modifiers=8)

    def insert_text(self, text: str) -> None:
        self.send("Input.insertText", {"text": text}, timeout=10.0)

    def human_type_text(self, text: str, *, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        """Human-paced typing: real per-char keystrokes for ASCII, small IME-like insertText bursts (2-5 chars) for CJK/Unicode,
        and chunked insertText with micro-pauses for >600 chars."""
        if not text:
            return
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if len(text) <= 600:
            for idx, line in enumerate(lines):
                if idx > 0:
                    self.press_shift_enter()
                    sleep_fn(random.uniform(0.035, 0.085))
                pos = 0
                n = len(line)
                while pos < n:
                    ch = line[pos]
                    if ord(ch) < 128:
                        self.send("Input.dispatchKeyEvent", {"type": "char", "text": ch}, timeout=5.0)
                        sleep_fn(random.uniform(0.014, 0.028))
                        pos += 1
                    else:
                        # Group consecutive non-ASCII (CJK/emoji) into natural 2-5 char IME bursts
                        burst = random.randint(2, 5)
                        end = pos
                        while end < n and (end - pos) < burst and ord(line[end]) >= 128:
                            end += 1
                        self.insert_text(line[pos:end])
                        sleep_fn(random.uniform(0.035, 0.075))
                        pos = end
        else:
            for idx, line in enumerate(lines):
                if idx > 0:
                    self.press_shift_enter()
                    sleep_fn(random.uniform(0.045, 0.095))
                if not line:
                    continue
                step = 240
                for off in range(0, len(line), step):
                    self.insert_text(line[off : off + step])
                    sleep_fn(random.uniform(0.045, 0.095))

    def pop_event(self, method: str) -> dict[str, Any] | None:
        for i, ev in enumerate(self.events):
            if ev.get("method") == method:
                return self.events.pop(i)
        return None

    def drain_events(self, method: str) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        keep: list[dict[str, Any]] = []
        for ev in self.events:
            if ev.get("method") == method:
                matched.append(ev)
            else:
                keep.append(ev)
        self.events = keep
        return matched

    def close(self) -> None:
        self.ws.close()


# ---------------------------------------------------------------------------
# Pure-CSS Multi-Candidate Selectors & Gemini Web DOM Helpers (v0.3.4)
# ---------------------------------------------------------------------------
DEFAULT_SELECTORS: dict[str, list[str]] = {
    "prompt_input": [
        "div.ql-editor[contenteditable='true']",
        "rich-textarea .ql-editor",
        "rich-textarea div[contenteditable='true']",
        "div[role='textbox'][contenteditable='true']",
    ],
    "send_button": [
        "button[aria-label='Send message']",
        "button[aria-label*='Send' i]",
        "button[aria-label*='发送']",
        "button.send-button",
    ],
    "stop_button": [
        "button[aria-label*='Stop response' i]",
        "button[aria-label*='Stop generating' i]",
        "button[aria-label*='Stop' i]",
        "button[aria-label*='停止']",
        "button.stop-button",
        ".stop-icon",
    ],
    "ui_mode_buttons": [
        "button.gem-segmented-button-action",
        "button[role='tab']",
    ],
    "model_picker_button": [
        "button[data-test-id='bard-mode-menu-button']",
        "button[aria-label*='mode picker' i]",
        "bard-mode-switcher button",
        "button.mode-switcher",
        "button[aria-label*='model' i]",
        "button[aria-label*='模型']",
    ],
    "model_menu_items": [
        ".cdk-overlay-pane gem-menu-item[role='menuitemradio']",
        "gem-menu-item[role='menuitemradio']",
        ".cdk-overlay-pane [role='menuitemradio']",
        ".cdk-overlay-pane [role='menuitem']",
        ".cdk-overlay-pane [role='option']",
        "button.mat-mdc-menu-item",
    ],
    "thinking_level_triggers": [
        ".cdk-overlay-pane gem-menu-item[role='menuitem']",
        ".cdk-overlay-pane [role='menuitem']",
        "gem-menu-item",
    ],
    "thinking_level_items": [
        ".cdk-overlay-pane gem-menu-item[role='menuitemradio']",
        ".cdk-overlay-pane [role='menuitemradio']",
        "gem-menu-item[role='menuitemradio']",
    ],
    "copy_response_button": [
        "button[aria-label='Copy response']",
        "button[aria-label*='Copy response' i]",
        "button[aria-label*='复制回答']",
        "copy-button button",
    ],
    "response_containers": [
        "message-content",
        "[data-test-id='message-content']",
        ".model-response-text",
        "model-response",
        "[data-test-id='model-response']",
    ],
    "user_queries": [
        "user-query",
        ".user-query-container",
        "[data-test-id='user-query']",
    ],
    "thinking_indicators": [
        "remy-plan-pill",
        "spark-thinking-steps",
        "model-thoughts",
        "[data-test-id*='thought']",
    ],
    "approval_cards": [
        "remy-confirmation-card-v2",
        "[data-test-id='confirmation-card']",
        "[data-test-id*='confirm']",
    ],
    "mention_options": [
        ".cdk-overlay-pane button[role='menuitem']",
        "[role='listbox'] [role='option']",
        ".cdk-overlay-pane [role='option']",
        ".cdk-overlay-pane mat-option",
        "mat-option",
    ],
    "tools_menu_button": [
        "button[aria-label='Upload & tools']",
        "button[aria-label*='Upload & tools' i]",
        "button[aria-label*='上传与工具']",
        "button[aria-label*='Tools' i]",
        "button[aria-label*='Add file' i]",
        "button[aria-label*='Upload' i]",
    ],
    "tools_menu_items": [
        ".cdk-overlay-pane [role='menuitemcheckbox']",
        ".cdk-overlay-pane [role='menuitem']",
        ".cdk-overlay-pane button.mat-mdc-menu-item",
        ".cdk-overlay-container [role='menuitemcheckbox']",
        ".cdk-overlay-container [role='menuitem']",
    ],
    "upload_file_option": [
        ".cdk-overlay-pane [role='menuitem'][aria-label*='Upload files' i]",
        ".cdk-overlay-container [role='menuitem'][aria-label*='Upload files' i]",
        ".cdk-overlay-pane [role='menuitem']",
    ],
    "generated_images": [
        "generated-image img",
        "single-image img",
        "model-response img",
        "[data-test-id='model-response'] img",
        "immersive-panel img",
    ],
    "image_download_button": [
        "button[aria-label*='Download full size' i]",
        "button[aria-label*='下载原图']",
        "button[aria-label*='下载完整尺寸']",
        "button[data-test-id*='download' i]",
        "generated-image button[aria-label*='Download' i]",
        "single-image button[aria-label*='Download' i]",
    ],
    "canvas_panel": [
        "immersive-panel",
        "code-immersive-panel",
        "[data-test-id='immersive-panel']",
    ],
    "new_chat_button": [
        "button[aria-label*='New chat' i]",
        "a[aria-label*='New chat' i]",
        "button[aria-label*='新对话']",
        "a[aria-label*='新对话']",
        "[data-test-id='new-chat-button']",
    ],
}

_CONV_ID_RE = re.compile(r"/app/([a-zA-Z0-9_-]{8,})")
_BLANK_HOME_RE = re.compile(r"^https://gemini\.google\.com(/u/\d+)?/app/?(\?.*)?$", re.IGNORECASE)

_DOM_NOISE_LINE_RE = re.compile(
    r"^(?:show thinking|hide thinking|thinking it through|working on it|creating plan|complete|done|zip|download|copy|copy code|gemini said|"
    r"显示思考过程|隐藏思考过程|正在思考|正在规划|已完成|下载|复制)$",
    re.IGNORECASE,
)
_DOM_TASK_STEP_RE = re.compile(
    r"^(?:(?:unzipping|unpacking|extracting|inspecting|reading|analyzing|running|executing|creating|writing|editing|updating|checking|verifying|building|packaging|zipping|compressing|installing|testing|searching|listing|scanning|loading)\b.{0,180}(?:\.{3}|…)?|"
    r"正在(?:解压|查看|读取|分析|检查|验证|运行|执行|创建|写入|更新|修改|修复|应用|整理|打包|压缩|安装|测试|搜索|列出|扫描|加载|构建|编译).{0,180}(?:\.{3}|…)?)$",
    re.IGNORECASE,
)
_DOM_ARTIFACT_CARD_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{1,120}(?:\.[a-zA-Z0-9]{1,10}|[_-][a-zA-Z0-9_.-]+)$")
_TASK_TRANSITIONAL_RE = re.compile(
    r"^(?:thinking it through|working on it|planning|creating plan|running tools?|executing|正在思考|正在规划|正在执行)",
    re.IGNORECASE,
)
_SHORT_REFUSAL_RE = re.compile(
    r"(?:"
    r"i(?:'m| am)\s+(?:sorry|unable|not able)|"
    r"i\s+(?:cannot|can't)\s+(?:access|read|modify|execute|run|help with|fulfill|comply|assist with|directly access)|"
    r"as an ai(?:\s+language model)?,?\s+i\s+(?:cannot|can't|don't have access)|"
    r"don't have access to (?:your )?(?:local|computer|files|system|terminal)|"
    r"无法(?:直接)?(?:访问|读取|操作|执行|修改)(?:您的?|你)?(?:本地|电脑|文件|系统|终端|目录)|"
    r"作为(?:一个)?(?:人工智能|ai).*?(?:无法|不能)(?:访问|操作|执行)|"
    r"抱歉[，,]?\s*我(?:无法|不能)(?:完成|访问|执行|处理)"
    r")",
    re.IGNORECASE,
)


_DOM_FENCE_RE = re.compile(r"^(?:`{3,}|~{3,})")
_DOM_MD_HEADING_RE = re.compile(r"^#{1,6}\s+")
_DOM_FILENAME_RE = re.compile(r"^[a-zA-Z0-9_.-]+\.(?:zip|md|txt|json|py|ts|js)$", re.IGNORECASE)


def sanitize_gemini_dom_text(raw: str) -> str:
    """Strip Task UI step chrome, Show thinking headers, ZIP badges, and trailing Complete labels
    without mangling real Markdown prose or fenced code blocks."""
    norm = str(raw or "").replace("\r\n", "\n")
    if not norm.strip():
        return ""
    raw_lines = norm.split("\n")

    # 1. Strip standalone `<artifact_name>\nZIP` download card badges outside fenced code blocks first
    #    (must run before trailing noise trim, otherwise trailing `ZIP` gets trimmed leaving `<artifact_name>` orphaned).
    no_zip_cards: list[str] = []
    in_fence = False
    removed_any = False
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        t = line.strip()
        if _DOM_FENCE_RE.match(t):
            in_fence = not in_fence
            no_zip_cards.append(line)
            i += 1
            continue
        if not in_fence and _DOM_ARTIFACT_CARD_RE.match(t):
            nxt = i + 1
            while nxt < len(raw_lines) and nxt <= i + 2 and not raw_lines[nxt].strip():
                nxt += 1
            if nxt < len(raw_lines) and raw_lines[nxt].strip().upper() == "ZIP":
                removed_any = True
                i = nxt + 1
                continue
        no_zip_cards.append(line)
        i += 1

    # 2. Trim leading Task chrome & noise headers
    start = 0
    skipped_noise = 0
    while start < len(no_zip_cards):
        t = no_zip_cards[start].strip()
        if not t:
            start += 1
            continue
        if _DOM_MD_HEADING_RE.match(t) or t.startswith("```") or t.startswith("<<<"):
            break
        if _DOM_NOISE_LINE_RE.match(t) or _DOM_TASK_STEP_RE.match(t):
            start += 1
            skipped_noise += 1
            removed_any = True
            continue
        if skipped_noise > 0 and _DOM_FILENAME_RE.match(t):
            start += 1
            removed_any = True
            continue
        break

    # 3. Trim trailing UI labels (Complete / Done / Copy / ZIP)
    end = len(no_zip_cards) - 1
    while end >= start:
        t = no_zip_cards[end].strip()
        if not t:
            end -= 1
            continue
        if _DOM_NOISE_LINE_RE.match(t):
            end -= 1
            removed_any = True
            continue
        break

    if not removed_any:
        return norm
    return "\n".join(no_zip_cards[start : end + 1]).strip()


def is_short_model_refusal(text: str) -> bool:
    """Detect sporadic Chat short refusals (< 600 chars) suitable for single-shot Task escalation."""
    cleaned = sanitize_gemini_dom_text(text)
    if not cleaned or len(cleaned) >= 600:
        return False
    if "```" in cleaned:
        return False
    return bool(_SHORT_REFUSAL_RE.search(cleaned))


def _is_task_transitional_reply(text: str, has_copy_btn: bool, task_step_count: int) -> bool:
    """Guard against prematurely completing on Task planning placeholders before real output settles."""
    if has_copy_btn:
        return False
    t = str(text or "").strip()
    if not t:
        return task_step_count > 0
    if len(t) < 180 and _TASK_TRANSITIONAL_RE.search(t):
        return True
    return False


def load_selectors() -> dict[str, list[str]]:
    """Return merged pure-CSS selectors, allowing optional hot-override via selectors.override.json."""
    merged = {k: list(v) for k, v in DEFAULT_SELECTORS.items()}
    override_path = Path(__file__).resolve().parent / "selectors.override.json"
    if override_path.is_file():
        try:
            raw = json.loads(override_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k in merged and isinstance(v, list) and all(isinstance(s, str) for s in v):
                        merged[k] = list(v)
        except Exception as exc:
            import sys as _sys
            _sys.stderr.write(f"[cdp_driver] WARN(load_selectors): {exc}\n")
    return merged


def extract_conversation_id(url: str) -> str:
    m = _CONV_ID_RE.search(str(url or ""))
    return m.group(1) if m else ""


def is_blank_gemini_home(url: str) -> bool:
    return bool(_BLANK_HOME_RE.match(str(url or "").strip()))


def _build_probe_js(sel: dict[str, list[str]] | None = None) -> str:
    s = sel or load_selectors()
    cfg_json = json.dumps(s, ensure_ascii=False)
    return f"""
(() => {{
  const S = {cfg_json};
  const isVisible = (el) => {{
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.display !== "none" && cs.visibility !== "hidden" && cs.opacity !== "0";
  }};
  const findFirst = (list) => {{
    for (const q of list) {{
      const nodes = Array.from(document.querySelectorAll(q));
      const vis = nodes.find(isVisible);
      if (vis) return vis;
    }}
    return null;
  }};

  const readyState = document.readyState || "";
  const url = location.href || "";
  const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";
  const lowerBody = bodyText.toLowerCase();

  const inputEl = findFirst(S.prompt_input);
  const sendBtn = findFirst(S.send_button);
  const stopBtn = findFirst(S.stop_button);
  const modePicker = findFirst(S.model_picker_button || []);
  const uiModeBtn = findFirst(S.ui_mode_buttons || []);
  const copyBtn = findFirst(S.copy_response_button || []);
  let stopBtnPoint = null;
  if (stopBtn) {{
    const sr = stopBtn.getBoundingClientRect();
    stopBtnPoint = {{ x: sr.left + sr.width / 2, y: sr.top + sr.height / 2 }};
  }}

  const needsLogin =
    url.includes("accounts.google.com") ||
    (lowerBody.includes("sign in") && !inputEl);
  const hasCaptcha =
    Boolean(document.querySelector("iframe[src*='recaptcha'], iframe[src*='signin/challenge'], #captcha-form")) ||
    lowerBody.includes("verify you are human") ||
    lowerBody.includes("verify it's you");

  // Detect active Allow/Deny approval cards or visible inline allow buttons
  let activeApprovalCard = false;
  for (const q of S.approval_cards) {{
    const cards = Array.from(document.querySelectorAll(q));
    for (const c of cards) {{
      const btns = Array.from(c.querySelectorAll("button"));
      if (btns.some(b => isVisible(b) && !b.disabled && b.getAttribute("aria-disabled") !== "true")) {{
        activeApprovalCard = true;
        break;
      }}
    }}
    if (activeApprovalCard) break;
  }}
  if (!activeApprovalCard) {{
    const allBtns = Array.from(document.querySelectorAll("main button, [role='dialog'] button"));
    for (const b of allBtns) {{
      if (!isVisible(b) || b.disabled || b.getAttribute("aria-disabled") === "true") continue;
      const lbl = ((b.innerText || b.getAttribute("aria-label") || "").trim());
      if (/^(allow|allow once|always allow|approve|允许|始终允许|仅允许一次)$/i.test(lbl)) {{
        activeApprovalCard = true;
        break;
      }}
    }}
  }}

  let lastReply = "";
  let responseCount = 0;
  for (const q of S.response_containers) {{
    const nodes = Array.from(document.querySelectorAll(q));
    if (nodes.length > 0) {{
      responseCount = nodes.length;
      const last = nodes[nodes.length - 1];
      lastReply = (last.innerText || last.textContent || "").trim();
      break;
    }}
  }}

  let userCount = 0;
  let lastUserQuery = "";
  for (const q of S.user_queries) {{
    const nodes = Array.from(document.querySelectorAll(q));
    if (nodes.length > 0) {{
      userCount = nodes.length;
      const lastU = nodes[nodes.length - 1];
      lastUserQuery = ((lastU.innerText || lastU.textContent || "").trim()).slice(0, 4000);
      break;
    }}
  }}

  let thinkingTextLen = 0;
  let taskStepCount = 0;
  for (const q of S.thinking_indicators) {{
    const nodes = Array.from(document.querySelectorAll(q));
    for (const n of nodes) {{
      thinkingTextLen += ((n.innerText || n.textContent || "").trim().length);
      if (q === "remy-plan-pill" || q === "spark-thinking-steps") {{
        taskStepCount += Math.max(1, n.querySelectorAll("li, [role='listitem'], .step, p").length);
      }}
    }}
  }}

  const editorText = inputEl ? ((inputEl.innerText || inputEl.textContent || "").replace(/\\u200b/g, "").trim()) : "";
  const editorTextLen = editorText.length;
  const sendEnabled = Boolean(sendBtn && !sendBtn.disabled && sendBtn.getAttribute("aria-disabled") !== "true");

  // Rate-limit detection: strictly exclude sidebar navigation history titles (avoid false positives from past "Usage Limit Reached" chats)
  let mainRateText = "";
  const mainScopes = Array.from(document.querySelectorAll("main, [role='main'], .cdk-overlay-container, mat-snack-bar-container, [role='alert']"));
  if (mainScopes.length > 0) {{
    for (const sc of mainScopes) {{
      if (sc.closest("nav, bard-sidenav, mat-sidenav, [role='navigation']")) continue;
      mainRateText += " " + ((sc.innerText || sc.textContent || "").slice(0, 6000));
    }}
  }} else {{
    const clone = document.body ? document.body.cloneNode(true) : null;
    if (clone) {{
      clone.querySelectorAll("nav, bard-sidenav, mat-sidenav, [role='navigation']").forEach(n => n.remove());
      mainRateText = (clone.innerText || clone.textContent || "").slice(0, 12000);
    }}
  }}
  const lowerMainRate = mainRateText.toLowerCase();
  const isNonBillingNotice =
    lowerMainRate.includes("switched to") ||
    lowerMainRate.includes("automatically switched");
  const rateLimited = !isNonBillingNotice && (
    lowerMainRate.includes("you've reached your limit") ||
    lowerMainRate.includes("reached your usage limit") ||
    lowerMainRate.includes("too many requests") ||
    lowerMainRate.includes("已达到使用上限") ||
    lowerMainRate.includes("达到生成上限")
  );

  // Generated images probe: strictly scoped to model-response & visible immersive-panel (NEVER message-content alone)
  const generatedImages = [];
  const seenImgSrc = new Set();
  const modelRespNodes = Array.from(document.querySelectorAll("model-response, [data-test-id='model-response']"));
  const imageScopes = [];
  if (modelRespNodes.length > 0) {{
    imageScopes.push(modelRespNodes[modelRespNodes.length - 1]);
  }}
  for (const cpSel of (S.canvas_panel || [])) {{
    for (const cp of document.querySelectorAll(cpSel)) {{
      if (isVisible(cp)) imageScopes.push(cp);
    }}
  }}
  for (const sc of imageScopes) {{
    for (const img of sc.querySelectorAll("img")) {{
      const src = img.currentSrc || img.src || "";
      if (!src || seenImgSrc.has(src)) continue;
      if (img.closest("user-query, .avatar, .mavatar-container, bard-avatar, nav, bard-sidenav")) continue;
      const nw = Number(img.naturalWidth || 0);
      const nh = Number(img.naturalHeight || 0);
      const inGenWrap = Boolean(img.closest("generated-image, single-image, [class*='generated-image'], [data-test-id*='generated-image']"));
      if (!inGenWrap && (!img.complete || nw < 256 || nh < 256)) continue;
      if (inGenWrap && (!img.complete || nw < 128 || nh < 128)) continue;
      seenImgSrc.add(src);
      generatedImages.push({{
        src: src.slice(0, 2048),
        naturalWidth: nw,
        naturalHeight: nh,
        complete: Boolean(img.complete),
        inGenWrap,
      }});
    }}
  }}
  let totalGeneratedImageCount = 0;
  for (const mr of modelRespNodes) {{
    for (const img of mr.querySelectorAll("img")) {{
      const src = img.currentSrc || img.src || "";
      if (!src || img.closest("user-query, .avatar, .mavatar-container, bard-avatar")) continue;
      const nw = Number(img.naturalWidth || 0);
      const nh = Number(img.naturalHeight || 0);
      const inGenWrap = Boolean(img.closest("generated-image, single-image, [class*='generated-image']"));
      if ((inGenWrap && img.complete && nw >= 128 && nh >= 128) || (img.complete && nw >= 256 && nh >= 256)) {{
        totalGeneratedImageCount += 1;
      }}
    }}
  }}

  const convMatch = url.match(/\\/app\\/([a-zA-Z0-9_-]{{8,}})/);

  return {{
    readyState,
    url,
    conversationId: convMatch ? convMatch[1] : "",
    needsLogin,
    hasCaptcha,
    hasInput: Boolean(inputEl),
    hasModePicker: Boolean(modePicker),
    hasUiModeToggle: Boolean(uiModeBtn),
    hasCopyBtn: Boolean(copyBtn),
    editorTextLen,
    hasSendBtn: Boolean(sendBtn),
    sendEnabled,
    isGenerating: Boolean(stopBtn),
    stopBtnPoint,
    activeApprovalCard,
    rateLimited,
    responseCount,
    userCount,
    lastUserQuery,
    thinkingTextLen,
    taskStepCount,
    lastReply,
    generatedImageCount: generatedImages.length,
    totalGeneratedImageCount,
    generatedImages,
  }};
}})()
"""


_PROBE_JS = _build_probe_js(DEFAULT_SELECTORS)


def capture_dom_diagnostics(
    cdp: Any,
    *,
    task_id: str,
    stage: str,
    diag_dir: Path | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """Capture a lightweight, secret-free DOM diagnostic JSON snapshot for post-mortem debugging."""
    if diag_dir is None:
        return ""
    diag_js = r"""
(() => {
  const editor = document.querySelector("div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true'], div[role='textbox'][contenteditable='true']");
  const sendSels = ["button[aria-label='Send message']", "button[aria-label*='Send' i]", "button[aria-label*='发送']", "button.send-button"];
  const stopSels = ["button[aria-label*='Stop response' i]", "button[aria-label*='Stop generating' i]", "button[aria-label*='Stop' i]", "button[aria-label*='停止']", "button.stop-button", ".stop-icon"];
  const inspectBtn = (sels) => {
    for (const q of sels) {
      for (const b of Array.from(document.querySelectorAll(q))) {
        const r = b.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        const cs = getComputedStyle(b);
        if (cs.display === "none" || cs.visibility === "hidden") continue;
        return {
          selector: q,
          aria: (b.getAttribute("aria-label") || "").trim().slice(0, 60),
          cls: (b.className || "").toString().slice(0, 80),
          disabled: Boolean(b.disabled || b.getAttribute("aria-disabled") === "true"),
          rect: { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) }
        };
      }
    }
    return null;
  };
  const mentionOverlay = Boolean(document.querySelector(".cdk-overlay-pane [role='option'], .cdk-overlay-pane mat-option, [role='listbox'] [role='option']"));
  const btns = Array.from(document.querySelectorAll("button"))
    .filter(b => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
    .map(b => ({
      text: (b.innerText || "").trim().slice(0, 60),
      aria: (b.getAttribute("aria-label") || "").trim().slice(0, 60),
      disabled: Boolean(b.disabled || b.getAttribute("aria-disabled") === "true")
    }))
    .filter(x => x.text || x.aria)
    .slice(0, 20);
  const cards = Array.from(document.querySelectorAll("remy-confirmation-card-v2, [data-test-id*='confirm'], [role='dialog']"))
    .map(e => (e.innerText || "").trim().slice(0, 200))
    .filter(Boolean)
    .slice(0, 5);
  return {
    url: location.href,
    readyState: document.readyState,
    editor_preview: editor ? (editor.innerText || "").trim().slice(0, 240) : "NO_EDITOR",
    editor_len: editor ? (editor.innerText || "").trim().length : -1,
    editor_has_focus: Boolean(editor && document.activeElement && (editor === document.activeElement || editor.contains(document.activeElement))),
    send_button_info: inspectBtn(sendSels),
    stop_button_info: inspectBtn(stopSels),
    mention_overlay_open: mentionOverlay,
    visible_buttons: btns,
    dialogs_or_cards: cards
  };
})()
"""
    snap: dict[str, Any] = {
        "task_id": task_id,
        "stage": stage,
        "captured_at": time.time(),
    }
    if extra:
        snap.update(extra)
    try:
        dom_info = cdp.eval_js(diag_js, await_promise=False, timeout=5.0)
        if isinstance(dom_info, dict):
            snap["dom"] = dom_info
    except Exception as exc:
        snap["dom_error"] = str(exc)

    try:
        diag_dir.mkdir(parents=True, exist_ok=True)
        safe_tid = re.sub(r"[^a-zA-Z0-9_-]", "_", task_id or "unknown")
        safe_stage = re.sub(r"[^a-zA-Z0-9_-]", "_", stage or "diag")
        out_path = diag_dir / f"{safe_tid}_{safe_stage}.json"
        out_path.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(out_path)
    except Exception:
        return ""


def _select_model_candidates_js(candidates: list[str], picker_selectors: list[str] | None = None) -> str:
    cands_json = json.dumps([c.strip().lower() for c in candidates if c.strip()])
    sels_json = json.dumps(picker_selectors or DEFAULT_SELECTORS["model_picker_button"], ensure_ascii=False)
    return f"""
(() => {{
  const cands = {cands_json};
  const sels = {sels_json};
  const isVis = (el) => {{
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.display !== "none" && cs.visibility !== "hidden" && cs.opacity !== "0";
  }};
  let picker = null;
  for (const q of sels) {{
    picker = Array.from(document.querySelectorAll(q)).find(isVis);
    if (picker) break;
  }}
  if (!picker) return {{ ok: false, reason: "no_picker", visible: [] }};
  const r = picker.getBoundingClientRect();
  return {{
    ok: true,
    pickerPoint: {{ x: r.left + r.width / 2, y: r.top + r.height / 2 }},
    pickerText: (picker.innerText || picker.textContent || "").trim().replace(/\\s+/g, " "),
    cands
  }};
}})()
"""


def _list_model_options_js(item_selectors: list[str] | None = None) -> str:
    sels_json = json.dumps(item_selectors or DEFAULT_SELECTORS["model_menu_items"], ensure_ascii=False)
    return f"""
(() => {{
  const sels = {sels_json};
  const isVis = (el) => {{
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.display !== "none" && cs.visibility !== "hidden" && cs.opacity !== "0";
  }};
  const seen = new Set();
  const out = [];
  for (const q of sels) {{
    const items = Array.from(document.querySelectorAll(q));
    for (const el of items) {{
      if (!isVis(el)) continue;
      const text = (el.innerText || el.textContent || "").trim().replace(/\\s+/g, " ");
      if (!text || seen.has(text)) continue;
      seen.add(text);
      const rect = el.getBoundingClientRect();
      const disabled = Boolean(
        el.disabled ||
        el.getAttribute("aria-disabled") === "true" ||
        el.classList.contains("mat-mdc-menu-item-disabled") ||
        el.classList.contains("disabled") ||
        el.querySelector("button[disabled], [aria-disabled='true']")
      );
      const checked = el.getAttribute("aria-checked") === "true";
      const role = el.getAttribute("role") || "";
      out.push({{
        text,
        role,
        checked,
        disabled,
        x: rect.left + rect.width / 2,
        y: rect.top + rect.height / 2
      }});
    }}
  }}
  return out;
}})()
"""


def _list_ui_mode_buttons_js(selectors: list[str] | None = None) -> str:
    sels_json = json.dumps(selectors or DEFAULT_SELECTORS["ui_mode_buttons"], ensure_ascii=False)
    return f"""
(() => {{
  const sels = {sels_json};
  const isVis = (el) => {{
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.display !== "none" && cs.visibility !== "hidden" && cs.opacity !== "0";
  }};
  const seen = new Set();
  const out = [];
  for (const q of sels) {{
    for (const b of Array.from(document.querySelectorAll(q))) {{
      if (!isVis(b)) continue;
      const text = (b.innerText || b.textContent || "").trim().replace(/\\s+/g, " ");
      if (!text || seen.has(text)) continue;
      seen.add(text);
      const r = b.getBoundingClientRect();
      out.push({{
        text,
        pressed: b.getAttribute("aria-pressed") === "true" || b.getAttribute("aria-selected") === "true",
        disabled: Boolean(b.disabled || b.getAttribute("aria-disabled") === "true"),
        x: r.left + r.width / 2,
        y: r.top + r.height / 2
      }});
    }}
  }}
  return out;
}})()
"""


_MODEL_ALIAS_TOKENS: dict[str, tuple[str, ...]] = {
    "helium": ("helium", "4 helium"),
    "neon": ("neon", "deeper analysis", "4 neon"),
    "deeper analysis": ("deeper analysis", "neon", "4 neon"),
    "carbon": ("carbon", "4 carbon"),
    "hydrogen": ("hydrogen", "everyday help", "4 hydrogen"),
    "everyday help": ("everyday help", "hydrogen", "4 hydrogen"),
    "auto": ("auto", "adapts to your needs"),
}

_THINKING_LEVEL_PATTERNS: dict[str, re.Pattern[str]] = {
    "low": re.compile(r"\b(?:low|fast and efficient)\b|低", re.IGNORECASE),
    "medium": re.compile(r"\b(?:medium|balanced depth)\b|中", re.IGNORECASE),
    "high": re.compile(r"\b(?:high|extra thorough)\b|高", re.IGNORECASE),
}

_THINKING_TRIGGER_RE = re.compile(r"thinking\s*level|思考等级|思考深度", re.IGNORECASE)


def _match_model_candidate(option_text: str, cand: str) -> bool:
    tl = option_text.strip().lower()
    cl = cand.strip().lower()
    if not tl or not cl:
        return False
    if _THINKING_TRIGGER_RE.search(tl):
        return False
    if any(pat.search(tl) for pat in _THINKING_LEVEL_PATTERNS.values()):
        # Avoid accidentally matching Thinking level submenu items (Low/Medium/High) as models
        if not any(tok in tl for tok in ("helium", "neon", "carbon", "hydrogen", "auto", "gemini", "flash", "pro")):
            return False
    if cl in tl:
        return True
    for alias in _MODEL_ALIAS_TOKENS.get(cl, ()):
        if alias in tl:
            return True
    return False


def detect_model_downgrade_to_auto(model_candidates: list[str] | None, resolved_model: str) -> str:
    """Return a non-empty diagnostic code when an explicit strong model was requested but Gemini fell back to Auto."""
    cands = [str(c or "").strip() for c in (model_candidates or []) if str(c or "").strip()]
    res = str(resolved_model or "").strip()
    if not cands or not res:
        return ""
    explicit_non_auto = [c for c in cands if c.lower() != "auto"]
    if not explicit_non_auto or cands[0].lower() == "auto":
        return ""
    if any(_match_model_candidate(res, c) for c in explicit_non_auto):
        return ""
    if _match_model_candidate(res, "auto"):
        return "explicit_model_unavailable_or_history_off"
    return ""


def _wait_for_mode_controls(
    cdp: Any,
    probe_js: str,
    *,
    need_picker: bool = True,
    need_toggle: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout_sec: float = 8.0,
    max_polls: int = 24,
) -> dict[str, Any]:
    """Wait briefly for bard-mode-menu-button and/or Chat|Task toggle hydration after ql-editor appears."""
    deadline = time.time() + max(0.5, float(timeout_sec))
    last_st: dict[str, Any] = {}
    polls = 0
    while time.time() < deadline and polls < max(1, int(max_polls)):
        polls += 1
        st = cdp.eval_js(probe_js, await_promise=False, timeout=5.0) or {}
        last_st = st
        picker_ok = (not need_picker) or bool(st.get("hasModePicker"))
        toggle_ok = (not need_toggle) or bool(st.get("hasUiModeToggle"))
        if picker_ok and toggle_ok:
            return st
        sleep_fn(0.35)
    return last_st


def _select_ui_mode_on_page(
    cdp: Any,
    selectors: dict[str, list[str]],
    target_ui_mode: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[str, str]:
    """Switch Gemini Chat | Task segmented control and verify aria-pressed.

    Returns: (resolved_ui_mode, fallback_reason)
    """
    want = (target_ui_mode or "chat").strip().lower()
    if want not in ("chat", "task"):
        want = "chat"

    btns = cdp.eval_js(_list_ui_mode_buttons_js(selectors.get("ui_mode_buttons")), await_promise=False, timeout=5.0) or []
    if not isinstance(btns, list):
        btns = []

    def _find_btn(mode_name: str, items: list[dict[str, Any]]) -> dict[str, Any] | None:
        pat = re.compile(r"\btask\b|任务", re.IGNORECASE) if mode_name == "task" else re.compile(r"\bchat\b|对话", re.IGNORECASE)
        for b in items:
            if pat.search(str(b.get("text", ""))):
                return b
        return None

    target_btn = _find_btn(want, btns)
    if want == "task":
        if not target_btn:
            return "chat", "task_button_missing"
        if target_btn.get("disabled"):
            return "chat", "task_quota_disabled"
        if target_btn.get("pressed"):
            return "task", ""
        cdp.mouse_click(float(target_btn["x"]), float(target_btn["y"]))
        verify_deadline = time.time() + 2.8
        while time.time() < verify_deadline:
            sleep_fn(0.35)
            cur_btns = cdp.eval_js(_list_ui_mode_buttons_js(selectors.get("ui_mode_buttons")), await_promise=False, timeout=5.0) or []
            tb = _find_btn("task", cur_btns if isinstance(cur_btns, list) else [])
            if tb and tb.get("pressed"):
                return "task", ""
        return "chat", "task_switch_unconfirmed"

    # want == "chat"
    task_btn = _find_btn("task", btns)
    if task_btn and task_btn.get("pressed") and target_btn and not target_btn.get("disabled"):
        cdp.mouse_click(float(target_btn["x"]), float(target_btn["y"]))
        sleep_fn(0.55)
    return "chat", ""


def _select_model_on_page(
    cdp: Any,
    selectors: dict[str, list[str]],
    model_candidates: list[str],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    keep_menu_open: bool = False,
) -> tuple[str, bool]:
    """Select first available model matching model_candidates (supports gem-menu-item[role='menuitemradio']).

    Returns: (resolved_model_text, menu_left_open)
    """
    sel_info = cdp.eval_js(
        _select_model_candidates_js(model_candidates, selectors.get("model_picker_button")),
        await_promise=False,
        timeout=6.0,
    ) or {}
    if not sel_info.get("ok") or not sel_info.get("pickerPoint"):
        return "", False

    pt = sel_info["pickerPoint"]
    picker_text = str(sel_info.get("pickerText", "") or "")

    cdp.mouse_click(float(pt["x"]), float(pt["y"]))
    sleep_fn(0.55)
    opts = cdp.eval_js(_list_model_options_js(selectors.get("model_menu_items")), await_promise=False, timeout=5.0) or []
    if not isinstance(opts, list):
        opts = []

    for cand in model_candidates:
        c = str(cand or "").strip()
        if not c:
            continue
        matched = next(
            (o for o in opts if not o.get("disabled") and _match_model_candidate(str(o.get("text", "")), c)),
            None,
        )
        if matched:
            resolved = str(matched.get("text", c))
            if matched.get("checked"):
                if not keep_menu_open:
                    cdp.press_key("Escape", "Escape", 27)
                    sleep_fn(0.2)
                    return resolved, False
                return resolved, True
            cdp.mouse_click(float(matched["x"]), float(matched["y"]))
            sleep_fn(0.45)
            return resolved, False

    cdp.press_key("Escape", "Escape", 27)
    sleep_fn(0.25)
    return picker_text, False


def _select_thinking_level_on_page(
    cdp: Any,
    selectors: dict[str, list[str]],
    level: str,
    *,
    menu_already_open: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    """Select Thinking level (low/medium/high) under Gemini Chat model picker via hover + click fallback."""
    lvl = (level or "").strip().lower()
    if lvl not in _THINKING_LEVEL_PATTERNS:
        if menu_already_open:
            cdp.press_key("Escape", "Escape", 27)
            sleep_fn(0.2)
        return ""

    pat = _THINKING_LEVEL_PATTERNS[lvl]
    item_sels = selectors.get("thinking_level_items") or DEFAULT_SELECTORS["thinking_level_items"]
    trig_sels = selectors.get("thinking_level_triggers") or DEFAULT_SELECTORS["thinking_level_triggers"]

    if not menu_already_open:
        sel_info = cdp.eval_js(
            _select_model_candidates_js([], selectors.get("model_picker_button")),
            await_promise=False,
            timeout=6.0,
        ) or {}
        if not sel_info.get("ok") or not sel_info.get("pickerPoint"):
            return ""
        pt = sel_info["pickerPoint"]
        cdp.mouse_click(float(pt["x"]), float(pt["y"]))
        sleep_fn(0.55)

    def _try_pick_level() -> str:
        items = cdp.eval_js(_list_model_options_js(item_sels), await_promise=False, timeout=5.0) or []
        if not isinstance(items, list):
            return ""
        for it in items:
            if it.get("disabled"):
                continue
            txt = str(it.get("text", "") or "")
            if not pat.search(txt):
                continue
            if it.get("checked"):
                cdp.press_key("Escape", "Escape", 27)
                sleep_fn(0.2)
                cdp.press_key("Escape", "Escape", 27)
                sleep_fn(0.15)
                return lvl
            cdp.mouse_click(float(it["x"]), float(it["y"]))
            sleep_fn(0.4)
            cdp.press_key("Escape", "Escape", 27)
            sleep_fn(0.15)
            return lvl
        return ""

    # 1. Submenu may already be mounted directly in overlay
    picked = _try_pick_level()
    if picked:
        return picked

    # 2. Locate 'Thinking level' trigger, hover first (real Gemini opens submenu on mouseMoved), fallback to click
    trigs = cdp.eval_js(_list_model_options_js(trig_sels), await_promise=False, timeout=5.0) or []
    trigger = next(
        (t for t in (trigs if isinstance(trigs, list) else []) if not t.get("disabled") and _THINKING_TRIGGER_RE.search(str(t.get("text", "")))),
        None,
    )
    if trigger:
        if hasattr(cdp, "mouse_move"):
            cdp.mouse_move(float(trigger["x"]), float(trigger["y"]))
        else:
            cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": float(trigger["x"]), "y": float(trigger["y"])}, timeout=5.0)
        sleep_fn(0.45)
        picked = _try_pick_level()
        if picked:
            return picked

        cdp.mouse_click(float(trigger["x"]), float(trigger["y"]))
        sleep_fn(0.45)
        picked = _try_pick_level()
        if picked:
            return picked

    cdp.press_key("Escape", "Escape", 27)
    sleep_fn(0.2)
    cdp.press_key("Escape", "Escape", 27)
    sleep_fn(0.15)
    return ""


def validate_attach_files(
    files: list[str],
    *,
    allowed_roots: list[Path],
    app_dir: Path,
    redactor: redaction.SecretRedactor,
    attach_any: bool = False,
) -> list[Path]:
    """Fail-closed validation for local `--attach` files."""
    validated: list[Path] = []
    for raw in files:
        p = Path(raw).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"附件文件不存在: {raw}")
        if redaction.is_gateway_control_file(p, app_dir):
            raise PermissionError(f"禁止上传网关控制文件: {p.name}")
        ok_red, red_reason = redactor.check_file_access(p)
        if not ok_red:
            raise PermissionError(red_reason)
        size = p.stat().st_size
        if size > MAX_ATTACH_BYTES:
            raise ValueError(f"附件超过 20 MiB 上限: {p.name} ({size} bytes)")
        if not attach_any and allowed_roots:
            in_root = False
            for r in allowed_roots:
                try:
                    p.relative_to(r.resolve())
                    in_root = True
                    break
                except ValueError:
                    continue
            if not in_root:
                raise PermissionError(f"附件不在白名单工作区内（如需强制上传请传 --attach-any）: {p}")
        validated.append(p)
    return validated


def open_or_reuse_gemini_tab(
    port: int,
    authuser: int | None = None,
    *,
    new_chat: bool = True,
    browser_mode: str = "managed_profile",
    force_new_tab: bool = False,
) -> dict[str, Any]:
    """Open or reuse a Gemini tab on the specified CDP port without leaking blank /app tabs.

    When `force_new_tab=True` (used for cold-reset recovery after a stalled Chat turn),
    always opens a clean `/app` tab instead of reusing a potentially dirty tab.
    """
    target_url = gemini_app_url(authuser)
    slot_prefix = f"/u/{int(authuser)}/" if (authuser is not None and int(authuser) >= 0) else "/app"
    if not force_new_tab:
        targets = _http_get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=4.0)
        if not isinstance(targets, list):
            targets = []

        if not new_chat:
            for t in targets:
                if t.get("type") == "page" and "gemini.google.com" in str(t.get("url", "")) and slot_prefix in str(t.get("url", "")):
                    if t.get("webSocketDebuggerUrl"):
                        return t

        # Exact URL match first
        for t in targets:
            u = str(t.get("url", "")).rstrip("/")
            if t.get("type") == "page" and u == target_url.rstrip("/") and t.get("webSocketDebuggerUrl"):
                return t

        # For dedicated managed_profile browsers, Google often redirects /u/1/app -> /u/0/app or /app;
        # reuse any blank Gemini home tab instead of leaking endless blank tabs.
        if browser_mode == "managed_profile":
            for t in targets:
                u = str(t.get("url", ""))
                if t.get("type") == "page" and is_blank_gemini_home(u) and t.get("webSocketDebuggerUrl"):
                    return t

    enc = urllib.parse.quote(target_url, safe=":/?&=%")
    created = _http_put_json(f"http://127.0.0.1:{int(port)}/json/new?{enc}", timeout=5.0)
    if not isinstance(created, dict) or not created.get("webSocketDebuggerUrl"):
        raise RuntimeError(f"无法在 CDP:{port} 创建 Gemini 标签页")
    return created


def open_or_attach_conversation_tab(
    port: int,
    conversation_url: str,
    *,
    wait_ready_sec: float = 4.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Attach to an existing Gemini conversation tab matching conversation_url, or open it and wait briefly for target navigation."""
    target_id = extract_conversation_id(conversation_url)
    targets = _http_get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=4.0)
    if isinstance(targets, list) and target_id:
        for t in targets:
            u = str(t.get("url", ""))
            if t.get("type") == "page" and target_id in u and t.get("webSocketDebuggerUrl"):
                return t
    enc = urllib.parse.quote(conversation_url, safe=":/?&=%")
    created = _http_put_json(f"http://127.0.0.1:{int(port)}/json/new?{enc}", timeout=5.0)
    if not isinstance(created, dict) or not created.get("webSocketDebuggerUrl"):
        raise RuntimeError(f"无法在 CDP:{port} 打开会话页进行拾取: {conversation_url}")
    if target_id and wait_ready_sec > 0:
        deadline = time.time() + float(wait_ready_sec)
        tab_id = str(created.get("id", "") or "")
        while time.time() < deadline:
            cur_u = str(created.get("url", "") or "")
            if target_id in cur_u:
                break
            sleep_fn(0.35)
            try:
                cur_targets = _http_get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=3.0)
                if isinstance(cur_targets, list):
                    for t in cur_targets:
                        if tab_id and str(t.get("id", "")) == tab_id:
                            created = t
                            break
                        if t.get("type") == "page" and target_id in str(t.get("url", "")) and t.get("webSocketDebuggerUrl"):
                            return t
            except Exception:
                break
    return created


def probe_account_readiness(
    account: dict[str, Any],
    *,
    tunnel_online: bool,
    public_url: str,
) -> dict[str, Any]:
    """Deterministically evaluate whether an account is ready for Mode 2A (MCP Duplex) or needs Mode 2B (Bundle)."""
    port = int(account.get("cdp_port", 9222) or 9222)
    authuser = account.get("authuser")
    app_mention = str(account.get("app_mention", "") or "").strip()
    devmode_enabled = bool(account.get("devmode_enabled", False))
    cdp_ok, _ = is_cdp_reachable(port, timeout=1.2)

    mcp_ready = True
    downgrade_reason = ""
    if not tunnel_online or not (public_url or "").strip():
        mcp_ready = False
        downgrade_reason = "tunnel_offline"
    elif not devmode_enabled:
        mcp_ready = False
        downgrade_reason = "devmode_unavailable"
    elif not app_mention:
        mcp_ready = False
        downgrade_reason = "no_app_mention"

    return {
        "account_id": str(account.get("id", "default")),
        "label": str(account.get("label", account.get("id", "default"))),
        "browser_mode": str(account.get("browser_mode", "managed_profile")),
        "cdp_port": port,
        "cdp_reachable": cdp_ok,
        "profile_initialized": is_account_profile_initialized(account),
        "authuser": authuser,
        "devmode_url": gemini_devmode_url(authuser),
        "app_url": gemini_app_url(authuser),
        "app_mention": app_mention,
        "devmode_enabled": devmode_enabled,
        "mcp_ready": mcp_ready,
        "downgrade_reason": downgrade_reason,
    }


def _focus_and_clear_editor(cdp: Any, selectors: dict[str, list[str]]) -> dict[str, Any] | None:
    s_json = json.dumps(selectors["prompt_input"], ensure_ascii=False)
    js = f"""
(() => {{
  const sels = {s_json};
  let el = null;
  for (const q of sels) {{
    const cand = Array.from(document.querySelectorAll(q)).find(n => {{
      const r = n.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    }});
    if (cand) {{ el = cand; break; }}
  }}
  if (!el) return null;
  el.focus();
  if ((el.innerText || "").trim().length > 0) {{
    try {{
      const sel = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(el);
      sel.removeAllRanges();
      sel.addRange(range);
      document.execCommand("delete", false);
    }} catch (_e) {{}}
    if ((el.innerText || "").trim().length > 0) {{
      while (el.firstChild) el.removeChild(el.firstChild);
    }}
    el.dispatchEvent(new InputEvent("input", {{ bubbles: true, inputType: "deleteContentBackward" }}));
  }}
  const r = el.getBoundingClientRect();
  return {{ x: r.left + Math.min(40, r.width / 2), y: r.top + r.height / 2 }};
}})()
"""
    pt = cdp.eval_js(js, await_promise=False, timeout=5.0)
    return pt if isinstance(pt, dict) else None


def _find_mention_option(
    cdp: Any,
    selectors: dict[str, list[str]],
    mention_app: str,
    *,
    prefer_group: str = "connectors",
) -> dict[str, Any] | None:
    """Locate a mention dropdown option while preferring Connectors over Skills.

    Gemini Web's `at-mentions-v2` dropdown lists Skills above Connectors and matches by
    substring, so a Skill whose name contains `wincontrol` would otherwise hijack
    `@WinControl`. Scoring prefers the target section (Connectors) and exact first-line
    title matches.
    """
    s_json = json.dumps(selectors["mention_options"], ensure_ascii=False)
    m_json = json.dumps(mention_app.strip().lstrip("@").lower(), ensure_ascii=False)
    grp_json = json.dumps((prefer_group or "connectors").strip().lower(), ensure_ascii=False)
    js = f"""
(() => {{
  const sels = {s_json};
  const needle = {m_json};
  const preferGroup = {grp_json};

  function classifyGroup(optEl) {{
    // Walk up to find the nearest mention overlay container and inspect section headers above optEl
    const container =
      optEl.closest('.cdk-overlay-pane, [role="listbox"], .at-mentions-v2-menu, .at-mentions-menu') ||
      optEl.parentElement;
    if (!container) return 'unknown';
    const optRect = optEl.getBoundingClientRect();
    let bestY = -1;
    let bestLabel = 'unknown';
    const candidates = container.querySelectorAll('h1,h2,h3,h4,[role="presentation"],[class*="header"],[class*="title"],[class*="section"],[class*="category"],div,span');
    for (const el of candidates) {{
      if (el === optEl || el.contains(optEl) || optEl.contains(el)) continue;
      if (el.children && el.children.length > 0) continue;
      const t = (el.innerText || el.textContent || '').trim().toLowerCase();
      if (!t || t.length > 32) continue;
      let grp = '';
      if (t === 'connectors' || t === 'apps' || t === 'extensions' || t === '连接器' || t === '应用') grp = 'connectors';
      else if (t === 'skills' || t === '技能') grp = 'skills';
      else continue;
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      if (r.top <= optRect.top + 4 && r.top >= bestY) {{
        bestY = r.top;
        bestLabel = grp;
      }}
    }}
    return bestLabel;
  }}

  const seen = new Set();
  const scored = [];
  for (const q of sels) {{
    const opts = Array.from(document.querySelectorAll(q));
    for (const o of opts) {{
      if (seen.has(o)) continue;
      seen.add(o);
      const r = o.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      const rawTxt = (o.innerText || o.textContent || '').trim();
      const txt = rawTxt.toLowerCase();
      if (!txt || !txt.includes(needle)) continue;
      const firstLine = (rawTxt.split(/\\r?\\n/)[0] || '').trim().toLowerCase();
      const exact = firstLine === needle || txt === needle;
      const grp = classifyGroup(o);

      let score = 0;
      if (preferGroup === 'connectors') {{
        if (grp === 'connectors' && exact) score = 100;
        else if (grp === 'connectors') score = 80;
        else if (grp === 'unknown' && exact) score = 60;
        else if (grp === 'unknown') score = 40;
        else if (grp === 'skills') score = -100; // never hijack Connector with a Skill
      }} else {{
        if (grp === preferGroup && exact) score = 100;
        else if (grp === preferGroup) score = 80;
        else if (exact) score = 60;
        else score = 40;
      }}
      if (score > 0) {{
        scored.push({{
          score,
          x: r.left + r.width / 2,
          y: r.top + r.height / 2,
          text: firstLine.slice(0, 80) || txt.slice(0, 80),
          group: grp,
          exact,
        }});
      }}
    }}
  }}
  if (!scored.length) return null;
  scored.sort((a, b) => b.score - a.score);
  return scored[0];
}})()
"""
    pt = cdp.eval_js(js, await_promise=False, timeout=4.0)
    return pt if isinstance(pt, dict) else None


def _find_send_button_point(cdp: Any, selectors: dict[str, list[str]]) -> dict[str, Any] | None:
    s_json = json.dumps(selectors["send_button"], ensure_ascii=False)
    js = f"""
(() => {{
  const sels = {s_json};
  for (const q of sels) {{
    const btns = Array.from(document.querySelectorAll(q));
    for (const b of btns) {{
      const r = b.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      const cs = getComputedStyle(b);
      if (cs.display === "none" || cs.visibility === "hidden") continue;
      const aria = (b.getAttribute("aria-label") || "").toLowerCase();
      const cls = (b.className || "").toString().toLowerCase();
      if (aria.includes("stop") || aria.includes("停止") || cls.includes("stop")) continue;
      const disabled = Boolean(b.disabled || b.getAttribute("aria-disabled") === "true");
      return {{ x: r.left + r.width / 2, y: r.top + r.height / 2, disabled }};
    }}
  }}
  return null;
}})()
"""
    pt = cdp.eval_js(js, await_promise=False, timeout=4.0)
    return pt if isinstance(pt, dict) else None


def _insert_mention_and_prompt(
    cdp: Any,
    *,
    selectors: dict[str, list[str]],
    mention_app: str,
    prompt: str,
    use_human_typing: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, bool, str]:
    """Two-stage insertion: select @App mention chip first, then insert prompt body.

    Returns: (ok, mention_chip_confirmed, error_msg)
    """
    input_pt = _focus_and_clear_editor(cdp, selectors)
    if not input_pt:
        return False, False, "无法定位 Gemini 输入框"

    cdp.mouse_click(float(input_pt["x"]), float(input_pt["y"]))
    sleep_fn(0.15)

    mention_clean = (mention_app or "").strip().lstrip("@")
    chip_confirmed = False
    if mention_clean:
        # Attempt 1: single insert '@WinControl' (fast path in Chat)
        cdp.insert_text(f"@{mention_clean}")
        opt_deadline = time.time() + 1.4
        while time.time() < opt_deadline:
            opt_pt = _find_mention_option(cdp, selectors, mention_clean)
            if opt_pt:
                cdp.mouse_click(float(opt_pt["x"]), float(opt_pt["y"]))
                sleep_fn(0.35)
                chip_confirmed = True
                break
            sleep_fn(0.25)

        # Attempt 2: two-beat '@' + pause + 'WinControl' (reliably triggers Connectors popup in Task & Chat)
        if not chip_confirmed:
            pt2 = _focus_and_clear_editor(cdp, selectors)
            if pt2:
                cdp.mouse_click(float(pt2["x"]), float(pt2["y"]))
                sleep_fn(0.15)
            cdp.insert_text("@")
            sleep_fn(0.35)
            cdp.insert_text(mention_clean)
            opt_deadline2 = time.time() + 2.4
            while time.time() < opt_deadline2:
                opt_pt = _find_mention_option(cdp, selectors, mention_clean)
                if opt_pt:
                    cdp.mouse_click(float(opt_pt["x"]), float(opt_pt["y"]))
                    sleep_fn(0.35)
                    chip_confirmed = True
                    break
                sleep_fn(0.25)

        if not chip_confirmed:
            # Ensure editor stays focused and separate mention text from body
            cdp.insert_text(" ")
            sleep_fn(0.15)
        else:
            # Verify chip/text exists and append leading space before body
            cdp.insert_text(" ")
            sleep_fn(0.1)

    body = prompt.lstrip()
    if mention_clean and body.lower().startswith(f"@{mention_clean.lower()}"):
        body = body[len(mention_clean) + 1:].lstrip()
    if body:
        if use_human_typing and hasattr(cdp, "human_type_text"):
            cdp.human_type_text(body, sleep_fn=sleep_fn)
        else:
            cdp.insert_text(body)
        # Verify text actually landed in editor (prevents silent IME/char drop -> false-positive empty submit)
        try:
            landed = int(
                cdp.eval_js(
                    "(() => { const el = document.querySelector(\"div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true'], div[role='textbox'][contenteditable='true']\"); return el ? ((el.innerText || el.textContent || '').replace(/\\u200b/g, '').trim().length) : -1; })()",
                    await_promise=False,
                    timeout=3.0,
                )
                or 0
            )
            if landed == 0:
                cdp.insert_text(body)
                sleep_fn(0.25)
        except Exception:
            pass
    sleep_fn(random.uniform(0.36, 0.68) if use_human_typing else 0.35)
    # If send button stayed disabled after CDP insertText, dispatch a data-less input event (never touch innerHTML)
    try:
        pt_chk = _find_send_button_point(cdp, selectors)
        if pt_chk and pt_chk.get("disabled"):
            cdp.eval_js(
                "(() => { const el = document.querySelector(\"div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true'], div[role='textbox'][contenteditable='true']\"); if (el && (el.innerText || '').trim().length > 0) { el.dispatchEvent(new Event('input', { bubbles: true })); } })()",
                await_promise=False,
                timeout=3.0,
            )
            sleep_fn(0.2)
    except Exception:
        pass
    return True, chip_confirmed, ""


def _submit_with_verification(
    cdp: Any,
    *,
    selectors: dict[str, list[str]],
    probe_js: str,
    baseline_responses: int,
    baseline_users: int,
    had_conv_id: bool,
    sleep_fn: Callable[[float], None] = time.sleep,
    send_ready_timeout: float = 20.0,
) -> tuple[bool, dict[str, Any]]:
    """Wait for Send button readiness and run up to 3 Click/Enter attempts with 4-way submission verification."""
    # 1. Wait for send button to become enabled (e.g., while attachments finish uploading)
    ready_deadline = time.time() + max(1.0, float(send_ready_timeout))
    while time.time() < ready_deadline:
        pt = _find_send_button_point(cdp, selectors)
        if pt and not pt.get("disabled"):
            break
        sleep_fn(0.3)

    def _is_submitted() -> tuple[bool, dict[str, Any]]:
        st = cdp.eval_js(probe_js, await_promise=False, timeout=6.0) or {}
        if int(st.get("editorTextLen", 1) or 0) == 0:
            return True, st
        if st.get("isGenerating") or st.get("activeApprovalCard"):
            return True, st
        if int(st.get("responseCount", 0) or 0) > baseline_responses:
            return True, st
        if int(st.get("userCount", 0) or 0) > baseline_users:
            return True, st
        if not had_conv_id and bool(st.get("conversationId") or extract_conversation_id(str(st.get("url", "")))):
            return True, st
        return False, st

    last_st: dict[str, Any] = {}
    for _ in range(3):
        pt = _find_send_button_point(cdp, selectors)
        if pt and not pt.get("disabled"):
            cdp.mouse_click(float(pt["x"]), float(pt["y"]))
            sleep_fn(0.95)
            ok_sub, last_st = _is_submitted()
            if ok_sub:
                return True, last_st

        # Fallback: focus editor and press Enter (only if no @Mention overlay is open)
        overlay_open = bool(
            cdp.eval_js(
                "(() => Boolean(document.querySelector(\".cdk-overlay-pane [role='option'], .cdk-overlay-pane mat-option, [role='listbox'] [role='option']\")))()",
                await_promise=False,
                timeout=3.0,
            )
        )
        if not overlay_open:
            cdp.eval_js(
                "(() => { const el = document.querySelector(\"div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true']\"); if (el) el.focus(); })()",
                await_promise=False,
                timeout=3.0,
            )
            cdp.press_key("Enter", "Enter", 13)
            sleep_fn(0.95)
            ok_sub, last_st = _is_submitted()
            if ok_sub:
                return True, last_st

    # Last-chance atomic DOM click fallback: only if stop_button is hidden, send_button enabled, and editor non-empty
    send_sels_json = json.dumps(selectors["send_button"], ensure_ascii=False)
    stop_sels_json = json.dumps(selectors["stop_button"], ensure_ascii=False)
    clicked = bool(
        cdp.eval_js(
            f"""(() => {{
  const stopSels = {stop_sels_json};
  for (const sq of stopSels) {{
    for (const sb of Array.from(document.querySelectorAll(sq))) {{
      const sr = sb.getBoundingClientRect();
      const scs = getComputedStyle(sb);
      if (sr.width > 0 && sr.height > 0 && scs.display !== 'none' && scs.visibility !== 'hidden') return false;
    }}
  }}
  const ed = document.querySelector("div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true'], div[role='textbox'][contenteditable='true']");
  if (!ed || (ed.innerText || '').trim().length === 0) return false;
  const sendSels = {send_sels_json};
  for (const q of sendSels) {{
    for (const b of Array.from(document.querySelectorAll(q))) {{
      const r = b.getBoundingClientRect();
      const cs = getComputedStyle(b);
      if (r.width <= 0 || r.height <= 0 || cs.display === 'none' || cs.visibility === 'hidden') continue;
      const aria = (b.getAttribute('aria-label') || '').toLowerCase();
      const cls = (b.className || '').toString().toLowerCase();
      if (aria.includes('stop') || aria.includes('停止') || cls.includes('stop')) continue;
      if (b.disabled || b.getAttribute('aria-disabled') === 'true') continue;
      b.click();
      return true;
    }}
  }}
  return false;
}})()""",
            await_promise=False,
            timeout=4.0,
        )
    )
    if clicked:
        sleep_fn(0.95)
        ok_sub, last_st = _is_submitted()
        if ok_sub:
            return True, last_st

    return False, last_st


# ---------------------------------------------------------------------------
# v0.4.0 Image Generation Mode: Tool Activation, Upload Fix, Three-Track
# Extraction, Shadow-Tab Harvesting & Soft-Refusal Detection
# ---------------------------------------------------------------------------
_SOFT_REFUSAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:i\s+can'?t\s+(?:generate|create|draw|make)\s+(?:that|this|an?\s+image|images|pictures))\b", re.IGNORECASE),
    re.compile(r"\b(?:unable\s+to\s+(?:generate|create)\s+(?:that|this|an?\s+image|images))\b", re.IGNORECASE),
    re.compile(r"\b(?:something\s+went\s+wrong|couldn'?t\s+generate\s+(?:an?\s+image|that))\b", re.IGNORECASE),
    re.compile(r"(?:无法生成(?:该|此|这张)?图片|不能生成(?:该|此)?图片|暂时无法为你生成图片|出了点问题|生成图片失败)"),
)

_MENU_EXCLUDED_RE = re.compile(
    r"\b(?:personalize|settings|create\s+video|search\s+google|upload\s+files|add\s+from\s+drive|import\s+code|more\s+uploads|switch\s+model|copy|delete)\b|个性化|设置|生成视频|创建视频|上传文件|从云端硬盘",
    re.IGNORECASE,
)
_IMAGE_TOOL_WHITELIST_RE = re.compile(
    r"^(?:create\s+images?|generate\s+images?|imagen|nano\s+banana|生成图片|创建图片|图片生成)$|\bcreate\s+images?\b|生成图片|创建图片",
    re.IGNORECASE,
)
_MORE_TOOLS_RE = re.compile(r"\bmore\s+tools\b|更多工具", re.IGNORECASE)
_UPLOAD_FILES_RE = re.compile(r"\bupload\s+files?\b|上传文件", re.IGNORECASE)


def is_soft_refusal_reply(text: str) -> bool:
    """Detect common Gemini Web soft-refusal or transient generation failure texts."""
    s = (text or "").strip()
    if not s or len(s) > 1200:
        return False
    return any(p.search(s) for p in _SOFT_REFUSAL_PATTERNS)


def _parse_aspect_ratio(aspect: str) -> float | None:
    s = (aspect or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[:/xX]\s*(\d+(?:\.\d+)?)$", s)
    if not m:
        return None
    w, h = float(m.group(1)), float(m.group(2))
    if w <= 0 or h <= 0:
        return None
    return w / h


def _allocate_unique_image_path(out_dir: Path, stem: str, ext: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    clean_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (stem or "image").strip()).strip(". ") or "image"
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    clean_ext = clean_ext.lower()
    if clean_ext not in (".png", ".jpg", ".jpeg", ".webp"):
        clean_ext = ".png"
    cand = out_dir / f"{clean_stem}{clean_ext}"
    if not cand.exists():
        return cand
    for idx in range(2, 1000):
        cand = out_dir / f"{clean_stem}_{idx:02d}{clean_ext}"
        if not cand.exists():
            return cand
    return out_dir / f"{clean_stem}_{int(time.time())}{clean_ext}"


def _validate_and_save_image_bytes(
    raw_bytes: bytes,
    *,
    output_dir: Path,
    filename_stem: str,
    cwd: Path | None = None,
    expected_aspect: str = "",
    source: str = "unknown",
) -> dict[str, Any] | None:
    """Validate image magic/dimensions via Pillow and atomically persist to output_dir."""
    if not raw_bytes or len(raw_bytes) < 512:
        return None
    try:
        from PIL import Image  # type: ignore[import-untyped]
        with Image.open(io.BytesIO(raw_bytes)) as im:
            im.load()
            width, height = im.size
            fmt = (im.format or "PNG").upper()
    except Exception:
        return None

    if width < 64 or height < 64:
        return None

    ext_map = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}
    mime_map = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
    ext = ext_map.get(fmt, ".png")
    mime = mime_map.get(fmt, "image/png")

    dest = _allocate_unique_image_path(output_dir, filename_stem, ext)
    fs_atomic.atomic_write_bytes(dest, raw_bytes, retries=3)

    exp_ratio = _parse_aspect_ratio(expected_aspect)
    aspect_match: bool | None = None
    if exp_ratio is not None and height > 0:
        actual_ratio = width / height
        aspect_match = abs(actual_ratio - exp_ratio) / exp_ratio <= 0.14

    rel_path = ""
    if cwd is not None:
        try:
            rel_path = str(dest.resolve().relative_to(cwd.resolve())).replace("\\", "/")
        except Exception:
            rel_path = ""

    meta: dict[str, Any] = {
        "path": str(dest.resolve()),
        "rel_path": rel_path,
        "file_uri": dest.resolve().as_uri(),
        "width": int(width),
        "height": int(height),
        "bytes": int(len(raw_bytes)),
        "mime": mime,
        "source": source,
    }
    if aspect_match is not None:
        meta["aspect_match"] = aspect_match
    return meta


def _find_visible_element_point(cdp: Any, selectors_list: list[str]) -> dict[str, float] | None:
    q_json = json.dumps(selectors_list, ensure_ascii=False)
    return cdp.eval_js(
        f"""(() => {{
          const list = {q_json};
          for (const q of list) {{
            for (const el of document.querySelectorAll(q)) {{
              const r = el.getBoundingClientRect();
              if (r.width <= 4 || r.height <= 4) continue;
              const cs = getComputedStyle(el);
              if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") continue;
              return {{x: r.left + r.width / 2, y: r.top + r.height / 2, boxX: r.left, boxY: r.top, width: r.width, height: r.height}};
            }}
          }}
          return null;
        }})()""",
        await_promise=False,
        timeout=5.0,
    )


def _list_overlay_menu_items(cdp: Any, selectors: dict[str, list[str]]) -> list[dict[str, Any]]:
    item_sels = selectors.get("tools_menu_items") or DEFAULT_SELECTORS["tools_menu_items"]
    q_json = json.dumps(item_sels, ensure_ascii=False)
    items = cdp.eval_js(
        f"""(() => {{
          const list = {q_json};
          const out = [];
          const seen = new Set();
          for (const q of list) {{
            for (const el of document.querySelectorAll(q)) {{
              if (seen.has(el)) continue;
              const r = el.getBoundingClientRect();
              if (r.width <= 4 || r.height <= 4) continue;
              const cs = getComputedStyle(el);
              if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") continue;
              seen.add(el);
              out.push({{
                text: ((el.innerText || el.textContent || "").trim().replace(/\\s+/g, " ")).slice(0, 120),
                aria: (el.getAttribute("aria-label") || "").slice(0, 120),
                role: el.getAttribute("role") || "",
                checked: el.getAttribute("aria-checked") === "true" || el.getAttribute("aria-pressed") === "true",
                disabled: Boolean(el.disabled || el.getAttribute("aria-disabled") === "true"),
                x: r.left + r.width / 2,
                y: r.top + r.height / 2,
                boxX: r.left,
                boxY: r.top,
                width: r.width,
                height: r.height
              }});
            }}
          }}
          return out;
        }})()""",
        await_promise=False,
        timeout=5.0,
    )
    return list(items or [])


def _activate_image_tool_on_page(
    cdp: Any,
    selectors: dict[str, list[str]],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Activate Gemini Web's native 'Create image' tool via Upload & tools menu with strict whitelist (never clicks Personalize)."""
    # 1. Check if an active Create image chip is already visible in input area
    already = bool(
        cdp.eval_js(
            """(() => {
              const scope = document.querySelector("input-area-v2, rich-textarea, form, main") || document.body;
              if (!scope) return false;
              for (const el of scope.querySelectorAll("button, [role='button'], mat-chip, [class*='chip']")) {
                const r = el.getBoundingClientRect();
                if (r.width <= 4 || r.height <= 4) continue;
                const txt = ((el.innerText || el.getAttribute("aria-label") || "").trim());
                if (/^(?:create\\s+images?|imagen|生成图片|创建图片)(?:\\s*[×x])?$/i.test(txt)) {
                  const pressed = el.getAttribute("aria-pressed") === "true" || el.getAttribute("aria-checked") === "true";
                  const removable = /remove|deselect|关闭|移除/i.test(el.getAttribute("aria-label") || "") || Boolean(el.querySelector("mat-icon, [aria-label*='remove' i]"));
                  if (pressed || removable) return true;
                }
              }
              return false;
            })()""",
            await_promise=False,
            timeout=5.0,
        )
    )
    if already:
        return True, "already_active"

    tools_sels = selectors.get("tools_menu_button") or DEFAULT_SELECTORS["tools_menu_button"]
    btn_pt = _find_visible_element_point(cdp, tools_sels)
    if not btn_pt:
        return False, "tools_button_not_found"

    def _click_pt(pt: dict[str, Any]) -> None:
        if hasattr(cdp, "human_move_and_click"):
            cdp.human_move_and_click(
                float(pt["x"]),
                float(pt["y"]),
                box={"x": pt.get("boxX", pt["x"]), "y": pt.get("boxY", pt["y"]), "width": pt.get("width", 0), "height": pt.get("height", 0)},
                sleep_fn=sleep_fn,
            )
        else:
            cdp.mouse_click(float(pt["x"]), float(pt["y"]))

    _click_pt(btn_pt)
    sleep_fn(0.45)

    for attempt in range(2):
        items = _list_overlay_menu_items(cdp, selectors)
        # Whitelist match Create image & strictly exclude Personalize/Settings/Create video/etc.
        for it in items:
            if it.get("disabled"):
                continue
            combined = f"{it.get('text', '')} {it.get('aria', '')}".strip()
            if not combined or _MENU_EXCLUDED_RE.search(combined):
                continue
            if _IMAGE_TOOL_WHITELIST_RE.search(combined):
                if it.get("checked"):
                    try:
                        cdp.press_key("Escape", "Escape", 27)
                    except Exception:
                        pass
                    return True, "already_checked"
                _click_pt(it)
                sleep_fn(0.45)
                return True, f"activated:{it.get('text') or it.get('aria')}"

        if attempt == 0:
            more_item = next(
                (it for it in items if not it.get("disabled") and _MORE_TOOLS_RE.search(f"{it.get('text', '')} {it.get('aria', '')}")),
                None,
            )
            if more_item:
                _click_pt(more_item)
                sleep_fn(0.45)
                continue
        break

    try:
        cdp.press_key("Escape", "Escape", 27)
    except Exception:
        pass
    return False, "create_image_item_not_found"


def _attach_files_to_page(
    cdp: Any,
    selectors: dict[str, list[str]],
    attach_files: list[Path],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Attach local files/reference images via direct input[type=file] or two-step Upload & tools -> Upload files,
    then verify preview readiness strictly inside the input area (never fooled by user avatar <img>)."""
    if not attach_files:
        return True
    file_paths = [str(p.resolve()) for p in attach_files]
    expected_img_count = sum(1 for p in attach_files if p.suffix.lower() in IMAGE_EXTS)
    attached = False

    try:
        doc = cdp.send("DOM.getDocument", {"depth": -1}, timeout=8.0)
        root_id = doc.get("root", {}).get("nodeId", 0)
        q = cdp.send("DOM.querySelector", {"nodeId": root_id, "selector": "input[type='file']"}, timeout=5.0)
        node_id = q.get("nodeId", 0)
    except Exception:
        node_id = 0

    if node_id:
        cdp.send("DOM.setFileInputFiles", {"nodeId": node_id, "files": file_paths}, timeout=10.0)
        attached = True
    else:
        cdp.send("Page.setInterceptFileChooserDialog", {"enabled": True}, timeout=5.0)
        try:
            tools_sels = selectors.get("tools_menu_button") or DEFAULT_SELECTORS["tools_menu_button"]
            upload_pt = _find_visible_element_point(cdp, tools_sels)
            if upload_pt:
                cdp.mouse_click(float(upload_pt["x"]), float(upload_pt["y"]))
                sleep_fn(0.45)
                # Check if FileChooser opened immediately (older single-step button)
                ev = cdp.pop_event("Page.fileChooserOpened")
                if not ev:
                    # Two-step menu: click "Upload files" item
                    items = _list_overlay_menu_items(cdp, selectors)
                    up_item = next(
                        (
                            it for it in items
                            if not it.get("disabled")
                            and _UPLOAD_FILES_RE.search(f"{it.get('text', '')} {it.get('aria', '')}")
                        ),
                        None,
                    )
                    if up_item:
                        cdp.mouse_click(float(up_item["x"]), float(up_item["y"]))
                        ev_deadline = time.time() + 5.0
                        while time.time() < ev_deadline:
                            ev = cdp.pop_event("Page.fileChooserOpened")
                            if ev:
                                break
                            sleep_fn(0.2)
                if ev:
                    backend_id = ev.get("params", {}).get("backendNodeId")
                    if backend_id:
                        cdp.send("DOM.setFileInputFiles", {"backendNodeId": backend_id, "files": file_paths}, timeout=10.0)
                        attached = True
        finally:
            try:
                cdp.send("Page.setInterceptFileChooserDialog", {"enabled": False}, timeout=5.0)
            except Exception:
                pass

    # Scoped attachment preview wait (strictly inside input area; ignores user avatar imgs)
    att_deadline = time.time() + 25.0
    while time.time() < att_deadline:
        ok_att = cdp.eval_js(
            f"""(() => {{
              const inputScope = document.querySelector("input-area-v2, .input-area-container, form") || document.body;
              const loading = inputScope.querySelector(".upload-spinner, mat-progress-bar, [aria-busy='true']");
              if (loading) return false;
              const expImgs = {expected_img_count};
              if (expImgs > 0) {{
                const previewImgs = Array.from(inputScope.querySelectorAll(
                  "uploader-file-preview img, .file-preview img, [data-test-id*='attachment'] img, [class*='preview'] img, img[src^='data:image'], img[src^='blob:']"
                )).filter(i => !i.closest("nav, bard-sidenav, .avatar, [class*='avatar'], [class*='profile']") && i.complete && i.naturalWidth > 0);
                return previewImgs.length >= expImgs;
              }}
              const chips = inputScope.querySelectorAll("uploader-file-preview, .file-preview, [data-test-id*='attachment'], [aria-label*='Remove' i]");
              return chips.length > 0 || true;
            }})()""",
            await_promise=False,
            timeout=5.0,
        )
        if ok_att:
            break
        sleep_fn(0.4)
    return attached


def _collect_network_image_requests(cdp: Any, tracked: list[dict[str, str]]) -> None:
    """Drain Network.responseReceived events and record generated-image requestIds for Track-3 fallback."""
    if not hasattr(cdp, "drain_events"):
        return
    for ev in cdp.drain_events("Network.responseReceived"):
        params = ev.get("params") or {}
        resp = params.get("response") or {}
        url = str(resp.get("url") or "")
        mime = str(resp.get("mimeType") or "").lower()
        rid = str(params.get("requestId") or "")
        if not rid or not url:
            continue
        if mime.startswith("image/") or "googleusercontent.com" in url or url.startswith("blob:"):
            tracked.append({"requestId": rid, "url": url, "mime": mime})
    if len(tracked) > 120:
        del tracked[:-120]


def _extract_generated_images_three_track(
    cdp: Any,
    *,
    selectors: dict[str, list[str]],
    generated_images: list[dict[str, Any]],
    output_dir: Path,
    filename_stem: str,
    cwd: Path | None = None,
    expected_aspect: str = "",
    prefer_full_size: bool = True,
    network_requests: list[dict[str, str]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Compliant pure-CDP three-track image extraction:
    Track 1: Browser.setDownloadBehavior + hover & click 'Download full size' (lossless original)
    Track 2: In-page fetch(url, {credentials:'include'}) -> Base64 (blob:/data:/CORS-allowed)
    Track 3: CDP Network.getResponseBody(requestId) (CORS-immune, zero Cookie decryption)
    """
    saved: list[dict[str, Any]] = []
    if not generated_images:
        return saved

    net_reqs = list(network_requests or [])
    _collect_network_image_requests(cdp, net_reqs)
    dl_sels = selectors.get("image_download_button") or DEFAULT_SELECTORS["image_download_button"]
    dl_sels_json = json.dumps(dl_sels, ensure_ascii=False)

    for idx, img_info in enumerate(generated_images):
        src = str(img_info.get("src") or "").strip()
        if not src:
            continue
        stem = filename_stem if len(generated_images) == 1 else f"{filename_stem}_{idx + 1:02d}"
        raw_bytes: bytes | None = None
        track_used = ""

        # Track 1: Browser.setDownloadBehavior + Download full size button
        if prefer_full_size:
            tmp_dl_dir = Path(tempfile.mkdtemp(prefix="wc_imgdl_"))
            try:
                cdp.send(
                    "Browser.setDownloadBehavior",
                    {"behavior": "allowAndName", "downloadPath": str(tmp_dl_dir), "eventsEnabled": True},
                    timeout=5.0,
                )
                # Scroll target image into view, hover to reveal overlay controls, then locate full-size download button
                src_json = json.dumps(src)
                hover_pt = cdp.eval_js(
                    f"""(() => {{
                      const targetSrc = {src_json};
                      const imgs = Array.from(document.querySelectorAll("model-response img, [data-test-id='model-response'] img, generated-image img, single-image img, immersive-panel img"));
                      const img = imgs.find(i => (i.currentSrc || i.src || "") === targetSrc) || imgs[imgs.length - 1];
                      if (!img) return null;
                      img.scrollIntoView({{block: "center", inline: "center"}});
                      const r = img.getBoundingClientRect();
                      return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};
                    }})()""",
                    await_promise=False,
                    timeout=5.0,
                )
                if isinstance(hover_pt, dict) and "x" in hover_pt:
                    cdp.mouse_move(float(hover_pt["x"]), float(hover_pt["y"]), steps=4, sleep_fn=sleep_fn)
                    sleep_fn(0.35)

                dl_pt = cdp.eval_js(
                    f"""(() => {{
                      const targetSrc = {src_json};
                      const dlSels = {dl_sels_json};
                      const imgs = Array.from(document.querySelectorAll("model-response img, [data-test-id='model-response'] img, generated-image img, single-image img, immersive-panel img"));
                      const img = imgs.find(i => (i.currentSrc || i.src || "") === targetSrc) || imgs[imgs.length - 1];
                      const scope = (img && (img.closest("generated-image, single-image, model-response, [data-test-id='model-response'], immersive-panel"))) || document;
                      for (const q of dlSels) {{
                        for (const b of scope.querySelectorAll(q)) {{
                          if (b.closest("code-block, pre")) continue;
                          const lbl = ((b.getAttribute("aria-label") || b.innerText || "").toLowerCase());
                          if (lbl.includes("download code") || lbl.includes("下载代码")) continue;
                          const r = b.getBoundingClientRect();
                          if (r.width <= 4 || r.height <= 4) continue;
                          const cs = getComputedStyle(b);
                          if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") continue;
                          return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};
                        }}
                      }}
                      return null;
                    }})()""",
                    await_promise=False,
                    timeout=5.0,
                )
                if isinstance(dl_pt, dict) and "x" in dl_pt:
                    cdp.mouse_click(float(dl_pt["x"]), float(dl_pt["y"]))
                    dl_deadline = time.time() + 20.0
                    while time.time() < dl_deadline:
                        # Check Browser.downloadProgress or completed file in tmp_dl_dir
                        if hasattr(cdp, "drain_events"):
                            for ev in cdp.drain_events("Browser.downloadProgress"):
                                st_ev = str((ev.get("params") or {}).get("state") or "")
                                if st_ev == "completed":
                                    break
                        files = [
                            f for f in tmp_dl_dir.iterdir()
                            if f.is_file() and not f.name.endswith(".crdownload") and not f.name.endswith(".tmp") and f.stat().st_size > 512
                        ]
                        if files:
                            raw_bytes = files[0].read_bytes()
                            track_used = "download_full_size"
                            break
                        sleep_fn(0.3)
            except Exception:
                raw_bytes = None
            finally:
                try:
                    cdp.send("Browser.setDownloadBehavior", {"behavior": "default"}, timeout=3.0)
                except Exception:
                    pass
                shutil.rmtree(tmp_dl_dir, ignore_errors=True)

        # Track 2: In-page offscreen <canvas> lossless readback at full naturalWidth x naturalHeight
        # (Immune to Gemini Web calling URL.revokeObjectURL() right after <img> finishes decoding!)
        if not raw_bytes:
            try:
                src_json = json.dumps(src)
                b64_canvas = cdp.eval_js(
                    f"""(() => {{
                      try {{
                        const targetSrc = {src_json};
                        const imgs = Array.from(document.querySelectorAll("model-response img, [data-test-id='model-response'] img, generated-image img, single-image img, immersive-panel img"));
                        const img = imgs.find(i => (i.currentSrc || i.src || "") === targetSrc) || imgs[imgs.length - 1];
                        if (!img || !img.complete || img.naturalWidth < 64 || img.naturalHeight < 64) return null;
                        const cv = document.createElement("canvas");
                        cv.width = img.naturalWidth;
                        cv.height = img.naturalHeight;
                        const ctx = cv.getContext("2d");
                        if (!ctx) return null;
                        ctx.drawImage(img, 0, 0);
                        const dataUrl = cv.toDataURL("image/png");
                        const idx = dataUrl.indexOf(",");
                        return idx > 0 ? dataUrl.slice(idx + 1) : null;
                      }} catch (e) {{
                        return null;
                      }}
                    }})()""",
                    await_promise=False,
                    timeout=15.0,
                )
                if isinstance(b64_canvas, str) and len(b64_canvas) > 100:
                    raw_bytes = base64.b64decode(b64_canvas)
                    track_used = "canvas_lossless"
            except Exception:
                raw_bytes = None

        # Track 3: In-page fetch(src, {credentials: 'include'}) -> Base64
        if not raw_bytes:
            try:
                if src.startswith("data:image/"):
                    _, b64_part = src.split(",", 1)
                    raw_bytes = base64.b64decode(b64_part)
                    track_used = "data_uri"
                else:
                    src_json = json.dumps(src)
                    b64_res = cdp.eval_js(
                        f"""(async () => {{
                          try {{
                            const resp = await fetch({src_json}, {{ credentials: "include" }});
                            if (!resp.ok) return null;
                            const blob = await resp.blob();
                            const buf = await blob.arrayBuffer();
                            const bytes = new Uint8Array(buf);
                            let bin = "";
                            const chunk = 0x8000;
                            for (let i = 0; i < bytes.length; i += chunk) {{
                              bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
                            }}
                            return btoa(bin);
                          }} catch (e) {{
                            return null;
                          }}
                        }})()""",
                        await_promise=True,
                        timeout=15.0,
                    )
                    if isinstance(b64_res, str) and len(b64_res) > 100:
                        raw_bytes = base64.b64decode(b64_res)
                        track_used = "page_fetch"
            except Exception:
                raw_bytes = None

        # Track 3: CDP Network.getResponseBody (CORS-immune, compliant, zero Cookie decryption)
        if not raw_bytes:
            _collect_network_image_requests(cdp, net_reqs)
            matched_rid = ""
            # Exact URL match first, then prefix/host match from latest to oldest
            for rec in reversed(net_reqs):
                if rec.get("url") == src:
                    matched_rid = rec["requestId"]
                    break
            if not matched_rid:
                src_base = src.split("=", 1)[0]
                for rec in reversed(net_reqs):
                    if src_base and rec.get("url", "").startswith(src_base):
                        matched_rid = rec["requestId"]
                        break
            if matched_rid:
                try:
                    body_res = cdp.send("Network.getResponseBody", {"requestId": matched_rid}, timeout=12.0)
                    body_str = str(body_res.get("body") or "")
                    if body_str:
                        raw_bytes = base64.b64decode(body_str) if body_res.get("base64Encoded") else body_str.encode("latin-1", errors="ignore")
                        track_used = "cdp_network_body"
                except Exception:
                    raw_bytes = None

        if raw_bytes:
            meta = _validate_and_save_image_bytes(
                raw_bytes,
                output_dir=output_dir,
                filename_stem=stem,
                cwd=cwd,
                expected_aspect=expected_aspect,
                source=track_used or "unknown",
            )
            if meta:
                saved.append(meta)

    return saved


def _probe_shadow_tab_for_images(
    *,
    cdp_port: int,
    conversation_url: str,
    selectors: dict[str, list[str]],
    output_dir: Path,
    filename_stem: str,
    cwd: Path | None = None,
    expected_aspect: str = "",
    prefer_full_size: bool = True,
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """When main SPA tab stalls during image generation, open a lightweight Shadow Tab to harvest completed images."""
    if not conversation_url or not extract_conversation_id(conversation_url):
        return None
    if cdp_port <= 0 and cdp_factory is None:
        return None

    target_id = ""
    ws_url = ""
    if cdp_factory is not None:
        ws_url = conversation_url
    else:
        try:
            q_url = urllib.parse.quote(conversation_url, safe=":/?&=%")
            req = urllib.request.Request(f"http://127.0.0.1:{cdp_port}/json/new?{q_url}", method="PUT")
            try:
                with _NO_PROXY_OPENER.open(req, timeout=8) as resp:
                    tab = json.loads(resp.read().decode("utf-8"))
            except Exception:
                with _NO_PROXY_OPENER.open(f"http://127.0.0.1:{cdp_port}/json/new?{q_url}", timeout=8) as resp:
                    tab = json.loads(resp.read().decode("utf-8"))
            target_id = str(tab.get("id") or "")
            ws_url = str(tab.get("webSocketDebuggerUrl") or "")
        except Exception:
            return None

    if not ws_url:
        return None

    probe_js = _build_probe_js(selectors)
    shadow_cdp = cdp_factory(ws_url) if cdp_factory is not None else CdpClient(ws_url, timeout=10.0)
    net_reqs: list[dict[str, str]] = []
    try:
        shadow_cdp.send("Page.enable", timeout=5.0)
        shadow_cdp.send("Runtime.enable", timeout=5.0)
        try:
            shadow_cdp.send("Network.enable", timeout=5.0)
        except Exception as exc:
            import sys as _sys
            _sys.stderr.write(f"[cdp_driver] WARN(shadow_network_enable): {exc}\n")
        deadline = time.time() + 18.0
        while time.time() < deadline:
            st = shadow_cdp.eval_js(probe_js, await_promise=False, timeout=6.0) or {}
            _collect_network_image_requests(shadow_cdp, net_reqs)
            imgs = list(st.get("generatedImages") or [])
            if imgs and not st.get("isGenerating"):
                saved = _extract_generated_images_three_track(
                    shadow_cdp,
                    selectors=selectors,
                    generated_images=imgs,
                    output_dir=output_dir,
                    filename_stem=filename_stem,
                    cwd=cwd,
                    expected_aspect=expected_aspect,
                    prefer_full_size=prefer_full_size,
                    network_requests=net_reqs,
                    sleep_fn=sleep_fn,
                )
                if saved:
                    return {
                        "images": saved,
                        "reply": sanitize_gemini_dom_text(str(st.get("lastReply") or "")),
                        "conversation_url": str(st.get("url") or conversation_url),
                        "via_shadow_tab": True,
                    }
            sleep_fn(1.0)
        return None
    except Exception:
        return None
    finally:
        try:
            shadow_cdp.close()
        except Exception:
            pass
        if target_id and cdp_port > 0:
            try:
                _NO_PROXY_OPENER.open(f"http://127.0.0.1:{cdp_port}/json/close/{target_id}", timeout=4).close()
            except Exception:
                pass


def _make_turn_result(
    *,
    status: str,
    exit_code: int,
    reply: str,
    mode_meta: dict[str, str],
    conversation_url: str = "",
    error: str = "",
    error_code: str = "",
    raw_reply: str | None = None,
    diag_path: str = "",
    **extra: Any,
) -> dict[str, Any]:
    res: dict[str, Any] = {
        "status": status,
        "exit_code": exit_code,
        "reply": reply,
        "resolved_model": mode_meta.get("resolved_model", ""),
        "resolved_ui_mode": mode_meta.get("resolved_ui_mode", ""),
        "resolved_thinking_level": mode_meta.get("resolved_thinking_level", ""),
        "ui_mode_fallback_reason": mode_meta.get("ui_mode_fallback_reason", ""),
    }
    if error:
        res["error"] = error
    if error_code:
        res["error_code"] = error_code
    if raw_reply is not None:
        res["raw_reply"] = raw_reply
    if conversation_url:
        res["conversation_url"] = conversation_url
    if diag_path:
        res["diag_path"] = diag_path
    res.update(extra)
    return res


def _wait_for_editor_ready(
    cdp: Any,
    probe_js: str,
    *,
    task_id: str,
    diag_dir: Path | None,
    on_awaiting_human: Callable[[str, str, str], None] | None,
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Wait for 2 consecutive responsive probes with an active input editor."""
    ready_hits = 0
    probe: dict[str, Any] = {}
    init_deadline = time.time() + 60.0
    while time.time() < init_deadline:
        probe = cdp.eval_js(probe_js, await_promise=False, timeout=8.0) or {}
        if probe.get("needsLogin") or probe.get("hasCaptcha"):
            kind = "captcha" if probe.get("hasCaptcha") else "login"
            if on_awaiting_human:
                on_awaiting_human(kind, "Gemini Web 需要登录或完成人机验证", str(probe.get("url", "")))
            diag_p = capture_dom_diagnostics(cdp, task_id=task_id, stage=f"init_{kind}", diag_dir=diag_dir)
            return None, {
                "status": "needs_human",
                "exit_code": 4,
                "error": f"Gemini Web 需要人工处理 ({kind})",
                "reply": "",
                "resolved_model": "",
                "diag_path": diag_p,
            }
        if probe.get("hasInput") and probe.get("readyState") in ("interactive", "complete"):
            ready_hits += 1
            if ready_hits >= 2:
                return probe, None
        else:
            ready_hits = 0
        sleep_fn(0.4)
    diag_p = capture_dom_diagnostics(cdp, task_id=task_id, stage="init_timeout", diag_dir=diag_dir)
    return None, {
        "status": "failed",
        "exit_code": 1,
        "error": "等待 Gemini Web 输入框就绪超时 (60s)",
        "reply": "",
        "resolved_model": "",
        "diag_path": diag_p,
    }


def _verify_resume_guards(
    cdp: Any,
    probe: dict[str, Any],
    probe_js: str,
    *,
    task_id: str,
    expected_conversation_id: str,
    diag_dir: Path | None,
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    exp_cid = (expected_conversation_id or "").strip()
    if exp_cid:
        cur_cid = str(probe.get("conversationId") or extract_conversation_id(str(probe.get("url", ""))) or "")
        if cur_cid != exp_cid:
            route_deadline = time.time() + 10.0
            while time.time() < route_deadline and cur_cid != exp_cid:
                sleep_fn(0.4)
                probe = cdp.eval_js(probe_js, await_promise=False, timeout=8.0) or probe
                cur_cid = str(probe.get("conversationId") or extract_conversation_id(str(probe.get("url", ""))) or "")
        if cur_cid != exp_cid:
            diag_p = capture_dom_diagnostics(
                cdp,
                task_id=task_id,
                stage="resume_conversation_mismatch",
                diag_dir=diag_dir,
                extra={"expected_conversation_id": exp_cid, "actual_conversation_id": cur_cid},
            )
            return probe, {
                "status": "failed",
                "exit_code": 1,
                "error_code": "resume_conversation_mismatch",
                "error": f"续聊目标会话校验失败：期望 {exp_cid}，当前页为 {cur_cid or '新会话/未知页'}（已中止，绝不静默新开对话）。",
                "reply": "",
                "resolved_model": "",
                "diag_path": diag_p,
            }

    if probe.get("isGenerating"):
        busy_deadline = time.time() + 15.0
        while time.time() < busy_deadline and probe.get("isGenerating"):
            sleep_fn(0.5)
            probe = cdp.eval_js(probe_js, await_promise=False, timeout=8.0) or probe
        if probe.get("isGenerating"):
            diag_p = capture_dom_diagnostics(cdp, task_id=task_id, stage="resume_conversation_busy", diag_dir=diag_dir)
            return probe, {
                "status": "failed",
                "exit_code": 1,
                "error_code": "conversation_busy",
                "error": "原会话当前仍在生成中（Stop 按钮活跃），请稍后再执行续聊或先用 harvest 拾取结果。",
                "reply": "",
                "resolved_model": "",
                "diag_path": diag_p,
            }
    return probe, None


def _configure_turn_mode_and_image_tool(
    cdp: Any,
    selectors: dict[str, list[str]],
    probe: dict[str, Any],
    probe_js: str,
    *,
    ui_mode: str,
    thinking_level: str,
    model_candidates: list[str] | None,
    resume_existing: bool,
    media_mode: bool,
    on_mode_resolved: Callable[[dict[str, str]], None] | None,
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, Any], dict[str, str], bool, str]:
    requested_ui_mode = (ui_mode or "chat").strip().lower()
    if requested_ui_mode not in ("chat", "task"):
        requested_ui_mode = "chat"
    requested_thinking = (thinking_level or "").strip().lower()
    resolved_ui_mode = requested_ui_mode if resume_existing else "chat"
    ui_mode_fallback_reason = ""
    resolved_model = ""
    resolved_thinking_level = ""

    if resume_existing:
        if resolved_ui_mode == "task":
            resolved_thinking_level = "task_native"
        elif requested_thinking:
            resolved_thinking_level = requested_thinking
    else:
        need_picker = bool(model_candidates or requested_thinking in _THINKING_LEVEL_PATTERNS)
        need_toggle = bool(requested_ui_mode == "task")
        need_mode_controls = need_picker or need_toggle
        if need_mode_controls and (
            (need_picker and not probe.get("hasModePicker"))
            or (need_toggle and not probe.get("hasUiModeToggle"))
        ):
            hydrated = _wait_for_mode_controls(
                cdp, probe_js, need_picker=need_picker, need_toggle=need_toggle, sleep_fn=sleep_fn, timeout_sec=8.0
            )
            if isinstance(hydrated, dict) and hydrated:
                probe = hydrated

        if requested_ui_mode == "task" or (need_mode_controls and probe.get("hasUiModeToggle")):
            resolved_ui_mode, ui_mode_fallback_reason = _select_ui_mode_on_page(
                cdp, selectors, requested_ui_mode, sleep_fn=sleep_fn
            )
        else:
            resolved_ui_mode = "chat"

        want_thinking = resolved_ui_mode == "chat" and requested_thinking in _THINKING_LEVEL_PATTERNS
        menu_open_for_thinking = False
        if model_candidates:
            resolved_model, menu_open_for_thinking = _select_model_on_page(
                cdp, selectors, model_candidates, sleep_fn=sleep_fn, keep_menu_open=want_thinking
            )
        if want_thinking:
            resolved_thinking_level = _select_thinking_level_on_page(
                cdp, selectors, requested_thinking, menu_already_open=menu_open_for_thinking, sleep_fn=sleep_fn
            )
        elif resolved_ui_mode == "task":
            resolved_thinking_level = "task_native"

    model_downgraded_reason = detect_model_downgrade_to_auto(model_candidates, resolved_model)
    mode_meta = {
        "resolved_ui_mode": resolved_ui_mode,
        "resolved_model": resolved_model,
        "resolved_thinking_level": resolved_thinking_level,
        "ui_mode_fallback_reason": ui_mode_fallback_reason,
        "model_downgraded_reason": model_downgraded_reason,
    }
    if on_mode_resolved:
        try:
            on_mode_resolved(mode_meta)
        except Exception as exc:
            import sys as _sys
            _sys.stderr.write(f"[cdp_driver] WARN(on_mode_resolved): {exc}\n")

    image_tool_activated = False
    image_tool_detail = ""
    if media_mode and not resume_existing:
        try:
            image_tool_activated, image_tool_detail = _activate_image_tool_on_page(cdp, selectors, sleep_fn=sleep_fn)
        except Exception as exc:
            image_tool_activated, image_tool_detail = False, f"activate_err:{exc}"
    return probe, mode_meta, image_tool_activated, image_tool_detail


def _wait_external_web_enrichment(
    cdp: Any,
    probe_js: str,
    ext_task: dict[str, Any],
    last_reply: str,
    *,
    resolved_ui_mode: str,
    reported_conv_url: str,
    on_conversation_url: Callable[[str], None] | None,
    sleep_fn: Callable[[float], None],
) -> tuple[str, str]:
    ext_status = str(ext_task.get("status", "completed"))
    ext_summary = str(ext_task.get("summary", "") or "")
    web_full = sanitize_gemini_dom_text(last_reply)
    need_web_enrich = False
    enrich_grace = 45.0 if resolved_ui_mode == "task" else 30.0
    enrich_need_ticks = 2
    if ext_status == "completed":
        rp_str = str(ext_task.get("report_path", "") or "")
        existing_len = len(ext_summary)
        if rp_str:
            try:
                rp_p = Path(rp_str)
                if rp_p.is_file():
                    existing_len = len(rp_p.read_text(encoding="utf-8", errors="replace").strip())
            except Exception:
                pass
        if existing_len < 600:
            need_web_enrich = True
        elif existing_len < 1200 and existing_len <= len(ext_summary) + 120:
            need_web_enrich = True
            enrich_grace = 5.0
            enrich_need_ticks = 1

    if not need_web_enrich:
        return web_full, reported_conv_url

    enrich_deadline = time.time() + enrich_grace
    enrich_stable = 0
    best_web = web_full
    while time.time() < enrich_deadline:
        est = cdp.eval_js(probe_js, await_promise=False, timeout=6.0) or {}
        e_url = str(est.get("url", "") or "")
        if not reported_conv_url and extract_conversation_id(e_url):
            reported_conv_url = e_url
            if on_conversation_url:
                on_conversation_url(reported_conv_url)
        e_rep = sanitize_gemini_dom_text(str(est.get("lastReply", "") or ""))
        e_gen = bool(est.get("isGenerating"))
        if e_rep and len(e_rep) >= len(best_web):
            if e_rep == best_web and not e_gen:
                enrich_stable += 1
                if enrich_stable >= enrich_need_ticks:
                    break
            else:
                best_web = e_rep
                enrich_stable = 0
        elif not e_gen:
            enrich_stable += 1
            if enrich_stable >= enrich_need_ticks:
                break
        sleep_fn(1.0)
    return best_web, reported_conv_url


def _try_complete_media_turn(
    cdp: Any,
    selectors: dict[str, list[str]],
    *,
    new_gen_imgs: list[dict[str, Any]],
    new_img_count: int,
    is_gen: bool,
    has_new_reply: bool,
    cur_reply: str,
    is_stale_baseline: bool,
    mode_meta: dict[str, str],
    reported_conv_url: str,
    output_dir: Path | None,
    cwd: Path | None,
    filename_stem: str,
    task_id: str,
    expected_aspect: str,
    prefer_full_size: bool,
    network_image_requests: list[dict[str, str]],
    image_tool_activated: bool,
    image_tool_detail: str,
    shadow_probe_after_sec: float,
    cdp_port: int,
    cdp_factory: Callable[[str], Any] | None,
    now: float,
    start_ts: float,
    last_img_sig: str,
    img_stable_ticks: int,
    last_reply: str,
    stable_ticks: int,
    last_shadow_probe_at: float,
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, Any] | None, str, int, str, int, float]:
    """Handle media-mode completion (three-track extraction, text-only fail-closed, shadow-tab rescue)."""
    eff_out_dir = output_dir or (cwd / "outputs" / "wincontrol_images" if cwd else Path(tempfile.gettempdir()) / "wincontrol_images")
    stem = filename_stem or (task_id or f"img_{int(time.time())}")
    if new_gen_imgs and not is_gen:
        cur_img_sig = "|".join(
            f"{im.get('src', '')}:{im.get('naturalWidth', 0)}x{im.get('naturalHeight', 0)}"
            for im in new_gen_imgs
        )
        if cur_img_sig == last_img_sig:
            img_stable_ticks += 1
        else:
            last_img_sig = cur_img_sig
            img_stable_ticks = 1
        if img_stable_ticks >= 2:
            saved_imgs = _extract_generated_images_three_track(
                cdp,
                selectors=selectors,
                generated_images=new_gen_imgs,
                output_dir=eff_out_dir,
                filename_stem=stem,
                cwd=cwd,
                expected_aspect=expected_aspect,
                prefer_full_size=prefer_full_size,
                network_requests=network_image_requests,
                sleep_fn=sleep_fn,
            )
            if saved_imgs:
                return (
                    _make_turn_result(
                        status="completed", exit_code=0,
                        reply=cur_reply or f"已生成 {len(saved_imgs)} 张图片",
                        raw_reply=cur_reply, mode_meta=mode_meta, conversation_url=reported_conv_url,
                        images=saved_imgs, image_tool_activated=image_tool_activated, image_tool_detail=image_tool_detail,
                    ),
                    last_img_sig, img_stable_ticks, last_reply, stable_ticks, last_shadow_probe_at,
                )
    elif has_new_reply and not is_gen and cur_reply and not is_stale_baseline:
        if cur_reply == last_reply:
            stable_ticks += 1
            if stable_ticks >= 4:
                return (
                    _make_turn_result(
                        status="failed", exit_code=1, error_code="no_image_generated",
                        error=f"Gemini 未生成有效图片（仅返回文本回复）：{cur_reply[:260]}",
                        reply=cur_reply, raw_reply=cur_reply, mode_meta=mode_meta, conversation_url=reported_conv_url,
                        soft_refusal=is_soft_refusal_reply(cur_reply), images=[],
                        image_tool_activated=image_tool_activated, image_tool_detail=image_tool_detail,
                    ),
                    last_img_sig, img_stable_ticks, last_reply, stable_ticks, last_shadow_probe_at,
                )
        else:
            last_reply = cur_reply
            stable_ticks = 0

    if (
        shadow_probe_after_sec > 0
        and reported_conv_url
        and new_img_count == 0
        and (now - start_ts) >= float(shadow_probe_after_sec)
        and (now - last_shadow_probe_at) >= 35.0
    ):
        last_shadow_probe_at = now
        shadow_res = _probe_shadow_tab_for_images(
            cdp_port=cdp_port, conversation_url=reported_conv_url, selectors=selectors,
            output_dir=eff_out_dir, filename_stem=stem, cwd=cwd,
            expected_aspect=expected_aspect, prefer_full_size=prefer_full_size,
            cdp_factory=cdp_factory, sleep_fn=sleep_fn,
        )
        if shadow_res and shadow_res.get("images"):
            return (
                _make_turn_result(
                    status="completed", exit_code=0,
                    reply=shadow_res.get("reply") or f"已通过 Shadow Tab 跨页收割 {len(shadow_res['images'])} 张图片",
                    raw_reply=shadow_res.get("reply") or "", mode_meta=mode_meta,
                    conversation_url=shadow_res.get("conversation_url") or reported_conv_url,
                    images=shadow_res["images"], via_shadow_tab=True,
                    image_tool_activated=image_tool_activated, image_tool_detail=image_tool_detail,
                ),
                last_img_sig, img_stable_ticks, last_reply, stable_ticks, last_shadow_probe_at,
            )

    return None, last_img_sig, img_stable_ticks, last_reply, stable_ticks, last_shadow_probe_at


def run_gemini_web_turn(
    *,
    ws_url: str,
    prompt: str,
    nonce: str,
    mention_app: str = "",
    model_candidates: list[str] | None = None,
    ui_mode: str = "chat",
    thinking_level: str = "",
    attach_files: list[Path] | None = None,
    timeout_sec: float = 240.0,
    idle_timeout_sec: float = 90.0,
    early_check_sec: float = 25.0,
    chat_pending_stall_sec: float = 90.0,
    human_grace_sec: float = 120.0,
    poll_external_done: Callable[[], dict[str, Any] | None] | None = None,
    poll_gateway_progress: Callable[[], tuple[float, int, bool]] | None = None,
    on_conversation_url: Callable[[str], None] | None = None,
    on_mode_resolved: Callable[[dict[str, str]], None] | None = None,
    on_awaiting_human: Callable[[str, str, str], None] | None = None,
    on_human_resolved: Callable[[], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    diag_dir: Path | None = None,
    task_id: str = "",
    resume_existing: bool = False,
    expected_conversation_id: str = "",
    media_mode: bool = False,
    output_dir: Path | None = None,
    filename_stem: str = "",
    cwd: Path | None = None,
    expected_aspect: str = "",
    prefer_full_size: bool = True,
    shadow_probe_after_sec: float = 60.0,
    cdp_port: int = 0,
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute one resilient Gemini Web turn via CDP (UI mode, model & thinking level, two-stage mention, Task/stall/image-aware Watchdog)."""
    selectors = load_selectors()
    probe_js = _build_probe_js(selectors)
    cdp = cdp_factory(ws_url) if cdp_factory is not None else CdpClient(ws_url, timeout=10.0)
    reported_conv_url = ""
    network_image_requests: list[dict[str, str]] = []
    image_tool_activated = False
    image_tool_detail = ""
    try:
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)
        if media_mode:
            try:
                cdp.send("Network.enable", timeout=5.0)
            except Exception:
                pass
        try:
            cdp.send("Page.bringToFront", timeout=5.0)
        except Exception:
            pass

        probe, init_err = _wait_for_editor_ready(
            cdp, probe_js, task_id=task_id, diag_dir=diag_dir, on_awaiting_human=on_awaiting_human, sleep_fn=sleep_fn
        )
        if init_err is not None or probe is None:
            return init_err or {"status": "failed", "exit_code": 1, "error": "init_failed", "reply": "", "resolved_model": ""}

        if resume_existing:
            probe, res_err = _verify_resume_guards(
                cdp, probe, probe_js, task_id=task_id,
                expected_conversation_id=expected_conversation_id, diag_dir=diag_dir, sleep_fn=sleep_fn,
            )
            if res_err is not None:
                return res_err

        probe, mode_meta, image_tool_activated, image_tool_detail = _configure_turn_mode_and_image_tool(
            cdp, selectors, probe, probe_js,
            ui_mode=ui_mode, thinking_level=thinking_level, model_candidates=model_candidates,
            resume_existing=resume_existing, media_mode=media_mode,
            on_mode_resolved=on_mode_resolved, sleep_fn=sleep_fn,
        )
        resolved_ui_mode = mode_meta["resolved_ui_mode"]
        resolved_model = mode_meta["resolved_model"]
        resolved_thinking_level = mode_meta["resolved_thinking_level"]
        ui_mode_fallback_reason = mode_meta["ui_mode_fallback_reason"]

        # 3. Native file/image attachments via CDP (direct input or Upload & tools -> Upload files + scoped preview wait)
        if attach_files:
            _attach_files_to_page(cdp, selectors, attach_files, sleep_fn=sleep_fn)

        # 4. Two-stage @Mention chip insertion + 4-way verified submission with 3 retries
        baseline_count = int(probe.get("responseCount", 0) or 0)
        baseline_users = int(probe.get("userCount", 0) or 0)
        baseline_img_total = int(probe.get("totalGeneratedImageCount", 0) or 0)
        baseline_img_srcs = {
            str(x.get("src") or "")
            for x in (probe.get("generatedImages") or [])
            if isinstance(x, dict) and x.get("src")
        }
        baseline_reply = sanitize_gemini_dom_text(str(probe.get("lastReply", "") or "")) if resume_existing else ""
        had_conv_id = bool(probe.get("conversationId") or extract_conversation_id(str(probe.get("url", ""))))

        ok_ins, chip_confirmed, ins_err = _insert_mention_and_prompt(
            cdp,
            selectors=selectors,
            mention_app="" if media_mode else mention_app,
            prompt=prompt,
            use_human_typing=media_mode,
            sleep_fn=sleep_fn,
        )
        if not ok_ins:
            diag_p = capture_dom_diagnostics(cdp, task_id=task_id, stage="insert_failed", diag_dir=diag_dir)
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "insert_failed",
                "error": ins_err,
                "reply": "",
                "resolved_model": resolved_model,
                "resolved_ui_mode": resolved_ui_mode,
                "resolved_thinking_level": resolved_thinking_level,
                "ui_mode_fallback_reason": ui_mode_fallback_reason,
                "diag_path": diag_p,
            }

        submitted, sub_st = _submit_with_verification(
            cdp,
            selectors=selectors,
            probe_js=probe_js,
            baseline_responses=baseline_count,
            baseline_users=baseline_users,
            had_conv_id=had_conv_id,
            sleep_fn=sleep_fn,
        )
        if not submitted:
            diag_p = capture_dom_diagnostics(
                cdp,
                task_id=task_id,
                stage="send_not_submitted",
                diag_dir=diag_dir,
                extra={"mention_app": mention_app, "mention_chip_confirmed": chip_confirmed},
            )
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "send_not_submitted",
                "error": "已填入提示词并重试 3 轮发送，但输入框仍未清空且未进入生成态（已保存现场诊断快照，未浪费等待时间）。",
                "reply": "",
                "resolved_model": resolved_model,
                "resolved_ui_mode": resolved_ui_mode,
                "resolved_thinking_level": resolved_thinking_level,
                "ui_mode_fallback_reason": ui_mode_fallback_reason,
                "diag_path": diag_p,
            }

        # Record conversation URL immediately if already navigated
        cur_u = str(sub_st.get("url", "") or "")
        if extract_conversation_id(cur_u):
            reported_conv_url = cur_u
            if on_conversation_url:
                on_conversation_url(reported_conv_url)

        # 5. Three-source, Task- & Stall- & Image-Aware Watchdog
        start_ts = time.time()
        deadline = start_ts + max(15.0, float(timeout_sec))
        effective_idle = max(20.0, float(idle_timeout_sec))
        last_shadow_probe_at = 0.0
        img_stable_ticks = 0
        last_img_sig = ""
        human_wait_started: float | None = None
        last_hb = start_ts
        last_progress_at = start_ts
        last_dom_sig: tuple[Any, ...] = (0, 0, 0, baseline_count, False)
        last_gw_sig: tuple[Any, ...] = (0.0, 0, False)
        last_gw_poll = 0.0
        early_checked = False
        last_reply = ""
        stable_ticks = 0
        pending_first_st: dict[str, Any] | None = sub_st if isinstance(sub_st, dict) and sub_st else None

        while time.time() < deadline:
            now = time.time()
            if poll_external_done:
                ext_task = poll_external_done()
                if ext_task:
                    web_full, reported_conv_url = _wait_external_web_enrichment(
                        cdp, probe_js, ext_task, last_reply,
                        resolved_ui_mode=resolved_ui_mode, reported_conv_url=reported_conv_url,
                        on_conversation_url=on_conversation_url, sleep_fn=sleep_fn,
                    )
                    return _make_turn_result(
                        status=str(ext_task.get("status", "completed")),
                        exit_code=int(ext_task.get("exit_code", 0)),
                        reply=str(ext_task.get("summary", "") or ""),
                        raw_reply=web_full,
                        mode_meta=mode_meta,
                        conversation_url=reported_conv_url,
                        external_closed=True,
                        external_task=ext_task,
                    )

            if on_heartbeat and (now - last_hb) >= 5.0:
                on_heartbeat()
                last_hb = now

            if poll_gateway_progress and (now - last_gw_poll) >= 2.5:
                last_gw_poll = now
                try:
                    gw_sig = poll_gateway_progress()
                    if gw_sig != last_gw_sig:
                        last_gw_sig = gw_sig
                        last_progress_at = now
                except Exception as exc:
                    import sys as _sys
                    _sys.stderr.write(f"[cdp_driver] WARN(poll_gateway_progress): {exc}\n")

            if pending_first_st is not None:
                st = pending_first_st
                pending_first_st = None
            else:
                st = cdp.eval_js(probe_js, await_promise=False, timeout=8.0) or {}
            st_url = str(st.get("url", "") or "")
            if not reported_conv_url and extract_conversation_id(st_url):
                reported_conv_url = st_url
                if on_conversation_url:
                    on_conversation_url(reported_conv_url)

            if st.get("rateLimited"):
                return {
                    "status": "rate_limited",
                    "exit_code": 15,
                    "retry_after_sec": 300,
                    "error": "Gemini Web 返回使用限流提示，已记录分模式冷却。",
                    "reply": sanitize_gemini_dom_text(str(st.get("lastReply", ""))),
                    "resolved_model": resolved_model,
                    "resolved_ui_mode": resolved_ui_mode,
                    "resolved_thinking_level": resolved_thinking_level,
                    "ui_mode_fallback_reason": ui_mode_fallback_reason,
                    "conversation_url": reported_conv_url,
                }

            if st.get("activeApprovalCard") or st.get("needsLogin") or st.get("hasCaptcha"):
                kind = "approval" if st.get("activeApprovalCard") else ("captcha" if st.get("hasCaptcha") else "login")
                last_progress_at = now  # do not trigger idle timeout while waiting on human grace period
                if human_wait_started is None:
                    human_wait_started = now
                    if on_awaiting_human:
                        msg = (
                            "Gemini Web 弹出 Allow/Deny 审批卡片，请在浏览器点击确认"
                            if kind == "approval"
                            else f"Gemini Web 需要人工处理 ({kind})"
                        )
                        on_awaiting_human(kind, msg, st_url)
                if (now - human_wait_started) >= human_grace_sec:
                    diag_p = capture_dom_diagnostics(cdp, task_id=task_id, stage=f"human_{kind}_timeout", diag_dir=diag_dir)
                    return {
                        "status": "needs_human",
                        "exit_code": 4,
                        "error": f"等待人工确认 ({kind}) 超过宽限期 {int(human_grace_sec)}s",
                        "reply": sanitize_gemini_dom_text(str(st.get("lastReply", ""))),
                        "resolved_model": resolved_model,
                        "resolved_ui_mode": resolved_ui_mode,
                        "resolved_thinking_level": resolved_thinking_level,
                        "ui_mode_fallback_reason": ui_mode_fallback_reason,
                        "conversation_url": reported_conv_url,
                        "diag_path": diag_p,
                    }
                sleep_fn(1.0)
                continue
            elif human_wait_started is not None:
                human_wait_started = None
                last_progress_at = now
                if on_human_resolved:
                    on_human_resolved()

            raw_reply_str = str(st.get("lastReply", "") or "")
            cur_reply = sanitize_gemini_dom_text(raw_reply_str)
            resp_cnt = int(st.get("responseCount", 0) or 0)
            think_len = int(st.get("thinkingTextLen", 0) or 0)
            task_steps = int(st.get("taskStepCount", 0) or 0)
            has_copy_btn = bool(st.get("hasCopyBtn"))
            is_gen = bool(st.get("isGenerating"))
            if media_mode:
                _collect_network_image_requests(cdp, network_image_requests)
            raw_gen_imgs = list(st.get("generatedImages") or [])
            new_gen_imgs = [
                im for im in raw_gen_imgs
                if isinstance(im, dict)
                and str(im.get("src") or "")
                and (not resume_existing or str(im.get("src") or "") not in baseline_img_srcs)
            ]
            total_img_cnt = int(st.get("totalGeneratedImageCount", 0) or 0)
            new_img_count = len(new_gen_imgs) if new_gen_imgs else max(0, total_img_cnt - baseline_img_total)
            dom_sig = (len(raw_reply_str), think_len, task_steps, resp_cnt, is_gen, new_img_count)
            if dom_sig != last_dom_sig:
                last_dom_sig = dom_sig
                last_progress_at = now

            # Guard for Gemini Web Chat + 4 Neon backend <pending-response> stall (tokensave Strategy A):
            # If a brand-new Chat turn has 0 response containers, no /app/<id>, no MCP start, and no generated images for >=90s,
            # click Stop and return chat_pending_stall early for clean cold-reset escalation.
            if (
                resolved_ui_mode == "chat"
                and not had_conv_id
                and not reported_conv_url
                and resp_cnt <= baseline_count
                and new_img_count == 0
                and not last_gw_sig[2]
                and chat_pending_stall_sec > 0
                and (now - start_ts) >= float(chat_pending_stall_sec)
            ):
                stop_pt = st.get("stopBtnPoint")
                if isinstance(stop_pt, dict) and "x" in stop_pt and "y" in stop_pt:
                    try:
                        cdp.mouse_click(float(stop_pt["x"]), float(stop_pt["y"]))
                        sleep_fn(0.4)
                    except Exception:
                        pass
                diag_p = capture_dom_diagnostics(
                    cdp,
                    task_id=task_id,
                    stage="chat_pending_stall",
                    diag_dir=diag_dir,
                    extra={"elapsed_sec": round(now - start_ts, 1), "resolved_model": resolved_model},
                )
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "chat_pending_stall",
                    "error": f"Chat 模式等待首字超过 {int(chat_pending_stall_sec)}s 仍停留在空白页且无回复容器（疑似服务端挂起），已提前中止以触发冷重置自愈。",
                    "reply": "",
                    "resolved_model": resolved_model,
                    "resolved_ui_mode": resolved_ui_mode,
                    "resolved_thinking_level": resolved_thinking_level,
                    "ui_mode_fallback_reason": ui_mode_fallback_reason,
                    "conversation_url": reported_conv_url,
                    "diag_path": diag_p,
                }

            # Early 25s self-check if neither MCP nor DOM showed any sign of life
            if (
                not early_checked
                and early_check_sec > 0
                and (now - start_ts) >= early_check_sec
                and not is_gen
                and resp_cnt <= baseline_count
                and think_len == 0
                and not last_gw_sig[2]
            ):
                early_checked = True
                if int(st.get("editorTextLen", 0) or 0) > 0:
                    # Residual prompt still in editor — attempt one automatic nudge
                    pt = _find_send_button_point(cdp, selectors)
                    if pt and not pt.get("disabled"):
                        cdp.mouse_click(float(pt["x"]), float(pt["y"]))
                        last_progress_at = now
                        sleep_fn(1.0)
                        continue

            is_stale_baseline = bool(resume_existing and baseline_reply and cur_reply == baseline_reply and resp_cnt <= baseline_count)
            last_user_q = str(st.get("lastUserQuery", "") or "").strip()
            # Cross-session collision guard: if this turn's prompt embedded `task_id` (e.g. mcp_duplex)
            # and the page's visible last user query does NOT contain `task_id` (nor does the reply carry
            # our nonce), the tab likely navigated to a different concurrent conversation on the same account.
            # Refuse to harvest that foreign conversation's reply as our task's completion.
            is_foreign_session = bool(
                task_id
                and (task_id in (prompt or ""))
                and last_user_q
                and (task_id not in last_user_q)
                and (extract_nonce_result(cur_reply, nonce) is None if cur_reply else True)
            )
            has_new_reply = (not is_stale_baseline) and (not is_foreign_session) and (
                resp_cnt > baseline_count or (cur_reply and cur_reply != last_reply and (not resume_existing or cur_reply != baseline_reply))
            )
            is_task_transitional = (
                resolved_ui_mode == "task"
                and _is_task_transitional_reply(raw_reply_str, has_copy_btn, task_steps)
            )

            # Media mode (image_gen) completion path: allow zero-text image-only replies & fail-closed on text-only refusal
            if media_mode and not is_foreign_session:
                media_res, last_img_sig, img_stable_ticks, last_reply, stable_ticks, last_shadow_probe_at = _try_complete_media_turn(
                    cdp, selectors,
                    new_gen_imgs=new_gen_imgs, new_img_count=new_img_count, is_gen=is_gen,
                    has_new_reply=has_new_reply, cur_reply=cur_reply, is_stale_baseline=is_stale_baseline,
                    mode_meta=mode_meta, reported_conv_url=reported_conv_url, output_dir=output_dir, cwd=cwd,
                    filename_stem=filename_stem, task_id=task_id, expected_aspect=expected_aspect,
                    prefer_full_size=prefer_full_size, network_image_requests=network_image_requests,
                    image_tool_activated=image_tool_activated, image_tool_detail=image_tool_detail,
                    shadow_probe_after_sec=shadow_probe_after_sec, cdp_port=cdp_port, cdp_factory=cdp_factory,
                    now=now, start_ts=start_ts, last_img_sig=last_img_sig, img_stable_ticks=img_stable_ticks,
                    last_reply=last_reply, stable_ticks=stable_ticks, last_shadow_probe_at=last_shadow_probe_at,
                    sleep_fn=sleep_fn,
                )
                if media_res is not None:
                    return media_res

            # Check HTML-safe nonce sentinel (non-media mode)
            if not media_mode and cur_reply and not is_task_transitional and not is_stale_baseline and not is_foreign_session:
                extracted = extract_nonce_result(cur_reply, nonce)
                if extracted is not None and not is_gen:
                    return {
                        "status": "completed",
                        "exit_code": 0,
                        "reply": extracted,
                        "raw_reply": cur_reply,
                        "resolved_model": resolved_model,
                        "resolved_ui_mode": resolved_ui_mode,
                        "resolved_thinking_level": resolved_thinking_level,
                        "ui_mode_fallback_reason": ui_mode_fallback_reason,
                        "conversation_url": reported_conv_url,
                    }

            if not media_mode and has_new_reply and not is_gen and cur_reply and not is_task_transitional and not is_stale_baseline:
                if cur_reply == last_reply:
                    stable_ticks += 1
                    needed_ticks = 2 if (resolved_ui_mode == "task" and has_copy_btn) else (6 if resolved_ui_mode == "task" else 4)
                    if stable_ticks >= needed_ticks:
                        return {
                            "status": "completed",
                            "exit_code": 0,
                            "reply": cur_reply,
                            "raw_reply": cur_reply,
                            "resolved_model": resolved_model,
                            "resolved_ui_mode": resolved_ui_mode,
                            "resolved_thinking_level": resolved_thinking_level,
                            "ui_mode_fallback_reason": ui_mode_fallback_reason,
                            "conversation_url": reported_conv_url,
                        }
                else:
                    last_reply = cur_reply
                    stable_ticks = 0
            elif is_task_transitional:
                stable_ticks = 0

            # Dual-source idle timeout check (only when neither DOM nor MCP gateway made progress)
            idle_elapsed = now - last_progress_at
            if idle_elapsed >= effective_idle and not is_gen:
                diag_p = capture_dom_diagnostics(
                    cdp,
                    task_id=task_id,
                    stage="idle_timeout",
                    diag_dir=diag_dir,
                    extra={
                        "elapsed_sec": round(now - start_ts, 1),
                        "idle_sec": round(idle_elapsed, 1),
                        "mcp_started": bool(last_gw_sig[2]),
                        "mcp_tool_calls": int(last_gw_sig[1]),
                        "conversation_url": reported_conv_url,
                    },
                )
                hint = f" 可执行 `wincontrol harvest {task_id}` 零额度拾取结果。" if reported_conv_url and task_id else ""
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "idle_timeout",
                    "error": f"等待 Gemini Web 无进展超时（已运行 {int(now - start_ts)}s，连续 {int(idle_elapsed)}s 无 DOM/MCP 进展）。{hint}",
                    "reply": last_reply,
                    "resolved_model": resolved_model,
                    "resolved_ui_mode": resolved_ui_mode,
                    "resolved_thinking_level": resolved_thinking_level,
                    "ui_mode_fallback_reason": ui_mode_fallback_reason,
                    "conversation_url": reported_conv_url,
                    "diag_path": diag_p,
                }

            sleep_fn(1.0)

        diag_p = capture_dom_diagnostics(
            cdp,
            task_id=task_id,
            stage="hard_timeout",
            diag_dir=diag_dir,
            extra={"elapsed_sec": round(time.time() - start_ts, 1), "conversation_url": reported_conv_url},
        )
        hint = f" 可执行 `wincontrol harvest {task_id}` 零额度拾取结果。" if reported_conv_url and task_id else ""
        return {
            "status": "failed",
            "exit_code": 1,
            "error_code": "hard_timeout",
            "error": f"等待 Gemini Web 响应超过硬上限 ({int(timeout_sec)}s)。{hint}",
            "reply": last_reply,
            "resolved_model": resolved_model,
            "resolved_ui_mode": resolved_ui_mode,
            "resolved_thinking_level": resolved_thinking_level,
            "ui_mode_fallback_reason": ui_mode_fallback_reason,
            "conversation_url": reported_conv_url,
            "diag_path": diag_p,
        }
    finally:
        cdp.close()


def harvest_gemini_conversation(
    *,
    ws_url: str,
    nonce: str = "",
    wait_finish_sec: float = 60.0,
    media_mode: bool = False,
    output_dir: Path | None = None,
    filename_stem: str = "",
    cwd: Path | None = None,
    expected_aspect: str = "",
    prefer_full_size: bool = True,
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Zero-quota harvest: read the latest reply (and generated images in media_mode) from an existing Gemini conversation tab."""
    selectors = load_selectors()
    probe_js = _build_probe_js(selectors)
    cdp = cdp_factory(ws_url) if cdp_factory is not None else CdpClient(ws_url, timeout=10.0)
    net_reqs: list[dict[str, str]] = []
    try:
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)
        if media_mode:
            try:
                cdp.send("Network.enable", timeout=5.0)
            except Exception:
                pass

        deadline = time.time() + max(5.0, float(wait_finish_sec))
        last_reply = ""
        stable_ticks = 0
        img_stable_ticks = 0
        last_img_sig = ""
        final_url = ""
        while time.time() < deadline:
            st = cdp.eval_js(probe_js, await_promise=False, timeout=8.0) or {}
            final_url = str(st.get("url", "") or final_url)
            if media_mode:
                _collect_network_image_requests(cdp, net_reqs)
            if st.get("needsLogin") or st.get("hasCaptcha"):
                return {
                    "ok": False,
                    "status": "needs_human",
                    "exit_code": 4,
                    "error": "拾取会话页需要人工登录或验证",
                    "conversation_url": final_url,
                }
            cur_reply = sanitize_gemini_dom_text(str(st.get("lastReply", "") or ""))
            is_gen = bool(st.get("isGenerating"))
            if media_mode:
                gen_imgs = [im for im in (st.get("generatedImages") or []) if isinstance(im, dict) and im.get("src")]
                if gen_imgs and not is_gen:
                    sig = "|".join(f"{im.get('src', '')}:{im.get('naturalWidth', 0)}x{im.get('naturalHeight', 0)}" for im in gen_imgs)
                    if sig == last_img_sig:
                        img_stable_ticks += 1
                    else:
                        last_img_sig = sig
                        img_stable_ticks = 1
                    if img_stable_ticks >= 2:
                        eff_out_dir = output_dir or (cwd / "outputs" / "wincontrol_images" if cwd else Path(tempfile.gettempdir()) / "wincontrol_images")
                        stem = filename_stem or f"harvest_{int(time.time())}"
                        saved_imgs = _extract_generated_images_three_track(
                            cdp,
                            selectors=selectors,
                            generated_images=gen_imgs,
                            output_dir=eff_out_dir,
                            filename_stem=stem,
                            cwd=cwd,
                            expected_aspect=expected_aspect,
                            prefer_full_size=prefer_full_size,
                            network_requests=net_reqs,
                            sleep_fn=sleep_fn,
                        )
                        if saved_imgs:
                            return {
                                "ok": True,
                                "status": "completed",
                                "exit_code": 0,
                                "reply": cur_reply or f"已拾取 {len(saved_imgs)} 张图片",
                                "raw_reply": cur_reply,
                                "images": saved_imgs,
                                "conversation_url": final_url,
                            }
            elif cur_reply and not is_gen:
                if cur_reply == last_reply:
                    stable_ticks += 1
                    if stable_ticks >= 2:
                        extracted = extract_nonce_result(cur_reply, nonce) if nonce else None
                        return {
                            "ok": True,
                            "status": "completed",
                            "exit_code": 0,
                            "reply": extracted if extracted is not None else cur_reply,
                            "raw_reply": cur_reply,
                            "conversation_url": final_url,
                        }
                else:
                    last_reply = cur_reply
                    stable_ticks = 0
            sleep_fn(1.0)

        if not media_mode and last_reply:
            extracted = extract_nonce_result(last_reply, nonce) if nonce else None
            return {
                "ok": True,
                "status": "completed",
                "exit_code": 0,
                "reply": extracted if extracted is not None else last_reply,
                "raw_reply": last_reply,
                "conversation_url": final_url,
            }
        return {
            "ok": False,
            "status": "failed",
            "exit_code": 1,
            "error_code": "no_image_generated" if media_mode else "",
            "error": "未在目标会话页读到有效生成图片（可能页面尚未加载完或未产生图片）。" if media_mode else "未在目标会话页读到有效助手回复（可能页面尚未加载完或未产生回复）。",
            "conversation_url": final_url,
        }
    finally:
        cdp.close()
