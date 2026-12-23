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
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANIFEST_FILENAME = "storyboard_manifest.json"
RECEIPTS_FILENAME = "media_receipts.json"
RECEIPT_TTL_SEC = 7 * 24 * 3600


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: Any, *, retries: int = 3) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    raw = json.dumps(data, ensure_ascii=False, indent=2)
    last_exc: Exception | None = None
    try:
        tmp.write_text(raw, encoding="utf-8")
        for attempt in range(max(1, retries)):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(0.05 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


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
        except Exception:
            pass
        return None, f"corrupted_json_backed_up:{backup.name}:{exc}"


def update_storyboard_manifest(
    output_dir: Path,
    *,
    cwd: Path | None,
    task_id: str,
    images: list[dict[str, Any]],
    prompt_summary: str = "",
    aspect: str = "",
    conversation_url: str = "",
) -> tuple[Path, str]:
    """Atomically append/update `<output_dir>/storyboard_manifest.json` with newly persisted images.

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

    for img in images or []:
        if not isinstance(img, dict):
            continue
        p_str = str(img.get("path") or "").strip()
        if not p_str:
            continue
        p_key = p_str.lower()
        stem_label = Path(p_str).stem
        if p_key in by_path:
            # Update technical metadata while preserving user-edited creative fields
            cur = shots[by_path[p_key]]
            cur["task_id"] = task_id or cur.get("task_id", "")
            cur["rel_path"] = str(img.get("rel_path") or cur.get("rel_path") or "")
            cur["file_uri"] = str(img.get("file_uri") or cur.get("file_uri") or "")
            cur["width"] = int(img.get("width", cur.get("width", 0)) or 0)
            cur["height"] = int(img.get("height", cur.get("height", 0)) or 0)
            cur["bytes"] = int(img.get("bytes", cur.get("bytes", 0)) or 0)
            cur["mime"] = str(img.get("mime") or cur.get("mime") or "image/png")
            cur["source"] = str(img.get("source") or cur.get("source") or "")
            if "aspect_match" in img:
                cur["aspect_match"] = bool(img["aspect_match"])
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
                "path": p_str,
                "rel_path": str(img.get("rel_path") or ""),
                "file_uri": str(img.get("file_uri") or Path(p_str).resolve(strict=False).as_uri()),
                "width": int(img.get("width", 0) or 0),
                "height": int(img.get("height", 0) or 0),
                "aspect": aspect or "",
                "bytes": int(img.get("bytes", 0) or 0),
                "mime": str(img.get("mime") or "image/png"),
                "source": str(img.get("source") or ""),
                "durationSec": 4.0,
                "motion": "zoom-in",
                "prompt_summary": clean_prompt,
                "conversation_url": conversation_url,
                "created_at": now_iso,
            }
            if "aspect_match" in img:
                entry["aspect_match"] = bool(img["aspect_match"])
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
            "prompt_sha256": p_hash,
            "prompt_preview": p_norm[:80],
            "status": rec.get("status") if rec.get("status") == "harvested" else "pending",
            "created_at": float(rec.get("created_at", now) or now),
            "updated_at": now,
        })
        receipts[task_id] = rec
        self._save(receipts)
        return rec

    def mark_harvested(self, task_id: str, *, images: list[dict[str, Any]] | None = None) -> bool:
        if not task_id:
            return False
        receipts = self._load()
        rec = receipts.get(task_id)
        if not rec:
            return False
        rec["status"] = "harvested"
        rec["harvested_count"] = len(images or [])
        rec["updated_at"] = time.time()
        receipts[task_id] = rec
        self._save(receipts)
        return True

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
