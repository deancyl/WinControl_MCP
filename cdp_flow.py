"""Compliant pure-CDP UI automation driver for Google Flow (https://flow.google.com/).

Supports:
- Image generation (default: Nano Banana 3, x1, 0 credits) with automatic fallback error codes.
- Video generation (Veo 3.1 - Lite / Omni 1.2 Flash, Frames & Ingredients) with strict credit
  budget guards (`max_credits`, `confirm_before_spend`, `confirm_credits`, `no_spend`).
- 4-state billing-safe submit machine (`NOT_SENT`, `ACCEPTED`, `REFUSED_NOT_BILLED`, `INDETERMINATE`):
  once `Start generation` is clicked, state transitions to `INDETERMINATE` and NEVER auto-retries.

Pure stdlib + `cdp_protocol`, `cdp_media`, `fs_atomic`, `redaction`, `runtime_common`.
Zero external browser drivers, zero Cookie decryption, zero reCAPTCHA minting, zero private RPC replay.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

import cdp_media
import cdp_protocol
import fs_atomic
import redaction  # noqa: F401 - available for caller/extension validation
import runtime_common  # noqa: F401


class SubmitState:
    """Billing-safe 4-state submission lifecycle (never retry once INDETERMINATE)."""

    NOT_SENT = "NotSent"
    ACCEPTED = "Accepted"
    REFUSED_NOT_BILLED = "RefusedNotBilled"
    INDETERMINATE = "Indeterminate"


FALLBACK_ELIGIBLE_ERROR_CODES: frozenset[str] = frozenset({
    "flow_geo_blocked",
    "flow_auth_required",
    "flow_quota_exhausted",
    "flow_ui_unavailable",
    "flow_submit_not_accepted",
})

# Friendly preset code -> UI model label mapping
FLOW_VIDEO_MODEL_UI_MAP: dict[str, tuple[str, str]] = {
    "veo_3_1_lite": ("Veo 3.1 - Lite", "720p"),
    "omni_1_2_flash_720p": ("Omni 1.2 Flash", "720p"),
    "omni_1_2_flash_360p": ("Omni 1.2 Flash", "360p"),
}

_CREDIT_QUOTE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:generating\s+will\s+use|will\s+use|uses?|cost[s]?)\s+([0-9][0-9,]*)\s*credits?", re.IGNORECASE),
    re.compile(r"(?:将消耗|消耗|需要|预计消耗|花费)\s*([0-9][0-9,]*)\s*(?:个)?(?:积分|点数|credits?)", re.IGNORECASE),
    re.compile(r"\b([0-9][0-9,]*)\s*credits?\b", re.IGNORECASE),
)

_CREDIT_BALANCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"([0-9][0-9,]*)\s*(?:google\s+flow\s+)?credits?", re.IGNORECASE),
    re.compile(r"([0-9][0-9,]*)\s*(?:个)?(?:Google\s+Flow\s+)?(?:积分|点数)", re.IGNORECASE),
)

_GEO_BLOCKED_RE = re.compile(
    r"not\s+available\s+in\s+your\s+(?:country|region|location)|currently\s+unavailable\s+in\s+your\s+region|不在支持(?:的)?地区|所在地区暂不支持",
    re.IGNORECASE,
)
_QUOTA_EXHAUSTED_RE = re.compile(
    r"daily\s+limit\s+reached|usage\s+limit|generation\s+limit|limit\s+reached|"
    r"reached\s+(?:your|the)\s+(?:daily\s+|hourly\s+|monthly\s+)?(?:usage\s+|generation\s+)?limit|"
    r"rate\s+limit(?:ed)?|out\s+of\s+credits|not\s+enough\s+credits|insufficient\s+credits|"
    r"quota\s+exceeded|too\s+many\s+requests|积分不足|额度已用完|今日次数已用完|"
    r"已达(?:到)?.*(?:上限|限额)|使用上限|使用限制|生成次数已用完",
    re.IGNORECASE,
)
_AUTH_REQUIRED_RE = re.compile(
    r"sign\s+in\s+to\s+continue|choose\s+an\s+account|登录以继续|请先登录",
    re.IGNORECASE,
)


def flow_home_url() -> str:
    return "https://flow.google.com/"


def parse_flow_credit_quote(text: str) -> int | None:
    """Parse real-time credit quote from Flow composer overlay text (e.g. 'Generating will use 48 credits')."""
    s = (text or "").strip()
    if not s:
        return None
    for pat in _CREDIT_QUOTE_PATTERNS:
        m = pat.search(s)
        if m:
            try:
                return int(m.group(1).replace(",", ""))
            except ValueError:
                continue
    return None


def parse_flow_credit_balance(text: str) -> int | None:
    """Parse remaining account credit balance from Flow Account details overlay (e.g. '1,050 Google Flow credits')."""
    s = (text or "").strip()
    if not s:
        return None
    for pat in _CREDIT_BALANCE_PATTERNS:
        m = pat.search(s)
        if m:
            try:
                return int(m.group(1).replace(",", ""))
            except ValueError:
                continue
    return None


FLOW_WORKSPACE_FILENAME = "flow_workspace.json"
DEFAULT_DEDICATED_PROJECT_TITLE = "WinControl MCP"
_PROJECT_ID_RE = re.compile(r"/project/([0-9a-zA-Z_-]+)", re.IGNORECASE)
_DEFAULT_FLOW_TITLE_RE = re.compile(r"^(?:[A-Z][a-z]{2}\s+\d{1,2}\s*[-–]\s*\d{1,2}[:：]\d{2}|untitled(?:\s+project)?|未命名(?:项目)?)$", re.IGNORECASE)


def _is_flow_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return u.startswith("https://flow.google.com") or u.startswith("http://flow.google.com")


def _is_flow_project_url(url: str) -> bool:
    return _is_flow_url(url) and "/project/" in (url or "").lower()


def extract_flow_project_id(url: str) -> str:
    """Extract the Flow project identifier from a `/project/<id>` URL."""
    m = _PROJECT_ID_RE.search(str(url or ""))
    return m.group(1).lower() if m else ""


def _workspace_store_path(runtime_dir: Path) -> Path:
    return Path(runtime_dir) / FLOW_WORKSPACE_FILENAME


def _load_workspace_map(runtime_dir: Path) -> dict[str, dict[str, Any]]:
    p = _workspace_store_path(runtime_dir)
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        ws = raw.get("workspaces") if isinstance(raw, dict) else None
        return dict(ws) if isinstance(ws, dict) else {}
    except Exception:
        return {}


def load_dedicated_flow_project_url(runtime_dir: Path, account_id: str) -> str:
    """Return the persisted dedicated WinControl Flow project URL for `account_id`, or `''`."""
    key = str(account_id or "default").strip() or "default"
    entry = _load_workspace_map(runtime_dir).get(key)
    if not isinstance(entry, dict):
        return ""
    url = str(entry.get("project_url") or "").strip()
    return url if _is_flow_project_url(url) else ""


def save_dedicated_flow_project_url(
    runtime_dir: Path,
    account_id: str,
    project_url: str,
    *,
    title: str = DEFAULT_DEDICATED_PROJECT_TITLE,
) -> None:
    """Persist the dedicated WinControl Flow project URL per account (zero secrets)."""
    url = str(project_url or "").strip()
    if not _is_flow_project_url(url):
        return
    key = str(account_id or "default").strip() or "default"
    ws = _load_workspace_map(runtime_dir)
    ws[key] = {
        "project_url": url,
        "title": str(title or DEFAULT_DEDICATED_PROJECT_TITLE),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    p = _workspace_store_path(runtime_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    fs_atomic.atomic_write_json(p, {"schema_version": 1, "workspaces": ws}, indent=2)


def clear_dedicated_flow_project_url(runtime_dir: Path, account_id: str) -> None:
    """Remove a stale dedicated Flow project entry for `account_id`."""
    key = str(account_id or "default").strip() or "default"
    ws = _load_workspace_map(runtime_dir)
    if key not in ws:
        return
    ws.pop(key, None)
    p = _workspace_store_path(runtime_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    fs_atomic.atomic_write_json(p, {"schema_version": 1, "workspaces": ws}, indent=2)


def open_or_reuse_flow_tab(
    port: int,
    *,
    project_url: str = "",
    force_new_tab: bool = False,
    allow_foreground: bool = False,
    _http_get_json_fn: Callable[..., Any] | None = None,
    _http_put_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Open or reuse a dedicated `flow.google.com` tab on the CDP port (never touches `gemini.google.com` tabs)."""
    get_json = _http_get_json_fn or cdp_protocol._http_get_json
    put_json = _http_put_json_fn or cdp_protocol._http_put_json
    target_url = project_url.strip() if project_url and _is_flow_url(project_url) else flow_home_url()

    if not force_new_tab:
        targets = get_json(f"http://127.0.0.1:{int(port)}/json/list", timeout=4.0)
        if not isinstance(targets, list):
            targets = []
        # 1. Exact project URL match if requested
        if project_url:
            for t in targets:
                u = str(t.get("url", ""))
                if t.get("type") == "page" and _is_flow_url(u) and project_url.rstrip("/") in u and t.get("webSocketDebuggerUrl"):
                    return t
        # 2. Prefer an existing /project/ workspace tab on flow.google.com
        for t in targets:
            u = str(t.get("url", ""))
            if t.get("type") == "page" and _is_flow_project_url(u) and t.get("webSocketDebuggerUrl"):
                return t
        # 3. Any existing flow.google.com tab (strictly never gemini.google.com)
        for t in targets:
            u = str(t.get("url", ""))
            if t.get("type") == "page" and _is_flow_url(u) and t.get("webSocketDebuggerUrl"):
                return t

    created = cdp_protocol.create_tab_in_background(
        port,
        target_url,
        background=not allow_foreground,
        timeout=6.0,
        _http_get_json_fn=get_json,
        _http_put_json_fn=put_json,
    )
    if not isinstance(created, dict) or not created.get("webSocketDebuggerUrl"):
        raise RuntimeError(f"无法在 CDP:{port} 创建 Google Flow 标签页")
    return created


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


