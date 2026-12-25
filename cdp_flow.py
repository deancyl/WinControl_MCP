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
import json
import re
import shutil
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
    r"daily\s+limit\s+reached|out\s+of\s+credits|not\s+enough\s+credits|insufficient\s+credits|quota\s+exceeded|too\s+many\s+requests|积分不足|额度已用完|今日次数已用完",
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


def _is_flow_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return u.startswith("https://flow.google.com") or u.startswith("http://flow.google.com")


def _is_flow_project_url(url: str) -> bool:
    return _is_flow_url(url) and "/project/" in (url or "").lower()


def open_or_reuse_flow_tab(
    port: int,
    *,
    project_url: str = "",
    force_new_tab: bool = False,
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

    enc = urllib.parse.quote(target_url, safe=":/?&=%")
    created = put_json(f"http://127.0.0.1:{int(port)}/json/new?{enc}", timeout=6.0)
    if not isinstance(created, dict) or not created.get("webSocketDebuggerUrl"):
        raise RuntimeError(f"无法在 CDP:{port} 创建 Google Flow 标签页")
    return created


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
        """(() => ({
          url: location.href || "",
          text: (document.body ? (document.body.innerText || "") : "").slice(0, 3000)
        }))()""",
        await_promise=False,
        timeout=6.0,
    ) or {}
    url = str(info.get("url") or "")
    txt = str(info.get("text") or "")
    if "accounts.google.com" in url.lower() or _AUTH_REQUIRED_RE.search(txt):
        return "flow_auth_required", "Google Flow 需要登录账号，请先在托管 Chrome 中完成 Google 登录。"
    if _GEO_BLOCKED_RE.search(txt):
        return "flow_geo_blocked", "当前账号所在地区暂不支持 Google Flow。"
    if _QUOTA_EXHAUSTED_RE.search(txt):
        return "flow_quota_exhausted", "Google Flow 当前额度或积分不足。"
    return "", ""


def _ensure_flow_workspace(cdp: Any, *, sleep_fn: Callable[[float], None] = time.sleep) -> tuple[bool, str, str]:
    """Ensure the Flow tab is inside a `/project/<uuid>` workspace (navigates to an existing project or creates one)."""
    deadline = time.time() + 18.0
    while time.time() < deadline:
        url = str(cdp.eval_js("location.href || ''", await_promise=False, timeout=5.0) or "")
        err_code, err_msg = _detect_flow_page_blocker(cdp)
        if err_code:
            return False, err_code, err_msg
        dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)

        if _is_flow_project_url(url):
            has_composer = bool(
                cdp.eval_js(
                    """Boolean(
                      document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']")
                      || document.querySelector("[aria-label='Flow Agent'], [aria-label='Settings trigger'], button.settings-trigger-button")
                    )""",
                    await_promise=False,
                    timeout=5.0,
                )
            )
            if has_composer:
                return True, "", url
            sleep_fn(0.8)
            continue

        # On flow.google.com home: open Projects tab and reuse an existing project (or click New project)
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
                sleep_fn(1.5)
    finally:
        try:
            cdp.send("Page.setInterceptFileChooserDialog", {"enabled": False}, timeout=5.0)
        except Exception:
            pass
    return attached


