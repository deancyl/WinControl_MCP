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
# Pure-CSS Multi-Candidate Selectors & Gemini Web DOM Helpers (v0.3.3)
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
        "[role='listbox'] [role='option']",
        ".cdk-overlay-pane [role='option']",
        ".cdk-overlay-pane mat-option",
        ".cdk-overlay-pane button[role='menuitem']",
        "mat-option",
    ],
}

_CONV_ID_RE = re.compile(r"/app/([a-zA-Z0-9_-]{8,})")
_BLANK_HOME_RE = re.compile(r"^https://gemini\.google\.com(/u/\d+)?/app/?(\?.*)?$", re.IGNORECASE)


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
  for (const q of S.user_queries) {{
    const nodes = Array.from(document.querySelectorAll(q));
    if (nodes.length > 0) {{
      userCount = nodes.length;
      break;
    }}
  }}

  let thinkingTextLen = 0;
  for (const q of S.thinking_indicators) {{
    const nodes = Array.from(document.querySelectorAll(q));
    for (const n of nodes) {{
      thinkingTextLen += ((n.innerText || n.textContent || "").trim().length);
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
    editorTextLen,
    hasSendBtn: Boolean(sendBtn),
    sendEnabled,
    isGenerating: Boolean(stopBtn),
    activeApprovalCard,
    rateLimited,
    responseCount,
    userCount,
    thinkingTextLen,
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


def open_or_reuse_gemini_tab(
    port: int,
    authuser: int | None = None,
    *,
    new_chat: bool = True,
    browser_mode: str = "managed_profile",
) -> dict[str, Any]:
    """Open or reuse a Gemini tab on the specified CDP port without leaking blank /app tabs."""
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


def open_or_attach_conversation_tab(port: int, conversation_url: str) -> dict[str, Any]:
    """Attach to an existing Gemini conversation tab matching conversation_url, or open it for zero-quota harvest."""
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


def _find_mention_option(cdp: Any, selectors: dict[str, list[str]], mention_app: str) -> dict[str, Any] | None:
    s_json = json.dumps(selectors["mention_options"], ensure_ascii=False)
    m_json = json.dumps(mention_app.strip().lstrip("@").lower(), ensure_ascii=False)
    js = f"""
(() => {{
  const sels = {s_json};
  const needle = {m_json};
  for (const q of sels) {{
    const opts = Array.from(document.querySelectorAll(q));
    for (const o of opts) {{
      const r = o.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      const txt = (o.innerText || o.textContent || "").trim().toLowerCase();
      if (txt && txt.includes(needle)) {{
        return {{ x: r.left + r.width / 2, y: r.top + r.height / 2, text: txt.slice(0, 80) }};
      }}
    }}
  }}
  return null;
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
        cdp.insert_text(f"@{mention_clean}")
        opt_deadline = time.time() + 3.5
        while time.time() < opt_deadline:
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

        # Fallback: focus editor and press Enter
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

    return False, last_st


def run_gemini_web_turn(
    *,
    ws_url: str,
    prompt: str,
    nonce: str,
    mention_app: str = "",
    model_candidates: list[str] | None = None,
    attach_files: list[Path] | None = None,
    timeout_sec: float = 240.0,
    idle_timeout_sec: float = 90.0,
    early_check_sec: float = 25.0,
    human_grace_sec: float = 120.0,
    poll_external_done: Callable[[], dict[str, Any] | None] | None = None,
    poll_gateway_progress: Callable[[], tuple[float, int, bool]] | None = None,
    on_conversation_url: Callable[[str], None] | None = None,
    on_awaiting_human: Callable[[str, str, str], None] | None = None,
    on_human_resolved: Callable[[], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    diag_dir: Path | None = None,
    task_id: str = "",
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute one resilient Gemini Web turn via CDP (two-stage mention, 4-way submit verify, dual timeout & diagnostics)."""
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
                    sleep_fn(0.5)
                    opts = cdp.eval_js(_list_model_options_js(), await_promise=False, timeout=5.0) or []
                    matched = next(
                        (o for o in opts if not o.get("disabled") and cand_l in str(o.get("text", "")).lower()),
                        None,
                    )
                    if matched:
                        cdp.mouse_click(float(matched["x"]), float(matched["y"]))
                        sleep_fn(0.4)
                        resolved_model = str(matched.get("text", cand))
                        break
                    cdp.press_key("Escape", "Escape", 27)
                    sleep_fn(0.25)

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
                "diag_path": diag_p,
            }

        # Record conversation URL immediately if already navigated
        cur_u = str(sub_st.get("url", "") or "")
        if extract_conversation_id(cur_u):
            reported_conv_url = cur_u
            if on_conversation_url:
                on_conversation_url(reported_conv_url)

        # 5. Dual-source, dual-timeout Watchdog (DOM + MCP gateway progress)
        start_ts = time.time()
        deadline = start_ts + max(15.0, float(timeout_sec))
        effective_idle = max(20.0, float(idle_timeout_sec))
        human_wait_started: float | None = None
        last_hb = start_ts
        last_progress_at = start_ts
        last_dom_sig: tuple[Any, ...] = (0, 0, baseline_count, False)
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
                    web_full = last_reply
                    # If Gemini called win_report_task_done BEFORE finishing its rich web reply
                    # (leaving report_path with only a short summary), briefly wait for the web
                    # response to settle so the full Markdown report is captured too.
                    need_web_enrich = False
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
                        if existing_len < 600 or existing_len <= len(ext_summary) + 120:
                            need_web_enrich = True

                    if need_web_enrich:
                        enrich_deadline = time.time() + 30.0
                        enrich_stable = 0
                        best_web = web_full
                        while time.time() < enrich_deadline:
                            est = cdp.eval_js(probe_js, await_promise=False, timeout=6.0) or {}
                            e_url = str(est.get("url", "") or "")
                            if not reported_conv_url and extract_conversation_id(e_url):
                                reported_conv_url = e_url
                                if on_conversation_url:
                                    on_conversation_url(reported_conv_url)
                            e_rep = str(est.get("lastReply", "") or "")
                            e_gen = bool(est.get("isGenerating"))
                            if e_rep and len(e_rep) >= len(best_web):
                                if e_rep == best_web and not e_gen:
                                    enrich_stable += 1
                                    if enrich_stable >= 2:
                                        break
                                else:
                                    best_web = e_rep
                                    enrich_stable = 0
                            elif not e_gen:
                                enrich_stable += 1
                                if enrich_stable >= 2:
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
                    "error": "Gemini Web 返回使用限流提示，已记录全局模型冷却。",
                    "reply": str(st.get("lastReply", "")),
                    "resolved_model": resolved_model,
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
                        "reply": str(st.get("lastReply", "")),
                        "resolved_model": resolved_model,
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

            cur_reply = str(st.get("lastReply", "") or "")
            resp_cnt = int(st.get("responseCount", 0) or 0)
            think_len = int(st.get("thinkingTextLen", 0) or 0)
            is_gen = bool(st.get("isGenerating"))
            dom_sig = (len(cur_reply), think_len, resp_cnt, is_gen)
            if dom_sig != last_dom_sig:
                last_dom_sig = dom_sig
                last_progress_at = now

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

            has_new_reply = resp_cnt > baseline_count or (cur_reply and cur_reply != last_reply)

            # Check HTML-safe nonce sentinel
            if cur_reply:
                extracted = extract_nonce_result(cur_reply, nonce)
                if extracted is not None and not is_gen:
                    return {
                        "status": "completed",
                        "exit_code": 0,
                        "reply": extracted,
                        "raw_reply": cur_reply,
                        "resolved_model": resolved_model,
                        "conversation_url": reported_conv_url,
                    }

            if has_new_reply and not is_gen and cur_reply:
                if cur_reply == last_reply:
                    stable_ticks += 1
                    if stable_ticks >= 4:
                        return {
                            "status": "completed",
                            "exit_code": 0,
                            "reply": cur_reply,
                            "raw_reply": cur_reply,
                            "resolved_model": resolved_model,
                            "conversation_url": reported_conv_url,
                        }
                else:
                    last_reply = cur_reply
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
            cur_reply = str(st.get("lastReply", "") or "")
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
