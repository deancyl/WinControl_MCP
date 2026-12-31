"""WinControl_MCP v0.3.0 — Zero-Dependency Pure-Python Chrome CDP Driver & Multi-Account Pool.

Supports:
1. Managed isolated Chrome profiles (`%LOCALAPPDATA%\WinControl_MCP\profiles\<id>`)
2. Attaching to an existing main browser with an explicit Google account slot
   (e.g. `authuser=7` -> `https://gemini.google.com/u/7/app` and `/u/7/devmode`)
   without touching any of the user's other tabs.
3. Hardened Gemini Web DOM interaction:
   - HTML-safe nonce delimiters `[[[WC_RESULT_<nonce>]]]` / `[[[END_WC_RESULT_<nonce>]]]`
   - Inner `message-content` / `.model-response-text` precedence over outer `model-response`
   - Disabled/upsell model option filtering & multi-candidate fallback
   - Native file/image attachment via CDP FileChooser interception with `naturalWidth > 0` wait
   - Inline `<remy-confirmation-card-v2>` approval detection + tray grace-wait callback

Low-level CDP/WebSocket/Chrome lifecycle primitives live in `cdp_protocol.py` and
image-generation/media extraction lives in `cdp_media.py`; all public and test-referenced
symbols are re-exported here for full backwards compatibility.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess  # noqa: F401 - kept for test monkey-patching (cdp_driver.subprocess.Popen)
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import cdp_canvas
import cdp_media
import cdp_protocol
import fs_atomic  # noqa: F401
import redaction  # noqa: F401

# Re-export protocol & media constants/functions for full compatibility
from cdp_protocol import (
    CHROME_CANDIDATES,
    CREATE_NO_WINDOW,
    MiniWSClient,
    NO_PROXY_OPENER,
    _BLANK_HOME_RE,
    _CONV_ID_RE,
    _MAX_CDP_EVENTS,
    _NO_PROXY_OPENER,
    _http_get_json,
    _http_put_json,
    _xor_ws_mask,
    bring_chrome_window_to_front,
    default_profiles_dir,
    extract_conversation_id,
    find_chrome_executable,
    find_reusable_gemini_tab,
    gemini_app_url,
    gemini_devmode_url,
    minimize_chrome_window,
    restore_chrome_window,
    gemini_skills_url,
    is_account_profile_initialized,
    is_blank_gemini_home,
    is_cdp_reachable,
)
from cdp_media import (
    IMAGE_EXTS,
    MAX_ATTACH_BYTES,
    _IMAGE_TOOL_WHITELIST_RE,
    _MENU_EXCLUDED_RE,
    _MORE_TOOLS_RE,
    _SOFT_REFUSAL_PATTERNS,
    _UPLOAD_FILES_RE,
    _activate_image_tool_on_page,
    _allocate_unique_image_path,
    _attach_files_to_page,
    _collect_network_image_requests,
    _extract_generated_images_three_track,
    _find_visible_element_point,
    _list_overlay_menu_items,
    _make_turn_result,
    _parse_aspect_ratio,
    _validate_and_save_image_bytes,
    is_soft_refusal_reply,
    validate_attach_files,
)

# Priority order places inner content containers before outer `model-response`
RESPONSE_CONTAINER_SELECTORS: tuple[str, ...] = (
    "message-content",
    "[data-test-id='message-content']",
    ".model-response-text",
    "model-response",
    "[data-test-id='model-response']",
)


class CdpClient(cdp_protocol.CdpClient):
    """High-level synchronous CDP client (honors `cdp_driver.MiniWSClient` test patches)."""

    def _create_ws(self, ws_url: str, timeout: float) -> Any:
        return MiniWSClient(ws_url, timeout=timeout)


def _enable_silent_background_focus(cdp: Any) -> None:
    """Emulate focus on a background or occluded tab without popping/restoring the OS window."""
    if hasattr(cdp, "ensure_focus_emulation"):
        try:
            cdp.ensure_focus_emulation()
            return
        except Exception:
            pass
    try:
        cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=3.0)
    except Exception:
        pass


def launch_account_chrome(
    account: dict[str, Any],
    *,
    chrome_path: str = "",
    open_url: str = "",
    visible: bool = True,
) -> tuple[bool, str]:
    """Launch Chrome for a managed profile or open a DevMode config window."""
    return cdp_protocol.launch_account_chrome(
        account,
        chrome_path=chrome_path,
        open_url=open_url,
        visible=visible,
        _find_chrome_fn=find_chrome_executable,
        _is_cdp_reachable_fn=is_cdp_reachable,
        _http_put_json_fn=_http_put_json,
    )


def open_or_reuse_gemini_tab(
    port: int,
    authuser: int | None = None,
    *,
    new_chat: bool = True,
    browser_mode: str = "managed_profile",
    force_new_tab: bool = False,
) -> dict[str, Any]:
    """Open or reuse a Gemini tab on the specified CDP port without leaking blank /app tabs."""
    return cdp_protocol.open_or_reuse_gemini_tab(
        port,
        authuser,
        new_chat=new_chat,
        browser_mode=browser_mode,
        force_new_tab=force_new_tab,
        _http_get_json_fn=_http_get_json,
        _http_put_json_fn=_http_put_json,
    )


normalize_gemini_conversation_url = cdp_protocol.normalize_gemini_conversation_url


def open_or_attach_conversation_tab(
    port: int,
    conversation_url: str,
    *,
    authuser: int | None = None,
    browser_mode: str = "",
    wait_ready_sec: float = 4.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Attach to an existing Gemini conversation tab matching conversation_url, or open it."""
    return cdp_protocol.open_or_attach_conversation_tab(
        port,
        conversation_url,
        authuser=authuser,
        browser_mode=browser_mode,
        wait_ready_sec=wait_ready_sec,
        sleep_fn=sleep_fn,
        _http_get_json_fn=_http_get_json,
        _http_put_json_fn=_http_put_json,
    )


def probe_account_readiness(
    account: dict[str, Any],
    *,
    tunnel_online: bool,
    public_url: str,
) -> dict[str, Any]:
    """Deterministically evaluate whether an account is ready for Mode 2A (MCP Duplex) or needs Mode 2B (Bundle)."""
    return cdp_protocol.probe_account_readiness(
        account,
        tunnel_online=tunnel_online,
        public_url=public_url,
        _is_cdp_reachable_fn=is_cdp_reachable,
        _is_profile_init_fn=is_account_profile_initialized,
    )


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
    return cdp_media._probe_shadow_tab_for_images(
        cdp_port=cdp_port,
        conversation_url=conversation_url,
        selectors=selectors,
        output_dir=output_dir,
        filename_stem=filename_stem,
        cwd=cwd,
        expected_aspect=expected_aspect,
        prefer_full_size=prefer_full_size,
        cdp_factory=cdp_factory,
        sleep_fn=sleep_fn,
        build_probe_js_fn=_build_probe_js,
        sanitize_reply_fn=sanitize_gemini_dom_text,
        cdp_cls=CdpClient,
    )