def _try_clear_stuck_fadeout_overlay(
    cdp: Any,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Unblock a `FLOW-LOADING-PAGE.loading-page-fade-out` overlay stuck by background throttling.

    In silent/hidden Chrome windows, Flow's Angular loading page can finish loading and apply
    `loading-page-fade-out`, yet stay stuck at `opacity: 1; pointer-events: auto` with zero
    active animations because the hidden tab never ticks compositor frames. This ONLY touches
    `FLOW-LOADING-PAGE.loading-page-fade-out` (never consent/auth/error modals).
    """
    try:
        dispatched = cdp.eval_js(
            """(() => {
              const el = document.querySelector("flow-loading-page.loading-page-fade-out");
              if (!el) return false;
              const anims = el.getAnimations ? el.getAnimations() : [];
              const hasRunning = anims.some(a => a && a.playState === "running");
              if (hasRunning && document.visibilityState === "visible") return false;
              const cs = getComputedStyle(el);
              if (cs.pointerEvents === "none") return false;
              try {
                const animName = (anims[0] && anims[0].animationName) || (cs.animationName && cs.animationName !== "none" ? cs.animationName.split(",")[0].trim() : "fade-out");
                el.dispatchEvent(new AnimationEvent("animationend", {animationName: animName, bubbles: true}));
              } catch (e) {}
              return true;
            })()""",
            await_promise=False,
            timeout=4.0,
        )
        if not dispatched:
            return False
        sleep_fn(0.25)
        # If Angular didn't remove it in hidden state, neutralize hit-testing on the finished fade-out shell.
        cleared = cdp.eval_js(
            """(() => {
              const el = document.querySelector("flow-loading-page.loading-page-fade-out");
              if (!el) return true;
              const cs = getComputedStyle(el);
              if (cs.pointerEvents === "none") return true;
              el.style.pointerEvents = "none";
              el.style.opacity = "0";
              return true;
            })()""",
            await_promise=False,
            timeout=4.0,
        )
        return bool(cleared)
    except Exception:
        return False


def dismiss_flow_overlays(cdp: Any, *, sleep_fn: Callable[[float], None] = time.sleep) -> bool:
    """Dismiss first-run walkthrough ('Skip') and bottom `.glue-cookie-notification-bar` overlays on flow.google.com."""
    any_dismissed = False
    for _ in range(3):
        res = cdp.eval_js(
            """(() => {
              let acted = false;
              let cookieVisible = false;
              // 1. Walkthrough skip buttons
              for (const b of document.querySelectorAll("button")) {
                const cls = String(b.className || "");
                const txt = (b.innerText || b.textContent || "").trim();
                const r = b.getBoundingClientRect();
                if (r.width <= 2 || r.height <= 2) continue;
                if (cls.includes("walkthrough") && /^(skip|跳过|done|got it)$/i.test(txt)) {
                  b.click();
                  acted = true;
                }
              }
              // 2. Bottom Google cookie consent bar (occludes Start generation button!)
              const bar = document.querySelector(".glue-cookie-notification-bar");
              if (bar) {
                const br = bar.getBoundingClientRect();
                const bcs = getComputedStyle(bar);
                if (br.width > 4 && br.height > 4 && bcs.display !== "none" && bcs.visibility !== "hidden") {
                  cookieVisible = true;
                  const rejectBtn = bar.querySelector(".glue-cookie-notification-bar__reject, button[class*='reject']");
                  const acceptBtn = bar.querySelector(".glue-cookie-notification-bar__accept, button[class*='accept']");
                  let target = rejectBtn || acceptBtn;
                  if (!target) {
                    const btns = Array.from(bar.querySelectorAll("button"));
                    target = btns.find(b => /^(no thanks|reject|拒绝|不同意)$/i.test((b.innerText || "").trim()))
                      || btns.find(b => /^(agree|accept|同意|接受)$/i.test((b.innerText || "").trim()))
                      || btns[0];
                  }
                  if (target) {
                    target.click();
                    acted = true;
                  }
                }
              }
              return {acted, cookieVisible};
            })()""",
            await_promise=False,
            timeout=5.0,
        ) or {}
        if isinstance(res, dict):
            acted = bool(res.get("acted"))
            cookie_vis = bool(res.get("cookieVisible"))
        else:
            acted = bool(res)
            cookie_vis = False
        if acted:
            any_dismissed = True
            sleep_fn(0.45)
        if not cookie_vis or not acted:
            break
    return any_dismissed


def _detect_flow_page_blocker(cdp: Any) -> tuple[str, str]:
    """Detect auth-required, geo-blocked, or quota-exhausted states on the current Flow page."""
    info = cdp.eval_js(
        """(() => {
          const full = (document.body ? (document.body.innerText || "") : "");
          const alerts = Array.from(document.querySelectorAll("[role='alert'], .mat-mdc-snack-bar-label, [class*='snackbar'], [class*='toast'], [class*='banner']"))
            .map(el => (el.innerText || el.textContent || "").trim())
            .filter(Boolean)
            .join("\\n")
            .slice(0, 1500);
          return {
            url: location.href || "",
            head: full.slice(0, 2200),
            tail: full.slice(-2200),
            alerts,
            hasServiceLoginLink: Boolean(document.querySelector("a[href*='accounts.google.com/ServiceLogin']"))
          };
        })()""",
        await_promise=False,
        timeout=6.0,
    ) or {}
    url = str(info.get("url") or "")
    parts = [str(info.get("head") or ""), str(info.get("tail") or ""), str(info.get("alerts") or "")]
    txt = "\n".join(p for p in parts if p) if any(parts) else str(info.get("text") or "")
    if (
        "accounts.google.com" in url.lower()
        or _AUTH_REQUIRED_RE.search(txt)
        or (bool(info.get("hasServiceLoginLink")) and not _is_flow_project_url(url))
    ):
        return "flow_auth_required", "Google Flow 需要登录账号，请先在托管 Chrome 中完成 Google 登录。"
    if _GEO_BLOCKED_RE.search(txt):
        return "flow_geo_blocked", "当前账号所在地区暂不支持 Google Flow。"
    if _QUOTA_EXHAUSTED_RE.search(txt):
        return "flow_quota_exhausted", "Google Flow 当前额度或积分不足。"
    return "", ""


def _try_rename_flow_project(
    cdp: Any,
    title: str = DEFAULT_DEDICATED_PROJECT_TITLE,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Best-effort rename of a newly created Flow project to `title` (never fatal)."""
    want = str(title or DEFAULT_DEDICATED_PROJECT_TITLE).strip()
    if not want:
        return False
    try:
        hit = cdp.eval_js(
            """(() => {
              const titleRe = /^(?:[A-Z][a-z]{2}\\s+\\d{1,2}\\s*[-–]\\s*\\d{1,2}[:：]\\d{2}|untitled(?:\\s+project)?|未命名(?:项目)?)$/i;
              const candidates = Array.from(document.querySelectorAll(
                "header input, [aria-label*='project' i] input, [aria-label*='title' i], header [contenteditable='true'], header button, h1, h2"
              ));
              for (const el of candidates) {
                if (el.closest(".ProseMirror, [role='textbox'].ProseMirror")) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 12 || r.height < 12 || r.top > 120) continue;
                const val = (el.tagName === "INPUT" || el.tagName === "TEXTAREA")
                  ? String(el.value || "").trim()
                  : String(el.innerText || el.textContent || "").trim();
                const aria = String(el.getAttribute("aria-label") || "");
                const looksLikeTitle = titleRe.test(val) || /project\\s*(name|title)|rename|项目名称|重命名/i.test(aria);
                if (!looksLikeTitle) continue;
                el.focus();
                if (el.tagName === "INPUT" || el.tagName === "TEXTAREA") {
                  el.select();
                  return {mode: "input"};
                }
                el.click();
                return {mode: "clicked"};
              }
              return {mode: "none"};
            })()""",
            await_promise=False,
            timeout=5.0,
        ) or {}
        mode = str(hit.get("mode") or "none") if isinstance(hit, dict) else "none"
        if mode == "none":
            return False
        if mode == "clicked":
            sleep_fn(0.35)
            cdp.eval_js(
                """(() => {
                  const inp = document.querySelector("header input, input[aria-label*='project' i], input[aria-label*='title' i], input:focus");
                  if (inp) { inp.focus(); inp.select(); return true; }
                  return false;
                })()""",
                await_promise=False,
                timeout=4.0,
            )
        cdp.press_key("a", "KeyA", 65, modifiers=2)
        cdp.press_key("Backspace", "Backspace", 8)
        cdp.insert_text(want)
        cdp.press_key("Enter", "Enter", 13)
        sleep_fn(0.3)
        return True
    except Exception:
        return False


def _flow_project_has_title(cdp: Any, title: str) -> bool:
    want = str(title or "").strip().lower()
    if not want:
        return False
    try:
        hdr = str(
            cdp.eval_js(
                """(() => {
                  const h = document.querySelector("header");
                  const t = h ? (h.innerText || "") : "";
                  return (document.title || "") + " | " + t.slice(0, 400);
                })()""",
                await_promise=False,
                timeout=4.0,
            )
            or ""
        ).lower()
        return want in hdr
    except Exception:
        return False


def _ensure_flow_workspace(
    cdp: Any,
    *,
    dedicated_project_url: str = "",
    create_dedicated: bool = True,
    dedicated_title: str = DEFAULT_DEDICATED_PROJECT_TITLE,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str, str]:
    """Ensure the Flow tab is inside the dedicated WinControl `/project/<uuid>` workspace.

    When `create_dedicated=True` (default), NEVER reuses an arbitrary personal Flow project
    (such as `Jan 01 - 00:00`). It navigates to the saved `dedicated_project_url` if available,
    reuses an existing project card named `dedicated_title`, or creates a fresh project.
    """
    target_pid = extract_flow_project_id(dedicated_project_url) if dedicated_project_url else ""
    navigated_to_dedicated = False
    dedicated_nav_started_at = 0.0
    navigated_home_for_create = False
    clicked_new_project = False
    blank_polls = 0
    deadline = time.time() + 36.0
    title_js = json.dumps(str(dedicated_title or DEFAULT_DEDICATED_PROJECT_TITLE).lower())

    def _safe_navigate(nav_url: str) -> None:
        try:
            cdp.send("Page.navigate", {"url": nav_url}, timeout=20.0)
        except TimeoutError:
            pass

    def _composer_ready() -> bool:
        return bool(
            cdp.eval_js(
                """Boolean(
                  document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']")
                  || document.querySelector("[aria-label='Flow Agent'], [aria-label='Settings trigger'], button.settings-trigger-button")
                )""",
                await_promise=False,
                timeout=5.0,
            )
        )

    while time.time() < deadline:
        try:
            url = str(cdp.eval_js("location.href || ''", await_promise=False, timeout=5.0) or "")
        except TimeoutError:
            sleep_fn(0.8)
            continue
        if target_pid and (not url or url.startswith("about:blank")) and blank_polls < 10:
            blank_polls += 1
            sleep_fn(0.6)
            continue
        err_code, err_msg = _detect_flow_page_blocker(cdp)
        if err_code:
            return False, err_code, err_msg
        dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)

        cur_pid = extract_flow_project_id(url) if _is_flow_project_url(url) else ""

        # 1. Saved dedicated project target
        if target_pid:
            if cur_pid and cur_pid == target_pid:
                if _composer_ready():
                    return True, "", url
                sleep_fn(0.8)
                continue
            if not navigated_to_dedicated:
                _safe_navigate(dedicated_project_url)
                navigated_to_dedicated = True
                dedicated_nav_started_at = time.time()
                sleep_fn(1.5)
                continue
            if (time.time() - dedicated_nav_started_at) > 15.0:
                target_pid = ""
            else:
                sleep_fn(0.8)
                continue

        # 2. Dedicated isolation mode (default): never pollute arbitrary personal projects
        if create_dedicated:
            if cur_pid:
                if clicked_new_project:
                    if _composer_ready():
                        _try_rename_flow_project(cdp, dedicated_title, sleep_fn=sleep_fn)
                        return True, "", url
                    sleep_fn(0.8)
                    continue
                if _flow_project_has_title(cdp, dedicated_title) and _composer_ready():
                    return True, "", url
                if not navigated_home_for_create:
                    _safe_navigate(flow_home_url())
                    navigated_home_for_create = True
                    sleep_fn(1.5)
                    continue
                sleep_fn(0.8)
                continue

            if _is_flow_url(url):
                nav_res = cdp.eval_js(
                    f"""(() => {{
                      const wantTitle = {title_js};
                      const links = Array.from(document.querySelectorAll("a[href*='/project/']"));
                      for (const link of links) {{
                        const card = link.closest("article, [class*='card'], [class*='project'], li") || link;
                        const label = String((card.innerText || "") + " " + (link.getAttribute("aria-label") || "")).toLowerCase();
                        if (wantTitle && label.includes(wantTitle) && link.href) {{
                          return {{action: "nav_dedicated", url: link.href}};
                        }}
                      }}
                      const tabs = Array.from(document.querySelectorAll("button[role='tab']"));
                      const projTab = tabs.find(t => {{
                        const tx = (t.innerText || "");
                        return tx.includes("Projects") || tx.includes("项目") || tx.includes("grid_view");
                      }});
                      if (projTab && projTab.getAttribute("aria-selected") !== "true") {{
                        projTab.click();
                        return {{action: "switched_tab"}};
                      }}
                      let newBtn = document.querySelector("button.projects-grid-new-project-button");
                      if (!newBtn) {{
                        newBtn = Array.from(document.querySelectorAll("button")).find(b => {{
                          const r = b.getBoundingClientRect();
                          if (r.width <= 4 || r.height <= 4) return false;
                          const tx = (b.innerText || b.getAttribute("aria-label") || "").trim();
                          return /new project|新建项目|创建项目/i.test(tx);
                        }}) || null;
                      }}
                      if (newBtn) {{
                        newBtn.click();
                        return {{action: "clicked_new"}};
                      }}
                      return {{action: "wait"}};
                    }})()""",
                    await_promise=False,
                    timeout=6.0,
                ) or {}
                act = nav_res.get("action") if isinstance(nav_res, dict) else ""
                if act == "nav_dedicated" and nav_res.get("url"):
                    dedicated_project_url = str(nav_res["url"])
                    target_pid = extract_flow_project_id(dedicated_project_url)
                    navigated_to_dedicated = True
                    dedicated_nav_started_at = time.time()
                    cdp.send("Page.navigate", {"url": dedicated_project_url}, timeout=10.0)
                    sleep_fn(1.5)
                    continue
                if act == "clicked_new":
                    clicked_new_project = True
                    sleep_fn(1.5)
                    continue
            sleep_fn(1.0)
            continue

        # 3. Legacy opt-out (`create_dedicated=False`): reuse current/first project or create one
        if cur_pid:
            if _composer_ready():
                return True, "", url
            sleep_fn(0.8)
            continue
        if _is_flow_url(url):
            nav_res = cdp.eval_js(
                """(() => {
                  const link = document.querySelector("a[href*='/project/']");
                  if (link && link.href) return {action: "nav", url: link.href};
                  const tabs = Array.from(document.querySelectorAll("button[role='tab']"));
                  const projTab = tabs.find(t => (t.innerText || "").includes("Projects") || (t.innerText || "").includes("grid_view"));
                  if (projTab && projTab.getAttribute("aria-selected") !== "true") {
                    projTab.click();
                    return {action: "switched_tab"};
                  }
                  const newBtn = document.querySelector("button.projects-grid-new-project-button");
                  if (newBtn) {
                    newBtn.click();
                    return {action: "clicked_new"};
                  }
                  return {action: "wait"};
                })()""",
                await_promise=False,
                timeout=6.0,
            ) or {}
            if nav_res.get("action") == "nav" and nav_res.get("url"):
                cdp.send("Page.navigate", {"url": str(nav_res["url"])}, timeout=10.0)
                sleep_fn(1.5)
                continue
        sleep_fn(1.0)

    return False, "flow_ui_unavailable", "Google Flow 工作区加载超时或未检测到可交互的生成界面。"


