"""WinControl_MCP v0.4.2 — Storyboard Manifest Store, 7-Day Pending Media Receipts,
and Read-Only Craft Flow Local Plugin Detection.

Zero extra third-party dependencies. All disk writes are atomic (.tmp + os.replace)
and corrupted JSON files are backed up as `.corrupted` rather than silently overwritten.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANIFEST_FILENAME = "storyboard_manifest.json"
RECEIPTS_FILENAME = "media_receipts.json"
RECEIPT_TTL_SEC = 7 * 24 * 3600


import fs_atomic


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: Any, *, retries: int = 3) -> None:
    fs_atomic.atomic_write_json(path, data, indent=2, retries=retries)


def _load_json_safe(path: Path) -> tuple[dict[str, Any] | None, str]:
    """Read JSON with UTF-8 BOM tolerance; backup corrupted JSON to `.corrupted` without silently wiping."""
    if not path.is_file():
        return None, ""
    try:
        raw = path.read_text(encoding="utf-8-sig")
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj, ""
        raise ValueError("root is not a JSON object")
    except Exception as exc:
        backup = path.with_name(f"{path.name}.{int(time.time())}.corrupted")
        try:
            shutil.copy2(path, backup)
        except Exception as bk_exc:
            sys.stderr.write(f"[media_store] WARN: failed to back up corrupted {path.name}: {bk_exc}\n")
        return None, f"corrupted_json_backed_up:{backup.name}:{exc}"


def update_storyboard_manifest(
    output_dir: Path,
    *,
    cwd: Path | None,
    task_id: str,
    images: list[dict[str, Any]] | None = None,
    videos: list[dict[str, Any]] | None = None,
    items: list[dict[str, Any]] | None = None,
    media_type: str = "image",
    engine: str = "",
    estimated_credits: int | None = None,
    duration_sec: float | None = None,
    prompt_summary: str = "",
    aspect: str = "",
    conversation_url: str = "",
) -> tuple[Path, str]:
    """Atomically append/update `<output_dir>/storyboard_manifest.json` with newly persisted media items.

    Backward compatible with callers passing `images=[...]`. Also accepts `videos=[...]` or unified
    `items=[...]` along with optional `media_type` (`"image"` | `"video"`), `engine` (`"flow"` | `"gemini_web"`),
    `estimated_credits`, and `duration_sec`.
    Preserves any user-customized fields (such as `label`, `durationSec`, `motion`) on existing shots.
    Returns `(manifest_path, warning_str)`.
    """
    out_dir = output_dir.resolve(strict=False)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / MANIFEST_FILENAME

    existing, warn = _load_json_safe(manifest_path)
    if existing is None:
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "managed_by": "wincontrol-mcp",
            "updated_at": _iso_now(),
            "cwd": str(cwd.resolve()) if cwd else str(out_dir),
            "output_dir": str(out_dir),
            "shots": [],
        }
    else:
        manifest = dict(existing)
        manifest.setdefault("schema_version", 1)
        manifest.setdefault("managed_by", "wincontrol-mcp")
        manifest["output_dir"] = str(out_dir)
        if cwd:
            manifest["cwd"] = str(cwd.resolve())
        if not isinstance(manifest.get("shots"), list):
            manifest["shots"] = []

    shots: list[dict[str, Any]] = [s for s in manifest["shots"] if isinstance(s, dict)]
    by_path: dict[str, int] = {}
    for idx, s in enumerate(shots):
        p_norm = str(s.get("path") or "").strip().lower()
        if p_norm:
            by_path[p_norm] = idx

    clean_prompt = " ".join((prompt_summary or "").split())[:220]
    now_iso = _iso_now()
    eff_media_type = (media_type or ("video" if (videos and not images) else "image")).strip().lower()
    if eff_media_type not in ("image", "video"):
        eff_media_type = "image"
    eff_engine = str(engine or "").strip().lower()

    source_items: list[dict[str, Any]] = []
    if items is not None:
        source_items.extend(items)
    else:
        if images:
            source_items.extend(images)
        if videos:
            source_items.extend(videos)

    default_mime = "video/mp4" if eff_media_type == "video" else "image/png"

    for item in source_items:
        if not isinstance(item, dict):
            continue
        p_str = str(item.get("path") or "").strip()
        if not p_str:
            continue
        p_key = p_str.lower()
        stem_label = Path(p_str).stem
        item_mtype = str(item.get("media_type") or eff_media_type or "image").strip().lower()
        item_engine = str(item.get("engine") or eff_engine or "").strip().lower()
        item_credits = item.get("estimated_credits") if item.get("estimated_credits") is not None else estimated_credits
        item_dur = item.get("duration_sec") if item.get("duration_sec") is not None else duration_sec
        default_dur = float(item_dur) if item_dur is not None else (8.0 if item_mtype == "video" else 4.0)

        if p_key in by_path:
            # Update technical metadata while preserving user-edited creative fields
            cur = shots[by_path[p_key]]
            cur["task_id"] = task_id or cur.get("task_id", "")
            cur["rel_path"] = str(item.get("rel_path") or cur.get("rel_path") or "")
            cur["file_uri"] = str(item.get("file_uri") or cur.get("file_uri") or "")
            cur["width"] = int(item.get("width", cur.get("width", 0)) or 0)
            cur["height"] = int(item.get("height", cur.get("height", 0)) or 0)
            cur["bytes"] = int(item.get("bytes", cur.get("bytes", 0)) or 0)
            cur["mime"] = str(item.get("mime") or cur.get("mime") or default_mime)
            cur["source"] = str(item.get("source") or cur.get("source") or "")
            cur["media_type"] = item_mtype
            if item_engine:
                cur["engine"] = item_engine
            if item_credits is not None:
                cur["estimated_credits"] = int(item_credits)
            if item_dur is not None:
                cur["duration_sec"] = float(item_dur)
            if "aspect_match" in item:
                cur["aspect_match"] = bool(item["aspect_match"])
            if aspect and not cur.get("aspect"):
                cur["aspect"] = aspect
            if conversation_url:
                cur["conversation_url"] = conversation_url
            if clean_prompt and not cur.get("prompt_summary"):
                cur["prompt_summary"] = clean_prompt
            cur["updated_at"] = now_iso
        else:
            entry: dict[str, Any] = {
                "shot_index": len(shots) + 1,
                "task_id": task_id,
                "label": stem_label,
                "media_type": item_mtype,
                "path": p_str,
                "rel_path": str(item.get("rel_path") or ""),
                "file_uri": str(item.get("file_uri") or Path(p_str).resolve(strict=False).as_uri()),
                "width": int(item.get("width", 0) or 0),
                "height": int(item.get("height", 0) or 0),
                "aspect": aspect or "",
                "bytes": int(item.get("bytes", 0) or 0),
                "mime": str(item.get("mime") or default_mime),
                "source": str(item.get("source") or ""),
                "durationSec": default_dur,
                "motion": "none" if item_mtype == "video" else "zoom-in",
                "prompt_summary": clean_prompt,
                "conversation_url": conversation_url,
                "created_at": now_iso,
            }
            if item_engine:
                entry["engine"] = item_engine
            if item_credits is not None:
                entry["estimated_credits"] = int(item_credits)
            if item_dur is not None:
                entry["duration_sec"] = float(item_dur)
            if "aspect_match" in item:
                entry["aspect_match"] = bool(item["aspect_match"])
            by_path[p_key] = len(shots)
            shots.append(entry)

    # Re-index sequentially
    for i, s in enumerate(shots, start=1):
        s["shot_index"] = i

    manifest["shots"] = shots
    manifest["updated_at"] = now_iso
    _atomic_write_json(manifest_path, manifest)
    return manifest_path, warn


class MediaReceiptStore:
    """7-day pending media receipt store (`.runtime/media_receipts.json`).

    Stores only metadata & SHA-256 prompt fingerprints (never cookies, tokens, or full prompts)
    so interrupted/timed-out image generations can be zero-quota harvested instead of re-billed.
    """

    def __init__(self, runtime_dir: Path, *, ttl_sec: float = RECEIPT_TTL_SEC) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.path = self.runtime_dir / RECEIPTS_FILENAME
        self.ttl_sec = max(60.0, float(ttl_sec))

    def _load(self) -> dict[str, dict[str, Any]]:
        data, _ = _load_json_safe(self.path)
        if not data or not isinstance(data.get("receipts"), dict):
            return {}
        now = time.time()
        kept: dict[str, dict[str, Any]] = {}
        for tid, rec in data["receipts"].items():
            if not isinstance(rec, dict):
                continue
            created = float(rec.get("created_at", 0) or 0)
            if created > 0 and (now - created) > self.ttl_sec:
                continue
            kept[str(tid)] = rec
        return kept

    def _save(self, receipts: dict[str, dict[str, Any]]) -> None:
        now = time.time()
        pruned = {
            tid: rec
            for tid, rec in receipts.items()
            if isinstance(rec, dict) and (now - float(rec.get("created_at", now) or now)) <= self.ttl_sec
        }
        _atomic_write_json(self.path, {"schema_version": 1, "updated_at": _iso_now(), "receipts": pruned})

    def record_pending(
        self,
        *,
        task_id: str,
        account_id: str,
        conversation_url: str,
        cwd: str,
        output_dir: str,
        filename: str = "",
        aspect: str = "",
        prompt: str = "",
        media_kind: str = "image",
        baseline_media_urls: list[str] | None = None,
        baseline_captured: bool | None = None,
        submit_state: str = "",
        engine_used: str = "",
    ) -> dict[str, Any]:
        if not task_id or not conversation_url:
            return {}
        receipts = self._load()
        p_norm = " ".join((prompt or "").split())
        p_hash = hashlib.sha256(p_norm.encode("utf-8", errors="replace")).hexdigest()[:12] if p_norm else ""
        rec = receipts.get(task_id) or {}
        now = time.time()
        rec.update({
            "task_id": task_id,
            "account_id": str(account_id or ""),
            "conversation_url": str(conversation_url),
            "cwd": str(cwd or ""),
            "output_dir": str(output_dir or ""),
            "filename": str(filename or ""),
            "aspect": str(aspect or ""),
            "media_kind": str(media_kind or rec.get("media_kind") or "image"),
            "prompt_sha256": p_hash,
            "prompt_preview": p_norm[:80],
            "status": rec.get("status") if rec.get("status") == "harvested" else "pending",
            "created_at": float(rec.get("created_at", now) or now),
            "updated_at": now,
        })
        if baseline_media_urls is not None:
            rec["baseline_media_urls"] = [str(u) for u in list(baseline_media_urls)[:200] if u]
        if baseline_captured is not None:
            rec["baseline_captured"] = bool(baseline_captured)
        if submit_state:
            rec["submit_state"] = str(submit_state)
        if engine_used:
            rec["engine_used"] = str(engine_used)
        receipts[task_id] = rec
        self._save(receipts)
        return rec

    def get_receipt(self, task_id: str) -> dict[str, Any] | None:
        if not task_id:
            return None
        rec = self._load().get(task_id)
        return dict(rec) if isinstance(rec, dict) else None

    def mark_harvested(
        self,
        task_id: str,
        *,
        images: list[dict[str, Any]] | None = None,
        videos: list[dict[str, Any]] | None = None,
        claimed_asset_keys: list[str] | None = None,
        conversation_url: str = "",
        media_kind: str = "",
    ) -> bool:
        if not task_id:
            return False
        receipts = self._load()
        rec = receipts.get(task_id)
        now = time.time()
        clean_keys: list[str] = []
        for k in (claimed_asset_keys or []):
            ks = str(k or "").strip()
            if ks and ks not in clean_keys:
                clean_keys.append(ks)
        if not rec:
            if not clean_keys:
                return False
            rec = {
                "task_id": task_id,
                "conversation_url": str(conversation_url or ""),
                "media_kind": str(media_kind or ("video" if videos else "image")),
                "created_at": now,
            }
        rec["status"] = "harvested"
        rec["harvested_count"] = len(images or videos or [])
        if conversation_url and not rec.get("conversation_url"):
            rec["conversation_url"] = str(conversation_url)
        if media_kind:
            rec["media_kind"] = str(media_kind)
        if clean_keys:
            existing_keys = [str(k) for k in (rec.get("claimed_asset_keys") or []) if k]
            merged = list(existing_keys)
            for k in clean_keys:
                if k not in merged:
                    merged.append(k)
            rec["claimed_asset_keys"] = merged[:200]
        rec["updated_at"] = now
        receipts[task_id] = rec
        self._save(receipts)
        return True

    def get_claimed_asset_keys(self, *, conversation_url: str = "", exclude_task_id: str = "") -> set[str]:
        """Return canonical asset keys already claimed by other tasks (optionally scoped to the same Flow project URL)."""
        target_conv = conversation_url.split("?")[0].rstrip("/").lower() if conversation_url else ""
        claimed: set[str] = set()
        for tid, rec in self._load().items():
            if exclude_task_id and tid == exclude_task_id:
                continue
            if target_conv:
                rec_conv = str(rec.get("conversation_url") or "").split("?")[0].rstrip("/").lower()
                if rec_conv != target_conv:
                    continue
            for k in (rec.get("claimed_asset_keys") or []):
                ks = str(k or "").strip()
                if ks:
                    claimed.add(ks)
        return claimed

    def list_pending(self, *, cwd: str = "", max_age_days: float = 7.0) -> list[dict[str, Any]]:
        receipts = self._load()
        now = time.time()
        cutoff = now - max(0.01, float(max_age_days)) * 86400.0
        cwd_norm = ""
        if cwd:
            try:
                cwd_norm = str(Path(cwd).resolve()).lower()
            except Exception:
                cwd_norm = cwd.strip().lower()
        out: list[dict[str, Any]] = []
        for rec in receipts.values():
            if rec.get("status") != "pending":
                continue
            if str(rec.get("submit_state") or "") in ("NotSent", "RefusedNotBilled"):
                continue
            created = float(rec.get("created_at", 0) or 0)
            if created < cutoff:
                continue
            if cwd_norm:
                try:
                    rc = str(Path(str(rec.get("cwd") or "")).resolve()).lower()
                except Exception:
                    rc = str(rec.get("cwd") or "").strip().lower()
                if rc != cwd_norm:
                    continue
            copy = dict(rec)
            copy["harvest_cmd"] = f"wincontrol harvest {rec['task_id']} --format json"
            out.append(copy)
        out.sort(key=lambda x: float(x.get("created_at", 0) or 0), reverse=True)
        return out

    def clear_receipt(self, target: str) -> int:
        receipts = self._load()
        if not target:
            return 0
        if target.strip().lower() == "all":
            n = len(receipts)
            self._save({})
            return n
        if target in receipts:
            receipts.pop(target, None)
            self._save(receipts)
            return 1
        return 0


def detect_craft_flow_plugin(*, plugins_root: Path | None = None) -> dict[str, Any]:
    """Strictly read-only probe for local Craft Flow plugin installation.

    NEVER installs plugins, NEVER modifies Craft Flow files, and NEVER executes unsigned helpers.
    """
    root = plugins_root if plugins_root is not None else (Path.home() / ".gemini" / "config" / "plugins")
    plugin_dir = root / "craft-flow"
    manifest_file = plugin_dir / "plugin.json"
    if not manifest_file.is_file():
        return {
            "installed": False,
            "version": "",
            "plugin_dir": str(plugin_dir),
            "local_tools_ready": False,
            "note": "未检测到 Craft Flow 本地插件（可选；安装后可与 WinControl 纯本地画布/SVG/时间线协同）。",
        }
    version = ""
    name = "craft-flow"
    try:
        meta = json.loads(manifest_file.read_text(encoding="utf-8-sig"))
        if isinstance(meta, dict):
            version = str(meta.get("version") or "").strip()
            name = str(meta.get("name") or "craft-flow").strip()
    except Exception:
        pass
    mcp_cfg = plugin_dir / "mcp_config.json"
    return {
        "installed": True,
        "name": name,
        "version": version,
        "plugin_dir": str(plugin_dir),
        "local_tools_ready": mcp_cfg.is_file(),
        "note": "已检测到 Craft Flow 插件，推荐仅通过纯本地零费工具（open_studio / add_layer(autoCutout=false) / edit_svg / build_scene_timeline / export_project）衔接 storyboard_manifest.json。",
    }
