"""Gemini Web Canvas & Deep Research tool switching, lossless artifact harvesting,
truncation checks, and Markdown code-fence preservation for WinControl_MCP.

Pure stdlib + local project modules (`cdp_media`, `fs_atomic`).
No Playwright, no private RPC, no clipboard/credential side effects.
"""

from __future__ import annotations

import html.parser
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

import cdp_media
import fs_atomic

VALID_TOOLS: tuple[str, ...] = ("none", "canvas", "deep_research")
MAX_INLINE_ARTIFACT_BYTES = 20_000

_CANVAS_TOOL_WHITELIST_RE = re.compile(
    r"^(?:canvas|画布)(?:\s*[×x])?$|\bcanvas\b|画布",
    re.IGNORECASE,
)
_CANVAS_EXCLUDED_RE = re.compile(
    r"\b(?:personalize|settings|create\s+image|create\s+video|search\s+google|"
    r"upload\s+files?|add\s+from\s+drive|import\s+code|more\s+uploads|switch\s+model|"
    r"deep\s+research|copy|delete)\b|个性化|设置|生成图片|创建图片|生成视频|创建视频|上传文件|从云端硬盘|深度研究",
    re.IGNORECASE,
)
_DR_TOOL_WHITELIST_RE = re.compile(
    r"^(?:deep\s+research|深度研究)(?:\s*[×x])?$|\bdeep\s+research\b|深度研究",
    re.IGNORECASE,
)
_DR_EXCLUDED_RE = re.compile(
    r"\b(?:personalize|settings|create\s+image|create\s+video|upload\s+files?|"
    r"add\s+from\s+drive|import\s+code|more\s+uploads|switch\s+model|canvas|copy|delete)\b|"
    r"个性化|设置|生成图片|创建图片|生成视频|创建视频|上传文件|从云端硬盘|画布",
    re.IGNORECASE,
)
_MORE_TOOLS_RE = re.compile(r"\bmore\s+tools\b|更多工具", re.IGNORECASE)

_VOID_HTML_TAGS: frozenset[str] = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

_DEFAULT_CANVAS_PANEL_SELECTORS: list[str] = [
    "immersive-panel",
    "code-immersive-panel",
    "[data-test-id='immersive-panel']",
    "immersive-entry-chip",
    "response-element immersive-panel",
]


def normalize_tool_name(value: Any) -> str:
    """Normalize CLI tool name into one of `VALID_TOOLS` (`none`, `canvas`, `deep_research`)."""
    raw = re.sub(r"[\s-]+", "_", str(value or "none").strip().lower())
    if raw in ("", "none", "off", "default"):
        return "none"
    if raw in ("canvas", "画布"):
        return "canvas"
    if raw in ("deep_research", "deepresearch", "dr", "深度研究"):
        return "deep_research"
    return "none"