def _try_complete_media_turn(
    cdp: Any,
    selectors: dict[str, list[str]],
    **kwargs: Any,
) -> tuple[dict[str, Any] | None, str, int, str, int, float]:
    """Handle media-mode completion (three-track extraction, text-only fail-closed, shadow-tab rescue)."""
    return cdp_media._try_complete_media_turn(
        cdp,
        selectors,
        build_probe_js_fn=_build_probe_js,
        sanitize_reply_fn=sanitize_gemini_dom_text,
        cdp_cls=CdpClient,
        **kwargs,
    )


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

  const hasLoginLink = Boolean(
    document.querySelector("a[href*='accounts.google.com/ServiceLogin'], a[href*='accounts.google.com/v3/signin']")
  );
  const hasVisibleSignInBtn = !inputEl && Array.from(document.querySelectorAll("button, a[role='button'], a")).some((b) => {{
    if (!isVisible(b)) return false;
    const t = ((b.innerText || b.textContent || "") + "").replace(/\\s+/g, " ").trim();
    const aria = (b.getAttribute("aria-label") || "").replace(/\\s+/g, " ").trim();
    const re = /^(sign in|log in|sign in to google|登录|登入|立即登录|使用\\s*google\\s*账号登录)$/i;
    return re.test(t) || re.test(aria);
  }});
  const needsLogin =
    url.includes("accounts.google.com") ||
    (!inputEl && (hasLoginLink || hasVisibleSignInBtn || lowerBody.includes("sign in")));
  const hasCaptcha =
    url.includes("/sorry/") ||
    Boolean(document.querySelector("iframe[src*='recaptcha'], iframe[src*='signin/challenge'], #captcha-form")) ||
    lowerBody.includes("verify you are human") ||
    lowerBody.includes("verify it's you") ||
    lowerBody.includes("异常流量") ||
    lowerBody.includes("unusual traffic") ||
    lowerBody.includes("人机身份验证");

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

  {cdp_canvas.build_reply_text_with_fences_js_fn()}
  let lastReply = "";
  let responseCount = 0;
  for (const q of S.response_containers) {{
    const nodes = Array.from(document.querySelectorAll(q));
    if (nodes.length > 0) {{
      responseCount = nodes.length;
      const last = nodes[nodes.length - 1];
      lastReply = extractReplyWithFences(last);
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
  let canvasVisible = false;
  let canvasTextLen = 0;
  let canvasNodeCount = 0;
  for (const cpSel of (S.canvas_panel || [])) {{
    for (const cp of document.querySelectorAll(cpSel)) {{
      if (isVisible(cp)) {{
        canvasVisible = true;
        canvasTextLen = Math.max(canvasTextLen, (cp.innerText || cp.textContent || "").length);
        canvasNodeCount = Math.max(canvasNodeCount, cp.querySelectorAll("*").length);
      }}
    }}
  }}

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
    canvasVisible,
    canvasTextLen,
    canvasNodeCount,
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
        _enable_silent_background_focus(cdp)
        try:
            cdp.mouse_click(float(target_btn["x"]), float(target_btn["y"]))
        except TimeoutError as exc:
            sys.stderr.write(f"[cdp_driver] WARN: task mode mouse_click timed out, falling back to DOM click: {exc}\n")
            sels_json = json.dumps(selectors.get("ui_mode_buttons") or DEFAULT_SELECTORS["ui_mode_buttons"], ensure_ascii=False)
            try:
                clicked = bool(
                    cdp.eval_js(
                        f"""(() => {{
  const sels = {sels_json};
  const pat = /\\btask\\b|任务/i;
  for (const q of sels) {{
    for (const b of Array.from(document.querySelectorAll(q))) {{
      const r = b.getBoundingClientRect();
      const cs = getComputedStyle(b);
      if (r.width <= 0 || r.height <= 0 || cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") continue;
      if (b.disabled || b.getAttribute("aria-disabled") === "true") continue;
      const text = (b.innerText || b.textContent || "").trim().replace(/\\s+/g, " ");
      if (pat.test(text)) {{ b.click(); return true; }}
    }}
  }}
  return false;
}})()""",
                        await_promise=False,
                        timeout=4.0,
                    )
                )
            except Exception:
                clicked = False
            if not clicked:
                return "chat", "task_switch_unconfirmed"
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
        _enable_silent_background_focus(cdp)
        try:
            cdp.mouse_click(float(target_btn["x"]), float(target_btn["y"]))
            sleep_fn(0.55)
        except TimeoutError as exc:
            sys.stderr.write(f"[cdp_driver] WARN: chat mode mouse_click timed out: {exc}\n")
    return "chat", ""


def _safe_escape_key(cdp: Any) -> None:
    try:
        cdp.press_key("Escape", "Escape", 27)
    except TimeoutError:
        pass


def _safe_dom_click_point(cdp: Any, x: float, y: float) -> bool:
    try:
        return bool(
            cdp.eval_js(
                f"""(() => {{
  const el = document.elementFromPoint({float(x)}, {float(y)});
  if (!el) return false;
  const target = el.closest ? (el.closest("button, [role='menuitem'], [role='menuitemradio'], [role='option'], mat-option") || el) : el;
  try {{ target.focus && target.focus(); }} catch (_) {{}}
  target.click();
  return true;
}})()""",
                await_promise=False,
                timeout=4.0,
            )
        )
    except Exception:
        return False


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

    _enable_silent_background_focus(cdp)
    try:
        cdp.mouse_click(float(pt["x"]), float(pt["y"]))
    except TimeoutError as exc:
        sys.stderr.write(f"[cdp_driver] WARN: model picker mouse_click timed out, falling back to DOM click: {exc}\n")
        if not _safe_dom_click_point(cdp, float(pt["x"]), float(pt["y"])):
            return picker_text, False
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
                    _safe_escape_key(cdp)
                    sleep_fn(0.2)
                    return resolved, False
                return resolved, True
            try:
                cdp.mouse_click(float(matched["x"]), float(matched["y"]))
            except TimeoutError as exc:
                sys.stderr.write(f"[cdp_driver] WARN: model option mouse_click timed out, falling back to DOM click: {exc}\n")
                if not _safe_dom_click_point(cdp, float(matched["x"]), float(matched["y"])):
                    return picker_text, False
            sleep_fn(0.45)
            return resolved, False

    _safe_escape_key(cdp)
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
            _safe_escape_key(cdp)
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
        _enable_silent_background_focus(cdp)
        try:
            cdp.mouse_click(float(pt["x"]), float(pt["y"]))
        except TimeoutError as exc:
            sys.stderr.write(f"[cdp_driver] WARN: thinking picker mouse_click timed out: {exc}\n")
            return ""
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
                _safe_escape_key(cdp)
                sleep_fn(0.2)
                _safe_escape_key(cdp)
                sleep_fn(0.15)
                return lvl
            _enable_silent_background_focus(cdp)
            try:
                cdp.mouse_click(float(it["x"]), float(it["y"]))
            except TimeoutError as exc:
                sys.stderr.write(f"[cdp_driver] WARN: thinking item mouse_click timed out: {exc}\n")
                return ""
            sleep_fn(0.4)
            _safe_escape_key(cdp)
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
        _enable_silent_background_focus(cdp)
        try:
            if hasattr(cdp, "mouse_move"):
                cdp.mouse_move(float(trigger["x"]), float(trigger["y"]))
            else:
                cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": float(trigger["x"]), "y": float(trigger["y"])}, timeout=5.0)
        except TimeoutError as exc:
            sys.stderr.write(f"[cdp_driver] WARN: thinking trigger hover timed out: {exc}\n")
            return ""
        sleep_fn(0.45)
        picked = _try_pick_level()
        if picked:
            return picked

        try:
            cdp.mouse_click(float(trigger["x"]), float(trigger["y"]))
        except TimeoutError as exc:
            sys.stderr.write(f"[cdp_driver] WARN: thinking trigger click timed out: {exc}\n")
            return ""
        sleep_fn(0.45)
        picked = _try_pick_level()
        if picked:
            return picked

    _safe_escape_key(cdp)
    sleep_fn(0.2)
    _safe_escape_key(cdp)
    sleep_fn(0.15)
    return ""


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


def _get_editor_text(cdp: Any, selectors: dict[str, list[str]]) -> str | None:
    """Return stripped editor text if JS returns a string, else None (mock-safe)."""
    s_json = json.dumps(selectors["prompt_input"], ensure_ascii=False)
    try:
        res = cdp.eval_js(
            f"""(() => {{
  const sels = {s_json};
  for (const q of sels) {{
    const el = Array.from(document.querySelectorAll(q)).find(n => {{
      const r = n.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    }});
    if (el) return ((el.innerText || el.textContent || "").replace(/\\u200b/g, ""));
  }}
  return null;
}})()""",
            await_promise=False,
            timeout=3.0,
        )
        return res if isinstance(res, str) else None
    except Exception:
        return None


def _collapse_caret_to_end(cdp: Any, selectors: dict[str, list[str]]) -> None:
    """Focus the editor and collapse the selection caret strictly to the end."""
    s_json = json.dumps(selectors["prompt_input"], ensure_ascii=False)
    try:
        cdp.eval_js(
            f"""(() => {{
  const sels = {s_json};
  for (const q of sels) {{
    const el = Array.from(document.querySelectorAll(q)).find(n => {{
      const r = n.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    }});
    if (!el) continue;
    el.focus();
    const sel = window.getSelection();
    if (sel) {{
      const range = document.createRange();
      range.selectNodeContents(el);
      range.collapse(false);
      sel.removeAllRanges();
      sel.addRange(range);
    }}
    return true;
  }}
  return false;
}})()""",
            await_promise=False,
            timeout=3.0,
        )
    except Exception:
        pass


def _clear_editor_reliably(
    cdp: Any,
    selectors: dict[str, list[str]],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any] | None, str | None]:
    """Clear Quill/contenteditable editor reliably using DOM clear plus CDP Ctrl+A/Backspace fallback."""
    pt = _focus_and_clear_editor(cdp, selectors)
    rem = _get_editor_text(cdp, selectors)
    if not (isinstance(rem, str) and rem.strip()):
        return pt, rem

    # Quill sometimes retains state across DOM mutations; use trusted CDP select-all + Backspace.
    if hasattr(cdp, "press_key"):
        try:
            cdp.press_key("a", "KeyA", 65, modifiers=2)
            cdp.press_key("Backspace", "Backspace", 8)
            sleep_fn(0.12)
        except TypeError:
            pass
        except Exception:
            pass
        rem = _get_editor_text(cdp, selectors)
        if not (isinstance(rem, str) and rem.strip()):
            return pt, rem

        try:
            cdp.press_key("a", "KeyA", 65, modifiers=2)
            cdp.press_key("Delete", "Delete", 46)
            cdp.eval_js(
                "(() => { const el = document.querySelector(\"div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true'], div[role='textbox'][contenteditable='true']\"); if (el) { el.focus(); try { document.execCommand('selectAll', false); document.execCommand('delete', false); } catch (_) {} } })()",
                await_promise=False,
                timeout=3.0,
            )
            sleep_fn(0.12)
        except TypeError:
            pass
        except Exception:
            pass
        rem = _get_editor_text(cdp, selectors)
    return pt, rem


def _insert_mention_and_prompt(
    cdp: Any,
    *,
    selectors: dict[str, list[str]],
    mention_app: str,
    prompt: str,
    use_human_typing: bool = False,
    allow_foreground: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, bool, str]:
    """Two-stage insertion: select @App mention chip first, then insert prompt body.

    Returns: (ok, mention_chip_confirmed, error_msg)
    """
    input_pt = _focus_and_clear_editor(cdp, selectors)
    if not input_pt:
        return False, False, "无法定位 Gemini 输入框"

    def _safe_focus_editor_click(pt: dict[str, Any]) -> None:
        try:
            cdp.mouse_click(float(pt["x"]), float(pt["y"]))
        except TimeoutError as exc:
            sys.stderr.write(f"[cdp_driver] WARN: editor mouse_click timed out, falling back to DOM focus: {exc}\n")
            if allow_foreground and hasattr(cdp, "ensure_window_visible"):
                try:
                    cdp.ensure_window_visible(sleep_fn=sleep_fn)
                except Exception:
                    pass
            else:
                _enable_silent_background_focus(cdp)
            try:
                cdp.eval_js(
                    "(() => { const el = document.querySelector(\"div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true'], div[role='textbox'][contenteditable='true']\"); if (el) el.focus(); })()",
                    await_promise=False,
                    timeout=3.0,
                )
            except Exception:
                pass

    def _safe_click_mention_option(opt_pt: dict[str, Any]) -> bool:
        try:
            cdp.mouse_click(float(opt_pt["x"]), float(opt_pt["y"]))
            return True
        except TimeoutError as exc:
            sys.stderr.write(f"[cdp_driver] WARN: mention option mouse_click timed out, falling back to DOM click: {exc}\n")
            try:
                return bool(
                    cdp.eval_js(
                        f"(() => {{ const el = document.elementFromPoint({float(opt_pt['x'])}, {float(opt_pt['y'])}); if (el) {{ el.click(); return true; }} return false; }})()",
                        await_promise=False,
                        timeout=3.0,
                    )
                )
            except Exception:
                return False

    _safe_focus_editor_click(input_pt)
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
                if _safe_click_mention_option(opt_pt):
                    sleep_fn(0.35)
                    chip_confirmed = True
                break
            sleep_fn(0.25)

        # Attempt 2: two-beat '@' + pause + 'WinControl' (reliably triggers Connectors popup in Task & Chat)
        if not chip_confirmed:
            pt2, rem2 = _clear_editor_reliably(cdp, selectors, sleep_fn=sleep_fn)
            if isinstance(rem2, str) and rem2.strip():
                # Editor refused to clear (Quill retained text): avoid clicking at x+40 or double-inserting '@'
                sys.stderr.write(
                    f"[cdp_driver] WARN: editor not empty before mention retry (len={len(rem2.strip())}); skipping duplicate insert\n"
                )
                _collapse_caret_to_end(cdp, selectors)
            else:
                if pt2:
                    _safe_focus_editor_click(pt2)
                    sleep_fn(0.15)
                cdp.insert_text("@")
                sleep_fn(0.35)
                cdp.insert_text(mention_clean)
                opt_deadline2 = time.time() + 2.4
                while time.time() < opt_deadline2:
                    opt_pt = _find_mention_option(cdp, selectors, mention_clean)
                    if opt_pt:
                        if _safe_click_mention_option(opt_pt):
                            sleep_fn(0.35)
                            chip_confirmed = True
                        break
                    sleep_fn(0.25)

        if not chip_confirmed:
            # Guard against interleaved duplicate @mention (e.g. '@Win@WinControl ... Control')
            cur_txt = _get_editor_text(cdp, selectors)
            m_low = mention_clean.lower()
            if isinstance(cur_txt, str):
                cur_low = cur_txt.lower()
                if cur_low.count(f"@{m_low}") >= 2 or (cur_txt.count("@") >= 2 and m_low in cur_low):
                    _, rem3 = _clear_editor_reliably(cdp, selectors, sleep_fn=sleep_fn)
                    if not (isinstance(rem3, str) and rem3.strip()):
                        cdp.insert_text(f"@{mention_clean}")
                        sleep_fn(0.15)
            # Collapse caret strictly to end before appending separator & body
            _collapse_caret_to_end(cdp, selectors)
            cdp.insert_text(" ")
            sleep_fn(0.15)
        else:
            # Verify chip/text exists, keep caret at end, and append leading space before body
            _collapse_caret_to_end(cdp, selectors)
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
    allow_foreground: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Wait for Send button readiness and run up to 3 Click/Enter attempts with 4-way submission verification."""
    _enable_silent_background_focus(cdp)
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
    mouse_timed_out = False
    for _ in range(3):
        pt = _find_send_button_point(cdp, selectors)
        if pt and not pt.get("disabled") and not mouse_timed_out:
            try:
                cdp.mouse_click(float(pt["x"]), float(pt["y"]))
                sleep_fn(0.95)
                ok_sub, last_st = _is_submitted()
                if ok_sub:
                    return True, last_st
            except TimeoutError as exc:
                mouse_timed_out = True
                sys.stderr.write(
                    f"[cdp_driver] WARN: send mouse_click timed out, falling back to Enter/DOM click: {exc}\n"
                )
                if allow_foreground and hasattr(cdp, "ensure_window_visible"):
                    try:
                        cdp.ensure_window_visible(sleep_fn=sleep_fn)
                    except Exception:
                        pass
                else:
                    _enable_silent_background_focus(cdp)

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
            try:
                cdp.press_key("Enter", "Enter", 13)
            except TimeoutError as exc:
                sys.stderr.write(
                    f"[cdp_driver] WARN: send Enter press_key timed out, jumping to DOM click fallback: {exc}\n"
                )
                break
            sleep_fn(0.95)
            ok_sub, last_st = _is_submitted()
            if ok_sub:
                return True, last_st
            if mouse_timed_out:
                break
        elif mouse_timed_out:
            break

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
      try {{ b.focus && b.focus(); }} catch (_) {{}}
      try {{ b.dispatchEvent(new PointerEvent('pointerdown', {{bubbles: true, cancelable: true}})); }} catch (_) {{}}
      try {{ b.dispatchEvent(new MouseEvent('mousedown', {{bubbles: true, cancelable: true}})); }} catch (_) {{}}
      try {{ b.dispatchEvent(new PointerEvent('pointerup', {{bubbles: true, cancelable: true}})); }} catch (_) {{}}
      try {{ b.dispatchEvent(new MouseEvent('mouseup', {{bubbles: true, cancelable: true}})); }} catch (_) {{}}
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
        for _ in range(8):
            sleep_fn(0.5)
            ok_sub, last_st = _is_submitted()
            if ok_sub:
                return True, last_st

    return False, last_st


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
            err_cd = "captcha" if kind == "captcha" else "needs_login"
            if on_awaiting_human:
                on_awaiting_human(kind, "Gemini Web 需要登录或完成人机验证", str(probe.get("url", "")))
            diag_p = capture_dom_diagnostics(cdp, task_id=task_id, stage=f"init_{kind}", diag_dir=diag_dir)
            return None, {
                "status": "needs_human",
                "exit_code": 4,
                "error_code": err_cd,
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
    tool: str = "none",
    allow_tool_fallback: bool = False,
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

    tool_requested = cdp_canvas.normalize_tool_name(tool)
    tool_used = ""
    tool_fallback_reason = ""
    if not media_mode and tool_requested != "none":
        ok_tool, detail_tool = cdp_canvas.activate_tool_on_page(
            cdp, selectors, tool_requested, sleep_fn=sleep_fn
        )
        if ok_tool:
            tool_used = tool_requested
        else:
            tool_fallback_reason = str(detail_tool or f"{tool_requested}_switch_unconfirmed")

    model_downgraded_reason = detect_model_downgrade_to_auto(model_candidates, resolved_model)
    mode_meta = {
        "resolved_ui_mode": resolved_ui_mode,
        "resolved_model": resolved_model,
        "resolved_thinking_level": resolved_thinking_level,
        "ui_mode_fallback_reason": ui_mode_fallback_reason,
        "model_downgraded_reason": model_downgraded_reason,
        "tool_requested": tool_requested,
        "tool_used": tool_used,
        "tool_fallback_reason": tool_fallback_reason,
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


def _reset_tab_to_new_chat(
    cdp: Any,
    selectors: dict[str, list[str]],
    probe_js: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, dict[str, Any] | None]:
    """Click SPA-internal New chat button on a warm Gemini tab and confirm blank home."""
    sels = list(selectors.get("new_chat_button") or [])
    if not sels:
        return False, None
    sels_js = json.dumps(sels)
    click_js = f"""(() => {{
      const sels = {sels_js};
      for (const s of sels) {{
        const els = document.querySelectorAll(s);
        for (const el of els) {{
          const r = el.getBoundingClientRect();
          const st = window.getComputedStyle(el);
          if (r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none' && !el.disabled && el.getAttribute('aria-disabled') !== 'true') {{
            try {{
              el.dispatchEvent(new PointerEvent('pointerdown', {{bubbles: true, cancelable: true}}));
              el.dispatchEvent(new MouseEvent('mousedown', {{bubbles: true, cancelable: true}}));
              el.dispatchEvent(new PointerEvent('pointerup', {{bubbles: true, cancelable: true}}));
              el.dispatchEvent(new MouseEvent('mouseup', {{bubbles: true, cancelable: true}}));
            }} catch (_) {{}}
            el.click();
            return true;
          }}
        }}
      }}
      return false;
    }})()"""
    try:
        clicked = bool(cdp.eval_js(click_js, await_promise=False, timeout=5.0))
    except Exception:
        clicked = False
    if not clicked:
        return False, None
    deadline = time.time() + 6.0
    while time.time() < deadline:
        sleep_fn(0.4)
        try:
            st = cdp.eval_js(probe_js, await_promise=False, timeout=5.0) or {}
        except Exception:
            continue
        if st.get("needsLogin") or st.get("hasCaptcha"):
            return False, None
        cid = extract_conversation_id(str(st.get("url") or ""))
        if not cid and st.get("hasInput"):
            return True, st
    return False, None


def _prepare_turn_session(
    cdp: Any,
    selectors: dict[str, list[str]],
    probe_js: str,
    *,
    ui_mode: str,
    thinking_level: str,
    model_candidates: list[str] | None,
    attach_files: list[Path] | None,
    strict_non_image_attach: bool = False,
    resume_existing: bool,
    reset_to_new_chat: bool = False,
    expected_conversation_id: str,
    media_mode: bool,
    tool: str = "none",
    allow_tool_fallback: bool = False,
    allow_foreground: bool = False,
    task_id: str,
    diag_dir: Path | None,
    on_mode_resolved: Callable[[dict[str, str]], None] | None,
    on_awaiting_human: Callable[[str, str, str], None] | None,
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, Any] | None, dict[str, str], bool, str, dict[str, Any] | None]:
    """Phase 1 of a Gemini Web turn: enable domains, wait for editor, verify resume guards, configure mode/tool, attach files."""
    cdp.send("Page.enable", timeout=5.0)
    cdp.send("Runtime.enable", timeout=5.0)
    if media_mode:
        try:
            cdp.send("Network.enable", timeout=5.0)
        except Exception:
            pass
    if allow_foreground:
        if hasattr(cdp, "ensure_window_visible"):
            try:
                cdp.ensure_window_visible(sleep_fn=sleep_fn)
            except Exception:
                pass
        else:
            try:
                cdp.send("Page.bringToFront", timeout=5.0)
            except Exception:
                pass
    _enable_silent_background_focus(cdp)

    probe, init_err = _wait_for_editor_ready(
        cdp, probe_js, task_id=task_id, diag_dir=diag_dir, on_awaiting_human=on_awaiting_human, sleep_fn=sleep_fn
    )
    if init_err is not None or probe is None:
        return (
            None,
            {},
            False,
            "",
            init_err or {"status": "failed", "exit_code": 1, "error": "init_failed", "reply": "", "resolved_model": ""},
        )

    if resume_existing:
        probe, res_err = _verify_resume_guards(
            cdp, probe, probe_js, task_id=task_id,
            expected_conversation_id=expected_conversation_id, diag_dir=diag_dir, sleep_fn=sleep_fn,
        )
        if res_err is not None:
            return None, {}, False, "", res_err
    elif reset_to_new_chat and extract_conversation_id(str(probe.get("url") or "")):
        ok_reset, fresh_probe = _reset_tab_to_new_chat(cdp, selectors, probe_js, sleep_fn=sleep_fn)
        if not ok_reset or fresh_probe is None:
            return (
                None,
                {},
                False,
                "",
                {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "warm_tab_reset_failed",
                    "error": "复用标签页切换新对话失败，将自动回退新建标签页",
                    "reply": "",
                    "resolved_model": "",
                },
            )
        probe = fresh_probe

    probe, mode_meta, image_tool_activated, image_tool_detail = _configure_turn_mode_and_image_tool(
        cdp, selectors, probe, probe_js,
        ui_mode=ui_mode, thinking_level=thinking_level, model_candidates=model_candidates,
        resume_existing=resume_existing, media_mode=media_mode,
        tool=tool, allow_tool_fallback=allow_tool_fallback,
        on_mode_resolved=on_mode_resolved, sleep_fn=sleep_fn,
    )

    req_tool = mode_meta.get("tool_requested", "none")
    if not media_mode and req_tool != "none" and not mode_meta.get("tool_used") and not allow_tool_fallback:
        diag_p = capture_dom_diagnostics(
            cdp,
            task_id=task_id,
            stage="tool_switch_unconfirmed",
            diag_dir=diag_dir,
            extra={
                "tool_requested": req_tool,
                "tool_fallback_reason": mode_meta.get("tool_fallback_reason", ""),
            },
        )
        return (
            None,
            mode_meta,
            False,
            "",
            {
                "status": "failed",
                "exit_code": 1,
                "error_code": "tool_switch_unconfirmed",
                "error": f"未能确认开启 Gemini Web 工具 `{req_tool}`（{mode_meta.get('tool_fallback_reason', '')}）。如需自动回退普通模式请传 --allow-tool-fallback。",
                "reply": "",
                "resolved_model": mode_meta.get("resolved_model", ""),
                "resolved_ui_mode": mode_meta.get("resolved_ui_mode", "chat"),
                "resolved_thinking_level": mode_meta.get("resolved_thinking_level", ""),
                "ui_mode_fallback_reason": mode_meta.get("ui_mode_fallback_reason", ""),
                "tool_requested": req_tool,
                "tool_used": "",
                "tool_fallback_reason": mode_meta.get("tool_fallback_reason", ""),
                "diag_path": diag_p,
            },
        )

    # Native file/image attachments via CDP (direct input or Upload & tools -> Upload files + scoped preview wait)
    attach_ok = True
    if attach_files:
        attach_ok = bool(
            _attach_files_to_page(
                cdp,
                selectors,
                attach_files,
                strict_non_image=strict_non_image_attach,
                sleep_fn=sleep_fn,
            )
        )

    return probe, mode_meta, image_tool_activated, image_tool_detail, (None if attach_ok else {"status": "_attach_failed"})


def _retry_submit_once(
    cdp: Any,
    selectors: dict[str, list[str]],
    *,
    allow_foreground: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Best-effort single re-submit when text stays stuck in the editor after initial send."""
    _enable_silent_background_focus(cdp)
    if allow_foreground and hasattr(cdp, "ensure_window_visible"):
        try:
            cdp.ensure_window_visible(sleep_fn=sleep_fn)
        except Exception:
            pass
    pt = _find_send_button_point(cdp, selectors)
    if pt and not pt.get("disabled"):
        try:
            cdp.mouse_click(float(pt["x"]), float(pt["y"]))
            return
        except TimeoutError as exc:
            sys.stderr.write(f"[cdp_driver] WARN: early resubmit mouse_click timed out: {exc}\n")
    try:
        overlay_open = bool(
            cdp.eval_js(
                "(() => Boolean(document.querySelector(\".cdk-overlay-pane [role='option'], .cdk-overlay-pane mat-option, [role='listbox'] [role='option']\")))()",
                await_promise=False,
                timeout=3.0,
            )
        )
        if not overlay_open and hasattr(cdp, "press_key"):
            cdp.eval_js(
                "(() => { const el = document.querySelector(\"div.ql-editor[contenteditable='true'], rich-textarea [contenteditable='true']\"); if (el) el.focus(); })()",
                await_promise=False,
                timeout=3.0,
            )
            cdp.press_key("Enter", "Enter", 13)
            return
    except Exception:
        pass
    try:
        send_sels_json = json.dumps(selectors["send_button"], ensure_ascii=False)
        cdp.eval_js(
            f"""(() => {{
  const sels = {send_sels_json};
  for (const q of sels) {{
    for (const b of Array.from(document.querySelectorAll(q))) {{
      const r = b.getBoundingClientRect();
      const cs = getComputedStyle(b);
      if (r.width <= 0 || r.height <= 0 || cs.display === 'none' || cs.visibility === 'hidden') continue;
      if (b.disabled || b.getAttribute('aria-disabled') === 'true') continue;
      try {{ b.dispatchEvent(new PointerEvent('pointerdown', {{bubbles: true, cancelable: true}})); }} catch (_) {{}}
      try {{ b.dispatchEvent(new MouseEvent('mousedown', {{bubbles: true, cancelable: true}})); }} catch (_) {{}}
      try {{ b.dispatchEvent(new PointerEvent('pointerup', {{bubbles: true, cancelable: true}})); }} catch (_) {{}}
      try {{ b.dispatchEvent(new MouseEvent('mouseup', {{bubbles: true, cancelable: true}})); }} catch (_) {{}}
      b.click();
      return true;
    }}
  }}
  return false;
}})()""",
            await_promise=False,
            timeout=4.0,
        )
    except Exception:
        pass


def _submit_turn_prompt(
    cdp: Any,
    selectors: dict[str, list[str]],
    probe: dict[str, Any],
    probe_js: str,
    mode_meta: dict[str, str],
    *,
    prompt: str,
    mention_app: str,
    resume_existing: bool,
    media_mode: bool,
    allow_foreground: bool = False,
    require_mention_chip: bool = False,
    task_id: str,
    diag_dir: Path | None,
    on_conversation_url: Callable[[str], None] | None,
    on_awaiting_human: Callable[[str, str, str], None] | None = None,
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any] | None]:
    """Phase 2 of a Gemini Web turn: snapshot baselines, insert @mention + prompt, and verify submission."""
    resolved_ui_mode = mode_meta["resolved_ui_mode"]
    resolved_model = mode_meta["resolved_model"]
    resolved_thinking_level = mode_meta["resolved_thinking_level"]
    ui_mode_fallback_reason = mode_meta["ui_mode_fallback_reason"]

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
    baselines = {
        "baseline_count": baseline_count,
        "baseline_users": baseline_users,
        "baseline_img_total": baseline_img_total,
        "baseline_img_srcs": baseline_img_srcs,
        "baseline_reply": baseline_reply,
        "had_conv_id": had_conv_id,
    }

    ok_ins, chip_confirmed, ins_err = _insert_mention_and_prompt(
        cdp,
        selectors=selectors,
        mention_app="" if media_mode else mention_app,
        prompt=prompt,
        use_human_typing=media_mode,
        allow_foreground=allow_foreground,
        sleep_fn=sleep_fn,
    )
    if not ok_ins:
        try:
            st_chk = cdp.eval_js(probe_js, await_promise=False, timeout=5.0) or {}
        except Exception:
            st_chk = {}
        if isinstance(st_chk, dict) and (st_chk.get("needsLogin") or st_chk.get("hasCaptcha")):
            kind = "captcha" if st_chk.get("hasCaptcha") else "login"
            err_cd = "captcha" if kind == "captcha" else "needs_login"
            if on_awaiting_human:
                on_awaiting_human(kind, "Gemini Web 需要登录或完成人机验证", str(st_chk.get("url", "")))
            diag_p = capture_dom_diagnostics(cdp, task_id=task_id, stage=f"insert_{kind}", diag_dir=diag_dir)
            return (
                {},
                baselines,
                "",
                {
                    "status": "needs_human",
                    "exit_code": 4,
                    "error_code": err_cd,
                    "error": f"Gemini Web 需要人工处理 ({kind})",
                    "reply": "",
                    "resolved_model": resolved_model,
                    "resolved_ui_mode": resolved_ui_mode,
                    "resolved_thinking_level": resolved_thinking_level,
                    "ui_mode_fallback_reason": ui_mode_fallback_reason,
                    "diag_path": diag_p,
                },
            )
        diag_p = capture_dom_diagnostics(cdp, task_id=task_id, stage="insert_failed", diag_dir=diag_dir)
        return (
            {},
            baselines,
            "",
            {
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
            },
        )

    baselines["mention_chip_confirmed"] = bool(chip_confirmed)
    if require_mention_chip and (not media_mode) and (mention_app or "").strip() and not chip_confirmed:
        _clear_editor_reliably(cdp, selectors, sleep_fn=sleep_fn)
        diag_p = capture_dom_diagnostics(
            cdp,
            task_id=task_id,
            stage="mcp_extension_not_mounted",
            diag_dir=diag_dir,
            extra={"mention_app": mention_app, "mention_chip_confirmed": False},
        )
        return (
            {},
            baselines,
            "",
            {
                "status": "failed",
                "exit_code": 1,
                "error_code": "mcp_extension_not_mounted",
                "error": f"账号未检测到 @{mention_app} 扩展/连接器挂载，已取消发送",
                "reply": "",
                "mention_chip_confirmed": False,
                "resolved_model": resolved_model,
                "resolved_ui_mode": resolved_ui_mode,
                "resolved_thinking_level": resolved_thinking_level,
                "ui_mode_fallback_reason": ui_mode_fallback_reason,
                "diag_path": diag_p,
            },
        )

    submitted, sub_st = _submit_with_verification(
        cdp,
        selectors=selectors,
        probe_js=probe_js,
        baseline_responses=baseline_count,
        baseline_users=baseline_users,
        had_conv_id=had_conv_id,
        sleep_fn=sleep_fn,
        allow_foreground=allow_foreground,
    )
    if not submitted:
        diag_p = capture_dom_diagnostics(
            cdp,
            task_id=task_id,
            stage="send_not_submitted",
            diag_dir=diag_dir,
            extra={"mention_app": mention_app, "mention_chip_confirmed": chip_confirmed},
        )
        return (
            {},
            baselines,
            "",
            {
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
            },
        )

    reported_conv_url = ""
    cur_u = str(sub_st.get("url", "") or "")
    if extract_conversation_id(cur_u):
        reported_conv_url = cur_u
        if on_conversation_url:
            on_conversation_url(reported_conv_url)

    return sub_st, baselines, reported_conv_url, None


def _handle_turn_human_gate(
    cdp: Any,
    st: dict[str, Any],
    *,
    now: float,
    human_wait_started: float | None,
    human_grace_sec: float,
    st_url: str,
    mode_meta: dict[str, str],
    reported_conv_url: str,
    task_id: str,
    diag_dir: Path | None,
    on_awaiting_human: Callable[[str, str, str], None] | None,
) -> tuple[float, dict[str, Any] | None]:
    """Handle approval card / login / captcha grace wait; returns (human_wait_started, timeout_result_or_None)."""
    kind = "approval" if st.get("activeApprovalCard") else ("captcha" if st.get("hasCaptcha") else "login")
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
        err_cd = "captcha" if kind == "captcha" else ("needs_login" if kind == "login" else "approval_timeout")
        return human_wait_started, {
            "status": "needs_human",
            "exit_code": 4,
            "error_code": err_cd,
            "error": f"等待人工确认 ({kind}) 超过宽限期 {int(human_grace_sec)}s",
            "reply": sanitize_gemini_dom_text(str(st.get("lastReply", ""))),
            "resolved_model": mode_meta["resolved_model"],
            "resolved_ui_mode": mode_meta["resolved_ui_mode"],
            "resolved_thinking_level": mode_meta["resolved_thinking_level"],
            "ui_mode_fallback_reason": mode_meta["ui_mode_fallback_reason"],
            "conversation_url": reported_conv_url,
            "diag_path": diag_p,
        }
    return human_wait_started, None


def _check_chat_pending_stall(
    cdp: Any,
    st: dict[str, Any],
    *,
    now: float,
    start_ts: float,
    chat_pending_stall_sec: float,
    mode_meta: dict[str, str],
    reported_conv_url: str,
    task_id: str,
    diag_dir: Path | None,
    sleep_fn: Callable[[float], None],
) -> dict[str, Any]:
    """Click Stop on a stalled blank Chat turn and return a diagnostic `chat_pending_stall` failure dict."""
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
        extra={"elapsed_sec": round(now - start_ts, 1), "resolved_model": mode_meta["resolved_model"]},
    )
    return {
        "status": "failed",
        "exit_code": 1,
        "error_code": "chat_pending_stall",
        "error": f"Chat 模式等待首字超过 {int(chat_pending_stall_sec)}s 仍停留在空白页且无回复容器（疑似服务端挂起），已提前中止以触发冷重置自愈。",
        "reply": "",
        "resolved_model": mode_meta["resolved_model"],
        "resolved_ui_mode": mode_meta["resolved_ui_mode"],
        "resolved_thinking_level": mode_meta["resolved_thinking_level"],
        "ui_mode_fallback_reason": mode_meta["ui_mode_fallback_reason"],
        "conversation_url": reported_conv_url,
        "diag_path": diag_p,
    }


