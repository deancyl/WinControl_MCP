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
    subprocess.Popen(cmd, close_fds=True)

    deadline = time.time() + 12.0
    while time.time() < deadline:
        ok, _ = is_cdp_reachable(port, timeout=1.0)
        if ok:
            return True, f"托管 Chrome (CDP:{port}) 启动就绪"
        time.sleep(0.3)
    return False, f"Chrome 已拉起但等待 CDP:{port} 超时（请确认端口未被占用）。"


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
        base = {"key": key}
        if code:
            base["code"] = code
        if windows_vk:
            base["windowsVirtualKeyCode"] = windows_vk
        self.send("Input.dispatchKeyEvent", {"type": "keyDown", **base}, timeout=5.0)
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
# Gemini Web DOM Probe & Automation Helpers
# ---------------------------------------------------------------------------
_PROBE_JS = r"""
(() => {
  const readyState = document.readyState || "";
  const url = location.href || "";
  const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";
  const lowerBody = bodyText.toLowerCase();

  const needsLogin =
    url.includes("accounts.google.com") ||
    lowerBody.includes("sign in") && !document.querySelector("rich-textarea, [contenteditable='true']");
  const hasCaptcha =
    Boolean(document.querySelector("iframe[src*='recaptcha'], #captcha-form")) ||
    lowerBody.includes("verify you are human");

  const inputEl = document.querySelector("rich-textarea .ql-editor, rich-textarea [contenteditable='true'], div[contenteditable='true'][role='textbox']");
  const sendBtn = document.querySelector("button.send-button, button[aria-label*='Send'], button[aria-label*='发送']");
  const stopBtn = document.querySelector("button[aria-label*='Stop'], button[aria-label*='停止'], .stop-icon");

  // Detect active (non-disabled) inline Allow/Deny approval cards
  const cards = Array.from(document.querySelectorAll("remy-confirmation-card-v2, [data-test-id='confirmation-card']"));
  let activeApprovalCard = false;
  for (const c of cards) {
    const btns = Array.from(c.querySelectorAll("button"));
    if (btns.some(b => !b.disabled && b.getAttribute("aria-disabled") !== "true")) {
      activeApprovalCard = true;
      break;
    }
  }

  // Extract latest assistant message preferring inner content containers
  const selectors = ["message-content", "[data-test-id='message-content']", ".model-response-text", "model-response"];
  let lastReply = "";
  let responseCount = 0;
  for (const sel of selectors) {
    const nodes = Array.from(document.querySelectorAll(sel));
    if (nodes.length > 0) {
      responseCount = nodes.length;
      const last = nodes[nodes.length - 1];
      lastReply = (last.innerText || last.textContent || "").trim();
      break;
    }
  }

  // Rate-limit detection
  const rateLimited =
    lowerBody.includes("you've reached your limit") ||
    lowerBody.includes("reached your usage limit") ||
    lowerBody.includes("too many requests") ||
    lowerBody.includes("已达到使用上限");

  return {
    readyState,
    url,
    needsLogin,
    hasCaptcha,
    hasInput: Boolean(inputEl),
    hasSendBtn: Boolean(sendBtn),
    isGenerating: Boolean(stopBtn),
    activeApprovalCard,
    rateLimited,
    responseCount,
    lastReply,
  };
})()
"""


def _select_model_candidates_js(candidates: list[str]) -> str:
    cands_json = json.dumps([c.strip().lower() for c in candidates if c.strip()])
    return f"""
(() => {{
  const cands = {cands_json};
  const picker = document.querySelector("[data-test-id='bard-mode-menu-button'], button.mode-switcher, button[aria-label*='model'], button[aria-label*='模型']");
  if (!picker) return {{ ok: false, reason: "no_picker", visible: [] }};
  const r = picker.getBoundingClientRect();
  return {{
    ok: true,
    pickerPoint: {{ x: r.left + r.width / 2, y: r.top + r.height / 2 }},
    pickerText: (picker.innerText || "").trim(),
    cands
  }};
}})()
"""


def _list_model_options_js() -> str:
    return r"""
(() => {
  const items = Array.from(document.querySelectorAll("[role='menuitem'], [role='option'], button.mat-mdc-menu-item"));
  const seen = new Set();
  const out = [];
  for (const el of items) {
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    const text = (el.innerText || el.textContent || "").trim().replace(/\s+/g, " ");
    if (!text || seen.has(text)) continue;
    seen.add(text);
    const disabled = Boolean(
      el.disabled ||
      el.getAttribute("aria-disabled") === "true" ||
      el.classList.contains("mat-mdc-menu-item-disabled") ||
      el.classList.contains("disabled") ||
      el.querySelector("button[disabled], [aria-disabled='true']")
    );
    out.push({
      text,
      disabled,
      x: rect.left + rect.width / 2,
      y: rect.top + rect.height / 2
    });
  }
  return out;
})()
"""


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