def _insert_flow_prompt(cdp: Any, prompt: str, *, sleep_fn: Callable[[float], None] = time.sleep) -> bool:
    """Bring Flow tab to front, focus ProseMirror textbox, clear existing text, and insert prompt via CDP."""
    try:
        cdp.send("Page.bringToFront", timeout=4.0)
        sleep_fn(0.2)
    except Exception:
        pass
    focused = bool(
        cdp.eval_js(
            """(() => {
              const ed = document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']");
              if (!ed) return false;
              ed.focus();
              return true;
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
    sleep_fn(0.4)
    return True


def _submit_flow_prompt_via_enter(cdp: Any, *, sleep_fn: Callable[[float], None] = time.sleep) -> bool:
    """Submit the current Flow prompt via a trusted Enter key inside the ProseMirror editor.

    Flow binds `(submit)` on `flow-rich-text-editor` directly to `submit(e)` where `e.isTrusted === true`.
    """
    try:
        cdp.send("Page.bringToFront", timeout=4.0)
        sleep_fn(0.15)
    except Exception:
        pass
    ready = bool(
        cdp.eval_js(
            """(() => {
              const ed = document.querySelector("div[role='textbox'].ProseMirror, [contenteditable='true'][role='textbox']");
              if (!ed) return false;
              const txt = (ed.innerText || ed.textContent || "").trim();
              if (!txt) return false;
              ed.focus();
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
    force_dom_click: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Click Flow's `Start generation` (`arrow_forward`) button with trusted CDP input ONLY.

    Never calls DOM `b.click()` because Flow's `flow-base-prompt-box.submit(a)` rejects untrusted events
    (`a.isTrusted === false`). Always activates the tab BEFORE probing coordinates.
    If the button is occluded (e.g. by `.glue-cookie-notification-bar`), attempts overlay dismissal +
    `scrollIntoView({block: 'center'})` and re-checks; if still occluded, returns `(False, 'start_button_occluded: ...')`
    so caller stays in `NOT_SENT` and NEVER enters `INDETERMINATE`.
    """
    use_direct_center = bool(direct_center_click or force_dom_click)
    try:
        cdp.send("Page.bringToFront", timeout=4.0)
        sleep_fn(0.25)
    except Exception:
        pass

    dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)
    btn = _probe_flow_start_button(cdp, scroll_into_view=True)
    if not btn.get("found"):
        return False, "未找到 Start generation 按钮"
    if btn.get("disabled"):
        return False, "Start generation 按钮处于禁用态（提示词可能未生效或参数不完整）"

    if btn.get("occluded"):
        dismiss_flow_overlays(cdp, sleep_fn=sleep_fn)
        btn = _probe_flow_start_button(cdp, scroll_into_view=True)
        if not btn.get("found"):
            return False, "未找到 Start generation 按钮"
        if btn.get("disabled"):
            return False, "Start generation 按钮处于禁用态（提示词可能未生效或参数不完整）"
        if btn.get("occluded"):
            return False, f"start_button_occluded: Start generation 按钮被遮挡 (topEl={btn.get('topDesc', 'unknown')})"

    cx = float(btn["x"])
    cy = float(btn["y"])
    try:
        if use_direct_center:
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
                {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1},
                timeout=10.0,
            )
        elif hasattr(cdp, "human_move_and_click"):
            cdp.human_move_and_click(
                cx,
                cy,
                box={"x": btn["boxX"], "y": btn["boxY"], "width": btn["width"], "height": btn["height"]},
                sleep_fn=sleep_fn,
            )
        else:
            cdp.mouse_click(cx, cy)
    except Exception as exc:
        return False, f"Start generation 信任鼠标点击失败: {exc}"
    return True, ""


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
    """Poll briefly (6-8s) after clicking Start generation to confirm submission took effect."""
    deadline = time.time() + max(1.0, float(wait_sec))
    while True:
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
        if any(u not in baseline_media for u in cur_media):
            return True, "new_media_appeared"
        if time.time() >= deadline:
            break
        sleep_fn(1.0)
    return False, "no_submit_signal"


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
        if clicked_dl:
            sleep_fn(0.45)
            # If clicking Download opened a resolution menu in `.cdk-overlay-pane`, pick highest free option
            allow_paid_js = "true" if allow_paid_upscale else "false"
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
            dl_deadline = time.time() + 25.0
            while time.time() < dl_deadline:
                files = [
                    f for f in tmp_dl_dir.iterdir()
                    if f.is_file() and not f.name.endswith(".crdownload") and not f.name.endswith(".tmp") and f.stat().st_size > 1024
                ]
                if files:
                    return files[0].read_bytes(), "flow_card_download_button"
                sleep_fn(0.4)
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
    model: str = "Nano Banana 3",
    aspect: str = "16:9",
    resolution: str = "2k",
    count: int = 1,
    output_dir: Path | None = None,
    filename_stem: str = "",
    cwd: Path | None = None,
    max_credits: int = 0,
    confirm_credits: int | None = None,
    no_spend: bool = False,
    timeout_sec: float = 240.0,
    task_id: str = "",
    on_heartbeat: Callable[[], None] | None = None,
    on_conversation_url: Callable[[str], None] | None = None,
    on_baseline_media: Callable[[list[str]], None] | None = None,
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one Google Flow Image generation turn via pure CDP (defaults to Nano Banana 3, x1, 0 credits)."""
    cdp = cdp_factory(ws_url) if cdp_factory is not None else cdp_protocol.CdpClient(ws_url, timeout=15.0)
    submit_state = SubmitState.NOT_SENT
    conv_url = ""
    quoted_credits: int | None = None
    credit_balance: int | None = None
    resolved_model = model
    try:
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)

        ok_ws, err_code, ws_detail = _ensure_flow_workspace(cdp, sleep_fn=sleep_fn)
        if not ok_ws:
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": err_code,
                "error": ws_detail,
                "reply": "",
                "images": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "reauth" if err_code == "flow_auth_required" else "fallback_gemini",
            }
        conv_url = ws_detail
        if on_conversation_url and conv_url:
            on_conversation_url(conv_url)

        credit_balance = read_flow_credit_balance(cdp, sleep_fn=sleep_fn)
        cfg = configure_flow_composer(
            cdp,
            mode="image",
            model=model,
            aspect=aspect,
            resolution=resolution,
            count=count,
            sleep_fn=sleep_fn,
        )
        if not cfg.get("ok"):
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": str(cfg.get("error_code") or "flow_ui_unavailable"),
                "error": str(cfg.get("error") or "Flow 生图配置失败"),
                "reply": "",
                "images": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "fallback_gemini",
            }
        resolved_model = str(cfg.get("resolved_model") or model)
        quoted_credits = cfg.get("quoted_credits")

        if no_spend:
            return {
                "status": "completed",
                "exit_code": 0,
                "dry_run": True,
                "reply": f"[no-spend] Flow Image 实时报价: {quoted_credits} 积分（模型: {resolved_model}，余量: {credit_balance}）",
                "images": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "confirm_or_run",
            }

        # Guard: Flow Image should be 0 credits unless explicitly authorized via max_credits + confirm_credits
        ok_guard, guard_msg = _check_credit_guard(
            quoted_credits=quoted_credits,
            max_credits=max_credits,
            confirm_credits=confirm_credits,
            confirm_before_spend=True,
        )
        if not ok_guard:
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "credit_guard_blocked",
                "error": guard_msg,
                "reply": "",
                "images": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "confirm_or_lower_budget",
            }

        if attach_files:
            upload_flow_ingredients(cdp, attach_files, sleep_fn=sleep_fn)

        baseline_list = _snapshot_flow_media_srcs(cdp, "image")
        baseline_imgs = set(baseline_list)
        if on_baseline_media:
            on_baseline_media(baseline_list[:60])
        if not _insert_flow_prompt(cdp, prompt, sleep_fn=sleep_fn):
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "flow_ui_unavailable",
                "error": "未找到 Google Flow 提示词输入框",
                "reply": "",
                "images": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "baseline_media_urls": baseline_list[:60],
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "fallback_gemini",
            }
        editor_len_before = _read_flow_editor_len(cdp)

        # Pre-click hit-test occlusion check + submit verification
        ok_click, click_err = _click_flow_start_generation(cdp, sleep_fn=sleep_fn)
        if not ok_click:
            submit_state = SubmitState.NOT_SENT
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "flow_submit_not_accepted" if click_err.startswith("start_button_occluded") else "flow_ui_unavailable",
                "error": click_err,
                "reply": "",
                "images": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "baseline_media_urls": baseline_list[:60],
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "fallback_gemini",
            }
        submit_state = SubmitState.INDETERMINATE

        # Verify submission took effect within 7s (prevents 180s blind wait if click was swallowed)
        is_free_image = (quoted_credits or 0) == 0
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
            if _submit_flow_prompt_via_enter(cdp, sleep_fn=sleep_fn):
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
                ok_rescue, _ = _click_flow_start_generation(cdp, direct_center_click=True, sleep_fn=sleep_fn)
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
                submit_state = SubmitState.NOT_SENT
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "flow_submit_not_accepted",
                    "error": "已尝试通过 Google Flow 信任点击与 Enter 提交，但提示词未清空且未进入生成态（未盲等，未扣分）。",
                    "reply": "",
                    "images": [],
                    "engine_used": "flow",
                    "resolved_model": resolved_model,
                    "conversation_url": conv_url,
                    "quoted_credits": quoted_credits,
                    "credit_balance": credit_balance,
                    "baseline_media_urls": baseline_list[:60],
                    "submit_state": submit_state,
                    "charged": "no",
                    "next_action": "fallback_gemini",
                }

        eff_out_dir = output_dir or (cwd / "outputs" / "wincontrol_images" if cwd else Path(tempfile.gettempdir()) / "wincontrol_images")
        stem = filename_stem or (task_id or f"flow_img_{int(time.time())}")
        deadline = time.time() + max(20.0, float(timeout_sec))
        last_hb = time.time()

        while time.time() < deadline:
            now = time.time()
            if on_heartbeat and (now - last_hb) >= 5.0:
                on_heartbeat()
                last_hb = now
            blk_code, blk_msg = _detect_flow_page_blocker(cdp)
            if blk_code == "flow_quota_exhausted":
                submit_state = SubmitState.REFUSED_NOT_BILLED
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": blk_code,
                    "error": blk_msg,
                    "reply": "",
                    "images": [],
                    "engine_used": "flow",
                    "resolved_model": resolved_model,
                    "conversation_url": conv_url,
                    "quoted_credits": quoted_credits,
                    "credit_balance": credit_balance,
                    "submit_state": submit_state,
                    "charged": "no",
                    "next_action": "fallback_gemini",
                }
            cur_imgs = _snapshot_flow_media_srcs(cdp, "image")
            new_imgs = [u for u in cur_imgs if u not in baseline_imgs]
            if new_imgs:
                submit_state = SubmitState.ACCEPTED
                saved: list[dict[str, Any]] = []
                for idx, u in enumerate(new_imgs[: max(1, int(count or 1))]):
                    raw_b, src_tag = _download_flow_media_bytes(cdp, media_url=u, media_kind="image", sleep_fn=sleep_fn)
                    if raw_b:
                        item_stem = stem if len(new_imgs) == 1 else f"{stem}_{idx + 1:02d}"
                        meta = cdp_media._validate_and_save_image_bytes(
                            raw_b,
                            output_dir=eff_out_dir,
                            filename_stem=item_stem,
                            cwd=cwd,
                            expected_aspect=aspect,
                            source=src_tag or "flow",
                        )
                        if meta:
                            saved.append(meta)
                if saved:
                    return {
                        "status": "completed",
                        "exit_code": 0,
                        "reply": f"已通过 Google Flow ({resolved_model}) 生成 {len(saved)} 张图片",
                        "images": saved,
                        "engine_used": "flow",
                        "resolved_model": resolved_model,
                        "conversation_url": conv_url,
                        "quoted_credits": quoted_credits,
                        "credit_balance": credit_balance,
                        "submit_state": submit_state,
                        "charged": "yes" if (quoted_credits or 0) > 0 else "no",
                        "next_action": "none",
                    }
            sleep_fn(1.5)

        return {
            "status": "failed",
            "exit_code": 1,
            "error_code": "hard_timeout",
            "error": f"Google Flow 生图等待超时 ({int(timeout_sec)}s)，已提交任务不自动重试，请到 Flow 页面核对。",
            "reply": "",
            "images": [],
            "engine_used": "flow",
            "resolved_model": resolved_model,
            "conversation_url": conv_url,
            "quoted_credits": quoted_credits,
            "credit_balance": credit_balance,
            "submit_state": submit_state,
            "charged": "maybe" if (quoted_credits or 0) > 0 else "no",
            "next_action": "reconcile",
        }
    finally:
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
    on_heartbeat: Callable[[], None] | None = None,
    on_conversation_url: Callable[[str], None] | None = None,
    on_baseline_media: Callable[[list[str]], None] | None = None,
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
    try:
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)

        ok_ws, err_code, ws_detail = _ensure_flow_workspace(cdp, sleep_fn=sleep_fn)
        if not ok_ws:
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": err_code,
                "error": ws_detail,
                "reply": "",
                "videos": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "max_credits": int(max_credits),
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "reauth" if err_code == "flow_auth_required" else "none",
            }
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
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": str(cfg.get("error_code") or "flow_ui_unavailable"),
                "error": str(cfg.get("error") or "Flow 生视频配置失败"),
                "reply": "",
                "videos": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "max_credits": int(max_credits),
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "none",
            }
        resolved_model = str(cfg.get("resolved_model") or model)
        quoted_credits = cfg.get("quoted_credits")

        if no_spend:
            return {
                "status": "completed",
                "exit_code": 0,
                "dry_run": True,
                "reply": f"[no-spend] Flow Video 实时报价: {quoted_credits} 积分（模型: {resolved_model}，余量: {credit_balance}）",
                "videos": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "max_credits": int(max_credits),
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "confirm_or_run",
            }

        # Hard credit guard BEFORE uploading or clicking Start generation
        ok_guard, guard_msg = _check_credit_guard(
            quoted_credits=quoted_credits,
            max_credits=max_credits,
            confirm_credits=confirm_credits,
            confirm_before_spend=confirm_before_spend,
        )
        if not ok_guard:
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "credit_guard_blocked",
                "error": guard_msg,
                "reply": "",
                "videos": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "max_credits": int(max_credits),
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "confirm_or_lower_budget",
            }

        upload_list: list[Path] = []
        if image_start is not None:
            upload_list.append(image_start)
        if image_end is not None:
            upload_list.append(image_end)
        if ingredients:
            upload_list.extend(ingredients)
        if upload_list:
            upload_flow_ingredients(cdp, upload_list, sleep_fn=sleep_fn)

        baseline_list = _snapshot_flow_media_srcs(cdp, "video")
        baseline_vids = set(baseline_list)
        if on_baseline_media:
            on_baseline_media(baseline_list[:60])
        if not _insert_flow_prompt(cdp, prompt, sleep_fn=sleep_fn):
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "flow_ui_unavailable",
                "error": "未找到 Google Flow 提示词输入框",
                "reply": "",
                "videos": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "max_credits": int(max_credits),
                "baseline_media_urls": baseline_list[:60],
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "fix_input",
            }

        # CRITICAL BILLING SAFETY: pre-click occlusion check keeps NOT_SENT if occluded;
        # once actually clicked, immediately enter INDETERMINATE and NEVER click twice!
        ok_click, click_err = _click_flow_start_generation(cdp, sleep_fn=sleep_fn)
        if not ok_click:
            submit_state = SubmitState.NOT_SENT
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "flow_submit_not_accepted" if click_err.startswith("start_button_occluded") else "flow_ui_unavailable",
                "error": click_err,
                "reply": "",
                "videos": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "max_credits": int(max_credits),
                "baseline_media_urls": baseline_list[:60],
                "submit_state": submit_state,
                "charged": "no",
                "next_action": "fix_input",
            }
        submit_state = SubmitState.INDETERMINATE

        eff_out_dir = output_dir or (cwd / "outputs" / "wincontrol_videos" if cwd else Path(tempfile.gettempdir()) / "wincontrol_videos")
        stem = filename_stem or (task_id or f"flow_vid_{int(time.time())}")
        deadline = time.time() + max(30.0, float(timeout_sec))
        last_hb = time.time()

        try:
            while time.time() < deadline:
                now = time.time()
                if on_heartbeat and (now - last_hb) >= 5.0:
                    on_heartbeat()
                    last_hb = now
                blk_code, blk_msg = _detect_flow_page_blocker(cdp)
                if blk_code == "flow_quota_exhausted":
                    submit_state = SubmitState.REFUSED_NOT_BILLED
                    return {
                        "status": "failed",
                        "exit_code": 1,
                        "error_code": blk_code,
                        "error": blk_msg,
                        "reply": "",
                        "videos": [],
                        "engine_used": "flow",
                        "resolved_model": resolved_model,
                        "conversation_url": conv_url,
                        "quoted_credits": quoted_credits,
                        "credit_balance": credit_balance,
                        "max_credits": int(max_credits),
                        "submit_state": submit_state,
                        "charged": "no",
                        "next_action": "none",
                    }
                cur_vids = _snapshot_flow_media_srcs(cdp, "video")
                new_vids = [u for u in cur_vids if u not in baseline_vids]
                if new_vids:
                    submit_state = SubmitState.ACCEPTED
                    saved_vids: list[dict[str, Any]] = []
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
                    if saved_vids:
                        return {
                            "status": "completed",
                            "exit_code": 0,
                            "reply": f"已通过 Google Flow ({resolved_model}) 生成 {len(saved_vids)} 段视频",
                            "videos": saved_vids,
                            "engine_used": "flow",
                            "resolved_model": resolved_model,
                            "conversation_url": conv_url,
                            "quoted_credits": quoted_credits,
                            "credit_balance": credit_balance,
                            "max_credits": int(max_credits),
                            "submit_state": submit_state,
                            "charged": "yes" if (quoted_credits or 0) > 0 else "no",
                            "next_action": "none",
                        }
                sleep_fn(2.0)
        except Exception as exc:
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "flow_submit_indeterminate",
                "error": f"已点击生成后发生异常（严禁自动重发以防重复扣分）：{exc}",
                "reply": "",
                "videos": [],
                "engine_used": "flow",
                "resolved_model": resolved_model,
                "conversation_url": conv_url,
                "quoted_credits": quoted_credits,
                "credit_balance": credit_balance,
                "max_credits": int(max_credits),
                "submit_state": SubmitState.INDETERMINATE,
                "charged": "maybe",
                "next_action": "reconcile",
            }

        return {
            "status": "failed",
            "exit_code": 1,
            "error_code": "hard_timeout",
            "error": f"Google Flow 视频生成等待超时 ({int(timeout_sec)}s)，已提交任务绝不自动重发，请到 Flow 页面核对产物与积分。",
            "reply": "",
            "videos": [],
            "engine_used": "flow",
            "resolved_model": resolved_model,
            "conversation_url": conv_url,
            "quoted_credits": quoted_credits,
            "credit_balance": credit_balance,
            "max_credits": int(max_credits),
            "submit_state": SubmitState.INDETERMINATE,
            "charged": "maybe",
            "next_action": "reconcile",
        }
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
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Zero-credit harvest of the latest generated image or video from an existing Google Flow project tab."""
    kind = "video" if str(media_kind or "").strip().lower() == "video" else "image"
    exclude_set = {str(u) for u in (exclude_urls or []) if u}
    cdp = cdp_factory(ws_url) if cdp_factory is not None else cdp_protocol.CdpClient(ws_url, timeout=15.0)
    conv_url = ""
    try:
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)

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
            fresh_urls = [u for u in cur_urls if u not in exclude_set]
            if fresh_urls:
                last_urls = fresh_urls
                saw_only_excluded = False
            elif cur_urls and exclude_set:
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
                    "error": "Google Flow 页面仅检测到任务启动前的历史旧图，未发现本次任务的新产物（已拦截，防止串图）。",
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

        # Flow prepends the newest batch at the top of the project feed (index 0); try index 0 first, then fallback to last
        stem = filename_stem or f"flow_harvest_{int(time.time())}"
        candidates = [last_urls[0]] + ([last_urls[-1]] if len(last_urls) > 1 and last_urls[-1] != last_urls[0] else [])
        for target_url in candidates:
            raw_b, src_tag = _download_flow_media_bytes(
                cdp,
                media_url=target_url,
                media_kind=kind,
                allow_paid_upscale=False,
                sleep_fn=sleep_fn,
            )
            if not raw_b:
                continue
            if kind == "video":
                meta = _save_video_bytes(
                    raw_b,
                    output_dir=output_dir,
                    filename_stem=stem,
                    cwd=cwd,
                    source=src_tag or "flow_harvest",
                    duration_sec=8.0,
                )
                if meta:
                    return {
                        "ok": True,
                        "status": "completed",
                        "exit_code": 0,
                        "reply": "已从 Google Flow 零额度拾取 1 段视频",
                        "videos": [meta],
                        "engine_used": "flow",
                        "conversation_url": conv_url,
                    }
            else:
                meta = cdp_media._validate_and_save_image_bytes(
                    raw_b,
                    output_dir=output_dir,
                    filename_stem=stem,
                    cwd=cwd,
                    expected_aspect=expected_aspect,
                    source=src_tag or "flow_harvest",
                )
                if meta:
                    return {
                        "ok": True,
                        "status": "completed",
                        "exit_code": 0,
                        "reply": "已从 Google Flow 零额度拾取 1 张图片",
                        "images": [meta],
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
