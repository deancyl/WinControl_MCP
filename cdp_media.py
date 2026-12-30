"""Image generation, attachment upload, three-track extraction, and Shadow Tab harvesting for Gemini Web CDP.

Extracted from `cdp_driver.py` as part of modularization. Depends only on stdlib, `fs_atomic`,
`redaction`, `runtime_common`, and `cdp_protocol`.
"""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import cdp_protocol
import fs_atomic
import redaction
import runtime_common

_NO_PROXY_OPENER = runtime_common.NO_PROXY_OPENER

IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
MAX_ATTACH_BYTES = 20 * 1024 * 1024  # 20 MiB fail-closed cap

_FALLBACK_TOOLS_MENU_BUTTON: list[str] = [
    "button[aria-label='Upload & tools']",
    "button[aria-label*='Upload & tools' i]",
    "button[aria-label*='上传与工具']",
    "button[aria-label*='Tools' i]",
    "button[aria-label*='Add file' i]",
    "button[aria-label*='Upload' i]",
]
_FALLBACK_TOOLS_MENU_ITEMS: list[str] = [
    ".cdk-overlay-pane [role='menuitemcheckbox']",
    ".cdk-overlay-pane [role='menuitem']",
    ".cdk-overlay-pane button.mat-mdc-menu-item",
    ".cdk-overlay-container [role='menuitemcheckbox']",
    ".cdk-overlay-container [role='menuitem']",
]
_FALLBACK_IMAGE_DOWNLOAD_BUTTON: list[str] = [
    "button[aria-label*='Download full size' i]",
    "button[aria-label*='下载原图']",
    "button[aria-label*='下载完整尺寸']",
    "button[data-test-id*='download' i]",
    "generated-image button[aria-label*='Download' i]",
    "single-image button[aria-label*='Download' i]",
]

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
_VIDEO_TOOL_WHITELIST_RE = re.compile(
    r"^(?:create\s+videos?|generate\s+videos?|veo|生成视频|创建视频|视频生成)$|\bcreate\s+videos?\b|生成视频|创建视频",
    re.IGNORECASE,
)
_VIDEO_MENU_EXCLUDED_RE = re.compile(
    r"\b(?:personalize|settings|create\s+image|search\s+google|upload\s+files|add\s+from\s+drive|import\s+code|more\s+uploads|switch\s+model|copy|delete)\b|个性化|设置|生成图片|创建图片|上传文件|从云端硬盘",
    re.IGNORECASE,
)
_GEMINI_5H_VIDEO_LIMIT_RE = re.compile(
    r"reached\s+your\s+(?:video|generation|usage)?\s*limit|try\s+again\s+(?:later|in\s+\d+\s*(?:hour|hr|minute|min))|too\s+many\s+(?:video\s+)?requests|video\s+generation\s+limit|已达到.*(?:上限|限制)|请.*(?:小时|分钟)后再试|暂时无法生成更多视频",
    re.IGNORECASE,
)
_MORE_TOOLS_RE = re.compile(r"\bmore\s+tools\b|更多工具", re.IGNORECASE)
_UPLOAD_FILES_RE = re.compile(r"\bupload\s+files?\b|上传文件", re.IGNORECASE)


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
    item_sels = selectors.get("tools_menu_items") or _FALLBACK_TOOLS_MENU_ITEMS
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

    tools_sels = selectors.get("tools_menu_button") or _FALLBACK_TOOLS_MENU_BUTTON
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
    strict_non_image: bool = False,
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
            tools_sels = selectors.get("tools_menu_button") or _FALLBACK_TOOLS_MENU_BUTTON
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
    strict_flag = "false" if strict_non_image else "true"
    att_verified = False
    att_deadline = time.time() + 25.0
    max_att_polls = 65
    att_polls = 0
    while att_polls < max_att_polls and time.time() < att_deadline:
        att_polls += 1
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
              return chips.length > 0 || {strict_flag};
            }})()""",
            await_promise=False,
            timeout=5.0,
        )
        if ok_att:
            att_verified = True
            break
        sleep_fn(0.4)
    if strict_non_image:
        return bool(attached and att_verified)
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
    dl_sels = selectors.get("image_download_button") or _FALLBACK_IMAGE_DOWNLOAD_BUTTON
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
    build_probe_js_fn: Callable[[dict[str, list[str]] | None], str] | None = None,
    sanitize_reply_fn: Callable[[str], str] | None = None,
    cdp_cls: Any = None,
) -> dict[str, Any] | None:
    """When main SPA tab stalls during image generation, open a lightweight Shadow Tab to harvest completed images."""
    if not conversation_url or not cdp_protocol.extract_conversation_id(conversation_url):
        return None
    if cdp_port <= 0 and cdp_factory is None:
        return None

    target_id = ""
    ws_url = ""
    if cdp_factory is not None:
        ws_url = conversation_url
    else:
        try:
            tab = cdp_protocol.create_tab_in_background(
                cdp_port,
                conversation_url,
                background=True,
                timeout=8.0,
            )
            if not isinstance(tab, dict):
                return None
            target_id = str(tab.get("id") or "")
            ws_url = str(tab.get("webSocketDebuggerUrl") or "")
        except Exception:
            return None

    if not ws_url:
        return None

    if build_probe_js_fn is None:
        raise ValueError("build_probe_js_fn is required for _probe_shadow_tab_for_images")
    probe_js = build_probe_js_fn(selectors)
    client_cls = cdp_cls or cdp_protocol.CdpClient
    shadow_cdp = cdp_factory(ws_url) if cdp_factory is not None else client_cls(ws_url, timeout=10.0)
    sanitize_fn = sanitize_reply_fn or (lambda s: (s or "").strip())
    net_reqs: list[dict[str, str]] = []
    try:
        shadow_cdp.send("Page.enable", timeout=5.0)
        shadow_cdp.send("Runtime.enable", timeout=5.0)
        try:
            shadow_cdp.send("Network.enable", timeout=5.0)
        except Exception as exc:
            sys.stderr.write(f"[cdp_driver] WARN(shadow_network_enable): {exc}\n")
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
                        "reply": sanitize_fn(str(st.get("lastReply") or "")),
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
    build_probe_js_fn: Callable[[dict[str, list[str]] | None], str] | None = None,
    sanitize_reply_fn: Callable[[str], str] | None = None,
    cdp_cls: Any = None,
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
            build_probe_js_fn=build_probe_js_fn, sanitize_reply_fn=sanitize_reply_fn, cdp_cls=cdp_cls,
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


def activate_gemini_video_tool(
    cdp: Any,
    selectors: dict[str, list[str]] | None = None,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Activate Gemini Web's native 'Create video' tool via Upload & tools menu with strict whitelist."""
    sels = selectors or {}
    already = bool(
        cdp.eval_js(
            """(() => {
              const scope = document.querySelector("input-area-v2, rich-textarea, form, main") || document.body;
              if (!scope) return false;
              for (const el of scope.querySelectorAll("button, [role='button'], mat-chip, [class*='chip']")) {
                const r = el.getBoundingClientRect();
                if (r.width <= 4 || r.height <= 4) continue;
                const txt = ((el.innerText || el.getAttribute("aria-label") || "").trim());
                if (/^(?:create\\s+videos?|veo|生成视频|创建视频)(?:\\s*[×x])?$/i.test(txt)) {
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

    tools_sels = sels.get("tools_menu_button") or _FALLBACK_TOOLS_MENU_BUTTON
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
        items = _list_overlay_menu_items(cdp, sels)
        for it in items:
            if it.get("disabled"):
                continue
            combined = f"{it.get('text', '')} {it.get('aria', '')}".strip()
            if not combined or _VIDEO_MENU_EXCLUDED_RE.search(combined):
                continue
            if _VIDEO_TOOL_WHITELIST_RE.search(combined):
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
    return False, "create_video_item_not_found"


def _save_gemini_video_bytes(
    raw_bytes: bytes,
    *,
    output_dir: Path,
    filename_stem: str,
    cwd: Path | None = None,
    source: str = "gemini_web",
) -> dict[str, Any] | None:
    if not raw_bytes or len(raw_bytes) < 2048:
        return None
    ext = ".webm" if raw_bytes[:4] == b"\x1a\x45\xdf\xa3" else ".mp4"
    mime = "video/webm" if ext == ".webm" else "video/mp4"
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
    return {
        "path": str(dest.resolve()),
        "rel_path": rel_path,
        "file_uri": dest.resolve().as_uri(),
        "bytes": int(len(raw_bytes)),
        "mime": mime,
        "source": source,
    }


def _extract_gemini_video_bytes(
    cdp: Any,
    video_src: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bytes | None, str]:
    """Extract rendered video bytes from Gemini Web via download button or in-page fetch (zero Cookie decryption)."""
    tmp_dl_dir = Path(tempfile.mkdtemp(prefix="wc_viddl_"))
    try:
        cdp.send(
            "Browser.setDownloadBehavior",
            {"behavior": "allowAndName", "downloadPath": str(tmp_dl_dir), "eventsEnabled": True},
            timeout=5.0,
        )
        clicked = bool(
            cdp.eval_js(
                """(() => {
                  const scope = document.querySelector("model-response:last-of-type, [data-test-id='model-response']:last-of-type") || document;
                  const btns = Array.from(scope.querySelectorAll("button[aria-label*='Download' i], button[aria-label*='下载'], a[download]"));
                  const hit = btns.find(b => {
                    const r = b.getBoundingClientRect();
                    const lbl = (b.getAttribute("aria-label") || b.innerText || "").toLowerCase();
                    return r.width > 4 && r.height > 4 && !lbl.includes("code") && !lbl.includes("代码");
                  });
                  if (!hit) return false;
                  hit.click();
                  return true;
                })()""",
                await_promise=False,
                timeout=5.0,
            )
        )
        if clicked:
            dl_deadline = time.time() + 25.0
            while time.time() < dl_deadline:
                files = [
                    f for f in tmp_dl_dir.iterdir()
                    if f.is_file() and not f.name.endswith(".crdownload") and not f.name.endswith(".tmp") and f.stat().st_size > 2048
                ]
                if files:
                    return files[0].read_bytes(), "gemini_download_button"
                sleep_fn(0.4)
    except Exception:
        pass
    finally:
        try:
            cdp.send("Browser.setDownloadBehavior", {"behavior": "default"}, timeout=3.0)
        except Exception:
            pass
        shutil.rmtree(tmp_dl_dir, ignore_errors=True)

    if video_src:
        try:
            src_json = json.dumps(video_src)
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
                timeout=25.0,
            )
            if isinstance(b64_res, str) and len(b64_res) > 100:
                return base64.b64decode(b64_res), "gemini_page_fetch"
        except Exception:
            pass
    return None, ""


def run_gemini_video_turn(
    *,
    ws_url: str,
    prompt: str,
    attach_files: list[Path] | None = None,
    output_dir: Path | None = None,
    filename_stem: str = "",
    cwd: Path | None = None,
    timeout_sec: float = 360.0,
    task_id: str = "",
    allow_foreground: bool = False,
    on_heartbeat: Callable[[], None] | None = None,
    on_conversation_url: Callable[[str], None] | None = None,
    cdp_factory: Callable[[str], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one 0-credit Gemini Web video generation turn via `Upload & tools -> Create video`."""
    cdp = cdp_factory(ws_url) if cdp_factory is not None else cdp_protocol.CdpClient(ws_url, timeout=15.0)
    conv_url = ""
    try:
        cdp.send("Page.enable", timeout=5.0)
        cdp.send("Runtime.enable", timeout=5.0)
        if allow_foreground:
            try:
                cdp.send("Page.bringToFront", timeout=4.0)
            except Exception:
                pass
        else:
            if hasattr(cdp, "ensure_focus_emulation"):
                try:
                    cdp.ensure_focus_emulation()
                except Exception:
                    pass
            else:
                try:
                    cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=3.0)
                except Exception:
                    pass

        # Wait for editor readiness
        ed_deadline = time.time() + 18.0
        ed_ready = False
        while time.time() < ed_deadline:
            ed_ready = bool(
                cdp.eval_js(
                    """Boolean(document.querySelector("div.ql-editor[contenteditable='true'], rich-textarea div[contenteditable='true'], div[role='textbox'][contenteditable='true']"))""",
                    await_promise=False,
                    timeout=5.0,
                )
            )
            if ed_ready:
                break
            sleep_fn(0.6)
        if not ed_ready:
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "gemini_editor_not_ready",
                "error": "Gemini 网页版输入框未就绪，无法发起视频生成。",
                "reply": "",
                "videos": [],
                "engine_used": "gemini_web",
                "conversation_url": conv_url,
                "quoted_credits": 0,
                "charged": "no",
                "next_action": "retry",
            }

        ok_tool, tool_detail = activate_gemini_video_tool(cdp, sleep_fn=sleep_fn)
        if not ok_tool:
            return {
                "status": "failed",
                "exit_code": 1,
                "error_code": "video_tool_unavailable",
                "error": f"当前 Gemini 网页版未找到「Create video / 生成视频」入口 ({tool_detail})。",
                "reply": "",
                "videos": [],
                "engine_used": "gemini_web",
                "conversation_url": conv_url,
                "quoted_credits": 0,
                "charged": "no",
                "next_action": "wait_or_switch_flow",
            }

        if attach_files:
            _attach_files_to_page(cdp, {}, attach_files, sleep_fn=sleep_fn)

        baseline_vids = set(
            cdp.eval_js(
                """Array.from(document.querySelectorAll("model-response video, [data-test-id='model-response'] video, video source")).map(v => v.currentSrc || v.src || "").filter(Boolean)""",
                await_promise=False,
                timeout=5.0,
            )
            or []
        )

        # Focus editor, insert prompt, and click Send
        cdp.eval_js(
            """(() => {
              const ed = document.querySelector("div.ql-editor[contenteditable='true'], rich-textarea div[contenteditable='true'], div[role='textbox'][contenteditable='true']");
              if (ed) ed.focus();
            })()""",
            await_promise=False,
            timeout=5.0,
        )
        if hasattr(cdp, "human_type_text"):
            cdp.human_type_text(prompt, sleep_fn=sleep_fn)
        else:
            cdp.insert_text(prompt)
        sleep_fn(0.4)
        send_pt = _find_visible_element_point(
            cdp,
            [
                "button[aria-label='Send message']",
                "button[aria-label*='Send' i]",
                "button[aria-label*='发送']",
                "button.send-button",
            ],
        )
        if send_pt:
            cdp.mouse_click(float(send_pt["x"]), float(send_pt["y"]))
        else:
            cdp.press_key("Enter", "Enter", 13)

        eff_out_dir = output_dir or (cwd / "outputs" / "wincontrol_videos" if cwd else Path(tempfile.gettempdir()) / "wincontrol_videos")
        stem = filename_stem or (task_id or f"gemini_vid_{int(time.time())}")
        deadline = time.time() + max(30.0, float(timeout_sec))
        last_hb = time.time()
        last_reply = ""
        text_stable_ticks = 0

        while time.time() < deadline:
            now = time.time()
            if on_heartbeat and (now - last_hb) >= 5.0:
                on_heartbeat()
                last_hb = now
            st = cdp.eval_js(
                """(() => {
                  const url = location.href || "";
                  const vids = Array.from(document.querySelectorAll("model-response video, [data-test-id='model-response'] video, video source"))
                    .map(v => v.currentSrc || v.src || "").filter(Boolean);
                  const resps = Array.from(document.querySelectorAll("message-content, [data-test-id='message-content'], .model-response-text, model-response"));
                  const lastText = resps.length ? ((resps[resps.length - 1].innerText || "").trim()) : "";
                  const stopBtn = document.querySelector("button[aria-label*='Stop' i], button[aria-label*='停止']");
                  const isGen = Boolean(stopBtn && stopBtn.getBoundingClientRect().width > 4);
                  return {url, vids, lastText, isGen};
                })()""",
                await_promise=False,
                timeout=8.0,
            ) or {}
            st_url = str(st.get("url") or "")
            if not conv_url and cdp_protocol.extract_conversation_id(st_url):
                conv_url = st_url
                if on_conversation_url:
                    on_conversation_url(conv_url)

            cur_text = str(st.get("lastText") or "").strip()
            if cur_text and _GEMINI_5H_VIDEO_LIMIT_RE.search(cur_text):
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "gemini_5h_rate_limited",
                    "error": f"Gemini 网页版 5 小时视频算力窗口已达上限（0 积分，未自动切换扣分引擎）：{cur_text[:240]}",
                    "reply": cur_text,
                    "videos": [],
                    "engine_used": "gemini_web",
                    "conversation_url": conv_url,
                    "quoted_credits": 0,
                    "charged": "no",
                    "next_action": "wait_or_switch_flow",
                }

            cur_vids = [str(u) for u in (st.get("vids") or []) if u and str(u) not in baseline_vids]
            is_gen = bool(st.get("isGen"))
            if cur_vids and not is_gen:
                raw_b, src_tag = _extract_gemini_video_bytes(cdp, cur_vids[-1], sleep_fn=sleep_fn)
                if raw_b:
                    meta = _save_gemini_video_bytes(
                        raw_b,
                        output_dir=eff_out_dir,
                        filename_stem=stem,
                        cwd=cwd,
                        source=src_tag or "gemini_web",
                    )
                    if meta:
                        return {
                            "status": "completed",
                            "exit_code": 0,
                            "reply": cur_text or "已通过 Gemini 网页版生成 1 段视频（0 积分）",
                            "videos": [meta],
                            "engine_used": "gemini_web",
                            "conversation_url": conv_url,
                            "quoted_credits": 0,
                            "charged": "no",
                            "next_action": "none",
                        }
            elif cur_text and not is_gen and not cur_vids:
                if cur_text == last_reply:
                    text_stable_ticks += 1
                    if text_stable_ticks >= 5:
                        return {
                            "status": "failed",
                            "exit_code": 1,
                            "error_code": "no_video_generated",
                            "error": f"Gemini 网页版未生成视频（仅返回文本回复）：{cur_text[:240]}",
                            "reply": cur_text,
                            "videos": [],
                            "engine_used": "gemini_web",
                            "conversation_url": conv_url,
                            "quoted_credits": 0,
                            "charged": "no",
                            "next_action": "wait_or_switch_flow",
                        }
                else:
                    last_reply = cur_text
                    text_stable_ticks = 0

            sleep_fn(2.0)

        return {
            "status": "failed",
            "exit_code": 1,
            "error_code": "hard_timeout",
            "error": f"Gemini 网页版生视频等待超时 ({int(timeout_sec)}s)。",
            "reply": last_reply,
            "videos": [],
            "engine_used": "gemini_web",
            "conversation_url": conv_url,
            "quoted_credits": 0,
            "charged": "no",
            "next_action": "reconcile",
        }
    finally:
        cdp.close()
