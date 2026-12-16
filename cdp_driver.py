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
import hashlib
import json
import os
import re
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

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
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x8A, 0x80 | len(payload)]) + mask
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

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
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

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


class CdpClient:
    """High-level synchronous CDP command/event client."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        self.ws = MiniWSClient(ws_url, timeout=timeout)
        self._next_id = 1
        self.events: list[dict[str, Any]] = []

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

    def mouse_move(self, x: float, y: float) -> None:
        """Trusted CDP mouse move (used for submenu hover such as Thinking level)."""
        try:
            self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=10.0)
        except TimeoutError:
            time.sleep(0.15)
            self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=10.0)

    def mouse_click(self, x: float, y: float) -> None:
        """Trusted CDP mouse click with single non-mutating mouseMoved retry."""
        try:
            self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=10.0)
        except TimeoutError:
            time.sleep(0.15)
            self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=10.0)
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
            timeout=10.0,
        )
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
            timeout=10.0,
        )

    def press_key(self, key: str, code: str = "", windows_vk: int = 0) -> None:
        base: dict[str, Any] = {"key": key}
        if code:
            base["code"] = code
        if windows_vk:
            base["windowsVirtualKeyCode"] = windows_vk
        down_params = {"type": "keyDown", **base}
        if key == "Enter":
            down_params["text"] = "\r"
            down_params["unmodifiedText"] = "\r"
        self.send("Input.dispatchKeyEvent", down_params, timeout=5.0)
        self.send("Input.dispatchKeyEvent", {"type": "keyUp", **base}, timeout=5.0)

    def insert_text(self, text: str) -> None:
        self.send("Input.insertText", {"text": text}, timeout=10.0)

    def pop_event(self, method: str) -> dict[str, Any] | None:
        for i, ev in enumerate(self.events):
            if ev.get("method") == method:
                return self.events.pop(i)
        return None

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
        if re.match(r"^(?:`{3,}|~{3,})", t):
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
        if re.match(r"^#{1,6}\s+", t) or t.startswith("```") or t.startswith("<<<"):
            break
        if _DOM_NOISE_LINE_RE.match(t) or _DOM_TASK_STEP_RE.match(t):
            start += 1
            skipped_noise += 1
            removed_any = True
            continue
        if skipped_noise > 0 and re.match(r"^[a-zA-Z0-9_.-]+\.(?:zip|md|txt|json|py|ts|js)$", t, re.IGNORECASE):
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
        except Exception:
            pass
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

  const rateLimited =
    lowerBody.includes("you've reached your limit") ||
    lowerBody.includes("reached your usage limit") ||
    lowerBody.includes("too many requests") ||
    lowerBody.includes("已达到使用上限");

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
    "neon": ("neon", "deeper analysis", "4 neon"),
    "deeper analysis": ("deeper analysis", "neon", "4 neon"),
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
        if not any(tok in tl for tok in ("neon", "hydrogen", "auto", "gemini", "flash", "pro")):
            return False
    if cl in tl:
        return True
    for alias in _MODEL_ALIAS_TOKENS.get(cl, ()):
        if alias in tl:
            return True
    return False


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
        cdp.insert_text(body)
    sleep_fn(0.35)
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
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute one resilient Gemini Web turn via CDP (UI mode, model & thinking level, two-stage mention, Task/stall-aware Watchdog)."""
    selectors = load_selectors()
    probe_js = _build_probe_js(selectors)
    cdp = cdp_factory(ws_url) if cdp_factory is not None else CdpClient(ws_url, timeout=10.0)
    reported_conv_url = ""
    try:
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)
        try:
            cdp.send("Page.bringToFront", timeout=5.0)
        except Exception:
            pass

        # 1. Wait for 2 consecutive responsive probes once interactive/complete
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
                return {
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
                    break
            else:
                ready_hits = 0
            sleep_fn(0.4)
        else:
            diag_p = capture_dom_diagnostics(cdp, task_id=task_id, stage="init_timeout", diag_dir=diag_dir)
            return {
                "status": "failed",
                "exit_code": 1,
                "error": "等待 Gemini Web 输入框就绪超时 (60s)",
                "reply": "",
                "resolved_model": "",
                "diag_path": diag_p,
            }

        # 1b. Resume guards: verify target conversation ID and ensure page is not currently busy generating
        if resume_existing:
            exp_cid = (expected_conversation_id or "").strip()
            if exp_cid:
                cur_cid = str(probe.get("conversationId") or extract_conversation_id(str(probe.get("url", ""))) or "")
                if cur_cid != exp_cid:
                    # Wait briefly for SPA route to finish updating before failing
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
                    return {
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
                    return {
                        "status": "failed",
                        "exit_code": 1,
                        "error_code": "conversation_busy",
                        "error": "原会话当前仍在生成中（Stop 按钮活跃），请稍后再执行续聊或先用 harvest 拾取结果。",
                        "reply": "",
                        "resolved_model": "",
                        "diag_path": diag_p,
                    }

        # 2. Strict sequence: (a) wait hydration if needed -> (b) Chat/Task toggle -> (c) Model -> (d) Thinking level (Chat only)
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
                    cdp,
                    probe_js,
                    need_picker=need_picker,
                    need_toggle=need_toggle,
                    sleep_fn=sleep_fn,
                    timeout_sec=8.0,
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
                    cdp,
                    selectors,
                    model_candidates,
                    sleep_fn=sleep_fn,
                    keep_menu_open=want_thinking,
                )

            if want_thinking:
                resolved_thinking_level = _select_thinking_level_on_page(
                    cdp,
                    selectors,
                    requested_thinking,
                    menu_already_open=menu_open_for_thinking,
                    sleep_fn=sleep_fn,
                )
            elif resolved_ui_mode == "task":
                resolved_thinking_level = "task_native"

        if on_mode_resolved:
            try:
                on_mode_resolved({
                    "resolved_ui_mode": resolved_ui_mode,
                    "resolved_model": resolved_model,
                    "resolved_thinking_level": resolved_thinking_level,
                    "ui_mode_fallback_reason": ui_mode_fallback_reason,
                })
            except Exception:
                pass

        # 3. Native file/image attachments via CDP DOM.setFileInputFiles
        if attach_files:
            file_paths = [str(p.resolve()) for p in attach_files]
            has_image = any(p.suffix.lower() in IMAGE_EXTS for p in attach_files)
            doc = cdp.send("DOM.getDocument", {"depth": -1}, timeout=8.0)
            root_id = doc.get("root", {}).get("nodeId", 0)
            q = cdp.send("DOM.querySelector", {"nodeId": root_id, "selector": "input[type='file']"}, timeout=5.0)
            node_id = q.get("nodeId", 0)
            if node_id:
                cdp.send("DOM.setFileInputFiles", {"nodeId": node_id, "files": file_paths}, timeout=10.0)
            else:
                cdp.send("Page.setInterceptFileChooserDialog", {"enabled": True}, timeout=5.0)
                upload_pt = cdp.eval_js(
                    "(() => { const b = document.querySelector(\"button[aria-label*='Upload'], button[aria-label*='上传'], button[aria-label*='Add file']\"); if (!b) return null; const r = b.getBoundingClientRect(); return {x: r.left+r.width/2, y: r.top+r.height/2}; })()",
                    await_promise=False,
                    timeout=5.0,
                )
                if upload_pt:
                    cdp.mouse_click(float(upload_pt["x"]), float(upload_pt["y"]))
                    ev_deadline = time.time() + 5.0
                    while time.time() < ev_deadline:
                        ev = cdp.pop_event("Page.fileChooserOpened")
                        if ev:
                            backend_id = ev.get("params", {}).get("backendNodeId")
                            if backend_id:
                                cdp.send("DOM.setFileInputFiles", {"backendNodeId": backend_id, "files": file_paths}, timeout=10.0)
                            break
                        sleep_fn(0.2)
                cdp.send("Page.setInterceptFileChooserDialog", {"enabled": False}, timeout=5.0)

            att_deadline = time.time() + 25.0
            while time.time() < att_deadline:
                ok_img = cdp.eval_js(
                    f"""(() => {{
                      const loading = document.querySelector(".upload-spinner, mat-progress-bar, [aria-busy='true']");
                      if (loading) return false;
                      if ({'true' if has_image else 'false'}) {{
                        const imgs = Array.from(document.querySelectorAll("img"));
                        return imgs.some(i => i.complete && i.naturalWidth > 0);
                      }}
                      return true;
                    }})()""",
                    await_promise=False,
                    timeout=5.0,
                )
                if ok_img:
                    break
                sleep_fn(0.4)

        # 4. Two-stage @Mention chip insertion + 4-way verified submission with 3 retries
        baseline_count = int(probe.get("responseCount", 0) or 0)
        baseline_users = int(probe.get("userCount", 0) or 0)
        baseline_reply = sanitize_gemini_dom_text(str(probe.get("lastReply", "") or "")) if resume_existing else ""
        had_conv_id = bool(probe.get("conversationId") or extract_conversation_id(str(probe.get("url", ""))))

        ok_ins, chip_confirmed, ins_err = _insert_mention_and_prompt(
            cdp,
            selectors=selectors,
            mention_app=mention_app,
            prompt=prompt,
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

        # 5. Three-source, Task- & Stall-Aware Watchdog (DOM + Task steps + MCP gateway progress)
        start_ts = time.time()
        deadline = start_ts + max(15.0, float(timeout_sec))
        effective_idle = max(20.0, float(idle_timeout_sec))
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
                    ext_status = str(ext_task.get("status", "completed"))
                    ext_summary = str(ext_task.get("summary", "") or "")
                    web_full = sanitize_gemini_dom_text(last_reply)
                    # If Gemini called win_report_task_done BEFORE finishing its rich web reply
                    # (leaving report_path with only a short summary), briefly wait for the web
                    # response to settle so the full Markdown report is captured too.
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
                        # If win_report_task_done already delivered a comprehensive report (>=1200 chars),
                        # finish immediately without blocking 25-45s on Gemini's post-tool confirmation bubble.
                        if existing_len < 600:
                            need_web_enrich = True
                        elif existing_len < 1200 and existing_len <= len(ext_summary) + 120:
                            need_web_enrich = True
                            enrich_grace = 5.0
                            enrich_need_ticks = 1

                    if need_web_enrich:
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
                        web_full = best_web

                    return {
                        "status": ext_status,
                        "exit_code": int(ext_task.get("exit_code", 0)),
                        "reply": ext_summary,
                        "raw_reply": web_full,
                        "external_closed": True,
                        "external_task": ext_task,
                        "resolved_model": resolved_model,
                        "resolved_ui_mode": resolved_ui_mode,
                        "resolved_thinking_level": resolved_thinking_level,
                        "ui_mode_fallback_reason": ui_mode_fallback_reason,
                        "conversation_url": reported_conv_url,
                    }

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
                except Exception:
                    pass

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
            dom_sig = (len(raw_reply_str), think_len, task_steps, resp_cnt, is_gen)
            if dom_sig != last_dom_sig:
                last_dom_sig = dom_sig
                last_progress_at = now

            # Guard for Gemini Web Chat + 4 Neon backend <pending-response> stall (tokensave Strategy A):
            # If a brand-new Chat turn has 0 response containers, no /app/<id>, and no MCP start for >=90s,
            # click Stop and return chat_pending_stall early for clean cold-reset escalation.
            if (
                resolved_ui_mode == "chat"
                and not had_conv_id
                and not reported_conv_url
                and resp_cnt <= baseline_count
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

            # Check HTML-safe nonce sentinel
            if cur_reply and not is_task_transitional and not is_stale_baseline and not is_foreign_session:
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

            if has_new_reply and not is_gen and cur_reply and not is_task_transitional and not is_stale_baseline:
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
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Zero-quota harvest: read the latest reply from an existing Gemini conversation tab without sending a new prompt."""
    selectors = load_selectors()
    probe_js = _build_probe_js(selectors)
    cdp = cdp_factory(ws_url) if cdp_factory is not None else CdpClient(ws_url, timeout=10.0)
    try:
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)

        deadline = time.time() + max(5.0, float(wait_finish_sec))
        last_reply = ""
        stable_ticks = 0
        final_url = ""
        while time.time() < deadline:
            st = cdp.eval_js(probe_js, await_promise=False, timeout=8.0) or {}
            final_url = str(st.get("url", "") or final_url)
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
            if cur_reply and not is_gen:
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

        if last_reply:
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
            "error": "未在目标会话页读到有效助手回复（可能页面尚未加载完或未产生回复）。",
            "conversation_url": final_url,
        }
    finally:
        cdp.close()