def open_or_reuse_gemini_tab(port: int, authuser: int | None = None, *, new_chat: bool = True) -> dict[str, Any]:
    """Open or reuse a Gemini tab on the specified CDP port without touching other user tabs."""
    target_url = gemini_app_url(authuser)
    slot_prefix = f"/u/{int(authuser)}/" if (authuser is not None and int(authuser) >= 0) else "/app"
    targets = _http_get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=4.0)
    if not isinstance(targets, list):
        targets = []

    if not new_chat:
        for t in targets:
            if t.get("type") == "page" and "gemini.google.com" in str(t.get("url", "")) and slot_prefix in str(t.get("url", "")):
                if t.get("webSocketDebuggerUrl"):
                    return t

    # Reuse an idle fresh /app tab if available, otherwise open a new tab
    for t in targets:
        u = str(t.get("url", "")).rstrip("/")
        if t.get("type") == "page" and u == target_url.rstrip("/") and t.get("webSocketDebuggerUrl"):
            return t

    enc = urllib.parse.quote(target_url, safe=":/?&=%")
    created = _http_put_json(f"http://127.0.0.1:{int(port)}/json/new?{enc}", timeout=5.0)
    if not isinstance(created, dict) or not created.get("webSocketDebuggerUrl"):
        raise RuntimeError(f"无法在 CDP:{port} 创建 Gemini 标签页")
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
        "authuser": authuser,
        "devmode_url": gemini_devmode_url(authuser),
        "app_url": gemini_app_url(authuser),
        "app_mention": app_mention,
        "devmode_enabled": devmode_enabled,
        "mcp_ready": mcp_ready,
        "downgrade_reason": downgrade_reason,
    }


