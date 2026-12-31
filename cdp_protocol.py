"""Low-level Chrome CDP protocol, RFC 6455 WebSocket client, and browser/tab lifecycle helpers.

Extracted from `cdp_driver.py` as part of modularization. Pure stdlib + `runtime_common`.
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import runtime_common

CREATE_NO_WINDOW = runtime_common.CREATE_NO_WINDOW
NO_PROXY_OPENER = runtime_common.NO_PROXY_OPENER
_NO_PROXY_OPENER = NO_PROXY_OPENER

CHROME_CANDIDATES: tuple[str, ...] = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

_CONV_ID_RE = re.compile(r"/app/([a-zA-Z0-9_-]{8,})")
_BLANK_HOME_RE = re.compile(r"^https://gemini\.google\.com(/u/\d+)?/app/?(\?.*)?$", re.IGNORECASE)


def gemini_app_url(authuser: int | None = None, *, browser_mode: str = "") -> str:
    if browser_mode == "managed_profile" and (authuser is None or int(authuser) == 0):
        return "https://gemini.google.com/app"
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


def extract_conversation_id(url: str) -> str:
    m = _CONV_ID_RE.search(url or "")
    return m.group(1) if m else ""


def is_blank_gemini_home(url: str) -> bool:
    return bool(_BLANK_HOME_RE.match((url or "").strip()))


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


def minimize_chrome_window(
    port: int,
    *,
    wait_page_sec: float = 1.5,
    timeout: float = 2.5,
    _http_get_json_fn: Callable[..., Any] | None = None,
    _cdp_cls: Callable[..., Any] | None = None,
) -> bool:
    """Silently ensure the Chrome window on `port` is minimized via CDP Browser domain."""
    get_json = _http_get_json_fn or _http_get_json
    client_cls = _cdp_cls or CdpClient
    base = f"http://127.0.0.1:{int(port)}"
    deadline = time.time() + max(0.0, float(wait_page_sec))
    ws_url = ""
    while True:
        try:
            targets = get_json(f"{base}/json/list", timeout=min(float(timeout), 2.5))
            if isinstance(targets, list):
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = str(t["webSocketDebuggerUrl"])
                        break
        except OSError:
            return False
        except Exception:
            return False
        if ws_url or time.time() >= deadline:
            break
        time.sleep(0.15)
    if not ws_url:
        return False

    cdp = None
    try:
        cdp = client_cls(ws_url, timeout=float(timeout))
        win = cdp.send("Browser.getWindowForTarget", {}, timeout=float(timeout)) or {}
        wid = win.get("windowId")
        cur_state = str((win.get("bounds") or {}).get("windowState") or "").lower()
        if cur_state == "minimized":
            return True
        if wid is None:
            return False
        cdp.send(
            "Browser.setWindowBounds",
            {"windowId": wid, "bounds": {"windowState": "minimized"}},
            timeout=float(timeout),
        )
        return True
    except Exception:
        return False
    finally:
        if cdp is not None:
            try:
                cdp.close()
            except Exception:
                pass


def restore_chrome_window(
    port: int,
    *,
    preferred_url_substrings: tuple[str, ...] = ("/sorry/", "accounts.google.com", "gemini.google.com"),
    wait_page_sec: float = 1.5,
    timeout: float = 2.5,
    _http_get_json_fn: Callable[..., Any] | None = None,
    _cdp_cls: Callable[..., Any] | None = None,
    _bring_front_fn: Callable[[str], bool] | None = None,
) -> bool:
    """Restore/un-minimize the Chrome window on `port` and focus the highest-priority tab."""
    get_json = _http_get_json_fn or _http_get_json
    client_cls = _cdp_cls or CdpClient
    bring_front = _bring_front_fn or bring_chrome_window_to_front
    base = f"http://127.0.0.1:{int(port)}"
    deadline = time.time() + max(0.0, float(wait_page_sec))
    pages: list[dict[str, Any]] = []
    while True:
        try:
            targets = get_json(f"{base}/json/list", timeout=min(float(timeout), 2.5))
            if isinstance(targets, list):
                pages = [
                    t
                    for t in targets
                    if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                ]
        except Exception:
            return False
        if pages or time.time() >= deadline:
            break
        time.sleep(0.15)
    if not pages:
        return False

    chosen: dict[str, Any] | None = None
    for sub in preferred_url_substrings:
        sub_l = str(sub).lower()
        if not sub_l:
            continue
        for t in pages:
            if sub_l in str(t.get("url") or "").lower():
                chosen = t
                break
        if chosen is not None:
            break
    if chosen is None:
        chosen = pages[0]

    ws_url = str(chosen["webSocketDebuggerUrl"])
    tab_title = str(chosen.get("title") or "").strip()

    cdp = None
    ok = False
    try:
        cdp = client_cls(ws_url, timeout=float(timeout))
        win = cdp.send("Browser.getWindowForTarget", {}, timeout=float(timeout)) or {}
        wid = win.get("windowId")
        cur_state = str((win.get("bounds") or {}).get("windowState") or "").lower()
        if cur_state == "minimized" and wid is not None:
            cdp.send(
                "Browser.setWindowBounds",
                {"windowId": wid, "bounds": {"windowState": "normal"}},
                timeout=float(timeout),
            )
        cdp.send("Page.bringToFront", {}, timeout=float(timeout))
        ok = True
    except Exception:
        ok = False
    finally:
        if cdp is not None:
            try:
                cdp.close()
            except Exception:
                pass

    if os.name == "nt":
        try:
            if bring_front(tab_title or "Chrome"):
                ok = True
            elif tab_title:
                bring_front("Chrome")
        except Exception:
            pass
    return ok


def launch_account_chrome(
    account: dict[str, Any],
    *,
    chrome_path: str = "",
    open_url: str = "",
    visible: bool = True,
    _find_chrome_fn: Callable[[str], str] | None = None,
    _is_cdp_reachable_fn: Callable[..., tuple[bool, dict[str, Any]]] | None = None,
    _http_put_json_fn: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Launch Chrome for a managed profile or open a DevMode config window."""
    find_exe = _find_chrome_fn or find_chrome_executable
    check_cdp = _is_cdp_reachable_fn or is_cdp_reachable
    put_json = _http_put_json_fn or _http_put_json

    exe = find_exe(chrome_path)
    if not exe:
        return False, "未找到本机 Chrome 或 Edge 可执行文件，请在设置中指定浏览器路径。"

    port = int(account.get("cdp_port", 9222) or 9222)
    authuser = account.get("authuser")
    target_url = open_url or gemini_app_url(authuser)
    browser_mode = str(account.get("browser_mode", "managed_profile") or "managed_profile")

    if browser_mode == "attach_existing":
        ok_cdp, _ = check_cdp(port)
        if ok_cdp:
            # Open a new tab via CDP without disturbing existing tabs
            try:
                created = create_tab_in_background(
                    port,
                    target_url,
                    background=not visible,
                    timeout=4.0,
                    _http_get_json_fn=None,
                    _http_put_json_fn=put_json,
                )
                if not isinstance(created, dict):
                    raise RuntimeError("create_tab_in_background returned empty")
                if visible:
                    try:
                        restore_chrome_window(port, timeout=2.5)
                    except Exception:
                        pass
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

    ok_cdp, _ = check_cdp(port)
    if ok_cdp:
        if open_url:
            try:
                create_tab_in_background(
                    port,
                    open_url,
                    background=not visible,
                    timeout=4.0,
                    _http_get_json_fn=None,
                    _http_put_json_fn=put_json,
                )
            except Exception:
                pass
        if visible:
            try:
                restore_chrome_window(port, timeout=2.5)
            except Exception:
                pass
            return True, f"已唤起托管 Chrome (CDP:{port}) 窗口"
        return True, f"托管 Chrome (CDP:{port}) 已运行"

    cmd = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-features=CalculateNativeWinOcclusion",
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
        if not visible and hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
            si.wShowWindow = 7  # SW_SHOWMINNOACTIVE: minimized without activating/stealing focus
            popen_kwargs["startupinfo"] = si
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
        ok, _ = check_cdp(port, timeout=1.0)
        if ok:
            if not visible:
                minimize_chrome_window(port, wait_page_sec=1.5, timeout=2.0)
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

    def _create_ws(self, ws_url: str, timeout: float) -> Any:
        return MiniWSClient(ws_url, timeout=timeout)

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        self.ws = self._create_ws(ws_url, timeout=timeout)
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

    def mouse_move(
        self,
        x: float,
        y: float,
        *,
        steps: int = 1,
        event_timeout: float = 2.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """Trusted CDP mouse move with optional multi-step human-like trajectory."""
        tx, ty = float(x), float(y)
        n_steps = max(1, int(steps or 1))
        ev_timeout = max(0.5, float(event_timeout))
        if n_steps > 1 and self._has_mouse_pos:
            sx, sy = self._mouse_x, self._mouse_y
            move_deadline = time.monotonic() + max(1.0, ev_timeout * 2.0)
            for i in range(1, n_steps + 1):
                if i > 1 and time.monotonic() >= move_deadline:
                    self.send(
                        "Input.dispatchMouseEvent",
                        {"type": "mouseMoved", "x": tx, "y": ty},
                        timeout=ev_timeout,
                    )
                    break
                t = i / n_steps
                # Smoothstep easing for natural cursor acceleration/deceleration
                ease = t * t * (3.0 - 2.0 * t)
                cx = sx + (tx - sx) * ease
                cy = sy + (ty - sy) * ease
                self.send(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": cx, "y": cy},
                    timeout=ev_timeout,
                )
                if i < n_steps:
                    sleep_fn(random.uniform(0.008, 0.018))
        else:
            try:
                self.send(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": tx, "y": ty},
                    timeout=ev_timeout,
                )
            except TimeoutError:
                sleep_fn(0.15)
                self.send(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": tx, "y": ty},
                    timeout=ev_timeout,
                )
        self._mouse_x, self._mouse_y = tx, ty
        self._has_mouse_pos = True

    def human_move_and_click(
        self,
        x: float,
        y: float,
        *,
        box: dict[str, float] | None = None,
        steps: int | None = None,
        event_timeout: float = 2.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """Compliant human-paced trajectory move + natural in-box offset click (no instant 0ms teleport)."""
        tx, ty = float(x), float(y)
        ev_timeout = max(0.5, float(event_timeout))
        click_timeout = max(ev_timeout, 3.0)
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
        self.mouse_move(tx, ty, steps=n_steps, event_timeout=ev_timeout, sleep_fn=sleep_fn)
        sleep_fn(random.uniform(0.06, 0.14))
        pressed = False
        try:
            self.send(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": tx, "y": ty, "button": "left", "buttons": 1, "clickCount": 1},
                timeout=click_timeout,
            )
            pressed = True
            sleep_fn(random.uniform(0.025, 0.055))
        finally:
            if pressed:
                try:
                    self.send(
                        "Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": tx, "y": ty, "button": "left", "buttons": 0, "clickCount": 1},
                        timeout=click_timeout,
                    )
                except Exception as exc:
                    sys.stderr.write(f"[cdp_driver] WARN: mouseReleased failed: {exc}\n")

    def trusted_click(
        self,
        x: float,
        y: float,
        *,
        human: bool = True,
        box: dict[str, float] | None = None,
        steps: int | None = None,
        event_timeout: float = 6.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """Dispatch a trusted left click (`buttons: 1` down, `buttons: 0` up)."""
        if human:
            self.human_move_and_click(x, y, box=box, steps=steps, event_timeout=event_timeout, sleep_fn=sleep_fn)
            return
        tx, ty = float(x), float(y)
        ev_timeout = max(0.5, float(event_timeout))
        self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": tx, "y": ty}, timeout=ev_timeout)
        sleep_fn(0.08)
        pressed = False
        try:
            self.send(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": tx, "y": ty, "button": "left", "buttons": 1, "clickCount": 1},
                timeout=ev_timeout,
            )
            pressed = True
            sleep_fn(0.05)
        finally:
            if pressed:
                try:
                    self.send(
                        "Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": tx, "y": ty, "button": "left", "buttons": 0, "clickCount": 1},
                        timeout=ev_timeout,
                    )
                except Exception as exc:
                    sys.stderr.write(f"[cdp_driver] WARN: mouseReleased failed: {exc}\n")
        self._mouse_x, self._mouse_y = tx, ty
        self._has_mouse_pos = True

    def ensure_focus_emulation(self) -> bool:
        """Enable CDP focus emulation so input events succeed even when Chrome is minimized/occluded."""
        if getattr(self, "_focus_emulation_enabled", False):
            return True
        try:
            self.send("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=3.0)
            self._focus_emulation_enabled = True
            return True
        except Exception:
            return False

    def ensure_window_visible(self, *, sleep_fn: Callable[[float], None] = time.sleep) -> bool:
        """Bring tab to front and restore OS-minimized/tiny/hidden browser windows via standard CDP Browser domain."""
        try:
            self.send("Page.bringToFront", timeout=4.0)
        except Exception as exc:
            sys.stderr.write(f"[cdp_driver] WARN: Page.bringToFront failed: {exc}\n")
        try:
            vp = self.eval_js(
                "(() => ({vis: document.visibilityState || '', w: window.innerWidth || 0, h: window.innerHeight || 0}))()",
                await_promise=False,
                timeout=4.0,
            ) or {}
            vis = str(vp.get("vis") or "")
            w = int(vp.get("w") or 0)
            h = int(vp.get("h") or 0)
            if vis != "visible" or w < 300 or h < 300:
                win = self.send("Browser.getWindowForTarget", {}, timeout=4.0) or {}
                wid = win.get("windowId")
                if wid is not None:
                    self.send(
                        "Browser.setWindowBounds",
                        {"windowId": wid, "bounds": {"windowState": "normal"}},
                        timeout=4.0,
                    )
                    sleep_fn(0.25)
                    self.send("Page.bringToFront", timeout=4.0)
                vp2 = self.eval_js(
                    "(() => ({vis: document.visibilityState || ''}))()",
                    await_promise=False,
                    timeout=3.0,
                ) or {}
                vis2 = str(vp2.get("vis") or "")
                if vis2 and vis2 != "visible":
                    if self.ensure_focus_emulation():
                        sys.stderr.write(
                            f"[cdp_driver] WARN: page still not visible after ensure_window_visible (vis={vis2}, focus_emulation=on)\n"
                        )
                    else:
                        sys.stderr.write(
                            f"[cdp_driver] WARN: page still not visible after ensure_window_visible (vis={vis2})\n"
                        )
            return True
        except Exception as exc:
            sys.stderr.write(f"[cdp_driver] WARN: ensure_window_visible failed: {exc}\n")
            return False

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


DEFAULT_MAX_TABS_PER_PORT = 5


def _is_gemini_home_url(url: str) -> bool:
    u = (url or "").strip().lower().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return u.endswith("gemini.google.com/app") or bool(re.search(r"gemini\.google\.com/u/\d+/app$", u))


def _is_gemini_conv_url(url: str) -> bool:
    u = (url or "").strip().lower().split("?", 1)[0].split("#", 1)[0]
    return bool(re.search(r"gemini\.google\.com(?:/u/\d+)?/app/[0-9a-zA-Z_-]+", u))


def _default_close_tab_http(port: int, target_id: str, timeout: float = 2.5) -> bool:
    if not port or int(port) <= 0 or not target_id:
        return False
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{int(port)}/json/close/{target_id}", method="GET")
        with runtime_common.no_proxy_urlopen(req, timeout=min(float(timeout), 2.5)):
            return True
    except Exception:
        return False


def prune_unused_tabs(
    port: int,
    *,
    max_tabs: int = DEFAULT_MAX_TABS_PER_PORT,
    protect_ids: set[str] | None = None,
    protect_urls: set[str] | None = None,
    timeout: float = 4.0,
    _http_get_json_fn: Callable[..., Any] | None = None,
    _close_tab_fn: Callable[[int, str], bool] | None = None,
) -> list[str]:
    """Silently close confirmed disposable tabs so total page tabs stay within `max_tabs`.

    Never brings Chrome to the foreground, never closes the last remaining tab, and never
    touches protected IDs/URLs or non-disposable user sites (e.g. `accounts.google.com`).
    Keeps at most 1 warm `flow.google.com/project/` tab and 1 Gemini home tab when present.
    """
    limit = int(max_tabs or 0)
    if limit <= 0 or not port or int(port) <= 0:
        return []
    get_json = _http_get_json_fn or _http_get_json
    close_fn = _close_tab_fn or (lambda p, tid: _default_close_tab_http(p, tid, timeout=timeout))
    base = f"http://127.0.0.1:{int(port)}"
    try:
        targets = get_json(f"{base}/json/list", timeout=min(float(timeout), 4.0))
    except Exception:
        return []
    if not isinstance(targets, list):
        return []
    pages = [t for t in targets if isinstance(t, dict) and t.get("type") == "page" and t.get("id")]
    if len(pages) <= limit:
        return []

    protected = {str(x) for x in (protect_ids or set()) if x}
    prot_urls = {u.strip() for u in (protect_urls or set()) if u and u.strip()}

    kept_flow_proj = False
    kept_gemini_home = False
    for t in pages:
        tid = str(t.get("id") or "")
        url = str(t.get("url") or "").strip()
        low = url.lower()
        if any(pu in url for pu in prot_urls):
            protected.add(tid)
        if not kept_flow_proj and "flow.google.com/project/" in low:
            protected.add(tid)
            kept_flow_proj = True
        if not kept_gemini_home and _is_gemini_home_url(url):
            protected.add(tid)
            kept_gemini_home = True

    # Chrome returns /json/list most-recently-active first; iterate reversed so oldest go first.
    buckets: list[list[str]] = [[], [], [], []]
    for t in reversed(pages):
        tid = str(t.get("id") or "")
        if tid in protected:
            continue
        url = str(t.get("url") or "").strip()
        low = url.lower()
        if not low or low.startswith("about:blank") or low.startswith("chrome://newtab"):
            buckets[0].append(tid)
        elif _is_gemini_home_url(url):
            buckets[1].append(tid)
        elif _is_gemini_conv_url(url):
            buckets[2].append(tid)
        elif "flow.google.com" in low:
            buckets[3].append(tid)

    closed: list[str] = []
    remaining = len(pages)
    for bucket in buckets:
        for tid in bucket:
            if remaining <= limit or remaining <= 1:
                return closed
            if close_fn(int(port), tid):
                closed.append(tid)
                remaining -= 1
    return closed


def create_tab_in_background(
    port: int,
    url: str,
    *,
    background: bool = True,
    max_tabs: int | None = DEFAULT_MAX_TABS_PER_PORT,
    protect_ids: set[str] | None = None,
    timeout: float = 8.0,
    _http_get_json_fn: Callable[..., Any] | None = None,
    _http_put_json_fn: Callable[..., Any] | None = None,
    _cdp_cls: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Create a browser tab via browser-level CDP `Target.createTarget(background=...)` to avoid popping Chrome on Windows.

    Falls back to HTTP `PUT /json/new?...` only when browser-level WebSocket is unavailable.
    """
    get_json = _http_get_json_fn or _http_get_json
    put_json = _http_put_json_fn or _http_put_json
    client_cls = _cdp_cls or CdpClient
    base = f"http://127.0.0.1:{int(port)}"

    if max_tabs is not None and int(max_tabs) > 0:
        try:
            prune_unused_tabs(
                port,
                max_tabs=max(1, int(max_tabs) - 1),
                protect_ids=protect_ids,
                timeout=min(float(timeout), 4.0),
                _http_get_json_fn=get_json,
            )
        except Exception:
            pass

    # Prefer browser-level Target.createTarget with background=True so Windows does not activate/restore Chrome.
    browser_ws = ""
    try:
        ver = get_json(f"{base}/json/version", timeout=min(float(timeout), 4.0))
        if isinstance(ver, dict):
            browser_ws = str(ver.get("webSocketDebuggerUrl") or "")
    except Exception:
        browser_ws = ""

    if browser_ws:
        browser_cdp = None
        try:
            browser_cdp = client_cls(browser_ws, timeout=float(timeout))
            res = browser_cdp.send(
                "Target.createTarget",
                {"url": url, "background": bool(background)},
                timeout=float(timeout),
            ) or {}
            target_id = str(res.get("targetId") or "") if isinstance(res, dict) else ""
            if target_id:
                deadline = time.time() + min(float(timeout), 2.5)
                while True:
                    targets = get_json(f"{base}/json/list", timeout=min(float(timeout), 4.0))
                    if isinstance(targets, list):
                        for t in targets:
                            if str(t.get("id") or "") == target_id and t.get("webSocketDebuggerUrl"):
                                return t
                    if time.time() >= deadline:
                        break
                    time.sleep(0.1)
                return {
                    "id": target_id,
                    "type": "page",
                    "url": url,
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{int(port)}/devtools/page/{target_id}",
                }
            raise RuntimeError(f"Target.createTarget returned no targetId: {res!r}")
        except Exception as exc:
            sys.stderr.write(
                f"[cdp_protocol] WARN: Target.createTarget(background={bool(background)}) failed ({exc}), "
                "falling back to /json/new\n"
            )
        finally:
            if browser_cdp is not None:
                try:
                    browser_cdp.close()
                except Exception:
                    pass

    enc = urllib.parse.quote(url, safe=":/?&=%")
    created = put_json(f"{base}/json/new?{enc}", timeout=min(float(timeout), 6.0))
    return created if isinstance(created, dict) else None


def find_reusable_gemini_tab(
    port: int,
    *,
    exclude_tab_ids: set[str] | None = None,
    timeout: float = 4.0,
    _http_get_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Find an idle healthy Gemini tab on `port` suitable for SPA-internal New-chat reuse."""
    get_json = _http_get_json_fn or _http_get_json
    try:
        targets = get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=min(float(timeout), 4.0))
    except Exception:
        return None
    if not isinstance(targets, list):
        return None
    excluded = {str(x) for x in (exclude_tab_ids or set()) if x}
    candidates: list[dict[str, Any]] = []
    for t in targets:
        if not isinstance(t, dict) or t.get("type") != "page":
            continue
        tid = str(t.get("id") or "").strip()
        ws = str(t.get("webSocketDebuggerUrl") or "").strip()
        url = str(t.get("url") or "").strip()
        low = url.lower()
        if not tid or not ws or tid in excluded:
            continue
        if "gemini.google.com" not in low:
            continue
        if any(bad in low for bad in ("/sorry/", "accounts.google.com", "about:blank", "chrome://", "flow.google.com")):
            continue
        candidates.append(t)
    # 1. Prefer a blank Gemini home tab
    for t in candidates:
        if is_blank_gemini_home(str(t.get("url") or "")):
            return t
    # 2. Fallback to the oldest healthy conversation tab (/json/list is MRU-first)
    for t in reversed(candidates):
        if _is_gemini_conv_url(str(t.get("url") or "")):
            return t
    return None


def open_or_reuse_gemini_tab(
    port: int,
    authuser: int | None = None,
    *,
    new_chat: bool = True,
    browser_mode: str = "managed_profile",
    force_new_tab: bool = False,
    _http_get_json_fn: Callable[..., Any] | None = None,
    _http_put_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Open or reuse a Gemini tab on the specified CDP port without leaking blank /app tabs.

    When `force_new_tab=True` (used for cold-reset recovery after a stalled Chat turn),
    always opens a clean `/app` tab instead of reusing a potentially dirty tab.
    """
    get_json = _http_get_json_fn or _http_get_json
    put_json = _http_put_json_fn or _http_put_json
    target_url = gemini_app_url(authuser, browser_mode=browser_mode)
    slot_prefix = f"/u/{int(authuser)}/" if (authuser is not None and int(authuser) >= 0) else "/app"
    targets: list[Any] | None = None
    if browser_mode == "managed_profile" and authuser is not None and int(authuser) > 0:
        try:
            raw_t = get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=min(4.0, 2.5))
            if isinstance(raw_t, list):
                targets = raw_t
                has_u0 = any(
                    isinstance(t, dict)
                    and t.get("type") == "page"
                    and (
                        "gemini.google.com/u/0/app" in str(t.get("url") or "").lower()
                        or is_blank_gemini_home(str(t.get("url") or ""))
                        and "/u/" not in str(t.get("url") or "").lower()
                    )
                    for t in targets
                )
                has_cfg_slot = any(
                    isinstance(t, dict)
                    and t.get("type") == "page"
                    and f"gemini.google.com/u/{int(authuser)}/" in str(t.get("url") or "").lower()
                    for t in targets
                )
                if has_u0 and not has_cfg_slot:
                    target_url = "https://gemini.google.com/app"
                    slot_prefix = "/app"
        except Exception:
            targets = None

    if not force_new_tab:
        if targets is None:
            targets = get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=4.0)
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

    created = create_tab_in_background(
        port,
        target_url,
        background=True,
        timeout=5.0,
        _http_get_json_fn=get_json,
        _http_put_json_fn=put_json,
    )
    if not isinstance(created, dict) or not created.get("webSocketDebuggerUrl"):
        raise RuntimeError(f"无法在 CDP:{port} 创建 Gemini 标签页")
    return created


def normalize_gemini_conversation_url(
    conversation_url: str,
    *,
    authuser: int | None = None,
    browser_mode: str = "",
    targets: list[dict[str, Any]] | None = None,
) -> str:
    """Normalize a Gemini conversation URL to match the account's active authuser slot.

    Mirrors `open_or_reuse_gemini_tab`'s managed_profile rule: when a dedicated
    managed profile configured with `authuser > 0` actually runs on `/u/0/` tabs
    only, rewrite the URL to `/u/0/app/<conv_id>` so zero-quota harvest and resume
    do not hit the wrong Google account slot.
    """
    raw = (conversation_url or "").strip()
    if not raw or "gemini.google.com" not in raw.lower():
        return raw
    conv_id = extract_conversation_id(raw)
    if not conv_id:
        return raw

    if browser_mode == "managed_profile":
        if authuser is None or int(authuser) == 0:
            return f"https://gemini.google.com/u/0/app/{conv_id}"
        slot = int(authuser)
        if isinstance(targets, list) and targets:
            has_u0 = any(
                isinstance(t, dict)
                and t.get("type") == "page"
                and (
                    "gemini.google.com/u/0/app" in str(t.get("url") or "").lower()
                    or (
                        is_blank_gemini_home(str(t.get("url") or ""))
                        and "/u/" not in str(t.get("url") or "").lower()
                    )
                )
                for t in targets
            )
            has_cfg_slot = any(
                isinstance(t, dict)
                and t.get("type") == "page"
                and f"gemini.google.com/u/{slot}/" in str(t.get("url") or "").lower()
                for t in targets
            )
            if has_u0 and not has_cfg_slot:
                return f"https://gemini.google.com/u/0/app/{conv_id}"
        return f"https://gemini.google.com/u/{slot}/app/{conv_id}"

    if authuser is not None and int(authuser) >= 0:
        return f"https://gemini.google.com/u/{int(authuser)}/app/{conv_id}"
    return raw


def open_or_attach_conversation_tab(
    port: int,
    conversation_url: str,
    *,
    authuser: int | None = None,
    browser_mode: str = "",
    wait_ready_sec: float = 4.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    _http_get_json_fn: Callable[..., Any] | None = None,
    _http_put_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Attach to an existing Gemini conversation tab matching conversation_url, or open it and wait briefly for target navigation."""
    get_json = _http_get_json_fn or _http_get_json
    put_json = _http_put_json_fn or _http_put_json
    target_id = extract_conversation_id(conversation_url)
    targets = get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=4.0)
    effective_url = normalize_gemini_conversation_url(
        conversation_url,
        authuser=authuser,
        browser_mode=browser_mode,
        targets=targets if isinstance(targets, list) else None,
    )
    expected_slot_match = re.search(r"/u/(\d+)/app/", effective_url)
    expected_slot = f"/u/{expected_slot_match.group(1)}/" if expected_slot_match else ""
    if isinstance(targets, list) and target_id:
        fallback_tab: dict[str, Any] | None = None
        for t in targets:
            u = str(t.get("url", ""))
            if t.get("type") == "page" and target_id in u and t.get("webSocketDebuggerUrl"):
                if expected_slot and expected_slot in u:
                    return t
                if fallback_tab is None:
                    fallback_tab = t
        if fallback_tab is not None:
            return fallback_tab
    created = create_tab_in_background(
        port,
        effective_url,
        background=True,
        timeout=5.0,
        _http_get_json_fn=get_json,
        _http_put_json_fn=put_json,
    )
    if not isinstance(created, dict) or not created.get("webSocketDebuggerUrl"):
        raise RuntimeError(f"无法在 CDP:{port} 打开会话页进行拾取: {effective_url}")
    if target_id and wait_ready_sec > 0:
        deadline = time.time() + float(wait_ready_sec)
        tab_id = str(created.get("id", "") or "")
        while time.time() < deadline:
            cur_u = str(created.get("url", "") or "")
            if target_id in cur_u:
                break
            sleep_fn(0.35)
            try:
                cur_targets = get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=3.0)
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
    _is_cdp_reachable_fn: Callable[..., tuple[bool, dict[str, Any]]] | None = None,
    _is_profile_init_fn: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate whether an account is ready for Mode 2A (MCP Duplex) or needs Mode 2B (Bundle)."""
    check_cdp = _is_cdp_reachable_fn or is_cdp_reachable
    check_prof = _is_profile_init_fn or is_account_profile_initialized
    port = int(account.get("cdp_port", 9222) or 9222)
    authuser = account.get("authuser")
    app_mention = str(account.get("app_mention", "") or "").strip()
    devmode_enabled = bool(account.get("devmode_enabled", False))
    cdp_ok, _ = check_cdp(port, timeout=1.2)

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
        "profile_initialized": check_prof(account),
        "authuser": authuser,
        "devmode_url": gemini_devmode_url(authuser),
        "app_url": gemini_app_url(authuser),
        "app_mention": app_mention,
        "devmode_enabled": devmode_enabled,
        "mcp_ready": mcp_ready,
        "downgrade_reason": downgrade_reason,
    }
