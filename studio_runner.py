"""Declarative omni-media batch & pipeline runner for WinControl_MCP (v0.6.3).

Pure stdlib orchestrator supporting:
- `wincontrol studio --manifest <jobs.json>` (mixed canvas / deep_research / delegate / image / video)
- `wincontrol image --batch-file <jobs.json>` (lightweight batch image shorthand)
- Single background Flow tab reuse (`cdp_flow.run_flow_image_turn(..., cdp=..., skip_workspace_ensure=..., skip_close=True)`)
- Heterogeneous concurrency control (Gemini Web up to 2 tabs + Flow 1 serial reused tab <= 3 slots)
- Quality & stability guards (`min_px` thumbnail gate + `degraded_retry`, `NotSent` transient backoff retry,
  idempotent `--resume`, `@job:<id>` style_ref chaining, atomic `studio_summary.json`, strict non-zero exit codes).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import copy
import hashlib
import json
import os
import re
import struct
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

import cdp_flow
import cdp_protocol
import fs_atomic

VALID_JOB_KINDS: frozenset[str] = frozenset({"image", "canvas", "deep_research", "delegate", "video"})
IMAGE_EXTS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".webp")
DEFAULT_STUDIO_MIN_PX = 1024
DEFAULT_STUDIO_DEGRADED_RETRY = 1
DEFAULT_TRANSIENT_RETRY = 2
DEFAULT_MAX_CONCURRENT = 3
FLOW_TAB_ROTATE_EVERY = 6
_FAILOVER_ERROR_CODES: frozenset[str] = frozenset({"flow_quota_exhausted", "flow_auth_required", "flow_geo_blocked"})

_TRANSIENT_ERROR_CODES: frozenset[str] = frozenset({
    "flow_submit_not_accepted",
    "start_button_occluded",
    "flow_ui_unavailable",
    "trusted_click_timeout",
    "timeout",
    "occluded",
})

_JOB_REF_RE = re.compile(r"^@job:([A-Za-z0-9_.\-]+)$")


# ---------------------------------------------------------------------------
# Pure-stdlib image dimension prober (PNG / JPEG / WebP / GIF)
# ---------------------------------------------------------------------------
def probe_image_dimensions(path: Path) -> tuple[int, int] | None:
    """Return (width, height) for PNG, JPEG, WebP, or GIF using stdlib only."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) < 24:
        return None

    # PNG: 8-byte signature + length(4) + 'IHDR'(4) + width(4) + height(4)
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return (int(w), int(h)) if w > 0 and h > 0 else None

    # GIF: 'GIF87a' or 'GIF89a' + width(2 LE) + height(2 LE)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return (int(w), int(h)) if w > 0 and h > 0 else None

    # WebP: RIFF....WEBP + chunk ('VP8 ', 'VP8L', 'VP8X')
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
            return (int(w), int(h)) if w > 0 and h > 0 else None
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return (int(w), int(h)) if w > 0 and h > 0 else None

    # JPEG: scan SOF markers
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 4 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    return (int(w), int(h)) if w > 0 and h > 0 else None
                break
            i += seg_len

    return None


def _load_runtime_config() -> dict[str, Any]:
    """Load WinControl config via delegate_cli if available, else empty dict."""
    try:
        import delegate_cli
        cfg = delegate_cli.load_config()
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _resolve_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw).expanduser()
    if p.is_absolute():
        return p.resolve()
    return (base_dir / p).resolve()


def _parse_job_ref(val: str) -> str:
    m = _JOB_REF_RE.match((val or "").strip())
    return m.group(1) if m else ""


def _read_json_file(path: Path) -> tuple[Any | None, str]:
    if not path.is_file():
        return None, f"清单文件不存在: {path}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return None, f"清单 JSON 解析失败 ({path.name}): {exc}"
    return raw, ""


