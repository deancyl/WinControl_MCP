"""WinControl_MCP v0.2.15: Atomic pre-mutation file checkpoints, diff/restore, and EOL/BOM preservation.

Design invariants:
- Strictly Python stdlib (`json`, `hashlib`, `difflib`, `threading`, `os`, `time`, `uuid`).
- Zero reverse imports from `server.py`; workspace boundary checks are injected via `safe_path_fn`.
- Preserves original file UTF-8 BOM and untouched line endings (local EOL adaptation only).
- `index.json` updates are protected by RLock + atomic `tmp -> os.replace`; corrupt index self-heals.
- Restores re-verify `safe_path_fn` (so shrinking `allowed_roots` blocks stale IDs) and enforce
  SHA-256 concurrent-modification guards unless `force=True`.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

UTF8_BOM = b"\xef\xbb\xbf"
MAX_CHECKPOINT_FILE_BYTES = 4 * 1024 * 1024  # 4 MiB per file
MAX_CHECKPOINT_ENTRIES = 80
MAX_CHECKPOINT_TOTAL_BYTES = 50 * 1024 * 1024  # 50 MiB total store budget


def detect_bom_and_eol(raw_bytes: bytes) -> tuple[str, bool, str]:
    """Decode UTF-8 bytes while preserving BOM presence and detecting dominant line ending."""
    has_bom = raw_bytes.startswith(UTF8_BOM)
    payload = raw_bytes[3:] if has_bom else raw_bytes
    text = payload.decode("utf-8")
    crlf_cnt = text.count("\r\n")
    lf_only_cnt = text.count("\n") - crlf_cnt
    dominant_eol = "\r\n" if crlf_cnt > lf_only_cnt else "\n"
    return text, has_bom, dominant_eol


def encode_preserving_bom(text: str, has_bom: bool) -> bytes:
    body = text.encode("utf-8")
    return (UTF8_BOM + body) if has_bom else body


def adapt_patch_eol(text: str, target: str, replacement: str, dominant_eol: str) -> tuple[str, str]:
    """Adapt target/replacement EOL only when exact match fails due to CRLF/LF mismatch.

    Never rewrites line endings in untouched regions of mixed-EOL files.
    """
    if not target or target in text:
        return target, replacement

    if dominant_eol == "\r\n" and "\r\n" not in target and "\n" in target:
        crlf_target = target.replace("\n", "\r\n")
        if crlf_target in text:
            # Convert lone \n in replacement to \r\n without doubling existing \r\n
            crlf_rep = replacement.replace("\r\n", "\n").replace("\n", "\r\n")
            return crlf_target, crlf_rep
    elif dominant_eol == "\n" and "\r\n" in target:
        lf_target = target.replace("\r\n", "\n")
        if lf_target in text:
            lf_rep = replacement.replace("\r\n", "\n")
            return lf_target, lf_rep

    return target, replacement


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(fp: Path, data: bytes, *, retries: int = 3) -> None:
    """Write bytes atomically via sibling temp file + os.replace with WinError 32 retry."""
    fp.parent.mkdir(parents=True, exist_ok=True)
    tmp = fp.parent / f".{fp.name}.tmp.{uuid.uuid4().hex[:8]}"
    last_exc: Exception | None = None
    try:
        tmp.write_bytes(data)
        for attempt in range(max(1, retries)):
            try:
                os.replace(tmp, fp)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(0.2)
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


class CheckpointStore:
    """Thread-safe local checkpoint manager stored under BASE_DIR/.checkpoints."""

    def __init__(
        self,
        store_dir: Path,
        *,
        max_entries: int = MAX_CHECKPOINT_ENTRIES,
        max_total_bytes: int = MAX_CHECKPOINT_TOTAL_BYTES,
        max_file_bytes: int = MAX_CHECKPOINT_FILE_BYTES,
    ) -> None:
        self.store_dir = store_dir
        self.blobs_dir = store_dir / "blobs"
        self.index_path = store_dir / "index.json"
        self.max_entries = max(10, int(max_entries))
        self.max_total_bytes = max(1024 * 1024, int(max_total_bytes))
        self.max_file_bytes = max(64 * 1024, int(max_file_bytes))
        self._lock = threading.RLock()
        self._index_cache_sig: tuple[int, int] = (-1, -1)
        self._index_cache: list[dict[str, Any]] = []

    def _ensure_dirs(self) -> None:
        self.blobs_dir.mkdir(parents=True, exist_ok=True)

    def _load_index_locked(self) -> list[dict[str, Any]]:
        if not self.index_path.is_file():
            self._index_cache_sig = (-1, -1)
            self._index_cache = []
            return []
        try:
            st = self.index_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return []
        if sig == self._index_cache_sig:
            return [dict(item) for item in self._index_cache]
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                cleaned = [item for item in data if isinstance(item, dict) and item.get("id")]
                self._index_cache = cleaned
                self._index_cache_sig = sig
                return [dict(item) for item in cleaned]
        except Exception:
            # Self-heal corrupt index without blocking edits
            try:
                corrupt = self.index_path.with_name(f"index.corrupt.{int(time.time())}.json")
                os.replace(self.index_path, corrupt)
            except OSError:
                pass
        self._index_cache_sig = (-1, -1)
        self._index_cache = []
        return []

    def _save_index_locked(self, entries: list[dict[str, Any]]) -> None:
        self._ensure_dirs()
        payload = (json.dumps(entries, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        _atomic_write_bytes(self.index_path, payload, retries=3)
        self._index_cache = [dict(item) for item in entries]
        try:
            st = self.index_path.stat()
            self._index_cache_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._index_cache_sig = (-1, -1)

    def count_checkpoints(self) -> int:
        with self._lock:
            self._load_index_locked()
            return len(self._index_cache)

    def _prune_locked(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # entries are ordered oldest -> newest
        kept = list(entries)
        removed: list[dict[str, Any]] = []
        while len(kept) > self.max_entries:
            removed.append(kept.pop(0))

        total_bytes = sum(int(e.get("before_size", 0) or 0) for e in kept)
        while total_bytes > self.max_total_bytes and len(kept) > 1:
            victim = kept.pop(0)
            total_bytes -= int(victim.get("before_size", 0) or 0)
            removed.append(victim)

        for item in removed:
            bname = str(item.get("blob_name", "") or "")
            if bname:
                try:
                    (self.blobs_dir / bname).unlink(missing_ok=True)
                except OSError:
                    pass
        return kept

    def create_checkpoint(
        self,
        fp: Path,
        *,
        display_path: str,
        action: str,
        client: str = "",
        batch_id: str = "",
    ) -> tuple[str, str]:
        """Capture pre-mutation file state. Returns (checkpoint_id, note)."""
        with self._lock:
            self._ensure_dirs()
            existed = fp.is_file()
            before_bytes = b""
            before_sha = ""
            before_size = 0
            blob_name = ""

            if existed:
                st_size = fp.stat().st_size
                if st_size > self.max_file_bytes:
                    return "", f"skipped: file size ({st_size}B) exceeds checkpoint limit"
                before_bytes = fp.read_bytes()
                before_size = len(before_bytes)
                before_sha = _sha256_bytes(before_bytes)

            cp_id = f"cp_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            if existed:
                blob_name = f"{cp_id}.bin"
                _atomic_write_bytes(self.blobs_dir / blob_name, before_bytes, retries=3)

            entry = {
                "id": cp_id,
                "batch_id": (batch_id or "").strip(),
                "created_at": time.time(),
                "path": str(fp.resolve()),
                "display_path": display_path,
                "action": action,
                "client": (client or "")[:80],
                "existed": existed,
                "before_sha256": before_sha,
                "before_size": before_size,
                "after_sha256": "",
                "after_size": 0,
                "blob_name": blob_name,
            }
            entries = self._load_index_locked()
            entries.append(entry)
            entries = self._prune_locked(entries)
            self._save_index_locked(entries)
            return cp_id, ""

    def finalize_checkpoint(self, cp_id: str, fp: Path) -> None:
        """Record post-mutation SHA-256 so restore can detect concurrent human edits."""
        if not cp_id:
            return
        with self._lock:
            entries = self._load_index_locked()
            target = next((e for e in entries if e.get("id") == cp_id), None)
            if not target:
                return
            if fp.is_file():
                data = fp.read_bytes()
                target["after_sha256"] = _sha256_bytes(data)
                target["after_size"] = len(data)
            self._save_index_locked(entries)

    def list_checkpoints(self, *, path_filter: str = "", limit: int = 25) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 80))
        flt = (path_filter or "").strip().lower().replace("\\", "/")
        with self._lock:
            entries = self._load_index_locked()
        out: list[dict[str, Any]] = []
        for e in reversed(entries):
            dp = str(e.get("display_path", "") or "")
            ap = str(e.get("path", "") or "")
            if flt and flt not in dp.lower().replace("\\", "/") and flt not in ap.lower().replace("\\", "/"):
                continue
            out.append(
                {
                    "id": e.get("id", ""),
                    "batch_id": str(e.get("batch_id", "") or ""),
                    "created_at": float(e.get("created_at", 0.0) or 0.0),
                    "display_path": dp or ap,
                    "path": ap,
                    "action": e.get("action", ""),
                    "client": e.get("client", ""),
                    "existed": bool(e.get("existed", True)),
                    "before_size": int(e.get("before_size", 0) or 0),
                    "after_size": int(e.get("after_size", 0) or 0),
                }
            )
            if len(out) >= lim:
                break
        return out

    def restore_batch(
        self,
        batch_id: str,
        safe_path_fn: Callable[[str], Path],
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Atomically restore all checkpoints belonging to `batch_id` in reverse order."""
        bid = (batch_id or "").strip()
        if not bid:
            return {"ok": False, "error": "batch_id is required"}
        with self._lock:
            entries = self._load_index_locked()
            matched = [e for e in entries if str(e.get("batch_id", "") or "") == bid]
        if not matched:
            return {"ok": False, "error": f"Batch checkpoint not found: {bid}"}

        restored: list[str] = []
        errors: list[str] = []
        for entry in reversed(matched):
            cid = str(entry.get("id", ""))
            res = self.restore_checkpoint(cid, safe_path_fn, force=force)
            dp = str(entry.get("display_path") or entry.get("path") or cid)
            if res.get("ok"):
                restored.append(dp)
            else:
                errors.append(f"{dp}: {res.get('error', 'restore failed')}")
        if errors:
            return {
                "ok": False,
                "batch_id": bid,
                "restored": restored,
                "errors": errors,
                "error": f"Batch restore partially failed ({len(restored)}/{len(matched)}): {'; '.join(errors)}",
            }
        return {
            "ok": True,
            "batch_id": bid,
            "restored": restored,
            "message": f"Restored batch {bid} ({len(restored)} file(s): {', '.join(restored)}).",
        }

    def _find_entry_locked(self, cp_id: str) -> dict[str, Any] | None:
        cid = (cp_id or "").strip()
        if not cid:
            return None
        entries = self._load_index_locked()
        return next((e for e in entries if e.get("id") == cid), None)

    def diff_checkpoint(
        self,
        cp_id: str,
        safe_path_fn: Callable[[str], Path],
        *,
        max_chars: int = 6000,
    ) -> dict[str, Any]:
        with self._lock:
            entry = self._find_entry_locked(cp_id)
            if not entry:
                return {"ok": False, "error": f"Checkpoint not found: {cp_id}"}
            bname = str(entry.get("blob_name", "") or "")
            existed = bool(entry.get("existed", True))
            before_bytes = b""
            if existed:
                blob_fp = self.blobs_dir / bname
                if not blob_fp.is_file():
                    return {"ok": False, "error": f"Checkpoint blob missing: {cp_id}"}
                before_bytes = blob_fp.read_bytes()

        fp = safe_path_fn(str(entry["path"]))
        cur_bytes = fp.read_bytes() if fp.is_file() else b""

        before_txt = before_bytes.decode("utf-8", errors="replace")
        cur_txt = cur_bytes.decode("utf-8", errors="replace")
        dp = str(entry.get("display_path") or fp.name)

        diff_lines = list(
            difflib.unified_diff(
                before_txt.splitlines(keepends=True),
                cur_txt.splitlines(keepends=True),
                fromfile=f"{dp} (before {cp_id})" if existed else "/dev/null (did not exist)",
                tofile=f"{dp} (current)" if fp.is_file() else "/dev/null (deleted)",
                n=3,
            )
        )
        diff_str = "".join(diff_lines)
        if not diff_str:
            diff_str = "(No difference between checkpoint and current file on disk.)"
        elif len(diff_str) > max_chars:
            diff_str = diff_str[: max_chars - 30] + "\n... [diff truncated] ..."

        return {
            "ok": True,
            "id": cp_id,
            "display_path": dp,
            "existed": existed,
            "diff": diff_str,
        }

    def restore_checkpoint(
        self,
        cp_id: str,
        safe_path_fn: Callable[[str], Path],
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Restore file to its pre-mutation state with workspace & SHA-256 concurrency guards."""
        with self._lock:
            entry = self._find_entry_locked(cp_id)
            if not entry:
                return {"ok": False, "error": f"Checkpoint not found: {cp_id}"}
            existed = bool(entry.get("existed", True))
            bname = str(entry.get("blob_name", "") or "")
            after_sha = str(entry.get("after_sha256", "") or "")
            dp = str(entry.get("display_path") or entry.get("path") or "")

            before_bytes = b""
            if existed:
                blob_fp = self.blobs_dir / bname
                if not blob_fp.is_file():
                    return {"ok": False, "error": f"Checkpoint blob missing: {cp_id}"}
                before_bytes = blob_fp.read_bytes()

            # Re-verify current workspace & sensitive-path policy (prevents stale-ID escape)
            fp = safe_path_fn(str(entry["path"]))

            # Concurrent-modification guard
            if not force and after_sha:
                if fp.is_file():
                    cur_sha = _sha256_bytes(fp.read_bytes())
                    if cur_sha != after_sha:
                        return {
                            "ok": False,
                            "conflict": True,
                            "error": (
                                f"Concurrent modification detected on {dp}: file on disk has changed "
                                f"since checkpoint {cp_id} was finalized. Pass force=True to overwrite."
                            ),
                        }
                elif existed:
                    # File was deleted externally after the edit
                    return {
                        "ok": False,
                        "conflict": True,
                        "error": (
                            f"Concurrent modification detected on {dp}: file was removed after {cp_id}. "
                            f"Pass force=True to recreate from checkpoint."
                        ),
                    }

            if not existed:
                if fp.is_file():
                    last_exc: Exception | None = None
                    for attempt in range(3):
                        try:
                            fp.unlink()
                            last_exc = None
                            break
                        except PermissionError as exc:
                            last_exc = exc
                            time.sleep(0.2)
                    if last_exc is not None:
                        return {"ok": False, "error": f"Failed to remove newly created file {dp}: {last_exc}"}
                return {
                    "ok": True,
                    "id": cp_id,
                    "display_path": dp,
                    "mode": "deleted_new_file",
                    "message": f"Rolled back {dp} (removed newly created file from {cp_id}).",
                }

            _atomic_write_bytes(fp, before_bytes, retries=3)
            return {
                "ok": True,
                "id": cp_id,
                "display_path": dp,
                "mode": "restored",
                "bytes": len(before_bytes),
                "message": f"Restored {dp} ({len(before_bytes)} bytes) to state before {cp_id}.",
            }