def ensure_flow_agent_off(cdp: Any, *, sleep_fn: Callable[[float], None] = time.sleep) -> bool:
    """Ensure the Flow Agent toggle (`spark` / `spark_off`) is OFF (`aria-checked='false'`) so direct-mode composer controls appear."""
    for _ in range(4):
        state = cdp.eval_js(
            """(() => {
              const findSwitch = () => {
                const byAria = document.querySelector("[aria-label='Flow Agent']");
                if (byAria) return byAria;
                for (const el of document.querySelectorAll("button, [role='switch']")) {
                  const icons = Array.from(el.querySelectorAll("mat-icon, .material-icons, .google-symbols")).map(i => (i.innerText || "").trim());
                  if (icons.includes("spark") || icons.includes("spark_off")) return el;
                }
                return null;
              };
              const sw = findSwitch();
              if (!sw) {
                // Already in direct mode if settings-trigger-button is visible
                const pill = document.querySelector("button.settings-trigger-button, [aria-label='Settings trigger']");
                return {found: false, off: Boolean(pill)};
              }
              const icons = Array.from(sw.querySelectorAll("mat-icon, .material-icons, .google-symbols")).map(i => (i.innerText || "").trim());
              const isOn = sw.getAttribute("aria-checked") === "true" || sw.classList.contains("checked") || (icons.includes("spark") && !icons.includes("spark_off"));
              if (isOn) {
                sw.click();
                return {found: true, off: false, clicked: true};
              }
              return {found: true, off: true, clicked: false};
            })()""",
            await_promise=False,
            timeout=5.0,
        ) or {}
        if state.get("off"):
            return True
        sleep_fn(0.7)
    return False


def read_flow_credit_balance(cdp: Any, *, sleep_fn: Callable[[float], None] = time.sleep) -> int | None:
    """Read remaining Google Flow credits from the Account details overlay (read-only, closes overlay after reading)."""
    opened = bool(
        cdp.eval_js(
            """(() => {
              const btn = document.querySelector("button.header-user-button, [aria-label='Account details']");
              if (!btn) return false;
              btn.click();
              return true;
            })()""",
            await_promise=False,
            timeout=5.0,
        )
    )
    if not opened:
        return None
    sleep_fn(0.7)
    try:
        texts = cdp.eval_js(
            """Array.from(document.querySelectorAll('.cdk-overlay-pane')).map(p => (p.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean)""",
            await_promise=False,
            timeout=5.0,
        ) or []
        for t in texts:
            bal = parse_flow_credit_balance(str(t))
            if bal is not None:
                return bal
        return None
    finally:
        cdp.eval_js(
            """(() => {
              const closeBtn = document.querySelector(".cdk-overlay-pane [aria-label='Close account panel']");
              if (closeBtn) closeBtn.click();
              else document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true}));
            })()""",
            await_promise=False,
            timeout=4.0,
        )
        sleep_fn(0.3)


def _open_flow_settings_popover(cdp: Any, *, sleep_fn: Callable[[float], None] = time.sleep) -> bool:
    """Open the direct-mode composer settings popover (`.cdk-overlay-pane`) if not already open."""
    already = bool(
        cdp.eval_js(
            """Boolean(document.querySelector(".cdk-overlay-pane [role='radio']"))""",
            await_promise=False,
            timeout=4.0,
        )
    )
    if already:
        return True
    clicked = bool(
        cdp.eval_js(
            """(() => {
              const pill = document.querySelector("button.settings-trigger-button, [aria-label='Settings trigger']");
              if (!pill) return false;
              pill.click();
              return true;
            })()""",
            await_promise=False,
            timeout=5.0,
        )
    )
    if clicked:
        sleep_fn(0.7)
    return clicked


def _close_flow_overlays(cdp: Any, *, sleep_fn: Callable[[float], None] = time.sleep) -> None:
    cdp.eval_js(
        """(() => {
          document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true}));
          const bd = document.querySelector(".cdk-overlay-backdrop");
          if (bd) bd.click();
        })()""",
        await_promise=False,
        timeout=4.0,
    )
    sleep_fn(0.3)


def read_flow_live_quote(cdp: Any, *, sleep_fn: Callable[[float], None] = time.sleep) -> tuple[int | None, str]:
    """Read real-time credit quote (`Generating will use N credits`) from the composer settings popover."""
    opened_here = not bool(
        cdp.eval_js("""Boolean(document.querySelector(".cdk-overlay-pane [role='radio']"))""", await_promise=False, timeout=4.0)
    )
    if opened_here:
        if not _open_flow_settings_popover(cdp, sleep_fn=sleep_fn):
            return None, ""
    try:
        texts = cdp.eval_js(
            """Array.from(document.querySelectorAll('.cdk-overlay-pane')).map(p => (p.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean)""",
            await_promise=False,
            timeout=5.0,
        ) or []
        for t in reversed(texts):
            s = str(t)
            q = parse_flow_credit_quote(s)
            if q is not None:
                return q, s
        return None, " | ".join(str(t) for t in texts)
    finally:
        if opened_here:
            _close_flow_overlays(cdp, sleep_fn=sleep_fn)