def _normalize_batch_to_manifest(
    raw: Any,
    *,
    engine: str = "",
    aspect: str = "",
    resolution: str = "",
    style: str = "",
    no_text: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Normalize a lightweight image batch JSON (list or {'jobs': [...]}) into studio manifest format."""
    if isinstance(raw, list):
        manifest: dict[str, Any] = {"version": 1, "jobs": copy.deepcopy(raw)}
    elif isinstance(raw, dict) and isinstance(raw.get("jobs"), list):
        manifest = copy.deepcopy(raw)
    else:
        return None, "批量出图清单必须是 JSON 数组或包含 'jobs' 列表的对象。"

    defaults = manifest.get("defaults")
    if not isinstance(defaults, dict):
        defaults = {}
        manifest["defaults"] = defaults

    if engine:
        defaults["engine"] = engine
    if aspect:
        defaults["aspect"] = aspect
    if resolution:
        defaults["resolution"] = resolution
    if style:
        defaults["style"] = style
    if no_text:
        defaults["no_text"] = True

    jobs_out: list[dict[str, Any]] = []
    for idx, item in enumerate(manifest.get("jobs") or [], start=1):
        if not isinstance(item, dict):
            return None, f"jobs[{idx - 1}] 必须是对象。"
        job = dict(item)
        if not str(job.get("id") or "").strip():
            job["id"] = str(job.get("filename") or f"img_{idx:02d}").strip()
        if not str(job.get("kind") or "").strip():
            job["kind"] = "image"
        jobs_out.append(job)
    manifest["jobs"] = jobs_out
    return manifest, ""


def _topological_sort(jobs: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Kahn topological sort returning (ordered_ids, cycle_ids)."""
    in_degree: dict[str, int] = {j["id"]: 0 for j in jobs}
    adj: dict[str, list[str]] = {j["id"]: [] for j in jobs}
    for j in jobs:
        jid = j["id"]
        for dep in j.get("depends_on") or []:
            adj[dep].append(jid)
            in_degree[jid] += 1

    queue: deque[str] = deque([j["id"] for j in jobs if in_degree[j["id"]] == 0])
    ordered: list[str] = []
    while queue:
        cur = queue.popleft()
        ordered.append(cur)
        for nxt in adj[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(ordered) != len(jobs):
        cycle_ids = [j["id"] for j in jobs if in_degree[j["id"]] > 0]
        return [], cycle_ids
    return ordered, []


def _validate_and_prepare_plan(
    manifest: dict[str, Any],
    *,
    manifest_path: Path,
    cfg: dict[str, Any],
    cwd_override: str = "",
    output_dir_override: str = "",
    account_override: str = "",
    resume_override: bool | None = None,
    show_browser: bool = False,
    min_px_override: int | None = None,
    degraded_retry_override: int | None = None,
    default_out_subdir: str = "outputs/wincontrol_studio",
) -> tuple[int, dict[str, Any] | None, dict[str, Any]]:
    """Validate manifest schema, dependencies, input files, and video credit guard."""
    if not isinstance(manifest, dict):
        return 2, None, {"ok": False, "exit_code": 2, "error_code": "invalid_manifest", "error": "清单顶层必须是 JSON 对象。"}

    raw_jobs = manifest.get("jobs")
    if not isinstance(raw_jobs, list) or not raw_jobs:
        return 2, None, {"ok": False, "exit_code": 2, "error_code": "empty_jobs", "error": "清单缺少非空的 'jobs' 列表。"}

    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    manifest_dir = manifest_path.parent.resolve()

    raw_cwd = (cwd_override or str(manifest.get("cwd") or "")).strip()
    eff_cwd = _resolve_path(raw_cwd, manifest_dir) if raw_cwd else manifest_dir

    raw_out = (output_dir_override or str(manifest.get("output_dir") or "")).strip()
    eff_out_dir = _resolve_path(raw_out, eff_cwd) if raw_out else (eff_cwd / default_out_subdir).resolve()

    eff_resume = (
        bool(resume_override)
        if resume_override is not None
        else bool(manifest.get("resume", True))
    )

    defaults = manifest.get("defaults") if isinstance(manifest.get("defaults"), dict) else {}
    style_groups = manifest.get("style_groups") if isinstance(manifest.get("style_groups"), dict) else {}

    cfg_min_px = int(dcfg.get("image_min_px", 0) or 0)
    cfg_deg_retry = int(dcfg.get("image_degraded_retry", 0) or 0)
    cfg_reuse_tab = bool(dcfg.get("flow_batch_reuse_tab", True))
    cfg_max_conc = max(1, min(DEFAULT_MAX_CONCURRENT, int(dcfg.get("max_concurrent_per_account", DEFAULT_MAX_CONCURRENT) or DEFAULT_MAX_CONCURRENT)))
    cfg_img_engine = str(dcfg.get("image_engine") or "flow_first").strip().lower()

    if min_px_override is not None:
        base_min_px = max(0, int(min_px_override))
    elif defaults.get("min_px") is not None:
        base_min_px = max(0, int(defaults.get("min_px") or 0))
    else:
        base_min_px = cfg_min_px if cfg_min_px > 0 else DEFAULT_STUDIO_MIN_PX

    if degraded_retry_override is not None:
        base_deg_retry = max(0, int(degraded_retry_override))
    elif defaults.get("degraded_retry") is not None:
        base_deg_retry = max(0, int(defaults.get("degraded_retry") or 0))
    else:
        base_deg_retry = cfg_deg_retry if cfg_deg_retry > 0 else DEFAULT_STUDIO_DEGRADED_RETRY

    base_transient_retry = max(0, int(defaults.get("transient_retry", DEFAULT_TRANSIENT_RETRY) if defaults.get("transient_retry") is not None else DEFAULT_TRANSIENT_RETRY))
    base_account = (account_override or str(defaults.get("account") or "auto")).strip() or "auto"

    normalized_jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, raw_j in enumerate(raw_jobs):
        if not isinstance(raw_j, dict):
            return 2, None, {"ok": False, "exit_code": 2, "error_code": "invalid_job", "error": f"jobs[{idx}] 必须是对象。"}
        jid = str(raw_j.get("id") or "").strip()
        if not jid:
            return 2, None, {"ok": False, "exit_code": 2, "error_code": "missing_job_id", "error": f"jobs[{idx}] 缺少 id。"}
        if jid in seen_ids:
            return 2, None, {"ok": False, "exit_code": 2, "error_code": "duplicate_job_id", "error": f"任务 id 重复: {jid}"}
        seen_ids.add(jid)

        kind = str(raw_j.get("kind") or "image").strip().lower()
        if kind not in VALID_JOB_KINDS:
            return 2, None, {
                "ok": False,
                "exit_code": 2,
                "error_code": "invalid_job_kind",
                "error": f"任务 '{jid}' 的 kind='{kind}' 不受支持，可选: {sorted(VALID_JOB_KINDS)}",
            }

        # Fail-closed video credit guard at preflight
        if kind == "video":
            cc = raw_j.get("confirm_credits")
            if cc is None or (isinstance(cc, bool)) or int(cc) < 0:
                return 2, None, {
                    "ok": False,
                    "exit_code": 2,
                    "error_code": "credit_guard_blocked",
                    "error": f"视频任务 '{jid}' 未提供用户显式确认的 confirm_credits，预检拦截以防误扣积分。",
                    "job_id": jid,
                }

        grp_name = str(raw_j.get("group") or "").strip()
        grp_cfg = style_groups.get(grp_name) if grp_name and isinstance(style_groups.get(grp_name), dict) else {}

        def _pick(key: str, fallback: Any = "") -> Any:
            if key in raw_j and raw_j[key] not in (None, ""):
                return raw_j[key]
            if key in grp_cfg and grp_cfg[key] not in (None, ""):
                return grp_cfg[key]
            if key in defaults and defaults[key] not in (None, ""):
                return defaults[key]
            return fallback

        job_out_raw = str(raw_j.get("output_dir") or grp_cfg.get("output_dir") or "").strip()
        job_out_dir = _resolve_path(job_out_raw, eff_cwd) if job_out_raw else eff_out_dir

        task_text = str(raw_j.get("task") or "").strip()
        task_file_raw = str(raw_j.get("task_file") or "").strip()
        task_file_path = ""
        if task_file_raw:
            tfp = _resolve_path(task_file_raw, eff_cwd)
            if not tfp.is_file():
                # Fallback relative to manifest directory
                tfp_alt = _resolve_path(task_file_raw, manifest_dir)
                if tfp_alt.is_file():
                    tfp = tfp_alt
                else:
                    return 2, None, {
                        "ok": False,
                        "exit_code": 2,
                        "error_code": "missing_input_file",
                        "error": f"任务 '{jid}' 的 task_file 不存在: {task_file_raw}",
                        "job_id": jid,
                    }
            task_file_path = str(tfp)
        elif not task_text:
            return 2, None, {
                "ok": False,
                "exit_code": 2,
                "error_code": "missing_prompt",
                "error": f"任务 '{jid}' 必须提供 'task' 或 'task_file'。",
                "job_id": jid,
            }

        # Collect style_ref and attach references (including @job:<id>)
        attaches_raw: list[str] = []
        style_ref = str(_pick("style_ref", "") or "").strip()
        if style_ref:
            attaches_raw.append(style_ref)
        for src_att in (defaults.get("attach"), grp_cfg.get("attach"), raw_j.get("attach")):
            if isinstance(src_att, list):
                for a in src_att:
                    s = str(a or "").strip()
                    if s and s not in attaches_raw:
                        attaches_raw.append(s)
            elif isinstance(src_att, str) and src_att.strip():
                s = src_att.strip()
                if s not in attaches_raw:
                    attaches_raw.append(s)

        deps: list[str] = []
        raw_deps = raw_j.get("depends_on")
        if isinstance(raw_deps, list):
            for d in raw_deps:
                ds = str(d or "").strip()
                if ds and ds not in deps:
                    deps.append(ds)
        elif isinstance(raw_deps, str) and raw_deps.strip():
            deps.append(raw_deps.strip())

        resolved_attaches: list[str] = []
        for att in attaches_raw:
            ref_id = _parse_job_ref(att)
            if ref_id:
                resolved_attaches.append(att)
                if ref_id not in deps:
                    deps.append(ref_id)
            else:
                ap = _resolve_path(att, eff_cwd)
                if not ap.is_file():
                    ap_alt = _resolve_path(att, manifest_dir)
                    if ap_alt.is_file():
                        ap = ap_alt
                    else:
                        return 2, None, {
                            "ok": False,
                            "exit_code": 2,
                            "error_code": "missing_input_file",
                            "error": f"任务 '{jid}' 的参考文件不存在: {att}",
                            "job_id": jid,
                        }
                resolved_attaches.append(str(ap))

        job_min_px = max(0, int(raw_j["min_px"])) if raw_j.get("min_px") is not None else base_min_px
        job_deg_retry = max(0, int(raw_j["degraded_retry"])) if raw_j.get("degraded_retry") is not None else base_deg_retry
        job_trans_retry = max(0, int(raw_j["transient_retry"])) if raw_j.get("transient_retry") is not None else base_transient_retry

        eng_raw = str(_pick("engine", "auto") or "auto").strip().lower()
        effective_img_engine = cfg_img_engine if eng_raw == "auto" else eng_raw
        uses_flow = kind == "image" and effective_img_engine in ("flow", "flow_first", "flow_only")

        normalized_jobs.append({
            "id": jid,
            "kind": kind,
            "group": grp_name,
            "task": task_text,
            "task_file": task_file_path,
            "depends_on": deps,
            "output_dir": str(job_out_dir),
            "filename": str(raw_j.get("filename") or jid).strip(),
            "artifact_name": str(raw_j.get("artifact_name") or raw_j.get("filename") or jid).strip(),
            "account": str(_pick("account", base_account) or base_account).strip() or "auto",
            "engine": eng_raw,
            "effective_image_engine": effective_img_engine,
            "uses_flow": uses_flow,
            "model": str(_pick("model", "") or "").strip(),
            "aspect": str(_pick("aspect", "16:9") or "16:9").strip(),
            "resolution": str(_pick("resolution", "2k") or "2k").strip().lower(),
            "count": max(1, min(4, int(_pick("count", 1) or 1))),
            "style": str(_pick("style", "") or "").strip(),
            "no_text": bool(raw_j.get("no_text") if "no_text" in raw_j else (grp_cfg.get("no_text") if "no_text" in grp_cfg else defaults.get("no_text", False))),
            "no_manifest": bool(raw_j.get("no_manifest", defaults.get("no_manifest", False))),
            "attach": resolved_attaches,
            "attach_any": bool(raw_j.get("attach_any", defaults.get("attach_any", False))),
            "min_px": job_min_px,
            "degraded_retry": job_deg_retry,
            "transient_retry": job_trans_retry,
            "max_wait_sec": raw_j.get("max_wait_sec", defaults.get("max_wait_sec")),
            "idle_timeout_sec": raw_j.get("idle_timeout_sec", defaults.get("idle_timeout_sec")),
            "confirm_credits": raw_j.get("confirm_credits"),
            "max_credits": raw_j.get("max_credits"),
            "show_browser": bool(show_browser),
        })

    # Verify all depends_on targets exist
    for j in normalized_jobs:
        for dep in j["depends_on"]:
            if dep not in seen_ids:
                return 2, None, {
                    "ok": False,
                    "exit_code": 2,
                    "error_code": "unknown_dependency",
                    "error": f"任务 '{j['id']}' 依赖了不存在的任务 id: '{dep}'",
                    "job_id": j["id"],
                }

    ordered_ids, cycle_ids = _topological_sort(normalized_jobs)
    if cycle_ids:
        return 2, None, {
            "ok": False,
            "exit_code": 2,
            "error_code": "dependency_cycle",
            "error": f"检测到循环依赖，涉及任务: {', '.join(cycle_ids)}",
            "cycle_ids": cycle_ids,
        }

    summary_path = eff_out_dir / "studio_summary.json"
    plan = {
        "manifest_path": str(manifest_path.resolve()),
        "cwd": str(eff_cwd),
        "output_dir": str(eff_out_dir),
        "summary_path": str(summary_path),
        "resume": eff_resume,
        "show_browser": bool(show_browser),
        "min_px": base_min_px,
        "degraded_retry": base_deg_retry,
        "transient_retry": base_transient_retry,
        "flow_batch_reuse_tab": cfg_reuse_tab,
        "max_concurrent_per_account": cfg_max_conc,
        "execution_order": ordered_ids,
        "jobs": normalized_jobs,
    }
    return 0, plan, {}


def _find_existing_valid_output(
    job: dict[str, Any],
    prev_results: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Check whether job already has a valid on-disk artifact for idempotent resume."""
    jid = job["id"]
    kind = job["kind"]
    min_px = int(job.get("min_px") or 0)
    prev = prev_results.get(jid)

    # 1. Check previous summary entry first
    if isinstance(prev, dict) and prev.get("status") in ("completed", "skipped"):
        p_str = str(prev.get("path") or "").strip()
        if p_str:
            p = Path(p_str)
            if p.is_file():
                if kind == "image":
                    if prev.get("degraded_thumbnail"):
                        return None
                    dims = probe_image_dimensions(p)
                    w = dims[0] if dims else int(prev.get("width") or 0)
                    h = dims[1] if dims else int(prev.get("height") or 0)
                    if min_px <= 0 or (w >= min_px and h >= min_px):
                        return {
                            "path": str(p.resolve()),
                            "width": w,
                            "height": h,
                            "download_source": str(prev.get("download_source") or "existing"),
                            "degraded_thumbnail": False,
                        }
                    return None
                return {"path": str(p.resolve())}

    # 2. Probe expected output path on disk directly
    out_dir = Path(job["output_dir"])
    if kind == "image":
        stem = str(job.get("filename") or jid).strip()
        for ext in IMAGE_EXTS:
            cand = out_dir / f"{stem}{ext}"
            if cand.is_file():
                dims = probe_image_dimensions(cand)
                if dims is None:
                    continue
                w, h = dims
                if min_px <= 0 or (w >= min_px and h >= min_px):
                    return {
                        "path": str(cand.resolve()),
                        "width": w,
                        "height": h,
                        "download_source": "existing",
                        "degraded_thumbnail": False,
                    }
    elif kind == "canvas":
        stem = str(job.get("artifact_name") or jid).strip()
        for ext in (".md", ".html", ".txt"):
            cand = out_dir / f"{stem}{ext}"
            if cand.is_file() and cand.stat().st_size > 0:
                return {"path": str(cand.resolve())}
    return None


def _is_transient_failure(res: dict[str, Any]) -> bool:
    """Return True only when failure is safe to retry (never retry Indeterminate or 2/4/15)."""
    rc = int(res.get("exit_code", 1) or 1)
    if rc in (0, 2, 4, 15):
        return False
    submit_state = str(res.get("submit_state") or "").strip()
    if submit_state == "Indeterminate":
        return False
    if submit_state == "NotSent":
        return True
    err_code = str(res.get("error_code") or "").strip().lower()
    if err_code in _TRANSIENT_ERROR_CODES:
        return True
    err_msg = str(res.get("error") or "").lower()
    return any(tok in err_msg for tok in ("occluded", "timed out", "timeout", "notsent", "未进入生成态"))


def _file_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a file (pure stdlib; returns '' if missing/unreadable)."""
    try:
        if not path.is_file():
            return ""
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def _read_job_prompt(job: dict[str, Any]) -> str:
    if job.get("task"):
        return str(job["task"])
    tf = str(job.get("task_file") or "")
    if tf and Path(tf).is_file():
        return Path(tf).read_text(encoding="utf-8-sig").strip()
    return ""


# ---------------------------------------------------------------------------
# Reusable single background Flow tab session (for Flow image batch queue)
# ---------------------------------------------------------------------------
class _FlowTabSession:
    """Maintains one background Google Flow CDP tab across sequential image jobs."""

    def __init__(self, *, cfg: dict[str, Any], account: str, show_browser: bool, reuse_tab: bool) -> None:
        self.cfg = cfg
        self.account = account
        self.show_browser = show_browser
        self.reuse_tab = reuse_tab
        self.port: int = 0
        self.acc_id: str = ""
        self.dedicated_url: str = ""
        self.tab: dict[str, Any] | None = None
        self.cdp: cdp_protocol.CdpClient | None = None
        self.workspace_ready: bool = False
        self._created_tab: bool = False
        self._exhausted_accounts: set[str] = set()
        self._jobs_on_tab: int = 0
        self.claimed_keys: set[str] = set()

    def _resolve_account(self) -> tuple[dict[str, Any] | None, str]:
        import delegate_cli
        accounts = delegate_cli.get_accounts(self.cfg)
        if not accounts:
            return None, "未配置任何 Chrome 账号。"
        if self.account and self.account != "auto":
            low = self.account.lower()
            for acc in accounts:
                if str(acc.get("id", "")).lower() == low or str(acc.get("label", "")).lower() == low:
                    return acc, ""
            return None, f"未找到指定账号: {self.account}"
        for acc in accounts:
            aid = str(acc.get("id") or "default")
            if aid not in self._exhausted_accounts:
                return acc, ""
        return None, "所有已配置账号均已触达 Google Flow 限额或不可用"

    def rotate_tab(self) -> None:
        """Refresh or reopen the Flow tab to prevent virtual-list DOM drift across long batches."""
        if self.cdp is not None and not self._created_tab:
            try:
                self.cdp.send("Page.reload", {"ignoreCache": False}, timeout=15.0)
            except Exception:
                pass
            self.workspace_ready = False
            self._jobs_on_tab = 0
            return
        self.reset()
        self._jobs_on_tab = 0

    def _ensure_open(self) -> tuple[bool, str]:
        if self.cdp is not None and self.tab is not None:
            return True, ""
        acc, err = self._resolve_account()
        if acc is None:
            return False, err
        import delegate_cli

        self.acc_id = str(acc.get("id") or "default")
        self.port = int(acc.get("cdp_port", 9222) or 9222)
        dcfg = self.cfg.get("delegate") if isinstance(self.cfg.get("delegate"), dict) else {}
        chrome_path = str(dcfg.get("chrome_path", "") or "")
        gw = None
        try:
            gw = delegate_cli.GatewayClient(self.cfg)
        except Exception:
            gw = None
        ok_ch, ch_msg = delegate_cli._ensure_account_chrome(
            gw,
            acc,
            chrome_path=chrome_path,
            visible=self.show_browser,
        )
        if not ok_ch:
            return False, ch_msg or f"账号 '{self.acc_id}' Chrome 未就绪"

        self.dedicated_url = cdp_flow.load_dedicated_flow_project_url(delegate_cli.RUNTIME_DIR, self.acc_id)
        existing_ids: set[str] = set()
        if self.reuse_tab:
            try:
                targets = cdp_protocol._http_get_json(f"http://127.0.0.1:{self.port}/json/list", timeout=3.0)
                if isinstance(targets, list):
                    existing_ids = {str(t.get("id") or "") for t in targets if isinstance(t, dict) and t.get("id")}
            except Exception:
                existing_ids = set()
        tab = cdp_flow.open_or_reuse_flow_tab(
            self.port,
            project_url=self.dedicated_url,
            force_new_tab=not self.reuse_tab,
            allow_foreground=self.show_browser,
        )
        ws_url = str(tab.get("webSocketDebuggerUrl") or "") if isinstance(tab, dict) else ""
        if not ws_url:
            return False, "无法打开后台 Google Flow 标签页（flow_ui_unavailable）"
        self.tab = tab
        self._created_tab = bool((not self.reuse_tab) or (str(tab.get("id") or "") not in existing_ids))
        self.cdp = cdp_protocol.CdpClient(ws_url, timeout=15.0)
        self.workspace_ready = False
        return True, ""

    def reset(self) -> None:
        if self.cdp is not None:
            try:
                self.cdp.close()
            except Exception:
                pass
            self.cdp = None
        if self.tab is not None and self.port > 0 and self._created_tab:
            try:
                import worker_executor
                worker_executor._close_cdp_tab_best_effort(self.port, self.tab)
            except Exception:
                pass
        self.tab = None
        self._created_tab = False
        self.workspace_ready = False

    def run_image(self, job: dict[str, Any], resolved_attaches: list[Path]) -> dict[str, Any]:
        import delegate_cli

        prompt = delegate_cli._build_image_generation_prompt(
            _read_job_prompt(job),
            aspect=job.get("aspect", "16:9"),
            style=job.get("style", ""),
            no_text=bool(job.get("no_text", False)),
            include_aspect_hint=False,
        )
        allow_failover = self.account in ("", "auto")
        max_loops = max(2, len(delegate_cli.get_accounts(self.cfg)) + 1) if allow_failover else 2
        conn_retries = 0
        for _ in range(max_loops):
            if self._jobs_on_tab >= FLOW_TAB_ROTATE_EVERY and self.cdp is not None:
                self.rotate_tab()
            ok, err = self._ensure_open()
            if not ok:
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "flow_ui_unavailable",
                    "submit_state": "NotSent",
                    "error": err,
                }
            try:
                turn = cdp_flow.run_flow_image_turn(
                    ws_url=str((self.tab or {}).get("webSocketDebuggerUrl") or ""),
                    prompt=prompt,
                    attach_files=resolved_attaches or None,
                    model=str(job.get("model") or "Nano Banana 3"),
                    aspect=str(job.get("aspect") or "16:9"),
                    resolution=str(job.get("resolution") or "2k"),
                    count=max(1, min(4, int(job.get("count") or 1))),
                    output_dir=Path(job["output_dir"]),
                    filename_stem=str(job.get("filename") or job["id"]),
                    cwd=Path(job.get("cwd") or job["output_dir"]),
                    max_credits=0,
                    timeout_sec=float(job.get("max_wait_sec") or 240.0),
                    task_id=f"studio_{job['id']}",
                    dedicated_project_url=self.dedicated_url,
                    create_dedicated=True,
                    allow_foreground=self.show_browser,
                    exclude_claimed_keys=set(self.claimed_keys),
                    cdp=self.cdp,
                    skip_workspace_ensure=bool(self.reuse_tab and self.workspace_ready),
                    skip_close=bool(self.reuse_tab),
                )
            except Exception as exc:
                self.reset()
                if conn_retries == 0:
                    conn_retries += 1
                    continue
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "flow_ui_unavailable",
                    "submit_state": "NotSent",
                    "error": f"Flow 同 Tab 复用连接异常: {exc}",
                }

            if turn.get("conversation_url"):
                self.dedicated_url = str(turn["conversation_url"])
                self.workspace_ready = True
            for ck in turn.get("claimed_media_urls") or []:
                if ck:
                    self.claimed_keys.add(str(ck))
            if not self.reuse_tab:
                self.reset()

            norm = _normalize_flow_turn_result(turn)
            norm["account_used"] = self.acc_id
            err_code = str(norm.get("error_code") or "")
            if norm.get("status") != "completed" and allow_failover and err_code in _FAILOVER_ERROR_CODES:
                old_id = self.acc_id
                self._exhausted_accounts.add(old_id)
                self.reset()
                self.dedicated_url = ""
                self.claimed_keys.clear()
                self._jobs_on_tab = 0
                next_acc, _ = self._resolve_account()
                if next_acc is not None:
                    next_id = str(next_acc.get("id") or "default")
                    sys.stderr.write(
                        f"[studio_runner] WARN: 账号 '{old_id}' 触发 {err_code}，自动切换至账号 '{next_id}' 继续执行\n"
                    )
                    continue
            if norm.get("status") == "completed":
                self._jobs_on_tab += 1
            return norm

        return {
            "status": "failed",
            "exit_code": 1,
            "error_code": "flow_ui_unavailable",
            "submit_state": "NotSent",
            "error": "Flow 连接重试失败",
        }

    def close(self) -> None:
        self.reset()


def _normalize_flow_turn_result(turn: dict[str, Any]) -> dict[str, Any]:
    """Normalize cdp_flow.run_flow_image_turn output into studio job result shape."""
    rc = int(turn.get("exit_code", 1 if turn.get("status") != "completed" else 0))
    raw_items = turn.get("images")
    if not isinstance(raw_items, list) or not raw_items:
        raw_items = turn.get("videos")
    if not isinstance(raw_items, list) or not raw_items:
        raw_items = turn.get("items")
    items = raw_items if isinstance(raw_items, list) else []
    first = items[0] if items and isinstance(items[0], dict) else {}
    path_str = str(first.get("path") or "")
    width = int(first.get("width") or 0)
    height = int(first.get("height") or 0)
    if path_str and (width <= 0 or height <= 0):
        dims = probe_image_dimensions(Path(path_str))
        if dims:
            width, height = dims
    return {
        "status": "completed" if rc == 0 and path_str else "failed",
        "exit_code": 0 if (rc == 0 and path_str) else (rc if rc != 0 else 1),
        "task_id": str(turn.get("task_id") or ""),
        "engine_used": "flow",
        "path": path_str,
        "paths": [str(it.get("path") or "") for it in items if isinstance(it, dict) and it.get("path")],
        "width": width,
        "height": height,
        "download_source": str(first.get("download_source") or first.get("source") or ""),
        "degraded_thumbnail": bool(first.get("degraded_thumbnail", False)),
        "submit_state": str(turn.get("submit_state") or ""),
        "error_code": str(turn.get("error_code") or ""),
        "error": str(turn.get("error") or ""),
    }


def _default_execute_delegate_job(job: dict[str, Any], resolved_attaches: list[Path], cwd: Path) -> dict[str, Any]:
    """Execute canvas / deep_research / delegate / gemini-image via delegate_cli subprocess."""
    import subprocess

    cli_py = Path(__file__).resolve().parent / "delegate_cli.py"
    kind = job["kind"]
    cmd: list[str] = [sys.executable, str(cli_py)]

    if kind == "image":
        cmd.extend(["image", "--engine", str(job.get("engine") or "gemini")])
        if job.get("filename"):
            cmd.extend(["--filename", str(job["filename"])])
        if job.get("aspect"):
            cmd.extend(["--aspect", str(job["aspect"])])
        if job.get("resolution"):
            cmd.extend(["--resolution", str(job["resolution"])])
        if job.get("count"):
            cmd.extend(["--count", str(job["count"])])
        if job.get("style"):
            cmd.extend(["--style", str(job["style"])])
        if job.get("no_text"):
            cmd.append("--no-text")
        if job.get("no_manifest"):
            cmd.append("--no-manifest")
    else:
        cmd.extend(["delegate", "--mode", "auto"])
        if kind == "canvas":
            cmd.extend(["--tool", "canvas"])
            if job.get("artifact_name"):
                cmd.extend(["--artifact-name", str(job["artifact_name"])])
        elif kind == "deep_research":
            cmd.extend(["--tool", "deep_research"])

    cmd.extend(["--cwd", str(cwd), "--output-dir", str(job["output_dir"]), "--format", "json"])
    if job.get("account"):
        cmd.extend(["--account", str(job["account"])])
    if job.get("model"):
        cmd.extend(["--model", str(job["model"])])
    if job.get("show_browser"):
        cmd.append("--show-browser")
    if job.get("attach_any"):
        cmd.append("--attach-any")
    if job.get("max_wait_sec"):
        cmd.extend(["--max-wait-sec", str(int(job["max_wait_sec"]))])
    if job.get("idle_timeout_sec"):
        cmd.extend(["--idle-timeout-sec", str(int(job["idle_timeout_sec"]))])

    if job.get("task_file"):
        cmd.extend(["--task-file", str(job["task_file"])])
    else:
        cmd.extend(["--task", str(job.get("task") or "")])

    for att in resolved_attaches:
        cmd.extend(["--attach", str(att)])

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    payload: dict[str, Any] = {}
    out = (proc.stdout or "").strip()
    if out:
        try:
            payload = json.loads(out)
        except Exception:
            payload = {}

    path_str = ""
    width = 0
    height = 0
    dl_src = ""
    degraded = False
    if kind == "image":
        imgs = payload.get("images") if isinstance(payload.get("images"), list) else []
        if imgs and isinstance(imgs[0], dict):
            path_str = str(imgs[0].get("path") or "")
            width = int(imgs[0].get("width") or 0)
            height = int(imgs[0].get("height") or 0)
            dl_src = str(imgs[0].get("download_source") or imgs[0].get("source") or "")
            degraded = bool(imgs[0].get("degraded_thumbnail", False))
    else:
        path_str = str(
            payload.get("artifact_path")
            or payload.get("report_path")
            or (payload.get("artifacts", [{}])[0].get("path") if isinstance(payload.get("artifacts"), list) and payload.get("artifacts") else "")
            or ""
        )

    return {
        "status": "completed" if proc.returncode == 0 else "failed",
        "exit_code": int(proc.returncode),
        "task_id": str(payload.get("task_id") or ""),
        "engine_used": str(payload.get("engine_used") or ("gemini" if kind != "image" else job.get("engine", ""))),
        "path": path_str,
        "width": width,
        "height": height,
        "download_source": dl_src,
        "degraded_thumbnail": degraded,
        "submit_state": str(payload.get("submit_state") or ""),
        "error_code": str(payload.get("error_code") or ("" if proc.returncode == 0 else "delegate_failed")),
        "error": str(payload.get("error") or ("" if proc.returncode == 0 else (proc.stderr or out)[:400])),
    }


def _compute_overall_exit_code(results: list[dict[str, Any]], failed_ids: list[str], degraded_ids: list[str]) -> int:
    if not failed_ids and not degraded_ids:
        return 0
    codes = {int(r.get("exit_code", 1) or 1) for r in results if r.get("status") == "failed"}
    for priority in (2, 4, 15):
        if priority in codes:
            return priority
    return 1


def _build_summary(
    *,
    plan: dict[str, Any],
    results_map: dict[str, dict[str, Any]],
    started_at: float,
) -> tuple[int, dict[str, Any]]:
    ordered_results: list[dict[str, Any]] = []
    for j in plan["jobs"]:
        jid = j["id"]
        if jid in results_map:
            ordered_results.append(results_map[jid])
        else:
            ordered_results.append({
                "id": jid,
                "kind": j["kind"],
                "status": "pending",
                "exit_code": 1,
                "path": "",
            })

    succeeded = sum(1 for r in ordered_results if r.get("status") == "completed")
    skipped = sum(1 for r in ordered_results if r.get("status") == "skipped")
    failed_ids = [r["id"] for r in ordered_results if r.get("status") not in ("completed", "skipped")]
    degraded_ids = [r["id"] for r in ordered_results if bool(r.get("degraded_thumbnail"))]
    exit_code = _compute_overall_exit_code(ordered_results, failed_ids, degraded_ids)

    summary = {
        "ok": exit_code == 0,
        "manifest_path": plan["manifest_path"],
        "output_dir": plan["output_dir"],
        "summary_path": plan["summary_path"],
        "total": len(ordered_results),
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": len(failed_ids),
        "failed_ids": failed_ids,
        "degraded_ids": degraded_ids,
        "exit_code": exit_code,
        "elapsed_sec": round(max(0.0, time.time() - started_at), 2),
        "results": ordered_results,
    }
    return exit_code, summary


def _execute_plan(
    plan: dict[str, Any],
    *,
    cfg: dict[str, Any],
    flow_executor: Callable[[dict[str, Any], list[Path]], dict[str, Any]] | None = None,
    delegate_executor: Callable[[dict[str, Any], list[Path], Path], dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[int, dict[str, Any]]:
    started_at = time.time()
    out_dir = Path(plan["output_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = Path(plan["summary_path"])
    cwd_path = Path(plan["cwd"])

    # Load previous summary for idempotent resume
    prev_results: dict[str, dict[str, Any]] = {}
    if plan["resume"] and summary_path.is_file():
        try:
            prev_raw = json.loads(summary_path.read_text(encoding="utf-8"))
            for item in prev_raw.get("results") or []:
                if isinstance(item, dict) and item.get("id"):
                    prev_results[str(item["id"])] = item
        except Exception:
            prev_results = {}

    jobs_by_id: dict[str, dict[str, Any]] = {j["id"]: j for j in plan["jobs"]}
    pending_ids: list[str] = list(plan["execution_order"])
    results_map: dict[str, dict[str, Any]] = {}
    completed_paths: dict[str, str] = {}
    sha_lock = threading.Lock()
    seen_sha256: dict[str, str] = {}
    out_dir_root = Path(plan["output_dir"])
    if out_dir_root.is_dir():
        for ext in IMAGE_EXTS:
            for existing_fp in out_dir_root.glob(f"*{ext}"):
                digest = _file_sha256(existing_fp)
                if digest and digest not in seen_sha256:
                    seen_sha256[digest] = existing_fp.stem

    # Prepare optional reusable Flow tab session when using default executor
    flow_session: _FlowTabSession | None = None
    if flow_executor is None and any(j.get("uses_flow") for j in plan["jobs"]):
        first_flow = next(j for j in plan["jobs"] if j.get("uses_flow"))
        flow_session = _FlowTabSession(
            cfg=cfg,
            account=str(first_flow.get("account") or "auto"),
            show_browser=bool(plan["show_browser"]),
            reuse_tab=bool(plan["flow_batch_reuse_tab"]),
        )

    eff_delegate_exec = delegate_executor or _default_execute_delegate_job

    def _resolve_runtime_attaches(job: dict[str, Any]) -> tuple[list[Path], str]:
        out: list[Path] = []
        for raw_att in job.get("attach") or []:
            ref_id = _parse_job_ref(raw_att)
            if ref_id:
                target = completed_paths.get(ref_id, "")
                if not target or not Path(target).is_file():
                    return [], f"前置任务 '{ref_id}' 未产出可用参考文件"
                out.append(Path(target))
            else:
                out.append(Path(raw_att))
        return out, ""

    def _run_single_job(job: dict[str, Any]) -> dict[str, Any]:
        jid = job["id"]
        kind = job["kind"]
        t0 = time.time()

        # Idempotent resume check
        if plan["resume"]:
            existing = _find_existing_valid_output(job, prev_results)
            if existing is not None:
                ex_path = str(existing.get("path", "") or "")
                if kind == "image" and ex_path:
                    ex_digest = _file_sha256(Path(ex_path))
                    if ex_digest:
                        with sha_lock:
                            seen_sha256[ex_digest] = jid
                return {
                    "id": jid,
                    "kind": kind,
                    "status": "skipped",
                    "exit_code": 0,
                    "task_id": "",
                    "path": existing.get("path", ""),
                    "width": int(existing.get("width", 0) or 0),
                    "height": int(existing.get("height", 0) or 0),
                    "download_source": str(existing.get("download_source") or "existing"),
                    "degraded_thumbnail": False,
                    "attempts": 0,
                    "elapsed_sec": round(time.time() - t0, 2),
                    "error_code": "",
                    "error": "",
                }

        att_paths, att_err = _resolve_runtime_attaches(job)
        if att_err:
            return {
                "id": jid,
                "kind": kind,
                "status": "failed",
                "exit_code": 1,
                "path": "",
                "width": 0,
                "height": 0,
                "download_source": "",
                "degraded_thumbnail": False,
                "attempts": 0,
                "elapsed_sec": round(time.time() - t0, 2),
                "error_code": "missing_dependency_output",
                "error": att_err,
            }

        min_px = int(job.get("min_px") or 0)
        deg_retries_left = int(job.get("degraded_retry") or 0)
        dup_retries_left = 1
        trans_retries_left = int(job.get("transient_retry") or 0)
        trans_used = 0
        attempts = 0
        last_res: dict[str, Any] = {}

        while True:
            attempts += 1
            job_with_cwd = dict(job)
            job_with_cwd["cwd"] = str(cwd_path)

            if job.get("uses_flow"):
                if flow_executor is not None:
                    res = flow_executor(job_with_cwd, att_paths)
                else:
                    assert flow_session is not None
                    res = flow_session.run_image(job_with_cwd, att_paths)
            else:
                res = eff_delegate_exec(job_with_cwd, att_paths, cwd_path)

            last_res = dict(res or {})

            # If image succeeded, enforce min_px & degraded_thumbnail gate
            if kind == "image" and int(last_res.get("exit_code", 1)) == 0 and last_res.get("status") == "completed":
                p_str = str(last_res.get("path") or "")
                w = int(last_res.get("width") or 0)
                h = int(last_res.get("height") or 0)
                if p_str and (w <= 0 or h <= 0):
                    dims = probe_image_dimensions(Path(p_str))
                    if dims:
                        w, h = dims
                        last_res["width"] = w
                        last_res["height"] = h
                is_degraded = bool(last_res.get("degraded_thumbnail", False)) or (
                    min_px > 0 and (w < min_px or h < min_px)
                )
                if is_degraded:
                    last_res["degraded_thumbnail"] = True
                    if deg_retries_left > 0:
                        deg_retries_left -= 1
                        continue
                    # Exhausted degraded retries -> fail explicitly, never pass silently
                    return {
                        "id": jid,
                        "kind": kind,
                        "status": "failed",
                        "exit_code": 1,
                        "task_id": str(last_res.get("task_id") or ""),
                        "path": p_str,
                        "width": w,
                        "height": h,
                        "download_source": str(last_res.get("download_source") or ""),
                        "degraded_thumbnail": True,
                        "attempts": attempts,
                        "elapsed_sec": round(time.time() - t0, 2),
                        "error_code": "degraded_thumbnail",
                        "error": f"产出分辨率 {w}x{h} 低于门禁 min_px={min_px}（已重试 {attempts - 1} 次仍降级）",
                    }
                # SHA-256 batch deduplication: reject stale/re-grabbed Flow cards cleanly
                if p_str:
                    digest = _file_sha256(Path(p_str))
                    if digest:
                        dup_owner = ""
                        with sha_lock:
                            prev_owner = seen_sha256.get(digest, "")
                            if prev_owner and prev_owner != jid:
                                dup_owner = prev_owner
                            else:
                                seen_sha256[digest] = jid
                        if dup_owner:
                            try:
                                Path(p_str).unlink(missing_ok=True)
                            except Exception:
                                pass
                            if job.get("uses_flow") and flow_session is not None:
                                flow_session.rotate_tab()
                            if dup_retries_left > 0:
                                dup_retries_left -= 1
                                continue
                            return {
                                "id": jid,
                                "kind": kind,
                                "status": "failed",
                                "exit_code": 1,
                                "task_id": str(last_res.get("task_id") or ""),
                                "path": "",
                                "width": w,
                                "height": h,
                                "download_source": str(last_res.get("download_source") or ""),
                                "degraded_thumbnail": False,
                                "attempts": attempts,
                                "elapsed_sec": round(time.time() - t0, 2),
                                "error_code": "duplicate_media_detected",
                                "error": f"产出图片 SHA-256 与已有产物 '{dup_owner}' 完全重复（疑似虚拟列表错抓旧图），已自动删除",
                            }
                ok_out = {
                    "id": jid,
                    "kind": kind,
                    "status": "completed",
                    "exit_code": 0,
                    "task_id": str(last_res.get("task_id") or ""),
                    "path": p_str,
                    "width": w,
                    "height": h,
                    "download_source": str(last_res.get("download_source") or ""),
                    "degraded_thumbnail": False,
                    "attempts": attempts,
                    "elapsed_sec": round(time.time() - t0, 2),
                    "error_code": "",
                    "error": "",
                }
                if last_res.get("account_used"):
                    ok_out["account_used"] = str(last_res["account_used"])
                return ok_out

            # Non-image success
            if int(last_res.get("exit_code", 1)) == 0 and last_res.get("status") == "completed":
                return {
                    "id": jid,
                    "kind": kind,
                    "status": "completed",
                    "exit_code": 0,
                    "task_id": str(last_res.get("task_id") or ""),
                    "path": str(last_res.get("path") or ""),
                    "width": 0,
                    "height": 0,
                    "download_source": "",
                    "degraded_thumbnail": False,
                    "attempts": attempts,
                    "elapsed_sec": round(time.time() - t0, 2),
                    "error_code": "",
                    "error": "",
                }

            # Failure path: retry ONLY on safe transient failures
            if _is_transient_failure(last_res) and trans_retries_left > 0:
                trans_retries_left -= 1
                delay = 3.0 * (2 ** trans_used)
                trans_used += 1
                sleep_fn(delay)
                continue

            return {
                "id": jid,
                "kind": kind,
                "status": "failed",
                "exit_code": int(last_res.get("exit_code", 1) or 1),
                "task_id": str(last_res.get("task_id") or ""),
                "path": str(last_res.get("path") or ""),
                "width": int(last_res.get("width") or 0),
                "height": int(last_res.get("height") or 0),
                "download_source": str(last_res.get("download_source") or ""),
                "degraded_thumbnail": bool(last_res.get("degraded_thumbnail", False)),
                "attempts": attempts,
                "elapsed_sec": round(time.time() - t0, 2),
                "error_code": str(last_res.get("error_code") or "job_failed"),
                "error": str(last_res.get("error") or "任务执行失败"),
            }

    # Heterogeneous DAG scheduler: Flow serial (max 1) + Gemini Web parallel (max 2) <= 3
    max_total = max(1, min(DEFAULT_MAX_CONCURRENT, int(plan["max_concurrent_per_account"] or DEFAULT_MAX_CONCURRENT)))
    max_flow = 1
    max_gemini = max(1, max_total - 1) if any(j.get("uses_flow") for j in plan["jobs"]) else max_total

    lock = threading.Lock()
    in_flight: dict[concurrent.futures.Future[dict[str, Any]], tuple[str, bool]] = {}
    flow_active = 0
    gemini_active = 0

    def _flush_summary() -> tuple[int, dict[str, Any]]:
        rc_now, summ_now = _build_summary(plan=plan, results_map=results_map, started_at=started_at)
        fs_atomic.atomic_write_json(summary_path, summ_now, indent=2, trailing_newline=True)
        return rc_now, summ_now

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_total) as pool:
            while pending_ids or in_flight:
                # 1. Fail-fast any pending jobs whose dependency failed
                progressed = False
                still_pending: list[str] = []
                for jid in pending_ids:
                    job = jobs_by_id[jid]
                    failed_deps = [
                        d for d in job["depends_on"]
                        if d in results_map and results_map[d]["status"] not in ("completed", "skipped")
                    ]
                    if failed_deps:
                        results_map[jid] = {
                            "id": jid,
                            "kind": job["kind"],
                            "status": "failed",
                            "exit_code": 1,
                            "task_id": "",
                            "path": "",
                            "width": 0,
                            "height": 0,
                            "download_source": "",
                            "degraded_thumbnail": False,
                            "attempts": 0,
                            "elapsed_sec": 0.0,
                            "error_code": "dependency_failed",
                            "error": f"前置依赖失败: {', '.join(failed_deps)}",
                        }
                        progressed = True
                    else:
                        still_pending.append(jid)
                pending_ids = still_pending

                # 2. Dispatch ready jobs respecting Flow(1) + Gemini(2) <= 3
                dispatched: list[str] = []
                for jid in pending_ids:
                    if (flow_active + gemini_active) >= max_total:
                        break
                    job = jobs_by_id[jid]
                    if not all(d in results_map and results_map[d]["status"] in ("completed", "skipped") for d in job["depends_on"]):
                        continue
                    is_flow = bool(job.get("uses_flow"))
                    if is_flow:
                        if flow_active >= max_flow:
                            continue
                        flow_active += 1
                    else:
                        if gemini_active >= max_gemini:
                            continue
                        gemini_active += 1
                    fut = pool.submit(_run_single_job, job)
                    in_flight[fut] = (jid, is_flow)
                    dispatched.append(jid)
                    progressed = True

                if dispatched:
                    pending_ids = [jid for jid in pending_ids if jid not in dispatched]

                if not in_flight:
                    if not progressed:
                        break
                    _flush_summary()
                    continue

                done_set, _ = concurrent.futures.wait(
                    list(in_flight.keys()),
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for fut in done_set:
                    jid, is_flow = in_flight.pop(fut)
                    if is_flow:
                        flow_active = max(0, flow_active - 1)
                    else:
                        gemini_active = max(0, gemini_active - 1)
                    try:
                        res = fut.result()
                    except Exception as exc:
                        res = {
                            "id": jid,
                            "kind": jobs_by_id[jid]["kind"],
                            "status": "failed",
                            "exit_code": 1,
                            "path": "",
                            "error_code": "runner_exception",
                            "error": str(exc),
                        }
                    with lock:
                        results_map[jid] = res
                        if res.get("status") in ("completed", "skipped") and res.get("path"):
                            completed_paths[jid] = str(res["path"])
                _flush_summary()
    finally:
        if flow_session is not None:
            flow_session.close()

    return _flush_summary()


# ---------------------------------------------------------------------------
# Public CLI contract functions (strict signatures per #141)
# ---------------------------------------------------------------------------
def run_studio_manifest(
    manifest_path: str,
    *,
    cwd: str = "",
    output_dir: str = "",
    account: str = "",
    resume: bool | None = None,
    dry_run: bool = False,
    show_browser: bool = False,
    min_px: int | None = None,
    degraded_retry: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run a declarative omni-media studio manifest (canvas / deep_research / delegate / image / video)."""
    mpath = Path(manifest_path).expanduser().resolve()
    raw, err = _read_json_file(mpath)
    if err:
        return 2, {"ok": False, "exit_code": 2, "error_code": "invalid_manifest", "error": err}

    cfg = _load_runtime_config()
    rc, plan, err_payload = _validate_and_prepare_plan(
        raw,
        manifest_path=mpath,
        cfg=cfg,
        cwd_override=cwd,
        output_dir_override=output_dir,
        account_override=account,
        resume_override=resume,
        show_browser=show_browser,
        min_px_override=min_px,
        degraded_retry_override=degraded_retry,
        default_out_subdir="outputs/wincontrol_studio",
    )
    if rc != 0 or plan is None:
        return rc, err_payload

    if dry_run:
        return 0, {
            "ok": True,
            "dry_run": True,
            "exit_code": 0,
            "manifest_path": plan["manifest_path"],
            "cwd": plan["cwd"],
            "output_dir": plan["output_dir"],
            "summary_path": plan["summary_path"],
            "resume": plan["resume"],
            "min_px": plan["min_px"],
            "degraded_retry": plan["degraded_retry"],
            "flow_batch_reuse_tab": plan["flow_batch_reuse_tab"],
            "max_concurrent_per_account": plan["max_concurrent_per_account"],
            "total": len(plan["jobs"]),
            "execution_order": plan["execution_order"],
            "jobs": [
                {
                    "id": j["id"],
                    "kind": j["kind"],
                    "depends_on": j["depends_on"],
                    "uses_flow": j["uses_flow"],
                    "aspect": j["aspect"],
                    "resolution": j["resolution"],
                    "attach": j["attach"],
                    "output_dir": j["output_dir"],
                    "filename": j["filename"],
                }
                for j in plan["jobs"]
            ],
        }

    return _execute_plan(plan, cfg=cfg)


def run_image_batch_file(
    batch_path: str,
    *,
    cwd: str = "",
    output_dir: str = "",
    account: str = "",
    engine: str = "",
    aspect: str = "",
    resolution: str = "",
    style: str = "",
    no_text: bool = False,
    resume: bool | None = None,
    dry_run: bool = False,
    show_browser: bool = False,
    min_px: int | None = None,
    degraded_retry: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run a lightweight batch image JSON file (list or {'jobs': [...]}) via the studio runner."""
    bpath = Path(batch_path).expanduser().resolve()
    raw, err = _read_json_file(bpath)
    if err:
        return 2, {"ok": False, "exit_code": 2, "error_code": "invalid_manifest", "error": err}

    manifest, norm_err = _normalize_batch_to_manifest(
        raw,
        engine=engine,
        aspect=aspect,
        resolution=resolution,
        style=style,
        no_text=no_text,
    )
    if norm_err or manifest is None:
        return 2, {"ok": False, "exit_code": 2, "error_code": "invalid_manifest", "error": norm_err}

    cfg = _load_runtime_config()
    rc, plan, err_payload = _validate_and_prepare_plan(
        manifest,
        manifest_path=bpath,
        cfg=cfg,
        cwd_override=cwd,
        output_dir_override=output_dir,
        account_override=account,
        resume_override=resume,
        show_browser=show_browser,
        min_px_override=min_px,
        degraded_retry_override=degraded_retry,
        default_out_subdir="outputs/wincontrol_images",
    )
    if rc != 0 or plan is None:
        return rc, err_payload

    if dry_run:
        return 0, {
            "ok": True,
            "dry_run": True,
            "exit_code": 0,
            "manifest_path": plan["manifest_path"],
            "cwd": plan["cwd"],
            "output_dir": plan["output_dir"],
            "summary_path": plan["summary_path"],
            "resume": plan["resume"],
            "min_px": plan["min_px"],
            "degraded_retry": plan["degraded_retry"],
            "flow_batch_reuse_tab": plan["flow_batch_reuse_tab"],
            "max_concurrent_per_account": plan["max_concurrent_per_account"],
            "total": len(plan["jobs"]),
            "execution_order": plan["execution_order"],
            "jobs": [
                {
                    "id": j["id"],
                    "kind": j["kind"],
                    "depends_on": j["depends_on"],
                    "uses_flow": j["uses_flow"],
                    "aspect": j["aspect"],
                    "resolution": j["resolution"],
                    "attach": j["attach"],
                    "output_dir": j["output_dir"],
                    "filename": j["filename"],
                }
                for j in plan["jobs"]
            ],
        }

    return _execute_plan(plan, cfg=cfg)