def _click_point_safely(
    cdp: Any,
    pt: dict[str, Any],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Click a point using human_move_and_click or mouse_click with TimeoutError guard."""
    try:
        if hasattr(cdp, "human_move_and_click"):
            cdp.human_move_and_click(
                float(pt["x"]),
                float(pt["y"]),
                box={
                    "x": pt.get("boxX", pt["x"]),
                    "y": pt.get("boxY", pt["y"]),
                    "width": pt.get("width", 0),
                    "height": pt.get("height", 0),
                },
                sleep_fn=sleep_fn,
            )
        else:
            cdp.mouse_click(float(pt["x"]), float(pt["y"]))
        return True, ""
    except TimeoutError as exc:
        sys.stderr.write(f"[cdp_canvas] WARN: click timed out, falling back to DOM click: {exc}\n")
        if hasattr(cdp, "eval_js"):
            try:
                tx = float(pt["x"])
                ty = float(pt["y"])
                dom_ok = bool(
                    cdp.eval_js(
                        f"(() => {{ const el = document.elementFromPoint({tx}, {ty}); if (el) {{ const btn = el.closest('button, [role=\"button\"], [role=\"menuitem\"], [role=\"menuitemcheckbox\"], [role=\"option\"]') || el; btn.click(); return true; }} return false; }})()",
                        await_promise=False,
                        timeout=3.0,
                    )
                )
                if dom_ok:
                    return True, ""
            except Exception as dom_exc:
                sys.stderr.write(f"[cdp_canvas] WARN: DOM click fallback failed: {dom_exc}\n")
        return False, "click_timeout"
    except Exception as exc:
        sys.stderr.write(f"[cdp_canvas] WARN: click failed: {exc}\n")
        return False, f"click_error:{exc}"


def _is_tool_chip_active_js(tool_name: str) -> str:
    if tool_name == "canvas":
        pattern = r"/^(?:canvas|画布)(?:\s*[×x])?$/i"
    else:
        pattern = r"/^(?:deep\s+research|深度研究)(?:\s*[×x])?$/i"
    return f"""(() => {{
      const re = {pattern};
      const scope = document.querySelector("input-area-v2, rich-textarea, form, main") || document.body;
      if (!scope) return false;
      for (const el of scope.querySelectorAll("button, [role='button'], mat-chip, [class*='chip']")) {{
        const r = el.getBoundingClientRect();
        if (r.width <= 4 || r.height <= 4) continue;
        const txt = ((el.innerText || el.getAttribute("aria-label") || "").trim().replace(/\\s+/g, " "));
        if (re.test(txt)) {{
          const pressed = el.getAttribute("aria-pressed") === "true" || el.getAttribute("aria-checked") === "true";
          const aria = (el.getAttribute("aria-label") || "");
          const removable = /remove|deselect|关闭|移除|cancel/i.test(aria) || Boolean(el.querySelector("mat-icon, [aria-label*='remove' i], [aria-label*='移除']"));
          const activeCls = /selected|active|checked/i.test(String(el.className || ""));
          if (pressed || removable || activeCls) return true;
        }}
      }}
      return false;
    }})()"""


def _find_direct_tool_button_js(tool_name: str) -> str:
    if tool_name == "canvas":
        pattern = r"/^(?:canvas|画布)$/i"
    else:
        pattern = r"/^(?:deep\s+research|深度研究)$/i"
    return f"""(() => {{
      const re = {pattern};
      const scope = document.querySelector("input-area-v2, form, main") || document.body;
      if (!scope) return null;
      for (const el of scope.querySelectorAll("button, [role='button']")) {{
        if (el.disabled || el.getAttribute("aria-disabled") === "true") continue;
        const r = el.getBoundingClientRect();
        if (r.width <= 4 || r.height <= 4) continue;
        const cs = getComputedStyle(el);
        if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") continue;
        const txt = ((el.innerText || el.getAttribute("aria-label") || "").trim().replace(/\\s+/g, " "));
        if (re.test(txt)) {{
          return {{
            text: txt,
            pressed: el.getAttribute("aria-pressed") === "true" || el.getAttribute("aria-checked") === "true",
            x: r.left + r.width / 2,
            y: r.top + r.height / 2,
            boxX: r.left,
            boxY: r.top,
            width: r.width,
            height: r.height
          }};
        }}
      }}
      return null;
    }})()"""


def _confirm_tool_active(
    cdp: Any,
    tool_name: str,
    *,
    timeout_sec: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    deadline = time.time() + max(0.3, float(timeout_sec))
    check_js = _is_tool_chip_active_js(tool_name)
    while time.time() < deadline:
        try:
            if bool(cdp.eval_js(check_js, await_promise=False, timeout=5.0)):
                return True
        except Exception:
            pass
        sleep_fn(0.25)
    return False


def activate_tool_on_page(
    cdp: Any,
    selectors: dict[str, list[str]],
    tool_name: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Activate Gemini Web `canvas` or `deep_research` tool with secondary DOM confirmation.

    Returns `(activated: bool, detail_or_reason: str)`.
    """
    tool = normalize_tool_name(tool_name)
    if tool == "none":
        return True, "none"

    whitelist_re = _CANVAS_TOOL_WHITELIST_RE if tool == "canvas" else _DR_TOOL_WHITELIST_RE
    excluded_re = _CANVAS_EXCLUDED_RE if tool == "canvas" else _DR_EXCLUDED_RE

    # 1. Already active chip in input area?
    try:
        if bool(cdp.eval_js(_is_tool_chip_active_js(tool), await_promise=False, timeout=5.0)):
            return True, "already_active"
    except Exception:
        pass

    # 2. Direct button in input bar (some Gemini Web layouts expose Canvas / Deep Research inline)
    try:
        direct_btn = cdp.eval_js(_find_direct_tool_button_js(tool), await_promise=False, timeout=5.0)
    except Exception:
        direct_btn = None
    if isinstance(direct_btn, dict) and direct_btn.get("x") is not None:
        if direct_btn.get("pressed"):
            return True, "already_pressed"
        ok_clk, err_clk = _click_point_safely(cdp, direct_btn, sleep_fn=sleep_fn)
        if not ok_clk:
            return False, f"{tool}_{err_clk}"
        if _confirm_tool_active(cdp, tool, timeout_sec=2.0, sleep_fn=sleep_fn):
            return True, f"activated_direct:{direct_btn.get('text') or tool}"
        return False, f"{tool}_switch_unconfirmed"

    # 3. Upload & tools menu (mirrors cdp_media._activate_image_tool_on_page)
    tools_sels = selectors.get("tools_menu_button") or [
        "button[aria-label='Upload & tools']",
        "button[aria-label*='Upload & tools' i]",
        "button[aria-label*='上传与工具']",
        "button[aria-label*='Tools' i]",
    ]
    btn_pt = cdp_media._find_visible_element_point(cdp, tools_sels)
    if not btn_pt:
        return False, f"{tool}_tools_button_not_found"

    ok_clk, err_clk = _click_point_safely(cdp, btn_pt, sleep_fn=sleep_fn)
    if not ok_clk:
        return False, f"{tool}_{err_clk}"

    def _wait_menu_items(timeout_s: float = 1.6) -> list[dict[str, Any]]:
        dl = time.time() + max(0.3, float(timeout_s))
        found: list[dict[str, Any]] = []
        while time.time() < dl:
            found = cdp_media._list_overlay_menu_items(cdp, selectors)
            if found:
                return found
            sleep_fn(0.25)
        return found

    def _wait_for_target_or_more(timeout_s: float = 1.6) -> list[dict[str, Any]]:
        dl = time.time() + max(0.3, float(timeout_s))
        found: list[dict[str, Any]] = []
        while time.time() < dl:
            found = cdp_media._list_overlay_menu_items(cdp, selectors)
            for it in found:
                if it.get("disabled"):
                    continue
                comb = f"{it.get('text', '')} {it.get('aria', '')}".strip()
                if comb and not excluded_re.search(comb) and whitelist_re.search(comb):
                    return found
            sleep_fn(0.25)
        return found

    sleep_fn(0.35)
    for attempt in range(2):
        items = _wait_menu_items(1.6) if attempt == 0 else _wait_for_target_or_more(1.6)
        for it in items:
            if it.get("disabled"):
                continue
            combined = f"{it.get('text', '')} {it.get('aria', '')}".strip()
            if not combined or excluded_re.search(combined):
                continue
            if whitelist_re.search(combined):
                if it.get("checked"):
                    try:
                        cdp.press_key("Escape", "Escape", 27)
                    except Exception:
                        pass
                    return True, "already_checked"
                ok_it, err_it = _click_point_safely(cdp, it, sleep_fn=sleep_fn)
                if not ok_it:
                    return False, f"{tool}_{err_it}"
                if _confirm_tool_active(cdp, tool, timeout_sec=2.0, sleep_fn=sleep_fn):
                    return True, f"activated:{it.get('text') or it.get('aria')}"
                return False, f"{tool}_switch_unconfirmed"

        if attempt == 0:
            more_item = next(
                (
                    it
                    for it in items
                    if not it.get("disabled") and _MORE_TOOLS_RE.search(f"{it.get('text', '')} {it.get('aria', '')}")
                ),
                None,
            )
            if more_item:
                ok_m, _ = _click_point_safely(cdp, more_item, sleep_fn=sleep_fn)
                if ok_m:
                    sleep_fn(0.35)
                    continue
            else:
                sys.stderr.write(
                    f"[cdp_canvas] WARN: '{tool}' and 'More tools' not found in items={[i.get('text') for i in items]}\n"
                )
        else:
            sys.stderr.write(
                f"[cdp_canvas] WARN: '{tool}' not found after 'More tools', items={[i.get('text') for i in items]}\n"
            )
        break

    try:
        cdp.press_key("Escape", "Escape", 27)
    except Exception:
        pass
    return False, f"{tool}_tool_not_found"


def build_canvas_probe_js(selectors: dict[str, list[str]] | None = None) -> str:
    """JS snippet to probe right-hand Canvas panel state for streaming heartbeat detection."""
    s = selectors or {}
    panel_sels = s.get("canvas_panel") or _DEFAULT_CANVAS_PANEL_SELECTORS
    q_json = json.dumps(panel_sels, ensure_ascii=False)
    return f"""(() => {{
      const panelSels = {q_json};
      const isVis = (el) => {{
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 10 || r.height <= 10) return false;
        const cs = getComputedStyle(el);
        return cs.display !== "none" && cs.visibility !== "hidden" && cs.opacity !== "0";
      }};
      let panel = null;
      for (const q of panelSels) {{
        for (const el of document.querySelectorAll(q)) {{
          if (isVis(el)) {{ panel = el; break; }}
        }}
        if (panel) break;
      }}
      if (!panel) {{
        return {{ visible: false, title: "", textLen: 0, nodeCount: 0, hasCodeToggle: false, isCodeView: false, hasCopyBtn: false }};
      }}
      const titleEl = panel.querySelector("h1, h2, [class*='title'], [data-test-id*='title']");
      const title = titleEl ? (titleEl.innerText || titleEl.textContent || "").trim().slice(0, 200) : "";
      const txt = (panel.innerText || panel.textContent || "");
      const nodeCount = panel.querySelectorAll("*").length;
      const btns = Array.from(panel.querySelectorAll("button, [role='tab'], [role='button']"));
      const hasCodeToggle = btns.some(b => /^(?:code|代码|源码|view code)$/i.test((b.innerText || b.getAttribute("aria-label") || "").trim()));
      const isCodeView = Boolean(panel.querySelector(".monaco-editor, .cm-editor, pre code, textarea"));
      const hasCopyBtn = btns.some(b => /copy|复制/i.test((b.getAttribute("aria-label") || b.innerText || "").trim()));
      return {{
        visible: true,
        title,
        textLen: txt.length,
        nodeCount,
        hasCodeToggle,
        isCodeView,
        hasCopyBtn
      }};
    }})()"""


def build_extract_canvas_js(selectors: dict[str, list[str]] | None = None) -> str:
    """JS snippet to extract raw Canvas source (prefers code view / editor model / pre>code over innerText)."""
    s = selectors or {}
    panel_sels = s.get("canvas_panel") or _DEFAULT_CANVAS_PANEL_SELECTORS
    q_json = json.dumps(panel_sels, ensure_ascii=False)
    return f"""(() => {{
      const panelSels = {q_json};
      const isVis = (el) => {{
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 10 || r.height <= 10) return false;
        const cs = getComputedStyle(el);
        return cs.display !== "none" && cs.visibility !== "hidden" && cs.opacity !== "0";
      }};
      let panel = null;
      for (const q of panelSels) {{
        for (const el of document.querySelectorAll(q)) {{
          if (isVis(el)) {{ panel = el; break; }}
        }}
        if (panel) break;
      }}
      if (!panel) return null;

      const titleEl = panel.querySelector("h1, h2, [class*='title'], [data-test-id*='title']");
      const title = titleEl ? (titleEl.innerText || titleEl.textContent || "").trim().slice(0, 200) : "";

      // 0. Monaco editor full model (100% lossless even when lines are virtualized)
      try {{
        if (window.monaco && window.monaco.editor && typeof window.monaco.editor.getModels === "function") {{
          const models = window.monaco.editor.getModels() || [];
          let bestVal = "";
          for (const m of models) {{
            const v = (m && typeof m.getValue === "function") ? String(m.getValue() || "") : "";
            if (v.trim().length > bestVal.trim().length) bestVal = v;
          }}
          if (bestVal.trim().length > 0) {{
            return {{ title, content: bestVal, method: "editor_model" }};
          }}
        }}
      }} catch (_e) {{}}

      // 1. Editor textarea (direct raw value)
      const ta = panel.querySelector("textarea");
      if (ta && (ta.value || "").trim().length > 0) {{
        return {{ title, content: ta.value, method: "editor_model" }};
      }}

      // 2. CodeMirror content
      const cm = panel.querySelector(".cm-content");
      if (cm && (cm.textContent || "").trim().length > 0) {{
        return {{ title, content: cm.textContent, method: "editor_model" }};
      }}

      // 3. Monaco view lines (preserve line breaks)
      const monacoLines = Array.from(panel.querySelectorAll(".monaco-editor .view-line"));
      if (monacoLines.length > 0) {{
        const joined = monacoLines.map(l => (l.textContent || "").replace(/\\u00a0/g, " ")).join("\\n");
        if (joined.trim().length > 0) {{
          return {{ title, content: joined, method: "code_view" }};
        }}
      }}

      // 4. <pre><code> raw textContent (lossless HTML/SVG/code)
      const codeBlocks = Array.from(panel.querySelectorAll("pre code, code-block code"));
      if (codeBlocks.length > 0) {{
        let best = codeBlocks[0];
        for (const cb of codeBlocks) {{
          if ((cb.textContent || "").length > (best.textContent || "").length) best = cb;
        }}
        const raw = (best.textContent || "");
        if (raw.trim().length > 0) {{
          return {{ title, content: raw, method: "pre_code" }};
        }}
      }}

      // 5. Fallback: panel textContent (less ideal than code view)
      const fallback = (panel.innerText || panel.textContent || "").trim();
      if (fallback.length > 0) {{
        return {{ title, content: fallback, method: "panel_text" }};
      }}
      return null;
    }})()"""


def _find_canvas_button_point_js(selectors: dict[str, list[str]] | None, pattern_js: str) -> str:
    s = selectors or {}
    panel_sels = s.get("canvas_panel") or _DEFAULT_CANVAS_PANEL_SELECTORS
    q_json = json.dumps(panel_sels, ensure_ascii=False)
    return f"""(() => {{
      const panelSels = {q_json};
      const re = {pattern_js};
      const isVis = (el) => {{
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 4 || r.height <= 4) return false;
        const cs = getComputedStyle(el);
        return cs.display !== "none" && cs.visibility !== "hidden" && cs.opacity !== "0";
      }};
      for (const q of panelSels) {{
        for (const panel of document.querySelectorAll(q)) {{
          if (!isVis(panel)) continue;
          for (const b of panel.querySelectorAll("button, [role='tab'], [role='button']")) {{
            if (!isVis(b) || b.disabled || b.getAttribute("aria-disabled") === "true") continue;
            const lbl = ((b.innerText || b.getAttribute("aria-label") || "").trim().replace(/\\s+/g, " "));
            if (re.test(lbl)) {{
              const r = b.getBoundingClientRect();
              return {{
                text: lbl,
                x: r.left + r.width / 2,
                y: r.top + r.height / 2,
                boxX: r.left,
                boxY: r.top,
                width: r.width,
                height: r.height
              }};
            }}
          }}
        }}
      }}
      return null;
    }})()"""


def detect_artifact_format(content: str, title: str = "") -> str:
    """Detect whether Canvas artifact content is `html`, `md`, or `txt`."""
    c = (content or "").lstrip()
    t = (title or "").lower()
    if t.endswith((".html", ".htm")) or re.search(r"<!DOCTYPE\s+html|<html\b|<section[^>]+id=['\"]wx-article-content['\"]|<svg\b", c, re.IGNORECASE):
        return "html"
    if t.endswith((".md", ".markdown")) or re.search(r"(?:^|\n)#{1,6}\s+\S|(?:^|\n)```", c):
        return "md"
    return "txt"


def _infer_title(content: str, raw_title: str = "", fmt: str = "txt") -> str:
    t = re.sub(r"\s+", " ", str(raw_title or "")).strip()
    if t and t.lower() not in ("canvas", "画布", "code", "preview", "代码", "预览"):
        return t[:160]
    if fmt == "html":
        m = re.search(r"<title[^>]*>([\s\S]*?)</title>", content or "", re.IGNORECASE)
        if m:
            found = re.sub(r"\s+", " ", m.group(1)).strip()
            if found:
                return found[:160]
    m_h = re.search(r"(?:^|\n)#\s+([^\r\n]{2,120})", content or "")
    if m_h:
        return m_h.group(1).strip()
    return "canvas_artifact"


def extract_canvas_artifact_on_page(
    cdp: Any,
    selectors: dict[str, list[str]] | None = None,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """Switch Canvas panel to code view (if available) and extract raw artifact content losslessly."""
    s = selectors or {}
    # Step 1: check if panel is visible
    try:
        panel_state = cdp.eval_js(build_canvas_probe_js(s), await_promise=False, timeout=6.0)
    except Exception:
        panel_state = None
    if not isinstance(panel_state, dict) or not panel_state.get("visible"):
        return None

    # Step 2: switch to Code view if toggle exists and not already in code view
    if panel_state.get("hasCodeToggle") and not panel_state.get("isCodeView"):
        try:
            code_pt = cdp.eval_js(
                _find_canvas_button_point_js(s, r"/^(?:code|代码|源码|view code)$/i"),
                await_promise=False,
                timeout=5.0,
            )
            if isinstance(code_pt, dict) and code_pt.get("x") is not None:
                _click_point_safely(cdp, code_pt, sleep_fn=sleep_fn)
                sleep_fn(0.35)
        except Exception as exc:
            sys.stderr.write(f"[cdp_canvas] WARN: code view toggle failed: {exc}\n")

    # Step 3: extract lossless source from DOM editor/pre/code
    try:
        raw_res = cdp.eval_js(build_extract_canvas_js(s), await_promise=False, timeout=8.0)
    except Exception as exc:
        sys.stderr.write(f"[cdp_canvas] WARN: canvas DOM extraction failed: {exc}\n")
        raw_res = None

    if not isinstance(raw_res, dict) or not str(raw_res.get("content") or "").strip():
        return None

    content = str(raw_res.get("content") or "")
    method = str(raw_res.get("method") or "panel_text")
    raw_title = str(raw_res.get("title") or panel_state.get("title") or "")
    fmt = detect_artifact_format(content, raw_title)
    title = _infer_title(content, raw_title, fmt)

    return {
        "title": title,
        "format": fmt,
        "content": content,
        "extraction_method": method,
    }


class _HtmlBalanceChecker(html.parser.HTMLParser):
    """Lightweight stdlib HTML parser to check wx-article-content closure and SVG balance."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.wx_found = False
        self.wx_closed = False
        self._wx_depth = 0
        self.svg_open = 0
        self.svg_closed = 0
        self._in_svg = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        ad = {k.lower(): (v or "") for k, v in attrs}
        if not self.wx_found and t == "section" and ad.get("id") == "wx-article-content":
            self.wx_found = True
            self._wx_depth = 1
        elif self._wx_depth > 0 and t not in _VOID_HTML_TAGS:
            self._wx_depth += 1

        if t == "svg":
            self.svg_open += 1
            self._in_svg += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "svg":
            self.svg_open += 1
            self.svg_closed += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "svg" and self._in_svg > 0:
            self._in_svg -= 1
            self.svg_closed += 1
        if self._wx_depth > 0 and t not in _VOID_HTML_TAGS:
            self._wx_depth -= 1
            if self._wx_depth == 0:
                self.wx_closed = True


def compute_close_checks(content: str, fmt: str) -> tuple[dict[str, Any], bool]:
    """Compute structural close checks and `truncated` flag for Canvas artifacts."""
    text = str(content or "")
    f = str(fmt or "txt").strip().lower()
    if f == "html":
        has_doctype = bool(re.search(r"<!DOCTYPE\s+html", text, re.IGNORECASE))
        has_html_open = bool(re.search(r"<html\b", text, re.IGNORECASE))
        has_html_close = bool(re.search(r"</html\s*>", text, re.IGNORECASE))
        checker = _HtmlBalanceChecker()
        try:
            checker.feed(text)
            checker.close()
        except Exception:
            pass
        svg_balanced = checker.svg_open == checker.svg_closed
        checks = {
            "has_doctype": has_doctype,
            "has_html_close": has_html_close,
            "has_wx_section": checker.wx_found,
            "wx_section_closed": (checker.wx_closed if checker.wx_found else False),
            "svg_balanced": svg_balanced,
        }
        truncated = (
            ((has_doctype or has_html_open) and not has_html_close)
            or (checker.wx_found and not checker.wx_closed)
            or not svg_balanced
        )
        return checks, truncated

    if f == "md":
        fence_count = 0
        for line in text.replace("\r\n", "\n").split("\n"):
            if re.match(r"^\s*`{3,}", line):
                fence_count += 1
        fence_balanced = (fence_count % 2) == 0
        return {"fence_balanced": fence_balanced}, (not fence_balanced)

    return {"non_empty": bool(text.strip())}, (not bool(text.strip()))


def _slugify_stem(raw: str, fallback: str = "canvas_artifact") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f\s]+', "_", str(raw or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._ ")
    return cleaned[:80] if cleaned else fallback


def _next_versioned_path(out_dir: Path, stem: str, ext: str, prev_path: str = "") -> tuple[Path, int]:
    """Allocate a non-overwriting versioned artifact path (`stem.ext`, `stem_v2.ext`, ...)."""
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    clean_stem = _slugify_stem(stem)

    if prev_path:
        pp = Path(prev_path)
        m = re.match(r"^(.*)_v(\d+)$", pp.stem, re.IGNORECASE)
        base_stem = m.group(1) if m else pp.stem
        prev_ver = int(m.group(2)) if m else 1
        next_ver = prev_ver + 1
        while True:
            cand = out_dir / f"{base_stem}_v{next_ver}{clean_ext}"
            if not cand.exists():
                return cand, next_ver
            next_ver += 1

    first = out_dir / f"{clean_stem}{clean_ext}"
    if not first.exists():
        return first, 1

    ver = 2
    while True:
        cand = out_dir / f"{clean_stem}_v{ver}{clean_ext}"
        if not cand.exists():
            return cand, ver
        ver += 1


def save_canvas_artifact(
    content: str,
    *,
    title: str,
    fmt: str,
    output_dir: Path,
    artifact_name: str = "",
    prev_path: str = "",
    extraction_method: str = "code_view",
) -> dict[str, Any]:
    """Atomically write a Canvas artifact to disk (never overwriting prior versions)."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = {"html": ".html", "md": ".md"}.get(fmt, ".txt")
    stem = _slugify_stem(artifact_name or title or "canvas_artifact")
    dest, version = _next_versioned_path(out_dir, stem, ext, prev_path=prev_path)
    fs_atomic.atomic_write_text(dest, content, retries=3, dot_prefix=False)
    raw_bytes = content.encode("utf-8")
    close_checks, truncated = compute_close_checks(content, fmt)
    return {
        "type": "canvas",
        "title": title,
        "format": fmt,
        "path": str(dest),
        "bytes": len(raw_bytes),
        "chars": len(content),
        "version": version,
        "prev_path": str(prev_path or ""),
        "truncated": truncated,
        "extraction_method": extraction_method,
        "close_checks": close_checks,
    }


def summarize_for_stdout(
    reply_text: str,
    artifacts: list[dict[str, Any]] | None,
    *,
    max_inline_bytes: int = MAX_INLINE_ARTIFACT_BYTES,
) -> str:
    """Protect host agent context: never echo full large Canvas HTML/source back into stdout summary."""
    text = str(reply_text or "").strip()
    arts = [a for a in (artifacts or []) if isinstance(a, dict) and a.get("path")]
    if not arts:
        return text

    # Strip raw HTML/<!DOCTYPE ...> blocks if somehow duplicated in main chat text
    cleaned = re.sub(r"```(?:html|HTML)\s*\r?\n[\s\S]*?(?:```|$)", "[Canvas HTML artifact saved to disk]", text)
    cleaned = re.sub(r"<!DOCTYPE\s+html[\s\S]*?(?:</html>|$)", "[Canvas HTML artifact saved to disk]", cleaned, flags=re.IGNORECASE)
    if len(cleaned.encode("utf-8")) > max_inline_bytes:
        cleaned = cleaned[:2000].rstrip() + "\n... [truncated; full artifact saved to disk]"

    lines = [cleaned] if cleaned else []
    for a in arts:
        lines.append(
            f"[Canvas Artifact v{a.get('version', 1)}] {a.get('path')} "
            f"({a.get('bytes', 0)} bytes, truncated={bool(a.get('truncated', False))})"
        )
    return "\n".join(lines).strip()


def extract_grounding_sources_on_page(cdp: Any) -> list[dict[str, str]]:
    """Extract citation / grounding source links for Deep Research responses (best effort)."""
    js = """(() => {
      const scopes = Array.from(document.querySelectorAll(
        "model-response, [data-test-id='model-response'], immersive-panel, [data-test-id*='source'], source-footnote"
      ));
      const seen = new Set();
      const out = [];
      for (const sc of scopes) {
        for (const a of sc.querySelectorAll("a[href]")) {
          const href = (a.href || "").trim();
          if (!href || !/^https?:\\/\\//i.test(href)) continue;
          if (/^https?:\\/\\/(?:gemini|accounts|support)\\.google\\.com/i.test(href)) continue;
          if (seen.has(href)) continue;
          seen.add(href);
          const title = ((a.innerText || a.getAttribute("aria-label") || a.title || "").trim().replace(/\\s+/g, " ")).slice(0, 200);
          out.push({ title, url: href });
          if (out.length >= 50) return out;
        }
      }
      return out;
    })()"""
    try:
        raw = cdp.eval_js(js, await_promise=False, timeout=5.0)
    except Exception:
        return []
    sources: list[dict[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            domain = urllib.parse.urlparse(url).netloc.lower()
            sources.append({
                "title": str(item.get("title") or domain).strip(),
                "url": url,
                "domain": domain,
            })
    return sources


def build_reply_text_with_fences_js_fn() -> str:
    """Reusable JS helper that preserves Markdown ```<lang> fences for <pre><code> blocks."""
    return """const extractReplyWithFences = (root) => {
      if (!root) return "";
      const hasPre = Boolean(root.querySelector && root.querySelector("pre code, code-block"));
      if (!hasPre) {
        return (root.innerText || root.textContent || "").trim();
      }
      const detectLang = (preEl, codeEl) => {
        const cls = String((codeEl && codeEl.className) || "") + " " + String((preEl && preEl.className) || "");
        const m = cls.match(/(?:language|lang)-([A-Za-z0-9_+-]+)/i);
        if (m) return m[1].toLowerCase();
        const cb = preEl && preEl.closest ? preEl.closest("code-block") : null;
        if (cb) {
          const hdr = cb.querySelector(".code-block-decoration, [class*='header'], span");
          const ht = ((hdr && (hdr.innerText || hdr.textContent)) || "").trim().toLowerCase();
          if (/^[a-z0-9_+-]{1,16}$/.test(ht)) return ht;
        }
        return "";
      };
      const parts = [];
      const walk = (node) => {
        if (!node) return;
        if (node.nodeType === 3) {
          parts.push(node.nodeValue || "");
          return;
        }
        if (node.nodeType !== 1) return;
        const tag = (node.tagName || "").toLowerCase();
        if (tag === "script" || tag === "style" || tag === "button") return;
        if (tag === "pre") {
          const codeEl = node.querySelector("code") || node;
          const lang = detectLang(node, codeEl);
          const rawCode = (codeEl.textContent || "").replace(/\\r\\n/g, "\\n");
          parts.push("\\n```" + lang + "\\n" + rawCode.replace(/\\n$/, "") + "\\n```\\n");
          return;
        }
        if (tag === "code-block") {
          const pre = node.querySelector("pre");
          if (pre) { walk(pre); return; }
        }
        if (tag === "br") { parts.push("\\n"); return; }
        const isBlock = /^(?:p|div|li|h[1-6]|tr|section|article|blockquote)$/.test(tag);
        for (const ch of node.childNodes) walk(ch);
        if (isBlock) parts.push("\\n");
      };
      walk(root);
      return parts.join("").replace(/\\n{3,}/g, "\\n\\n").trim();
    };"""