def _finalize_canvas_and_sources(
    cdp: Any,
    selectors: dict[str, list[str]],
    *,
    result: dict[str, Any],
    mode_meta: dict[str, str],
    tool: str,
    canvas_visible: bool,
    output_dir: Path | None,
    cwd: Path | None,
    artifact_name: str,
    prev_artifact_path: str,
    task_id: str,
    sleep_fn: Callable[[float], None],
) -> dict[str, Any]:
    """Attach tool metadata, harvest Canvas artifacts (with zero-context-echo summary), and DR sources."""
    req_tool = mode_meta.get("tool_requested") or cdp_canvas.normalize_tool_name(tool)
    used_tool = mode_meta.get("tool_used", "")
    fallback_reason = mode_meta.get("tool_fallback_reason", "")
    result["tool_requested"] = req_tool
    result["tool_used"] = used_tool
    result["tool_fallback_reason"] = fallback_reason

    want_canvas = (req_tool == "canvas" or used_tool == "canvas" or (canvas_visible and output_dir is not None))
    if want_canvas and canvas_visible:
        raw_art = cdp_canvas.extract_canvas_artifact_on_page(cdp, selectors, sleep_fn=sleep_fn)
        if raw_art and raw_art.get("content"):
            eff_out = output_dir or (
                (cwd / "outputs" / "wincontrol_canvas") if cwd else (Path(tempfile.gettempdir()) / "wincontrol_canvas")
            )
            stem = artifact_name or task_id or ""
            art_meta = cdp_canvas.save_canvas_artifact(
                str(raw_art["content"]),
                title=str(raw_art.get("title") or "canvas_artifact"),
                fmt=str(raw_art.get("format") or "txt"),
                output_dir=eff_out,
                artifact_name=stem,
                prev_path=prev_artifact_path,
                extraction_method=str(raw_art.get("extraction_method") or "code_view"),
            )
            result["artifacts"] = [art_meta]
            result["reply"] = cdp_canvas.summarize_for_stdout(str(result.get("reply") or ""), result["artifacts"])
            if not used_tool:
                result["tool_used"] = "canvas"

    if req_tool == "deep_research" or used_tool == "deep_research":
        sources = cdp_canvas.extract_grounding_sources_on_page(cdp)
        if sources:
            result["sources"] = sources
    return result