def run_gemini_web_turn(
    *,
    ws_url: str,
    prompt: str,
    nonce: str,
    model_candidates: list[str] | None = None,
    attach_files: list[Path] | None = None,
    timeout_sec: float = 240.0,
    human_grace_sec: float = 120.0,
    poll_external_done: Callable[[], dict[str, Any] | None] | None = None,
    on_awaiting_human: Callable[[str, str, str], None] | None = None,
    on_human_resolved: Callable[[], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Execute one full Gemini Web turn via CDP with approval grace-wait & nonce extraction."""
    cdp = CdpClient(ws_url, timeout=10.0)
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
            probe = cdp.eval_js(_PROBE_JS, await_promise=False, timeout=8.0) or {}
            if probe.get("needsLogin") or probe.get("hasCaptcha"):
                kind = "captcha" if probe.get("hasCaptcha") else "login"
                if on_awaiting_human:
                    on_awaiting_human(kind, "Gemini Web 需要登录或完成人机验证", str(probe.get("url", "")))
                return {
                    "status": "needs_human",
                    "exit_code": 4,
                    "error": f"Gemini Web 需要人工处理 ({kind})",
                    "reply": "",
                    "resolved_model": "",
                }
            if probe.get("hasInput") and probe.get("readyState") in ("interactive", "complete"):
                ready_hits += 1
                if ready_hits >= 2:
                    break
            else:
                ready_hits = 0
            time.sleep(0.4)
        else:
            return {
                "status": "failed",
                "exit_code": 1,
                "error": "等待 Gemini Web 输入框就绪超时 (60s)",
                "reply": "",
                "resolved_model": "",
            }

        # 2. Multi-candidate model selection (filtering disabled/upsell options)
        resolved_model = ""
        if model_candidates:
            sel_info = cdp.eval_js(_select_model_candidates_js(model_candidates), await_promise=False, timeout=6.0) or {}
            if sel_info.get("ok") and sel_info.get("pickerPoint"):
                pt = sel_info["pickerPoint"]
                for cand in model_candidates:
                    cand_l = cand.strip().lower()
                    if not cand_l:
                        continue
                    cdp.mouse_click(float(pt["x"]), float(pt["y"]))
                    time.sleep(0.5)
                    opts = cdp.eval_js(_list_model_options_js(), await_promise=False, timeout=5.0) or []
                    matched = next(
                        (o for o in opts if not o.get("disabled") and cand_l in str(o.get("text", "")).lower()),
                        None,
                    )
                    if matched:
                        cdp.mouse_click(float(matched["x"]), float(matched["y"]))
                        time.sleep(0.4)
                        resolved_model = str(matched.get("text", cand))
                        break
                    # Close menu cleanly before trying next candidate
                    cdp.press_key("Escape", "Escape", 27)
                    time.sleep(0.25)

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
                # Fallback: intercept file chooser and click upload button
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
                        time.sleep(0.2)
                cdp.send("Page.setInterceptFileChooserDialog", {"enabled": False}, timeout=5.0)

            # Wait for preview chips / image decoding (`img.complete && naturalWidth > 0`)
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
                time.sleep(0.4)

        # 4. Focus input box, insert prompt, and submit
        baseline_count = int(probe.get("responseCount", 0) or 0)
        input_pt = cdp.eval_js(
            "(() => { const el = document.querySelector(\"rich-textarea .ql-editor, rich-textarea [contenteditable='true'], div[contenteditable='true'][role='textbox']\"); if (!el) return null; el.focus(); const r = el.getBoundingClientRect(); return {x: r.left+Math.min(40, r.width/2), y: r.top+r.height/2}; })()",
            await_promise=False,
            timeout=5.0,
        )
        if not input_pt:
            return {"status": "failed", "exit_code": 1, "error": "无法定位 Gemini 输入框", "reply": "", "resolved_model": resolved_model}
        cdp.mouse_click(float(input_pt["x"]), float(input_pt["y"]))
        cdp.insert_text(prompt)
        time.sleep(0.3)

        send_pt = cdp.eval_js(
            "(() => { const b = document.querySelector(\"button.send-button, button[aria-label*='Send'], button[aria-label*='发送']\"); if (!b || b.disabled) return null; const r = b.getBoundingClientRect(); return {x: r.left+r.width/2, y: r.top+r.height/2}; })()",
            await_promise=False,
            timeout=5.0,
        )
        if send_pt:
            cdp.mouse_click(float(send_pt["x"]), float(send_pt["y"]))
        else:
            cdp.press_key("Enter", "Enter", 13)

        # 5. Watchdog loop: monitor external MCP closure, nonce delimiters, approval cards, and rate limits
        deadline = time.time() + max(15.0, float(timeout_sec))
        human_wait_started: float | None = None
        last_hb = time.time()
        last_reply = ""
        stable_ticks = 0

        while time.time() < deadline:
            if poll_external_done:
                ext_task = poll_external_done()
                if ext_task:
                    return {
                        "status": ext_task.get("status", "completed"),
                        "exit_code": int(ext_task.get("exit_code", 0)),
                        "reply": ext_task.get("summary", ""),
                        "external_closed": True,
                        "resolved_model": resolved_model,
                    }

            if on_heartbeat and (time.time() - last_hb) >= 5.0:
                on_heartbeat()
                last_hb = time.time()

            st = cdp.eval_js(_PROBE_JS, await_promise=False, timeout=8.0) or {}
            if st.get("rateLimited"):
                return {
                    "status": "rate_limited",
                    "exit_code": 15,
                    "retry_after_sec": 300,
                    "error": "Gemini Web 返回使用限流提示，已记录全局模型冷却。",
                    "reply": str(st.get("lastReply", "")),
                    "resolved_model": resolved_model,
                }

            if st.get("activeApprovalCard") or st.get("needsLogin") or st.get("hasCaptcha"):
                kind = "approval" if st.get("activeApprovalCard") else ("captcha" if st.get("hasCaptcha") else "login")
                if human_wait_started is None:
                    human_wait_started = time.time()
                    if on_awaiting_human:
                        msg = (
                            "Gemini Web 弹出 Allow/Deny 审批卡片，请在浏览器点击确认"
                            if kind == "approval"
                            else f"Gemini Web 需要人工处理 ({kind})"
                        )
                        on_awaiting_human(kind, msg, str(st.get("url", "")))
                if (time.time() - human_wait_started) >= human_grace_sec:
                    return {
                        "status": "needs_human",
                        "exit_code": 4,
                        "error": f"等待人工确认 ({kind}) 超过宽限期 {int(human_grace_sec)}s",
                        "reply": str(st.get("lastReply", "")),
                        "resolved_model": resolved_model,
                    }
                time.sleep(1.0)
                continue
            elif human_wait_started is not None:
                human_wait_started = None
                if on_human_resolved:
                    on_human_resolved()

            cur_reply = str(st.get("lastReply", "") or "")
            has_new_reply = int(st.get("responseCount", 0) or 0) > baseline_count or (cur_reply and cur_reply != last_reply)

            # Check HTML-safe nonce sentinel
            if cur_reply:
                extracted = extract_nonce_result(cur_reply, nonce)
                if extracted is not None and not st.get("isGenerating"):
                    return {
                        "status": "completed",
                        "exit_code": 0,
                        "reply": extracted,
                        "raw_reply": cur_reply,
                        "resolved_model": resolved_model,
                    }

            if has_new_reply and not st.get("isGenerating") and cur_reply:
                if cur_reply == last_reply:
                    stable_ticks += 1
                    if stable_ticks >= 4:
                        return {
                            "status": "completed",
                            "exit_code": 0,
                            "reply": cur_reply,
                            "raw_reply": cur_reply,
                            "resolved_model": resolved_model,
                        }
                else:
                    last_reply = cur_reply
                    stable_ticks = 0

            time.sleep(1.0)

        return {
            "status": "failed",
            "exit_code": 1,
            "error": f"等待 Gemini Web 响应超时 ({int(timeout_sec)}s)",
            "reply": last_reply,
            "resolved_model": resolved_model,
        }
    finally:
        cdp.close()