def configure_flow_composer(
    cdp: Any,
    *,
    mode: str = "image",
    model: str = "",
    aspect: str = "16:9",
    resolution: str = "",
    count: int = 1,
    video_submode: str = "",
    keep_open: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Configure Flow direct-mode composer (mode, submode, aspect, model, resolution, count=1) and read live quote."""
    if not ensure_flow_agent_off(cdp, sleep_fn=sleep_fn):
        return {"ok": False, "error_code": "flow_ui_unavailable", "error": "无法关闭 Flow Agent 切换到直接生成模式"}

    if not _open_flow_settings_popover(cdp, sleep_fn=sleep_fn):
        return {"ok": False, "error_code": "flow_ui_unavailable", "error": "未找到 Flow 生成设置入口（Settings trigger）"}

    mode_l = (mode or "image").strip().lower()
    target_icon = "videocam" if mode_l == "video" else "image"
    target_word = "video" if mode_l == "video" else "image"
    # Normalize friendly video preset codes (e.g. veo_3_1_lite -> ("Veo 3.1 - Lite", "720p"))
    eff_model = (model or "").strip()
    eff_res = (resolution or "").strip().lower()
    if mode_l == "video" and eff_model in FLOW_VIDEO_MODEL_UI_MAP:
        eff_model, mapped_res = FLOW_VIDEO_MODEL_UI_MAP[eff_model]
        if not eff_res:
            eff_res = mapped_res
    if not eff_model:
        eff_model = "Veo 3.1 - Lite" if mode_l == "video" else "Nano Banana 3"
    if not eff_res:
        eff_res = "720p" if mode_l == "video" else "2k"
    eff_count = max(1, min(4, int(count or 1)))

    # 1. Switch Image / Video radio tab
    cdp.eval_js(
        f"""(() => {{
          const radios = Array.from(document.querySelectorAll(".cdk-overlay-pane [role='radio']"));
          const target = radios.find(el => {{
            const icons = Array.from(el.querySelectorAll("mat-icon, .material-icons, .google-symbols")).map(i => (i.innerText || "").trim());
            const txt = (el.innerText || "").toLowerCase();
            return icons.includes({json.dumps(target_icon)}) || txt.includes({json.dumps(target_word)});
          }});
          if (target && target.getAttribute("aria-checked") !== "true") target.click();
        }})()""",
        await_promise=False,
        timeout=5.0,
    )
    sleep_fn(0.5)

    # 2. Video submode (Frames vs Ingredients) if requested
    if mode_l == "video" and video_submode:
        sub_icon = "crop_free" if video_submode.lower() == "frames" else "chrome_extension"
        sub_word = "frames" if video_submode.lower() == "frames" else "ingredients"
        cdp.eval_js(
            f"""(() => {{
              const radios = Array.from(document.querySelectorAll(".cdk-overlay-pane [role='radio']"));
              const target = radios.find(el => {{
                const icons = Array.from(el.querySelectorAll("mat-icon, .material-icons, .google-symbols")).map(i => (i.innerText || "").trim());
                const txt = (el.innerText || "").toLowerCase();
                return icons.includes({json.dumps(sub_icon)}) || txt.includes({json.dumps(sub_word)});
              }});
              if (target && target.getAttribute("aria-checked") !== "true") target.click();
            }})()""",
            await_promise=False,
            timeout=5.0,
        )
        sleep_fn(0.4)

    # 3. Aspect ratio selection (direct radio in Video mode; dropdown in Image mode)
    eff_aspect = (aspect or "16:9").strip()
    if eff_aspect:
        aspect_set = bool(
            cdp.eval_js(
                f"""(() => {{
                  const want = {json.dumps(eff_aspect)};
                  const radios = Array.from(document.querySelectorAll(".cdk-overlay-pane [role='radio']"));
                  const r = radios.find(el => (el.innerText || "").includes(want));
                  if (r) {{
                    if (r.getAttribute("aria-checked") !== "true") r.click();
                    return true;
                  }}
                  const dd = document.querySelector(".cdk-overlay-pane button[aria-label^='Aspect ratio']");
                  if (dd) {{ dd.click(); return false; }}
                  return true;
                }})()""",
                await_promise=False,
                timeout=5.0,
            )
        )
        if not aspect_set:
            sleep_fn(0.45)
            cdp.eval_js(
                f"""(() => {{
                  const want = {json.dumps(eff_aspect)};
                  const panes = Array.from(document.querySelectorAll(".cdk-overlay-pane"));
                  const topPane = panes[panes.length - 1];
                  if (!topPane) return;
                  for (const el of topPane.querySelectorAll("button, [role='menuitem'], [role='option'], [role='menuitemradio']")) {{
                    if ((el.innerText || "").includes(want)) {{ el.click(); return; }}
                  }}
                }})()""",
                await_promise=False,
                timeout=5.0,
            )
            sleep_fn(0.4)

    # 4. Model family dropdown
    resolved_model = str(
        cdp.eval_js(
            """(() => {
              const btn = document.querySelector(".cdk-overlay-pane button[aria-label='Select model family']");
              return btn ? (btn.innerText || "").replace(/\\s+/g, " ").trim() : "";
            })()""",
            await_promise=False,
            timeout=5.0,
        )
        or ""
    )
    if eff_model and eff_model.lower() not in resolved_model.lower():
        opened_dd = bool(
            cdp.eval_js(
                """(() => {
                  const btn = document.querySelector(".cdk-overlay-pane button[aria-label='Select model family']");
                  if (!btn) return false;
                  btn.click();
                  return true;
                })()""",
                await_promise=False,
                timeout=5.0,
            )
        )
        if opened_dd:
            sleep_fn(0.5)
            picked = str(
                cdp.eval_js(
                    f"""(() => {{
                      const want = {json.dumps(eff_model.lower())};
                      const panes = Array.from(document.querySelectorAll(".cdk-overlay-pane"));
                      const topPane = panes[panes.length - 1];
                      if (!topPane) return "";
                      const items = Array.from(topPane.querySelectorAll("button, [role='menuitem'], [role='option'], [role='menuitemradio']"));
                      const hit = items.find(el => !el.disabled && (el.innerText || "").toLowerCase().includes(want));
                      if (hit) {{
                        const txt = (hit.innerText || "").replace(/\\s+/g, " ").trim();
                        hit.click();
                        return txt;
                      }}
                      document.dispatchEvent(new KeyboardEvent("keydown", {{key: "Escape", bubbles: true}}));
                      return "";
                    }})()""",
                    await_promise=False,
                    timeout=5.0,
                )
                or ""
            )
            if picked:
                resolved_model = picked
            sleep_fn(0.45)

    # 5. Resolution radio (1k / 2k / 360p / 720p)
    if eff_res:
        cdp.eval_js(
            f"""(() => {{
              const want = {json.dumps(eff_res)};
              const radios = Array.from(document.querySelectorAll(".cdk-overlay-pane [role='radio']"));
              const r = radios.find(el => (el.innerText || "").toLowerCase().includes(want));
              if (r && r.getAttribute("aria-checked") !== "true") r.click();
            }})()""",
            await_promise=False,
            timeout=5.0,
        )
        sleep_fn(0.3)

    # 6. Output count radio (ALWAYS enforce requested count, default x1!)
    count_label = f"x{eff_count}"
    cdp.eval_js(
        f"""(() => {{
          const want = {json.dumps(count_label)};
          const radios = Array.from(document.querySelectorAll(".cdk-overlay-pane [role='radio']"));
          const r = radios.find(el => (el.innerText || "").trim().toLowerCase() === want);
          if (r && r.getAttribute("aria-checked") !== "true") r.click();
        }})()""",
        await_promise=False,
        timeout=5.0,
    )
    sleep_fn(0.45)

    quoted_credits, quote_raw = read_flow_live_quote(cdp, sleep_fn=sleep_fn)
    if not keep_open:
        _close_flow_overlays(cdp, sleep_fn=sleep_fn)

    return {
        "ok": True,
        "resolved_model": resolved_model.replace("arrow_drop_down", "").strip() or eff_model,
        "quoted_credits": quoted_credits,
        "quote_raw": quote_raw,
        "count": eff_count,
        "aspect": eff_aspect,
        "resolution": eff_res,
    }


def upload_flow_ingredients(
    cdp: Any,
    files: list[Path],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Upload reference images/frames into Flow composer via `Add ingredients` -> `Upload media` + CDP FileChooser."""
    if not files:
        return True
    file_paths = [str(p.resolve()) for p in files]
    attached = False
    cdp.send("Page.setInterceptFileChooserDialog", {"enabled": True}, timeout=5.0)
    try:
        opened = bool(
            cdp.eval_js(
                """(() => {
                  const btn = document.querySelector("[aria-label='Add ingredients to the prompt box'], [aria-label='Upload']");
                  if (!btn) return false;
                  btn.click();
                  return true;
                })()""",
                await_promise=False,
                timeout=5.0,
            )
        )
        if not opened:
            return False
        sleep_fn(0.55)
        ev = cdp.pop_event("Page.fileChooserOpened")
        if not ev:
            cdp.eval_js(
                """(() => {
                  for (const el of document.querySelectorAll(".cdk-overlay-pane button, .cdk-overlay-pane [role='menuitem']")) {
                    const txt = (el.innerText || "").toLowerCase();
                    if (txt.includes("upload media") || txt.includes("上传媒体") || txt.includes("upload")) {
                      el.click();
                      return true;
                    }
                  }
                  return false;
                })()""",
                await_promise=False,
                timeout=5.0,
            )
            ev_deadline = time.time() + 6.0
            while time.time() < ev_deadline:
                ev = cdp.pop_event("Page.fileChooserOpened")
                if ev:
                    break
                sleep_fn(0.2)
        if ev:
            backend_id = (ev.get("params") or {}).get("backendNodeId")
            if backend_id:
                cdp.send("DOM.setFileInputFiles", {"backendNodeId": backend_id, "files": file_paths}, timeout=10.0)
                attached = True
                chip_deadline = time.time() + 4.0
                for _ in range(14):
                    has_chip = bool(
                        cdp.eval_js(
                            """(() => {
                              const box = document.querySelector("flow-base-prompt-box, form, [class*='prompt-box'], [class*='composer']") || document.body;
                              if (!box) return false;
                              return Boolean(
                                box.querySelector(
                                  "img[src^='blob:'], img[src^='data:image/'], [class*='ingredient'] img, [class*='chip'], button[aria-label*='Remove' i], button[aria-label*='移除']"
                                )
                              );
                            })()""",
                            await_promise=False,
                            timeout=4.0,
                        )
                    )
                    if has_chip:
                        break
                    if time.time() >= chip_deadline:
                        break
                    sleep_fn(0.3)
    finally:
        try:
            cdp.send("Page.setInterceptFileChooserDialog", {"enabled": False}, timeout=5.0)
        except Exception:
            pass
    return attached


_STABLE_MEDIA_QUERY_KEYS: frozenset[str] = frozenset({
    "id",
    "media_id",
    "mediaid",
    "asset_id",
    "assetid",
    "name",
    "file",
    "key",
    "resource",
    "uuid",
    "item",
})
_GOOGLE_SIZE_SUFFIX_RE = re.compile(r"=[a-zA-Z0-9_-]{2,40}$")
_FLOW_TELEMETRY_HINTS: tuple[str, ...] = (
    "play.google.com/log",
    "google-analytics",
    "doubleclick",
    "ogads-pa",
    "clients6.google.com/log",
    "/log?",
    "jserror",
    "cspreport",
)
_TRANSIENT_OVERLAY_RE = re.compile(
    r"flow-loading-page|loading-page|fade-out|spinner|backdrop|mat-progress|shimmer",
    re.IGNORECASE,
)


def canonical_flow_media_key(url: str) -> str:
    """Normalize a Flow media URL by stripping volatile signing/sizing parameters.

    Prevents stale media from slipping past `exclude_urls` when signed query tokens or
    thumbnail size directives (`=s512` -> `=s2048`) rotate between baseline and harvest.
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    low_raw = raw.lower()
    if low_raw.startswith("blob:"):
        return raw
    if low_raw.startswith("data:"):
        return "data:" + hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:24]
    if not (low_raw.startswith("http://") or low_raw.startswith("https://")):
        return raw
    parts = urllib.parse.urlsplit(raw)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path
    if "googleusercontent.com" in netloc:
        path = _GOOGLE_SIZE_SUFFIX_RE.sub("", path)
    kept_q: list[tuple[str, str]] = []
    if parts.query:
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=False):
            if k.lower() in _STABLE_MEDIA_QUERY_KEYS:
                kept_q.append((k.lower(), v))
        kept_q.sort()
    query_str = urllib.parse.urlencode(kept_q) if kept_q else ""
    return urllib.parse.urlunsplit((scheme, netloc, path, query_str, ""))


def _ensure_flow_window_visible(
    cdp: Any,
    *,
    allow_foreground: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Only restore OS-minimized windows or bring tabs to foreground when `allow_foreground=True`."""
    if not allow_foreground:
        # Read-only silent mode: NEVER call Browser.setWindowBounds(normal) or Page.bringToFront,
        # because restoring a minimized Chrome window on Windows pops it straight onto the desktop.
        _enable_silent_background_focus(cdp)
        return
    if hasattr(cdp, "ensure_window_visible"):
        cdp.ensure_window_visible(sleep_fn=sleep_fn)
        return
    try:
        cdp.send("Page.bringToFront", timeout=4.0)
        sleep_fn(0.15)
    except Exception:
        return
    try:
        win = cdp.send("Browser.getWindowForTarget", {}, timeout=4.0) or {}
        wid = win.get("windowId") if isinstance(win, dict) else None
        bounds = win.get("bounds") if isinstance(win, dict) and isinstance(win.get("bounds"), dict) else {}
        win_state = str(bounds.get("windowState") or "").lower()
        if win_state == "minimized" and wid is not None:
            cdp.send(
                "Browser.setWindowBounds",
                {"windowId": wid, "bounds": {"windowState": "normal"}},
                timeout=4.0,
            )
            sleep_fn(0.25)
            cdp.send("Page.bringToFront", timeout=4.0)
            return
        vp = cdp.eval_js(
            "(() => ({vis: document.visibilityState || '', w: window.innerWidth || 0, h: window.innerHeight || 0}))()",
            await_promise=False,
            timeout=4.0,
        ) or {}
        if isinstance(vp, dict) and vp:
            vis = str(vp.get("vis") or "")
            w = int(vp.get("w") or 0)
            h = int(vp.get("h") or 0)
            if ((vis and vis != "visible") or (0 < w < 300) or (0 < h < 300)) and wid is not None:
                cdp.send(
                    "Browser.setWindowBounds",
                    {"windowId": wid, "bounds": {"windowState": "normal"}},
                    timeout=4.0,
                )
                sleep_fn(0.25)
                cdp.send("Page.bringToFront", timeout=4.0)
    except Exception:
        pass


def _arm_flow_network_monitor(cdp: Any) -> bool:
    """Enable passive read-only CDP Network event observation before clicking Start generation."""
    if not hasattr(cdp, "drain_events"):
        return False
    try:
        cdp.send("Network.enable", timeout=4.0)
        cdp.drain_events("Network.requestWillBeSent")
        return True
    except Exception:
        return False


def _inspect_flow_network_submit_signal(cdp: Any) -> str:
    """Passively inspect browser-initiated POST requests for generation submission signals.

    Returns `"network_post_dispatched"`, `"recaptcha_in_flight"`, or `""`.
    Strictly read-only observation — never modifies, intercepts, or replays requests.
    """
    if not hasattr(cdp, "drain_events"):
        return ""
    try:
        events = cdp.drain_events("Network.requestWillBeSent") or []
    except Exception:
        return ""
    saw_recaptcha = False
    for ev in events:
        req = (ev.get("params") or {}).get("request") if isinstance(ev, dict) else None
        if not isinstance(req, dict):
            continue
        if str(req.get("method") or "").upper() != "POST":
            continue
        url = str(req.get("url") or "").lower()
        if not url or any(h in url for h in _FLOW_TELEMETRY_HINTS):
            continue
        if "flow.google.com/" in url and any(t in url for t in ("/api/", "/_/", "trpc", "generate", "batch")):
            return "network_post_dispatched"
        if "labs.google/" in url and any(t in url for t in ("/fx/api/", "trpc", "generate", "batch")):
            return "network_post_dispatched"
        if ".googleapis.com/" in url and any(t in url for t in ("generate", "batchasync", "projects/", "media", "video", "image")):
            return "network_post_dispatched"
        if "recaptcha/enterprise" in url and ("reload" in url or "clr" in url):
            saw_recaptcha = True
    return "recaptcha_in_flight" if saw_recaptcha else ""


def _wait_flow_start_button_ready(
    cdp: Any,
    *,
    timeout_sec: float = 6.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wait briefly for Start generation button to finish form validation and leave disabled state."""
    poll_interval = 0.3
    max_polls = max(2, int(max(0.3, float(timeout_sec)) / poll_interval) + 1)
    deadline = time.time() + max(0.3, float(timeout_sec))
    btn: dict[str, Any] = {}
    missing_count = 0
    for idx in range(max_polls):
        btn = _probe_flow_start_button(cdp, scroll_into_view=True) or {}
        if not btn.get("found"):
            missing_count += 1
            if missing_count >= 2 or idx >= max_polls - 1 or time.time() >= deadline:
                return btn
            sleep_fn(poll_interval)
            continue
        missing_count = 0
        if not btn.get("disabled"):
            if btn.get("occluded"):
                dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)
                btn = _probe_flow_start_button(cdp, scroll_into_view=True) or btn
            return btn
        if idx >= max_polls - 1 or time.time() >= deadline:
            return btn
        sleep_fn(poll_interval)
    return btn


def _insert_flow_prompt(
    cdp: Any,
    prompt: str,
    *,
    allow_foreground: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Restore/focus Flow tab, focus ProseMirror textbox, clear existing text, and insert prompt via CDP."""
    _ensure_flow_window_visible(cdp, allow_foreground=allow_foreground, sleep_fn=sleep_fn)
    focused = bool(
        cdp.eval_js(
            """(() => {
              const ed = document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']");
              if (!ed) return false;
              ed.focus();
              return Boolean(document.activeElement === ed || ed.contains(document.activeElement) || true);
            })()""",
            await_promise=False,
            timeout=5.0,
        )
    )
    if not focused:
        return False
    # Clear existing prompt text via Ctrl+A + Backspace
    cdp.press_key("a", "KeyA", 65, modifiers=2)
    cdp.press_key("Backspace", "Backspace", 8)
    sleep_fn(0.15)
    if hasattr(cdp, "human_type_text"):
        cdp.human_type_text(prompt, sleep_fn=sleep_fn)
    else:
        cdp.insert_text(prompt)
    sleep_fn(0.35)
    # Single silent retry if real editor reports empty after insertion (ignores mock None returns)
    if (prompt or "").strip():
        try:
            raw_len = cdp.eval_js(
                """(() => {
                  const ed = document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']");
                  return ed ? (ed.innerText || ed.textContent || "").trim().length : null;
                })()""",
                await_promise=False,
                timeout=4.0,
            )
            if isinstance(raw_len, (int, float)) and int(raw_len) == 0:
                cdp.eval_js(
                    """(() => {
                      const ed = document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']");
                      if (ed) ed.focus();
                    })()""",
                    await_promise=False,
                    timeout=4.0,
                )
                cdp.insert_text(prompt)
                sleep_fn(0.25)
        except Exception:
            pass
    return True


def _submit_flow_prompt_via_enter(
    cdp: Any,
    *,
    allow_foreground: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Submit the current Flow prompt via a trusted Enter key inside the ProseMirror editor.

    Flow binds `(submit)` on `flow-rich-text-editor` directly to `submit(e)` where `e.isTrusted === true`.
    """
    _ensure_flow_window_visible(cdp, allow_foreground=allow_foreground, sleep_fn=sleep_fn)
    btn = _wait_flow_start_button_ready(cdp, timeout_sec=2.0, sleep_fn=sleep_fn)
    if btn.get("found") and btn.get("disabled"):
        return False
    ready = bool(
        cdp.eval_js(
            """(() => {
              const ed = document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']");
              if (!ed) return false;
              const txt = (ed.innerText || ed.textContent || "").trim();
              if (!txt) return false;
              ed.focus();
              try {
                const range = document.createRange();
                range.selectNodeContents(ed);
                range.collapse(false);
                const sel = window.getSelection();
                if (sel) { sel.removeAllRanges(); sel.addRange(range); }
              } catch (e) {}
              return true;
            })()""",
            await_promise=False,
            timeout=5.0,
        )
    )
    if not ready:
        return False
    cdp.press_key("Enter", "Enter", 13)
    sleep_fn(0.25)
    return True


def _probe_flow_start_button(cdp: Any, *, scroll_into_view: bool = False) -> dict[str, Any]:
    """Locate Flow's Start generation button and run a `document.elementFromPoint` hit-test occlusion check."""
    scroll_flag = "true" if scroll_into_view else "false"
    return cdp.eval_js(
        f"""(() => {{
          const findBtn = () => {{
            const byAria = document.querySelector("button[aria-label='Start generation']");
            if (byAria) return byAria;
            for (const b of document.querySelectorAll("button")) {{
              const icons = Array.from(b.querySelectorAll("mat-icon, .material-icons, .google-symbols")).map(i => (i.innerText || "").trim());
              if (icons.includes("arrow_forward") && b.getBoundingClientRect().top >= 450) return b;
            }}
            return null;
          }};
          const b = findBtn();
          if (!b) return {{found: false}};
          if ({scroll_flag}) {{
            try {{ b.scrollIntoView({{block: "center", inline: "center"}}); }} catch (e) {{}}
          }}
          const disabled = Boolean(b.disabled || b.getAttribute("aria-disabled") === "true");
          const r = b.getBoundingClientRect();
          const cx = r.left + r.width / 2;
          const cy = r.top + r.height / 2;
          const topEl = document.elementFromPoint(cx, cy);
          const topElInsideBtn = Boolean(topEl && (topEl === b || b.contains(topEl)));
          const topDesc = topEl ? ((topEl.tagName || "") + (topEl.className ? "." + String(topEl.className).slice(0, 60) : "")) : "null";
          return {{
            found: true,
            disabled,
            occluded: !topElInsideBtn,
            topElInsideBtn,
            topDesc,
            x: cx,
            y: cy,
            boxX: r.left,
            boxY: r.top,
            width: r.width,
            height: r.height
          }};
        }})()""",
        await_promise=False,
        timeout=5.0,
    ) or {}


def _click_flow_start_generation(
    cdp: Any,
    *,
    direct_center_click: bool = False,
    allow_foreground: bool = False,
    allow_timeout_retry: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Click Flow's `Start generation` (`arrow_forward`) button with trusted CDP input ONLY.

    Never calls DOM `b.click()` because Flow's `flow-base-prompt-box.submit(a)` rejects untrusted events
    (`a.isTrusted === false`). Restores minimized windows (only brings to foreground if `allow_foreground=True`),
    waits for transient `disabled` validation and transient loading overlays (`FLOW-LOADING-PAGE`, `fade-out`,
    `spinner`, `backdrop`) to clear BEFORE probing coordinates. If still occluded, returns
    `(False, 'start_button_occluded: ...')` so caller stays in `NOT_SENT` and NEVER enters `INDETERMINATE`.
    When `allow_timeout_retry=True` (0-credit image mode strictly before submission), retries once after 1.5s
    if trusted click raises `TimeoutError`.
    """
    _ensure_flow_window_visible(cdp, allow_foreground=allow_foreground, sleep_fn=sleep_fn)
    dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)
    btn = _wait_flow_start_button_ready(cdp, timeout_sec=6.0, sleep_fn=sleep_fn)
    if not btn.get("found"):
        return False, "未找到 Start generation 按钮"
    if btn.get("disabled"):
        return False, "Start generation 按钮处于禁用态（提示词可能未生效或参数不完整）"

    if btn.get("occluded"):
        dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)
        btn = _probe_flow_start_button(cdp, scroll_into_view=True)
        if btn.get("found") and btn.get("occluded") and _TRANSIENT_OVERLAY_RE.search(str(btn.get("topDesc") or "")):
            overlay_deadline = time.time() + 10.0
            for poll_idx in range(26):
                if time.time() >= overlay_deadline:
                    break
                sleep_fn(0.4)
                btn = _probe_flow_start_button(cdp, scroll_into_view=True) or {}
                if not btn.get("found") or not btn.get("occluded"):
                    break
                top_desc = str(btn.get("topDesc") or "")
                if not _TRANSIENT_OVERLAY_RE.search(top_desc):
                    dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)
                    btn = _probe_flow_start_button(cdp, scroll_into_view=True) or {}
                    break
                low_desc = top_desc.lower()
                if poll_idx >= 5 and "flow-loading-page" in low_desc and "loading-page-fade-out" in low_desc:
                    if _try_clear_stuck_fadeout_overlay(cdp, sleep_fn=sleep_fn):
                        btn = _probe_flow_start_button(cdp, scroll_into_view=True) or {}
                        if not btn.get("found") or not btn.get("occluded"):
                            break
        if btn.get("found") and btn.get("occluded"):
            low_desc = str(btn.get("topDesc") or "").lower()
            if "flow-loading-page" in low_desc and "loading-page-fade-out" in low_desc:
                if _try_clear_stuck_fadeout_overlay(cdp, sleep_fn=sleep_fn):
                    btn = _probe_flow_start_button(cdp, scroll_into_view=True) or {}
        if not btn.get("found"):
            return False, "未找到 Start generation 按钮"
        if btn.get("disabled"):
            return False, "Start generation 按钮处于禁用态（提示词可能未生效或参数不完整）"
        if btn.get("occluded"):
            return False, f"start_button_occluded: Start generation 按钮被遮挡 (topEl={btn.get('topDesc', 'unknown')})"

    max_attempts = 2 if allow_timeout_retry else 1
    for attempt in range(max_attempts):
        cx = float(btn["x"])
        cy = float(btn["y"])
        box = {"x": btn["boxX"], "y": btn["boxY"], "width": btn["width"], "height": btn["height"]}
        try:
            if hasattr(cdp, "trusted_click"):
                cdp.trusted_click(cx, cy, human=not direct_center_click, box=box, sleep_fn=sleep_fn)
            elif direct_center_click:
                cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy}, timeout=10.0)
                sleep_fn(0.08)
                cdp.send(
                    "Input.dispatchMouseEvent",
                    {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "buttons": 1, "clickCount": 1},
                    timeout=10.0,
                )
                sleep_fn(0.05)
                cdp.send(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "buttons": 0, "clickCount": 1},
                    timeout=10.0,
                )
            elif hasattr(cdp, "human_move_and_click"):
                cdp.human_move_and_click(cx, cy, box=box, sleep_fn=sleep_fn)
            else:
                cdp.mouse_click(cx, cy)
            return True, ""
        except Exception as exc:
            is_timeout = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
            if is_timeout and allow_timeout_retry and attempt == 0:
                sleep_fn(1.5)
                re_btn = _probe_flow_start_button(cdp, scroll_into_view=True) or {}
                if re_btn.get("found") and not re_btn.get("disabled") and not re_btn.get("occluded"):
                    btn = re_btn
                continue
            return False, f"Start generation 信任鼠标点击失败: {exc}"
    return False, "Start generation 信任鼠标点击失败"


def _read_flow_editor_len(cdp: Any) -> int:
    val = cdp.eval_js(
        """(() => {
          const ed = document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']");
          return ed ? (ed.innerText || ed.textContent || "").trim().length : 0;
        })()""",
        await_promise=False,
        timeout=5.0,
    )
    try:
        return int(val or 0)
    except Exception:
        return 0


def _check_flow_submit_accepted(
    cdp: Any,
    *,
    editor_len_before: int,
    baseline_media: set[str],
    media_kind: str,
    wait_sec: float = 7.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Poll briefly after clicking Start generation to confirm submission took effect.

    Combines passive read-only CDP `Network.requestWillBeSent` observation (highest confidence,
    prevents slow-response double-submit) with DOM state and canonicalized media diffing.
    """
    baseline_keys = {canonical_flow_media_key(u) for u in baseline_media if u}
    poll_interval = 0.5
    max_polls = max(2, int(max(1.0, float(wait_sec)) / poll_interval) + 1)
    deadline = time.time() + max(1.0, float(wait_sec))
    saw_recaptcha = False
    recaptcha_extended = False
    polls = 0
    while polls < max_polls:
        polls += 1
        net_sig = _inspect_flow_network_submit_signal(cdp)
        if net_sig == "network_post_dispatched":
            return True, "network_post_dispatched"
        if net_sig == "recaptcha_in_flight":
            saw_recaptcha = True
            if not recaptcha_extended:
                recaptcha_extended = True
                max_polls += 8
                deadline += 4.0

        st = cdp.eval_js(
            """(() => {
              const ed = document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']");
              const edLen = ed ? (ed.innerText || ed.textContent || "").trim().length : 0;
              const btn = document.querySelector("button[aria-label='Start generation']");
              const btnDisabled = Boolean(btn && (btn.disabled || btn.getAttribute("aria-disabled") === "true"));
              const hasProgress = Boolean(
                document.querySelector(
                  "mat-progress-spinner, mat-progress-bar, [role='progressbar'], [aria-busy='true'], [class*='generating'], [class*='loading-card'], [class*='shimmer']"
                )
              );
              return {edLen, btnDisabled, hasProgress};
            })()""",
            await_promise=False,
            timeout=5.0,
        ) or {}
        if isinstance(st, dict):
            ed_len = int(st.get("edLen", editor_len_before) or 0)
            if editor_len_before > 0 and ed_len <= max(0, int(editor_len_before * 0.5)):
                return True, "editor_cleared"
            if st.get("btnDisabled"):
                return True, "start_button_disabled"
            if st.get("hasProgress"):
                return True, "generation_progress_visible"
        cur_media = _snapshot_flow_media_srcs(cdp, media_kind)
        if any(canonical_flow_media_key(u) not in baseline_keys for u in cur_media):
            return True, "new_media_appeared"
        if polls >= max_polls or time.time() >= deadline:
            break
        sleep_fn(poll_interval)
    if saw_recaptcha:
        return True, "recaptcha_in_flight"
    return False, "no_submit_signal"


def _make_flow_result(
    *,
    media_kind: str,
    status: str,
    exit_code: int,
    resolved_model: str,
    conv_url: str,
    quoted_credits: int | None,
    credit_balance: int | None,
    submit_state: str,
    charged: str,
    next_action: str,
    reply: str = "",
    error_code: str = "",
    error: str = "",
    items: list[dict[str, Any]] | None = None,
    max_credits: int | None = None,
    dry_run: bool | None = None,
    baseline_media_urls: list[str] | None = None,
    baseline_captured: bool | None = None,
    claimed_media_urls: list[str] | None = None,
) -> dict[str, Any]:
    """Single result factory eliminating repetitive 16-line return dicts across image/video turns."""
    out: dict[str, Any] = {
        "status": status,
        "exit_code": int(exit_code),
        "reply": reply,
        ("videos" if media_kind == "video" else "images"): list(items or []),
        "engine_used": "flow",
        "resolved_model": resolved_model,
        "conversation_url": conv_url,
        "quoted_credits": quoted_credits,
        "credit_balance": credit_balance,
        "submit_state": submit_state,
        "charged": charged,
        "next_action": next_action,
    }
    if error_code:
        out["error_code"] = error_code
    if error:
        out["error"] = error
    if max_credits is not None:
        out["max_credits"] = int(max_credits)
    if dry_run is not None:
        out["dry_run"] = bool(dry_run)
    if baseline_media_urls is not None:
        out["baseline_media_urls"] = [str(u) for u in baseline_media_urls[:200] if u]
    if baseline_captured is not None:
        out["baseline_captured"] = bool(baseline_captured)
    if claimed_media_urls is not None:
        out["claimed_media_urls"] = [str(k) for k in claimed_media_urls if k]
    return out


def _snapshot_flow_media_srcs(cdp: Any, media_kind: str) -> list[str]:
    """Snapshot real generated image or video URLs on Flow (ordered in DOM order; excludes avatars/icons)."""
    if media_kind == "video":
        urls = cdp.eval_js(
            """(() => {
              const out = [];
              const seen = new Set();
              for (const el of document.querySelectorAll("video, video source")) {
                const u = el.currentSrc || el.src || "";
                if (!u || seen.has(u)) continue;
                seen.add(u);
                out.push(u);
              }
              return out;
            })()""",
            await_promise=False,
            timeout=5.0,
        ) or []
    else:
        urls = cdp.eval_js(
            """(() => {
              const out = [];
              const seen = new Set();
              const isExcluded = (u) => {
                const l = u.toLowerCase();
                return l.includes("ssl.gstatic.com")
                  || l.includes("lh3.google.com")
                  || l.includes("googleusercontent.com/a/")
                  || l.includes("googleusercontent.com/ogw/");
              };
              const isPreferred = (img, u) => {
                const l = u.toLowerCase();
                const alt = String(img.alt || "");
                return l.includes("/asb/") || l.startsWith("blob:") || l.startsWith("data:image/") || /tile/i.test(alt);
              };
              const imgs = Array.from(document.querySelectorAll("img")).filter(i => {
                const u = i.currentSrc || i.src || "";
                if (!u || isExcluded(u)) return false;
                if (i.closest("header, nav, .gb_C, [class*='avatar'], [class*='profile']")) return false;
                return i.complete && i.naturalWidth >= 128 && i.naturalHeight >= 128;
              });
              const preferred = imgs.filter(i => isPreferred(i, i.currentSrc || i.src || ""));
              const pool = preferred.length > 0 ? preferred : imgs;
              for (const i of pool) {
                const u = i.currentSrc || i.src || "";
                if (!u || seen.has(u)) continue;
                seen.add(u);
                out.push(u);
              }
              return out;
            })()""",
            await_promise=False,
            timeout=5.0,
        ) or []
    return [str(u) for u in urls if u]


def _annotate_flow_image_meta(meta: dict[str, Any], src_tag: str) -> dict[str, Any]:
    """Attach `download_source` and `degraded_thumbnail` metadata to a saved Flow image item."""
    dl_src = str(src_tag or "flow").strip() or "flow"
    meta["download_source"] = dl_src
    w = int(meta.get("width") or 0)
    h = int(meta.get("height") or 0)
    degraded = bool(dl_src == "flow_page_fetch" and (w < 1024 or h < 1024))
    meta["degraded_thumbnail"] = degraded
    if degraded:
        sys.stderr.write(
            f"[cdp_flow] WARN: flow_page_fetch returned degraded thumbnail ({w}x{h} < 1024px): {meta.get('path', '')}\n"
        )
    return meta


def _is_flow_generating(cdp: Any) -> bool:
    """Return True if Flow currently displays a generation spinner/progressbar/shimmer."""
    try:
        return bool(
            cdp.eval_js(
                """Boolean(document.querySelector(
                  "mat-progress-spinner, mat-progress-bar, [role='progressbar'], [aria-busy='true'], [class*='generating'], [class*='loading-card'], [class*='shimmer']"
                ))""",
                await_promise=False,
                timeout=4.0,
            )
        )
    except Exception:
        return False


def _download_flow_media_bytes(
    cdp: Any,
    *,
    media_url: str,
    media_kind: str,
    allow_paid_upscale: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bytes | None, str]:
    """Download a specific Flow image/video by locating its single-item card's Download button, then falling back to in-page fetch.

    Never blindly calls global `document.querySelector("button[aria-label='Download']")`.
    If the first card download attempt fails, performs `scrollIntoView({block:'center'})` + hover on the card
    and retries once before falling back to `flow_page_fetch`.
    If a resolution menu pops up in `.cdk-overlay-pane`, selects the highest free option (never clicks options mentioning 'credit').
    """
    tmp_dl_dir = Path(tempfile.mkdtemp(prefix="wc_flowdl_"))
    try:
        cdp.send(
            "Browser.setDownloadBehavior",
            {"behavior": "allowAndName", "downloadPath": str(tmp_dl_dir), "eventsEnabled": True},
            timeout=5.0,
        )
        u_json = json.dumps(media_url)
        kind_json = json.dumps(media_kind)
        allow_paid_js = "true" if allow_paid_upscale else "false"

        def _try_card_download(hover_first: bool, wait_sec: float) -> tuple[bytes | None, str]:
            if hover_first:
                hover_pt = cdp.eval_js(
                    f"""(() => {{
                      const targetUrl = {u_json};
                      const kind = {kind_json};
                      const sel = kind === "video" ? "video, video source" : "img";
                      const nodes = Array.from(document.querySelectorAll(sel));
                      const el = nodes.find(n => (n.currentSrc || n.src || "") === targetUrl);
                      if (!el) return null;
                      try {{ el.scrollIntoView({{block: "center", inline: "center"}}); }} catch (e) {{}}
                      const card = el.closest("article, [class*='card'], [class*='tile'], [class*='item']") || el.parentElement || el;
                      for (const evName of ["mouseenter", "mouseover", "mousemove"]) {{
                        try {{
                          card.dispatchEvent(new MouseEvent(evName, {{bubbles: true, cancelable: true}}));
                          el.dispatchEvent(new MouseEvent(evName, {{bubbles: true, cancelable: true}}));
                        }} catch (e) {{}}
                      }}
                      const r = el.getBoundingClientRect();
                      return (r.width > 4 && r.height > 4) ? {{x: r.left + r.width / 2, y: r.top + r.height / 2}} : null;
                    }})()""",
                    await_promise=False,
                    timeout=5.0,
                )
                if isinstance(hover_pt, dict) and hover_pt.get("x") is not None and hover_pt.get("y") is not None:
                    try:
                        if hasattr(cdp, "mouse_move"):
                            cdp.mouse_move(float(hover_pt["x"]), float(hover_pt["y"]), steps=2, sleep_fn=sleep_fn)
                    except Exception:
                        pass
                sleep_fn(0.45)

            clicked_dl = bool(
                cdp.eval_js(
                    f"""(() => {{
                      const targetUrl = {u_json};
                      const kind = {kind_json};
                      const sel = kind === "video" ? "video, video source" : "img";
                      const nodes = Array.from(document.querySelectorAll(sel));
                      const el = nodes.find(n => (n.currentSrc || n.src || "") === targetUrl);
                      if (!el) return false;
                      const mediaTag = kind === "video" ? "video" : "img";
                      // Walk up 1..6 ancestors to find the tightest single-media card container with a Download button
                      let cur = el.parentElement;
                      for (let depth = 1; depth <= 6 && cur && cur !== document.body; depth++) {{
                        const mediaCount = cur.querySelectorAll(mediaTag).length;
                        const dlBtns = Array.from(cur.querySelectorAll("button[aria-label*='Download' i], button[aria-label*='下载']"));
                        if (mediaCount === 1 && dlBtns.length >= 1) {{
                          dlBtns[0].click();
                          return true;
                        }}
                        cur = cur.parentElement;
                      }}
                      return false;
                    }})()""",
                    await_promise=False,
                    timeout=5.0,
                )
            )
            if not clicked_dl:
                return None, ""
            sleep_fn(0.45)
            # If clicking Download opened a resolution menu in `.cdk-overlay-pane`, pick highest free option
            cdp.eval_js(
                f"""(() => {{
                  const allowPaid = {allow_paid_js};
                  const panes = Array.from(document.querySelectorAll(".cdk-overlay-pane"));
                  if (!panes.length) return false;
                  const topPane = panes[panes.length - 1];
                  const items = Array.from(topPane.querySelectorAll("button, [role='menuitem'], [role='option']"))
                    .filter(el => !el.disabled && el.getBoundingClientRect().width > 4);
                  if (!items.length) return false;
                  const safeItems = allowPaid ? items : items.filter(el => !/credit|积分/i.test(el.innerText || ""));
                  if (!safeItems.length) return false;
                  const rank = (el) => {{
                    const t = (el.innerText || "").toLowerCase();
                    if (t.includes("4k")) return 50;
                    if (t.includes("2k")) return 40;
                    if (t.includes("original") || t.includes("原图") || t.includes("1080")) return 35;
                    if (t.includes("1k") || t.includes("720")) return 25;
                    return 10;
                  }};
                  safeItems.sort((a, b) => rank(b) - rank(a));
                  safeItems[0].click();
                  return true;
                }})()""",
                await_promise=False,
                timeout=5.0,
            )
            dl_deadline = time.time() + wait_sec
            while time.time() < dl_deadline:
                files = [
                    f for f in tmp_dl_dir.iterdir()
                    if f.is_file() and not f.name.endswith(".crdownload") and not f.name.endswith(".tmp") and f.stat().st_size > 1024
                ]
                if files:
                    return files[0].read_bytes(), "flow_card_download_button"
                sleep_fn(0.4)
            return None, ""

        raw_dl, tag_dl = _try_card_download(hover_first=False, wait_sec=25.0)
        if raw_dl:
            return raw_dl, tag_dl
        raw_dl, tag_dl = _try_card_download(hover_first=True, wait_sec=15.0)
        if raw_dl:
            return raw_dl, tag_dl
    except Exception:
        pass
    finally:
        try:
            cdp.send("Browser.setDownloadBehavior", {"behavior": "default"}, timeout=3.0)
        except Exception:
            pass
        shutil.rmtree(tmp_dl_dir, ignore_errors=True)

    # Fallback: in-page fetch(media_url, {credentials: 'include'}) -> base64
    if media_url:
        try:
            u_json = json.dumps(media_url)
            b64_res = cdp.eval_js(
                f"""(async () => {{
                  try {{
                    const resp = await fetch({u_json}, {{ credentials: "include" }});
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
                timeout=25.0,
            )
            if isinstance(b64_res, str) and len(b64_res) > 100:
                return base64.b64decode(b64_res), "flow_page_fetch"
        except Exception:
            pass

    return None, ""


def _save_video_bytes(
    raw_bytes: bytes,
    *,
    output_dir: Path,
    filename_stem: str,
    cwd: Path | None = None,
    source: str = "flow",
    duration_sec: float | None = None,
) -> dict[str, Any] | None:
    """Validate minimal MP4/WebM signature and atomically save video file to output_dir."""
    if not raw_bytes or len(raw_bytes) < 2048:
        return None
    ext = ".mp4"
    mime = "video/mp4"
    if raw_bytes[:4] == b"\x1a\x45\xdf\xa3":
        ext = ".webm"
        mime = "video/webm"
    output_dir.mkdir(parents=True, exist_ok=True)
    clean_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (filename_stem or "video").strip()).strip(". ") or "video"
    dest = output_dir / f"{clean_stem}{ext}"
    if dest.exists():
        for idx in range(2, 1000):
            cand = output_dir / f"{clean_stem}_{idx:02d}{ext}"
            if not cand.exists():
                dest = cand
                break
    fs_atomic.atomic_write_bytes(dest, raw_bytes, retries=3)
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
        "bytes": int(len(raw_bytes)),
        "mime": mime,
        "source": source,
    }
    if duration_sec is not None:
        meta["duration_sec"] = float(duration_sec)
    return meta


def _check_credit_guard(
    *,
    quoted_credits: int | None,
    max_credits: int,
    confirm_credits: int | None,
    confirm_before_spend: bool,
    allow_unknown_quote: bool = False,
) -> tuple[bool, str]:
    """Enforce fail-closed credit budget & explicit confirmation guard before clicking Start generation."""
    if quoted_credits is None:
        if allow_unknown_quote:
            return True, ""
        return False, "未能读取 Google Flow 实时积分报价，已按安全策略拦截（未发起生成、未扣分）。"
    if quoted_credits > int(max_credits):
        return (
            False,
            f"本次生成实时报价 {quoted_credits} 积分，超过上限 {int(max_credits)} 积分，已拦截（未发起生成、未扣分）。",
        )
    if quoted_credits > 0 and confirm_before_spend:
        if confirm_credits is None:
            return (
                False,
                f"本次生成将消耗 {quoted_credits} 积分，但未传入 --confirm-credits 显式确认，已拦截（未发起生成、未扣分）。",
            )
        if quoted_credits > int(confirm_credits):
            return (
                False,
                f"本次生成实时报价 {quoted_credits} 积分，高于已确认额度 --confirm-credits={int(confirm_credits)}，已拦截（未发起生成、未扣分）。",
            )
    return True, ""


def run_flow_image_turn(
    *,
    ws_url: str,
    prompt: str,
    attach_files: list[Path] | None = None,
    model: str = "",
    aspect: str = "16:9",
    resolution: str = "",
    count: int = 1,
    output_dir: Path | None = None,
    filename_stem: str = "",
    cwd: Path | None = None,
    max_credits: int = 0,
    confirm_credits: int | None = None,
    no_spend: bool = False,
    timeout_sec: float = 240.0,
    task_id: str = "",
    dedicated_project_url: str = "",
    create_dedicated: bool = True,
    dedicated_title: str = DEFAULT_DEDICATED_PROJECT_TITLE,
    allow_foreground: bool = False,
    exclude_claimed_keys: set[str] | None = None,
    cdp: cdp_protocol.CdpClient | None = None,
    skip_workspace_ensure: bool = False,
    skip_close: bool = False,
    on_heartbeat: Callable[[], None] | None = None,
    on_conversation_url: Callable[[str], None] | None = None,
    on_baseline_media: Callable[[list[str]], None] | None = None,
    on_submit_state: Callable[[str], None] | None = None,
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one Google Flow Image generation turn via pure CDP (defaults to Nano Banana 3, x1, 0 credits)."""
    if cdp is None:
        cdp = cdp_factory(ws_url) if cdp_factory is not None else cdp_protocol.CdpClient(ws_url, timeout=15.0)
    eff_model = (model or "").strip() or "Nano Banana 3"
    eff_resolution = (resolution or "").strip() or "2k"
    target_count = max(1, min(4, int(count or 1)))
    submit_state = SubmitState.NOT_SENT
    conv_url = ""
    quoted_credits: int | None = None
    credit_balance: int | None = None
    resolved_model = eff_model
    baseline_list: list[str] = []
    baseline_captured = False

    def _emit_submit(st: str) -> None:
        nonlocal submit_state
        submit_state = st
        if on_submit_state:
            on_submit_state(st)

    def _res(**kw: Any) -> dict[str, Any]:
        return _make_flow_result(
            media_kind="image",
            resolved_model=resolved_model,
            conv_url=conv_url,
            quoted_credits=quoted_credits,
            credit_balance=credit_balance,
            submit_state=kw.pop("submit_state", submit_state),
            baseline_media_urls=kw.pop("baseline_media_urls", baseline_list if baseline_captured else None),
            baseline_captured=kw.pop("baseline_captured", baseline_captured),
            **kw,
        )

    try:
        _emit_submit(SubmitState.NOT_SENT)
        _enable_silent_background_focus(cdp)
        if skip_workspace_ensure:
            cur_href = ""
            try:
                cur_href = str(cdp.eval_js("location.href", timeout=4.0) or "").strip()
            except Exception:
                cur_href = ""
            conv_url = cur_href or dedicated_project_url or ""
            if on_conversation_url and conv_url:
                on_conversation_url(conv_url)
        else:
            cdp.send("Page.enable", timeout=5.0)
            cdp.send("Runtime.enable", timeout=5.0)

            ok_ws, err_code, ws_detail = _ensure_flow_workspace(
                cdp,
                dedicated_project_url=dedicated_project_url,
                create_dedicated=create_dedicated,
                dedicated_title=dedicated_title,
                sleep_fn=sleep_fn,
            )
            if not ok_ws:
                return _res(
                    status="failed",
                    exit_code=1,
                    error_code=err_code,
                    error=ws_detail,
                    charged="no",
                    next_action="reauth" if err_code == "flow_auth_required" else "fallback_gemini",
                )
            conv_url = ws_detail
            if on_conversation_url and conv_url:
                on_conversation_url(conv_url)

        # Skip account balance overlay (~1s) for normal 0-credit image runs
        if no_spend or int(max_credits or 0) > 0:
            credit_balance = read_flow_credit_balance(cdp, sleep_fn=sleep_fn)
        cfg = configure_flow_composer(
            cdp,
            mode="image",
            model=eff_model,
            aspect=aspect,
            resolution=eff_resolution,
            count=target_count,
            sleep_fn=sleep_fn,
        )
        if not cfg.get("ok"):
            return _res(
                status="failed",
                exit_code=1,
                error_code=str(cfg.get("error_code") or "flow_ui_unavailable"),
                error=str(cfg.get("error") or "Flow 生图配置失败"),
                charged="no",
                next_action="fallback_gemini",
            )
        resolved_model = str(cfg.get("resolved_model") or eff_model)
        quoted_credits = cfg.get("quoted_credits")
        if quoted_credits is not None and quoted_credits > 0 and credit_balance is None:
            credit_balance = read_flow_credit_balance(cdp, sleep_fn=sleep_fn)

        if no_spend:
            return _res(
                status="completed",
                exit_code=0,
                dry_run=True,
                reply=f"[no-spend] Flow Image 实时报价: {quoted_credits} 积分（模型: {resolved_model}，余量: {credit_balance}）",
                charged="no",
                next_action="confirm_or_run",
            )

        # Guard: Flow Image should be 0 credits unless explicitly authorized via max_credits + confirm_credits
        ok_guard, guard_msg = _check_credit_guard(
            quoted_credits=quoted_credits,
            max_credits=max_credits,
            confirm_credits=confirm_credits,
            confirm_before_spend=True,
        )
        if not ok_guard:
            return _res(
                status="failed",
                exit_code=1,
                error_code="credit_guard_blocked",
                error=guard_msg,
                charged="no",
                next_action="confirm_or_lower_budget",
            )

        if attach_files:
            upload_flow_ingredients(cdp, attach_files, sleep_fn=sleep_fn)

        baseline_list = _snapshot_flow_media_srcs(cdp, "image")[:200]
        baseline_captured = True
        baseline_imgs = set(baseline_list)
        baseline_keys = {canonical_flow_media_key(u) for u in baseline_list if u}
        claimed_excl_keys = {canonical_flow_media_key(k) for k in (exclude_claimed_keys or set()) if k}
        excluded_keys = baseline_keys | claimed_excl_keys
        if on_baseline_media:
            on_baseline_media(baseline_list)
        if not _insert_flow_prompt(cdp, prompt, allow_foreground=allow_foreground, sleep_fn=sleep_fn):
            return _res(
                status="failed",
                exit_code=1,
                error_code="flow_ui_unavailable",
                error="未找到 Google Flow 提示词输入框",
                charged="no",
                next_action="fallback_gemini",
            )
        editor_len_before = _read_flow_editor_len(cdp)

        # Enable passive read-only Network POST observation BEFORE clicking Start generation
        _arm_flow_network_monitor(cdp)
        is_free_image = (quoted_credits or 0) == 0
        ok_click, click_err = _click_flow_start_generation(
            cdp,
            allow_foreground=allow_foreground,
            allow_timeout_retry=is_free_image,
            sleep_fn=sleep_fn,
        )
        if not ok_click:
            _emit_submit(SubmitState.NOT_SENT)
            return _res(
                status="failed",
                exit_code=1,
                error_code="flow_submit_not_accepted" if click_err.startswith("start_button_occluded") else "flow_ui_unavailable",
                error=click_err,
                charged="no",
                next_action="fallback_gemini",
            )
        _emit_submit(SubmitState.INDETERMINATE)

        # Verify submission took effect within 7s (prevents 180s blind wait if click was swallowed)
        accepted, _accept_sig = _check_flow_submit_accepted(
            cdp,
            editor_len_before=editor_len_before,
            baseline_media=baseline_imgs,
            media_kind="image",
            wait_sec=7.0,
            sleep_fn=sleep_fn,
        )
        if not accepted and is_free_image:
            # 0-credit image ONLY: Rescue #1 = trusted Enter key; Rescue #2 = trusted direct center click.
            # Never uses untrusted DOM `b.click()`.
            dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)
            if _submit_flow_prompt_via_enter(cdp, allow_foreground=allow_foreground, sleep_fn=sleep_fn):
                accepted, _accept_sig = _check_flow_submit_accepted(
                    cdp,
                    editor_len_before=editor_len_before,
                    baseline_media=baseline_imgs,
                    media_kind="image",
                    wait_sec=5.0,
                    sleep_fn=sleep_fn,
                )
            if not accepted:
                dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)
                ok_rescue, _ = _click_flow_start_generation(
                    cdp,
                    direct_center_click=True,
                    allow_foreground=allow_foreground,
                    allow_timeout_retry=False,
                    sleep_fn=sleep_fn,
                )
                if ok_rescue:
                    accepted, _accept_sig = _check_flow_submit_accepted(
                        cdp,
                        editor_len_before=editor_len_before,
                        baseline_media=baseline_imgs,
                        media_kind="image",
                        wait_sec=5.0,
                        sleep_fn=sleep_fn,
                    )
            if not accepted:
                _emit_submit(SubmitState.NOT_SENT)
                return _res(
                    status="failed",
                    exit_code=1,
                    error_code="flow_submit_not_accepted",
                    error="已尝试通过 Google Flow 信任点击与 Enter 提交，但提示词未清空且未进入生成态（未盲等，未扣分）。",
                    charged="no",
                    next_action="fallback_gemini",
                )

        eff_out_dir = output_dir or (cwd / "outputs" / "wincontrol_images" if cwd else Path(tempfile.gettempdir()) / "wincontrol_images")
        stem = filename_stem or (task_id or f"flow_img_{int(time.time())}")
        deadline = time.time() + max(20.0, float(timeout_sec))
        last_hb = time.time()
        latest_new_imgs: list[str] = []
        partial_idle_since: float | None = None
        partial_idle_polls = 0

        def _save_batch(urls_to_save: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
            saved_out: list[dict[str, Any]] = []
            claimed_out: list[str] = []
            selected = urls_to_save[:target_count]
            for idx, u in enumerate(selected):
                raw_b, src_tag = _download_flow_media_bytes(cdp, media_url=u, media_kind="image", sleep_fn=sleep_fn)
                if raw_b:
                    item_stem = stem if len(selected) == 1 else f"{stem}_{idx + 1:02d}"
                    meta = cdp_media._validate_and_save_image_bytes(
                        raw_b,
                        output_dir=eff_out_dir,
                        filename_stem=item_stem,
                        cwd=cwd,
                        expected_aspect=aspect,
                        source=src_tag or "flow",
                    )
                    if meta:
                        _annotate_flow_image_meta(meta, src_tag or "flow")
                        saved_out.append(meta)
                        ck = canonical_flow_media_key(u)
                        if ck:
                            claimed_out.append(ck)
            return saved_out, claimed_out

        while time.time() < deadline:
            now = time.time()
            if on_heartbeat and (now - last_hb) >= 5.0:
                on_heartbeat()
                last_hb = now
            blk_code, blk_msg = _detect_flow_page_blocker(cdp)
            if blk_code == "flow_quota_exhausted":
                _emit_submit(SubmitState.REFUSED_NOT_BILLED)
                return _res(
                    status="failed",
                    exit_code=1,
                    error_code=blk_code,
                    error=blk_msg,
                    charged="no",
                    next_action="fallback_gemini",
                )
            cur_imgs = _snapshot_flow_media_srcs(cdp, "image")
            new_imgs = [u for u in cur_imgs if canonical_flow_media_key(u) not in excluded_keys]
            if new_imgs:
                latest_new_imgs = new_imgs
                ready_to_download = False
                if target_count <= 1 or len(new_imgs) >= target_count:
                    ready_to_download = True
                else:
                    if not _is_flow_generating(cdp):
                        if partial_idle_since is None:
                            partial_idle_since = now
                            partial_idle_polls = 1
                        else:
                            partial_idle_polls += 1
                        if (now - partial_idle_since) >= 3.0 or partial_idle_polls >= 3:
                            ready_to_download = True
                    else:
                        partial_idle_since = None
                        partial_idle_polls = 0

                if ready_to_download:
                    _emit_submit(SubmitState.ACCEPTED)
                    saved, claimed_keys = _save_batch(new_imgs)
                    if saved:
                        return _res(
                            status="completed",
                            exit_code=0,
                            reply=f"已通过 Google Flow ({resolved_model}) 生成 {len(saved)} 张图片",
                            items=saved,
                            claimed_media_urls=claimed_keys,
                            charged="yes" if (quoted_credits or 0) > 0 else "no",
                            next_action="none",
                        )
            sleep_fn(1.5)

        if latest_new_imgs:
            _emit_submit(SubmitState.ACCEPTED)
            saved, claimed_keys = _save_batch(latest_new_imgs)
            if saved:
                return _res(
                    status="completed",
                    exit_code=0,
                    reply=f"已通过 Google Flow ({resolved_model}) 生成 {len(saved)} 张图片",
                    items=saved,
                    claimed_media_urls=claimed_keys,
                    charged="yes" if (quoted_credits or 0) > 0 else "no",
                    next_action="none",
                )

        return _res(
            status="failed",
            exit_code=1,
            error_code="hard_timeout",
            error=f"Google Flow 生图等待超时 ({int(timeout_sec)}s)，已提交任务不自动重试，请到 Flow 页面核对。",
            charged="maybe" if (quoted_credits or 0) > 0 else "no",
            next_action="reconcile",
        )
    finally:
        if not skip_close:
            cdp.close()


def run_flow_video_turn(
    *,
    ws_url: str,
    prompt: str,
    model: str = "veo_3_1_lite",
    aspect: str = "16:9",
    resolution: str = "720p",
    count: int = 1,
    image_start: Path | None = None,
    image_end: Path | None = None,
    ingredients: list[Path] | None = None,
    output_dir: Path | None = None,
    filename_stem: str = "",
    cwd: Path | None = None,
    max_credits: int = 30,
    confirm_credits: int | None = None,
    confirm_before_spend: bool = True,
    no_spend: bool = False,
    timeout_sec: float = 360.0,
    task_id: str = "",
    dedicated_project_url: str = "",
    create_dedicated: bool = True,
    dedicated_title: str = DEFAULT_DEDICATED_PROJECT_TITLE,
    on_heartbeat: Callable[[], None] | None = None,
    on_conversation_url: Callable[[str], None] | None = None,
    on_baseline_media: Callable[[list[str]], None] | None = None,
    on_submit_state: Callable[[str], None] | None = None,
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one Google Flow Video generation turn with strict credit guards and zero-retry INDETERMINATE safety."""
    cdp = cdp_factory(ws_url) if cdp_factory is not None else cdp_protocol.CdpClient(ws_url, timeout=15.0)
    submit_state = SubmitState.NOT_SENT
    conv_url = ""
    quoted_credits: int | None = None
    credit_balance: int | None = None
    resolved_model = model
    baseline_list: list[str] = []
    baseline_captured = False

    def _emit_submit(st: str) -> None:
        nonlocal submit_state
        submit_state = st
        if on_submit_state:
            on_submit_state(st)

    def _res(**kw: Any) -> dict[str, Any]:
        return _make_flow_result(
            media_kind="video",
            resolved_model=resolved_model,
            conv_url=conv_url,
            quoted_credits=quoted_credits,
            credit_balance=credit_balance,
            max_credits=int(max_credits),
            submit_state=kw.pop("submit_state", submit_state),
            baseline_media_urls=kw.pop("baseline_media_urls", baseline_list if baseline_captured else None),
            baseline_captured=kw.pop("baseline_captured", baseline_captured),
            **kw,
        )

    try:
        _emit_submit(SubmitState.NOT_SENT)
        _enable_silent_background_focus(cdp)
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)

        ok_ws, err_code, ws_detail = _ensure_flow_workspace(
            cdp,
            dedicated_project_url=dedicated_project_url,
            create_dedicated=create_dedicated,
            dedicated_title=dedicated_title,
            sleep_fn=sleep_fn,
        )
        if not ok_ws:
            return _res(
                status="failed",
                exit_code=1,
                error_code=err_code,
                error=ws_detail,
                charged="no",
                next_action="reauth" if err_code == "flow_auth_required" else "none",
            )
        conv_url = ws_detail
        if on_conversation_url and conv_url:
            on_conversation_url(conv_url)

        credit_balance = read_flow_credit_balance(cdp, sleep_fn=sleep_fn)
        video_submode = "frames" if (image_start is not None or image_end is not None) else "ingredients"
        cfg = configure_flow_composer(
            cdp,
            mode="video",
            model=model,
            aspect=aspect,
            resolution=resolution,
            count=count,
            video_submode=video_submode,
            sleep_fn=sleep_fn,
        )
        if not cfg.get("ok"):
            return _res(
                status="failed",
                exit_code=1,
                error_code=str(cfg.get("error_code") or "flow_ui_unavailable"),
                error=str(cfg.get("error") or "Flow 生视频配置失败"),
                charged="no",
                next_action="none",
            )
        resolved_model = str(cfg.get("resolved_model") or model)
        quoted_credits = cfg.get("quoted_credits")

        if no_spend:
            return _res(
                status="completed",
                exit_code=0,
                dry_run=True,
                reply=f"[no-spend] Flow Video 实时报价: {quoted_credits} 积分（模型: {resolved_model}，余量: {credit_balance}）",
                charged="no",
                next_action="confirm_or_run",
            )

        # Hard credit guard BEFORE uploading or clicking Start generation
        ok_guard, guard_msg = _check_credit_guard(
            quoted_credits=quoted_credits,
            max_credits=max_credits,
            confirm_credits=confirm_credits,
            confirm_before_spend=confirm_before_spend,
        )
        if not ok_guard:
            return _res(
                status="failed",
                exit_code=1,
                error_code="credit_guard_blocked",
                error=guard_msg,
                charged="no",
                next_action="confirm_or_lower_budget",
            )

        upload_list: list[Path] = []
        if image_start is not None:
            upload_list.append(image_start)
        if image_end is not None:
            upload_list.append(image_end)
        if ingredients:
            upload_list.extend(ingredients)
        if upload_list:
            upload_flow_ingredients(cdp, upload_list, sleep_fn=sleep_fn)

        baseline_list = _snapshot_flow_media_srcs(cdp, "video")[:200]
        baseline_captured = True
        baseline_vids = set(baseline_list)
        baseline_keys = {canonical_flow_media_key(u) for u in baseline_list if u}
        if on_baseline_media:
            on_baseline_media(baseline_list)
        if not _insert_flow_prompt(cdp, prompt, sleep_fn=sleep_fn):
            return _res(
                status="failed",
                exit_code=1,
                error_code="flow_ui_unavailable",
                error="未找到 Google Flow 提示词输入框",
                charged="no",
                next_action="fix_input",
            )

        # CRITICAL BILLING SAFETY: pre-click occlusion check keeps NOT_SENT if occluded;
        # once actually clicked, immediately enter INDETERMINATE and NEVER click twice!
        editor_len_before = _read_flow_editor_len(cdp)
        net_armed = _arm_flow_network_monitor(cdp)
        ok_click, click_err = _click_flow_start_generation(cdp, sleep_fn=sleep_fn)
        if not ok_click:
            _emit_submit(SubmitState.NOT_SENT)
            return _res(
                status="failed",
                exit_code=1,
                error_code="flow_submit_not_accepted" if click_err.startswith("start_button_occluded") else "flow_ui_unavailable",
                error=click_err,
                charged="no",
                next_action="fix_input",
            )
        _emit_submit(SubmitState.INDETERMINATE)

        eff_out_dir = output_dir or (cwd / "outputs" / "wincontrol_videos" if cwd else Path(tempfile.gettempdir()) / "wincontrol_videos")
        stem = filename_stem or (task_id or f"flow_vid_{int(time.time())}")
        deadline = time.time() + max(30.0, float(timeout_sec))
        last_hb = time.time()

        try:
            # Passive post-click verification for paid video (ZERO second click / ZERO retry!).
            # Only fast-fails to NOT_SENT when network monitor was armed, ZERO POST/reCAPTCHA occurred,
            # editor text remained intact, and Start generation button is still enabled & idle.
            if editor_len_before > 0:
                accepted_v, _sig_v = _check_flow_submit_accepted(
                    cdp,
                    editor_len_before=editor_len_before,
                    baseline_media=baseline_vids,
                    media_kind="video",
                    wait_sec=8.0,
                    sleep_fn=sleep_fn,
                )
                if not accepted_v and net_armed:
                    st_after = cdp.eval_js(
                        """(() => {
                          const ed = document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']");
                          const edLen = ed ? (ed.innerText || ed.textContent || "").trim().length : 0;
                          const btn = document.querySelector("button[aria-label='Start generation']");
                          const btnFound = Boolean(btn);
                          const btnDisabled = Boolean(btn && (btn.disabled || btn.getAttribute("aria-disabled") === "true"));
                          const hasProgress = Boolean(
                            document.querySelector(
                              "mat-progress-spinner, mat-progress-bar, [role='progressbar'], [aria-busy='true'], [class*='generating'], [class*='loading-card'], [class*='shimmer']"
                            )
                          );
                          return {edLen, btnFound, btnDisabled, hasProgress};
                        })()""",
                        await_promise=False,
                        timeout=5.0,
                    ) or {}
                    if (
                        isinstance(st_after, dict)
                        and int(st_after.get("edLen", 0) or 0) >= max(1, int(editor_len_before * 0.8))
                        and bool(st_after.get("btnFound"))
                        and not bool(st_after.get("btnDisabled"))
                        and not bool(st_after.get("hasProgress"))
                    ):
                        _emit_submit(SubmitState.NOT_SENT)
                        return _res(
                            status="failed",
                            exit_code=1,
                            error_code="flow_submit_not_accepted",
                            error="已点击 Flow 视频生成按钮但未检测到网络 POST 或生成态，且提示词未清空（严禁自动重发，未盲等 360s）。",
                            charged="no",
                            next_action="fix_input",
                        )

            while time.time() < deadline:
                now = time.time()
                if on_heartbeat and (now - last_hb) >= 5.0:
                    on_heartbeat()
                    last_hb = now
                blk_code, blk_msg = _detect_flow_page_blocker(cdp)
                if blk_code == "flow_quota_exhausted":
                    _emit_submit(SubmitState.REFUSED_NOT_BILLED)
                    return _res(
                        status="failed",
                        exit_code=1,
                        error_code=blk_code,
                        error=blk_msg,
                        charged="no",
                        next_action="none",
                    )
                cur_vids = _snapshot_flow_media_srcs(cdp, "video")
                new_vids = [u for u in cur_vids if canonical_flow_media_key(u) not in baseline_keys]
                if new_vids:
                    _emit_submit(SubmitState.ACCEPTED)
                    saved_vids: list[dict[str, Any]] = []
                    claimed_keys: list[str] = []
                    for idx, u in enumerate(new_vids[: max(1, int(count or 1))]):
                        raw_b, src_tag = _download_flow_media_bytes(cdp, media_url=u, media_kind="video", sleep_fn=sleep_fn)
                        if raw_b:
                            item_stem = stem if len(new_vids) == 1 else f"{stem}_{idx + 1:02d}"
                            meta = _save_video_bytes(
                                raw_b,
                                output_dir=eff_out_dir,
                                filename_stem=item_stem,
                                cwd=cwd,
                                source=src_tag or "flow",
                                duration_sec=8.0,
                            )
                            if meta:
                                saved_vids.append(meta)
                                ck = canonical_flow_media_key(u)
                                if ck:
                                    claimed_keys.append(ck)
                    if saved_vids:
                        return _res(
                            status="completed",
                            exit_code=0,
                            reply=f"已通过 Google Flow ({resolved_model}) 生成 {len(saved_vids)} 段视频",
                            items=saved_vids,
                            claimed_media_urls=claimed_keys,
                            charged="yes" if (quoted_credits or 0) > 0 else "no",
                            next_action="none",
                        )
                sleep_fn(2.0)
        except Exception as exc:
            return _res(
                status="failed",
                exit_code=1,
                error_code="flow_submit_indeterminate",
                error=f"已点击生成后发生异常（严禁自动重发以防重复扣分）：{exc}",
                submit_state=SubmitState.INDETERMINATE,
                charged="maybe",
                next_action="reconcile",
            )

        return _res(
            status="failed",
            exit_code=1,
            error_code="hard_timeout",
            error=f"Google Flow 视频生成等待超时 ({int(timeout_sec)}s)，已提交任务绝不自动重发，请到 Flow 页面核对产物与积分。",
            submit_state=SubmitState.INDETERMINATE,
            charged="maybe",
            next_action="reconcile",
        )
    finally:
        cdp.close()


def harvest_flow_media(
    *,
    ws_url: str,
    media_kind: str = "image",
    output_dir: Path,
    filename_stem: str = "",
    cwd: Path | None = None,
    expected_aspect: str = "",
    wait_finish_sec: float = 30.0,
    exclude_urls: set[str] | list[str] | None = None,
    expected_project_url: str = "",
    max_items: int = 1,
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Zero-credit harvest of the latest generated image or video from an existing Google Flow project tab."""
    kind = "video" if str(media_kind or "").strip().lower() == "video" else "image"
    exclude_keys = {canonical_flow_media_key(u) for u in (exclude_urls or []) if u}
    exp_pid = extract_flow_project_id(expected_project_url) if expected_project_url else ""
    cdp = cdp_factory(ws_url) if cdp_factory is not None else cdp_protocol.CdpClient(ws_url, timeout=15.0)
    conv_url = ""
    try:
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)
        if exp_pid:
            try:
                cur_u = str(cdp.eval_js("location.href || ''", await_promise=False, timeout=4.0) or "")
                if extract_flow_project_id(cur_u) != exp_pid:
                    cdp.send("Page.navigate", {"url": expected_project_url}, timeout=10.0)
                    sleep_fn(1.5)
            except Exception:
                pass

        deadline = time.time() + max(5.0, float(wait_finish_sec))
        last_urls: list[str] = []
        saw_only_excluded = False
        while True:
            info = cdp.eval_js(
                """(() => ({
                  url: location.href || "",
                  text: (document.body ? (document.body.innerText || "") : "").slice(0, 3000),
                  generating: Boolean(document.querySelector(
                    "mat-progress-spinner, mat-progress-bar, [role='progressbar'], [aria-busy='true'], [class*='generating'], [class*='loading-card'], [class*='shimmer']"
                  ))
                }))()""",
                await_promise=False,
                timeout=6.0,
            ) or {}
            conv_url = str(info.get("url") or conv_url)
            txt = str(info.get("text") or "")
            if "accounts.google.com" in conv_url.lower() or _AUTH_REQUIRED_RE.search(txt):
                return {
                    "ok": False,
                    "status": "needs_human",
                    "exit_code": 4,
                    "error_code": "flow_auth_required",
                    "error": "Google Flow 拾取页需要人工登录。",
                    "engine_used": "flow",
                    "conversation_url": conv_url,
                }

            dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)
            cur_urls = _snapshot_flow_media_srcs(cdp, kind)
            fresh_urls = [u for u in cur_urls if canonical_flow_media_key(u) not in exclude_keys]
            if fresh_urls:
                last_urls = fresh_urls
                saw_only_excluded = False
            elif cur_urls and exclude_keys:
                saw_only_excluded = True
            is_generating = bool(info.get("generating"))
            if last_urls and not is_generating:
                break
            if time.time() >= deadline:
                break
            sleep_fn(1.5)

        if not last_urls:
            if saw_only_excluded:
                return {
                    "ok": False,
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "no_new_media_found",
                    "error": "Google Flow 页面仅检测到任务启动前或已被其他任务认领的历史产物，未发现本次任务的新产物（已拦截，防止串图）。",
                    "engine_used": "flow",
                    "conversation_url": conv_url,
                }
            return {
                "ok": False,
                "status": "failed",
                "exit_code": 1,
                "error_code": "no_media_found",
                "error": f"未在 Google Flow 页面检测到可拾取的{('视频' if kind == 'video' else '图片')}产物。",
                "engine_used": "flow",
                "conversation_url": conv_url,
            }

        # Flow prepends the newest batch at the top of the project feed (index 0)
        stem = filename_stem or f"flow_harvest_{int(time.time())}"
        eff_max = max(1, int(max_items or 1))
        if eff_max == 1:
            candidates = [last_urls[0]] + ([last_urls[-1]] if len(last_urls) > 1 and last_urls[-1] != last_urls[0] else [])
        else:
            candidates = list(last_urls[:eff_max])
        saved_items: list[dict[str, Any]] = []
        claimed_keys: list[str] = []
        for idx, target_url in enumerate(candidates):
            raw_b, src_tag = _download_flow_media_bytes(
                cdp,
                media_url=target_url,
                media_kind=kind,
                allow_paid_upscale=False,
                sleep_fn=sleep_fn,
            )
            if not raw_b:
                continue
            ck = canonical_flow_media_key(target_url)
            item_stem = stem if eff_max == 1 or len(candidates) == 1 else f"{stem}_{idx + 1:02d}"
            if kind == "video":
                meta = _save_video_bytes(
                    raw_b,
                    output_dir=output_dir,
                    filename_stem=item_stem,
                    cwd=cwd,
                    source=src_tag or "flow_harvest",
                    duration_sec=8.0,
                )
            else:
                meta = cdp_media._validate_and_save_image_bytes(
                    raw_b,
                    output_dir=output_dir,
                    filename_stem=item_stem,
                    cwd=cwd,
                    expected_aspect=expected_aspect,
                    source=src_tag or "flow_harvest",
                )
                if meta:
                    _annotate_flow_image_meta(meta, src_tag or "flow_harvest")
            if meta:
                saved_items.append(meta)
                if ck:
                    claimed_keys.append(ck)
                if len(saved_items) >= eff_max:
                    break

        if saved_items:
            if kind == "video":
                return {
                    "ok": True,
                    "status": "completed",
                    "exit_code": 0,
                    "reply": f"已从 Google Flow 零额度拾取 {len(saved_items)} 段视频",
                    "videos": saved_items,
                    "claimed_media_urls": claimed_keys,
                    "engine_used": "flow",
                    "conversation_url": conv_url,
                }
            return {
                "ok": True,
                "status": "completed",
                "exit_code": 0,
                "reply": f"已从 Google Flow 零额度拾取 {len(saved_items)} 张图片",
                "images": saved_items,
                "claimed_media_urls": claimed_keys,
                "engine_used": "flow",
                "conversation_url": conv_url,
            }

        return {
            "ok": False,
            "status": "failed",
            "exit_code": 1,
            "error_code": "no_media_found",
            "error": "检测到 Google Flow 产物节点但下载/校验失败。",
            "engine_used": "flow",
            "conversation_url": conv_url,
        }
    finally:
        cdp.close()