def _poll_turn_until_done(
    cdp: Any,
    selectors: dict[str, list[str]],
    probe_js: str,
    mode_meta: dict[str, str],
    baselines: dict[str, Any],
    sub_st: dict[str, Any],
    *,
    prompt: str,
    nonce: str,
    reported_conv_url: str,
    network_image_requests: list[dict[str, str]],
    image_tool_activated: bool,
    image_tool_detail: str,
    timeout_sec: float,
    idle_timeout_sec: float,
    early_check_sec: float,
    chat_pending_stall_sec: float,
    human_grace_sec: float,
    poll_external_done: Callable[[], dict[str, Any] | None] | None,
    poll_gateway_progress: Callable[[], tuple[float, int, bool]] | None,
    on_conversation_url: Callable[[str], None] | None,
    on_awaiting_human: Callable[[str, str, str], None] | None,
    on_human_resolved: Callable[[], None] | None,
    on_heartbeat: Callable[[], None] | None,
    diag_dir: Path | None,
    task_id: str,
    resume_existing: bool,
    media_mode: bool,
    tool: str = "none",
    artifact_name: str = "",
    prev_artifact_path: str = "",
    output_dir: Path | None,
    filename_stem: str,
    cwd: Path | None,
    expected_aspect: str,
    prefer_full_size: bool,
    shadow_probe_after_sec: float,
    cdp_port: int,
    cdp_factory: Callable[[str], Any] | None,
    sleep_fn: Callable[[float], None],
) -> dict[str, Any]:
    """Phase 3 of a Gemini Web turn: three-source, Task- & Stall- & Image-Aware Watchdog polling loop."""
    resolved_ui_mode = mode_meta["resolved_ui_mode"]
    resolved_model = mode_meta["resolved_model"]
    resolved_thinking_level = mode_meta["resolved_thinking_level"]
    ui_mode_fallback_reason = mode_meta["ui_mode_fallback_reason"]

    baseline_count = baselines["baseline_count"]
    baseline_img_total = baselines["baseline_img_total"]
    baseline_img_srcs = baselines["baseline_img_srcs"]
    baseline_reply = baselines["baseline_reply"]
    had_conv_id = baselines["had_conv_id"]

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
    early_resubmit_at: float | None = None
    last_reply = ""
    stable_ticks = 0
    pending_first_st: dict[str, Any] | None = sub_st if isinstance(sub_st, dict) and sub_st else None
    mention_chip_confirmed = baselines.get("mention_chip_confirmed")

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
                sys.stderr.write(f"[cdp_driver] WARN(poll_gateway_progress): {exc}\n")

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
            last_progress_at = now  # do not trigger idle timeout while waiting on human grace period
            human_wait_started, gate_err = _handle_turn_human_gate(
                cdp, st,
                now=now, human_wait_started=human_wait_started, human_grace_sec=human_grace_sec,
                st_url=st_url, mode_meta=mode_meta, reported_conv_url=reported_conv_url,
                task_id=task_id, diag_dir=diag_dir, on_awaiting_human=on_awaiting_human,
            )
            if gate_err is not None:
                return gate_err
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
        canvas_visible = bool(st.get("canvasVisible"))
        canvas_text_len = int(st.get("canvasTextLen", 0) or 0)
        canvas_node_count = int(st.get("canvasNodeCount", 0) or 0)
        dom_sig = (
            len(raw_reply_str),
            think_len,
            task_steps,
            resp_cnt,
            is_gen,
            new_img_count,
            canvas_visible,
            canvas_text_len,
            canvas_node_count,
        )
        if dom_sig != last_dom_sig:
            last_dom_sig = dom_sig
            last_progress_at = now

        # Guard for Gemini Web Chat + 4 Neon backend <pending-response> stall (tokensave Strategy A)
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
            return _check_chat_pending_stall(
                cdp, st,
                now=now, start_ts=start_ts, chat_pending_stall_sec=chat_pending_stall_sec,
                mode_meta=mode_meta, reported_conv_url=reported_conv_url,
                task_id=task_id, diag_dir=diag_dir, sleep_fn=sleep_fn,
            )

        # Early 12s fast submit-stall probe if neither MCP nor DOM showed any sign of life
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
                _retry_submit_once(cdp, selectors, sleep_fn=sleep_fn)
                early_resubmit_at = now
                last_progress_at = now
                sleep_fn(1.0)
                continue

        # Phase B: if text is still stuck in editor 5s after early resubmit, fast-fail so caller can cold-retry
        if early_resubmit_at is not None and (now - early_resubmit_at) >= 5.0:
            early_resubmit_at = None
            if (
                not is_gen
                and resp_cnt <= baseline_count
                and think_len == 0
                and not last_gw_sig[2]
                and int(st.get("editorTextLen", 0) or 0) > 0
            ):
                diag_p = capture_dom_diagnostics(
                    cdp,
                    task_id=task_id,
                    stage="send_not_submitted",
                    diag_dir=diag_dir,
                    extra={
                        "after_early_resubmit": True,
                        "elapsed_sec": round(now - start_ts, 1),
                    },
                )
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "send_not_submitted",
                    "error": "发送后快速探针确认原文仍滞留输入框且补点发送无效，已提前终止并触发自愈重试（未白等 idle_timeout）。",
                    "reply": last_reply,
                    "resolved_model": resolved_model,
                    "resolved_ui_mode": resolved_ui_mode,
                    "resolved_thinking_level": resolved_thinking_level,
                    "ui_mode_fallback_reason": ui_mode_fallback_reason,
                    "conversation_url": reported_conv_url,
                    "diag_path": diag_p,
                    "mention_chip_confirmed": mention_chip_confirmed,
                }

        is_stale_baseline = bool(resume_existing and baseline_reply and cur_reply == baseline_reply and resp_cnt <= baseline_count)
        last_user_q = str(st.get("lastUserQuery", "") or "").strip()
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

        # Media mode (image_gen) completion path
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
                return _finalize_canvas_and_sources(
                    cdp, selectors,
                    result={
                        "status": "completed",
                        "exit_code": 0,
                        "reply": extracted,
                        "raw_reply": cur_reply,
                        "resolved_model": resolved_model,
                        "resolved_ui_mode": resolved_ui_mode,
                        "resolved_thinking_level": resolved_thinking_level,
                        "ui_mode_fallback_reason": ui_mode_fallback_reason,
                        "conversation_url": reported_conv_url,
                        **({"mention_chip_confirmed": bool(mention_chip_confirmed)} if mention_chip_confirmed is not None else {}),
                    },
                    mode_meta=mode_meta,
                    tool=tool,
                    canvas_visible=canvas_visible,
                    output_dir=output_dir,
                    cwd=cwd,
                    artifact_name=artifact_name,
                    prev_artifact_path=prev_artifact_path,
                    task_id=task_id,
                    sleep_fn=sleep_fn,
                )

        if not media_mode and has_new_reply and not is_gen and cur_reply and not is_task_transitional and not is_stale_baseline:
            if cur_reply == last_reply:
                stable_ticks += 1
                needed_ticks = 2 if (resolved_ui_mode == "task" and has_copy_btn) else (6 if resolved_ui_mode == "task" else 4)
                if stable_ticks >= needed_ticks:
                    return _finalize_canvas_and_sources(
                        cdp, selectors,
                        result={
                            "status": "completed",
                            "exit_code": 0,
                            "reply": cur_reply,
                            "raw_reply": cur_reply,
                            "resolved_model": resolved_model,
                            "resolved_ui_mode": resolved_ui_mode,
                            "resolved_thinking_level": resolved_thinking_level,
                            "ui_mode_fallback_reason": ui_mode_fallback_reason,
                            "conversation_url": reported_conv_url,
                            **({"mention_chip_confirmed": bool(mention_chip_confirmed)} if mention_chip_confirmed is not None else {}),
                        },
                        mode_meta=mode_meta,
                        tool=tool,
                        canvas_visible=canvas_visible,
                        output_dir=output_dir,
                        cwd=cwd,
                        artifact_name=artifact_name,
                        prev_artifact_path=prev_artifact_path,
                        task_id=task_id,
                        sleep_fn=sleep_fn,
                    )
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
    early_check_sec: float = 12.0,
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
    reset_to_new_chat: bool = False,
    expected_conversation_id: str = "",
    media_mode: bool = False,
    tool: str = "none",
    allow_tool_fallback: bool = False,
    artifact_name: str = "",
    prev_artifact_path: str = "",
    output_dir: Path | None = None,
    filename_stem: str = "",
    cwd: Path | None = None,
    expected_aspect: str = "",
    prefer_full_size: bool = True,
    shadow_probe_after_sec: float = 60.0,
    cdp_port: int = 0,
    strict_non_image_attach: bool = False,
    fallback_prompt_body: str = "",
    allow_foreground: bool = False,
    require_mention_chip: bool = False,
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute one resilient Gemini Web turn via CDP (UI mode, model & thinking level, two-stage mention, Task/stall/image-aware Watchdog)."""
    selectors = load_selectors()
    probe_js = _build_probe_js(selectors)
    cdp = cdp_factory(ws_url) if cdp_factory is not None else CdpClient(ws_url, timeout=10.0)
    network_image_requests: list[dict[str, str]] = []
    try:
        try:
            probe, mode_meta, image_tool_activated, image_tool_detail, prep_err = _prepare_turn_session(
                cdp, selectors, probe_js,
                ui_mode=ui_mode, thinking_level=thinking_level, model_candidates=model_candidates,
                attach_files=attach_files, strict_non_image_attach=strict_non_image_attach,
                resume_existing=resume_existing,
                reset_to_new_chat=reset_to_new_chat,
                expected_conversation_id=expected_conversation_id, media_mode=media_mode,
                tool=tool, allow_tool_fallback=allow_tool_fallback,
                allow_foreground=allow_foreground,
                task_id=task_id, diag_dir=diag_dir, on_mode_resolved=on_mode_resolved,
                on_awaiting_human=on_awaiting_human, sleep_fn=sleep_fn,
            )
        except TimeoutError as exc:
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "cdp_renderer_timeout",
                "error": f"后台标签页渲染器响应超时（{exc}）",
                "reply": "",
                "resolved_model": "",
            }
        effective_prompt = prompt
        if isinstance(prep_err, dict) and prep_err.get("status") == "_attach_failed":
            if fallback_prompt_body:
                sys.stderr.write(
                    f"[cdp_driver] WARN: strict non-image attachment failed for task={task_id}; "
                    "falling back to direct prompt injection.\n"
                )
                effective_prompt = fallback_prompt_body
                prep_err = None
            else:
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "attachment_upload_failed",
                    "error": "超长指令附件上传未确认成功，已中止发送以防丢失任务内容。",
                    "reply": "",
                    "resolved_model": "",
                }
        if prep_err is not None or probe is None:
            return prep_err or {"status": "failed", "exit_code": 1, "error": "init_failed", "reply": "", "resolved_model": ""}

        try:
            sub_st, baselines, reported_conv_url, sub_err = _submit_turn_prompt(
                cdp, selectors, probe, probe_js, mode_meta,
                prompt=effective_prompt, mention_app=mention_app, resume_existing=resume_existing,
                media_mode=media_mode, allow_foreground=allow_foreground,
                require_mention_chip=require_mention_chip,
                task_id=task_id, diag_dir=diag_dir,
                on_conversation_url=on_conversation_url,
                on_awaiting_human=on_awaiting_human,
                sleep_fn=sleep_fn,
            )
        except TimeoutError as exc:
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "cdp_renderer_timeout",
                "error": f"后台标签页渲染器响应超时（{exc}）",
                "reply": "",
                "resolved_model": "",
            }
        if sub_err is not None:
            return sub_err

        return _poll_turn_until_done(
            cdp, selectors, probe_js, mode_meta, baselines, sub_st,
            prompt=prompt, nonce=nonce, reported_conv_url=reported_conv_url,
            network_image_requests=network_image_requests,
            image_tool_activated=image_tool_activated, image_tool_detail=image_tool_detail,
            timeout_sec=timeout_sec, idle_timeout_sec=idle_timeout_sec,
            early_check_sec=early_check_sec, chat_pending_stall_sec=chat_pending_stall_sec,
            human_grace_sec=human_grace_sec, poll_external_done=poll_external_done,
            poll_gateway_progress=poll_gateway_progress, on_conversation_url=on_conversation_url,
            on_awaiting_human=on_awaiting_human, on_human_resolved=on_human_resolved,
            on_heartbeat=on_heartbeat, diag_dir=diag_dir, task_id=task_id,
            resume_existing=resume_existing, media_mode=media_mode,
            tool=tool, artifact_name=artifact_name, prev_artifact_path=prev_artifact_path,
            output_dir=output_dir,
            filename_stem=filename_stem, cwd=cwd, expected_aspect=expected_aspect,
            prefer_full_size=prefer_full_size, shadow_probe_after_sec=shadow_probe_after_sec,
            cdp_port=cdp_port, cdp_factory=cdp_factory, sleep_fn=sleep_fn,
        )
    finally:
        cdp.close()


def harvest_gemini_conversation(
    *,
    ws_url: str,
    nonce: str = "",
    wait_finish_sec: float = 60.0,
    media_mode: bool = False,
    tool: str = "none",
    artifact_name: str = "",
    prev_artifact_path: str = "",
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
        last_canvas_visible = False
        stable_ticks = 0
        img_stable_ticks = 0
        last_img_sig = ""
        final_url = ""
        while time.time() < deadline:
            st = cdp.eval_js(probe_js, await_promise=False, timeout=8.0) or {}
            final_url = str(st.get("url", "") or final_url)
            last_canvas_visible = bool(st.get("canvasVisible"))
            if media_mode:
                _collect_network_image_requests(cdp, net_reqs)
            if st.get("needsLogin") or st.get("hasCaptcha"):
                err_cd = "captcha" if st.get("hasCaptcha") else "needs_login"
                return {
                    "ok": False,
                    "status": "needs_human",
                    "exit_code": 4,
                    "error_code": err_cd,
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
                        res = {
                            "ok": True,
                            "status": "completed",
                            "exit_code": 0,
                            "reply": extracted if extracted is not None else cur_reply,
                            "raw_reply": cur_reply,
                            "conversation_url": final_url,
                        }
                        req_tool = cdp_canvas.normalize_tool_name(tool)
                        if last_canvas_visible and (req_tool == "canvas" or output_dir is not None):
                            _finalize_canvas_and_sources(
                                cdp, selectors,
                                result=res,
                                mode_meta={"tool_requested": req_tool, "tool_used": "canvas" if req_tool == "canvas" else "", "tool_fallback_reason": ""},
                                tool=req_tool,
                                canvas_visible=True,
                                output_dir=output_dir,
                                cwd=cwd,
                                artifact_name=artifact_name or filename_stem,
                                prev_artifact_path=prev_artifact_path,
                                task_id=filename_stem or f"harvest_{int(time.time())}",
                                sleep_fn=sleep_fn,
                            )
                        elif req_tool == "deep_research":
                            _finalize_canvas_and_sources(
                                cdp, selectors,
                                result=res,
                                mode_meta={"tool_requested": req_tool, "tool_used": req_tool, "tool_fallback_reason": ""},
                                tool=req_tool,
                                canvas_visible=False,
                                output_dir=output_dir,
                                cwd=cwd,
                                artifact_name=artifact_name or filename_stem,
                                prev_artifact_path=prev_artifact_path,
                                task_id=filename_stem or f"harvest_{int(time.time())}",
                                sleep_fn=sleep_fn,
                            )
                        return res
                else:
                    last_reply = cur_reply
                    stable_ticks = 0
            sleep_fn(1.0)

        if not media_mode and (last_reply or (last_canvas_visible and (cdp_canvas.normalize_tool_name(tool) == "canvas" or output_dir is not None))):
            extracted = extract_nonce_result(last_reply, nonce) if (nonce and last_reply) else None
            res = {
                "ok": True,
                "status": "completed",
                "exit_code": 0,
                "reply": extracted if extracted is not None else last_reply,
                "raw_reply": last_reply,
                "conversation_url": final_url,
            }
            req_tool = cdp_canvas.normalize_tool_name(tool)
            if last_canvas_visible and (req_tool == "canvas" or output_dir is not None):
                _finalize_canvas_and_sources(
                    cdp, selectors,
                    result=res,
                    mode_meta={"tool_requested": req_tool, "tool_used": "canvas" if req_tool == "canvas" else "", "tool_fallback_reason": ""},
                    tool=req_tool,
                    canvas_visible=True,
                    output_dir=output_dir,
                    cwd=cwd,
                    artifact_name=artifact_name or filename_stem,
                    prev_artifact_path=prev_artifact_path,
                    task_id=filename_stem or f"harvest_{int(time.time())}",
                    sleep_fn=sleep_fn,
                )
            elif req_tool == "deep_research":
                _finalize_canvas_and_sources(
                    cdp, selectors,
                    result=res,
                    mode_meta={"tool_requested": req_tool, "tool_used": req_tool, "tool_fallback_reason": ""},
                    tool=req_tool,
                    canvas_visible=False,
                    output_dir=output_dir,
                    cwd=cwd,
                    artifact_name=artifact_name or filename_stem,
                    prev_artifact_path=prev_artifact_path,
                    task_id=filename_stem or f"harvest_{int(time.time())}",
                    sleep_fn=sleep_fn,
                )
            return res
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
