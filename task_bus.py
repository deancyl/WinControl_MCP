"""WinControl_MCP v0.3.0 — Duplex Task Bus, Write Fences, Cooldowns & Human-Intervention Events.

Persists delegated tasks, per-task write fences, model/account cooldowns, and
awaiting-human events under `<app_dir>/.runtime/` with atomic JSON writes.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import psutil

import fs_atomic
from redaction import SecretRedactor

# Standardized explicit downgrade reason codes (No Silent Fallback)
DOWNGRADE_REASONS: dict[str, tuple[str, str]] = {
    "tunnel_offline": (
        "Cloudflare 隧道未启动或公网 URL 不可达，已降级为本地打包上传模式（无法由 Gemini 实时操控本地终端或桌面）。",
        "在 WinControl 托盘控制台启动隧道或运行 `wincontrol doctor` 检查公网可达性后，即可自动恢复 MCP 实时双工。",
    ),
    "devmode_unavailable": (
        "所选账号未检测到已开启的 Gemini Developer Mode，已降级为本地打包上传模式。",
        "在托盘控制台点击「账号池 -> 配置 DevMode」打开对应槽位（如 https://gemini.google.com/u/7/devmode），确认 English (US) / 美区个人号 / Activity 已开启并绑定 WinControl URL。",
    ),
    "no_app_mention": (
        "账号配置中未填写绑定的 @AppName，无法在 Gemini Web 唤醒 MCP 工具，已降级为本地打包上传模式。",
        "在托盘控制台「账号池」为该账号填写 Custom MCP App 名称（如 WinControl）并保存。",
    ),
    "mcp_handshake_failed": (
        "已向 Gemini Web 发送 @AppName 唤醒指令，但超时未收到 win_get_pending_task 回调，已降级为本地打包上传模式。",
        "请确认 Gemini Developer Mode 中已刷新保存最新工具列表，且隧道公网地址与账号专属 Token 有效。",
    ),
    "account_rate_limited_fallback": (
        "具备 DevMode 的主力账号均处于限流冷却中，已自动切换至普通备用账号并降级为本地打包上传模式。",
        "等待主力账号冷却结束或在账号池中添加更多已开启 DevMode 的账号即可恢复 MCP 实时双工。",
    ),
}

TERMINAL_STATES: frozenset[str] = frozenset({
    "completed",
    "failed",
    "cancelled",
    "needs_human",
    "rate_limited",
})

ACTIVE_STATES: frozenset[str] = frozenset({
    "queued",
    "dispatched",
    "running",
    "awaiting_human",
})

DEFAULT_MAX_CONCURRENT_PER_ACCOUNT = 3


class AccountConcurrencyLimitError(RuntimeError):
    """Raised when an account exceeds its configured concurrent task limit."""

    def __init__(
        self,
        account_id: str,
        active_count: int,
        max_concurrent: int,
        message: str = "",
    ) -> None:
        self.account_id = str(account_id or "")
        self.active_count = int(active_count)
        self.max_concurrent = int(max_concurrent)
        self.error_code = "account_concurrency_limit"
        msg = message or (
            f"账号 '{self.account_id}' 已达并发上限 ({self.active_count}/{self.max_concurrent})，"
            "请等待当前任务完成或调大 delegate.max_concurrent_per_account 后重试。"
        )
        super().__init__(msg)

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error_code": self.error_code,
            "account_id": self.account_id,
            "active_count": self.active_count,
            "max_concurrent": self.max_concurrent,
            "message": str(self),
            "error": str(self),
        }


def _norm_account_key(account_id: str) -> str:
    return str(account_id or "").strip().lower()


def _norm_cwd_key(cwd: str) -> str:
    raw = str(cwd or "").strip()
    if not raw:
        return ""
    try:
        resolved = str(Path(raw).resolve(strict=False))
    except Exception:
        resolved = raw
    return os.path.normcase(os.path.normpath(resolved))


def _norm_tab_key(cdp_port: int, tab_id: str) -> tuple[int, str]:
    return (int(cdp_port or 0), str(tab_id or "").strip())

HARVESTABLE_SUBMIT_STATES: frozenset[str] = frozenset({
    "Accepted",
    "Indeterminate",
})

NON_HARVESTABLE_SUBMIT_STATES: frozenset[str] = frozenset({
    "NotSent",
    "RefusedNotBilled",
})

NON_HARVESTABLE_ERROR_CODES: frozenset[str] = frozenset({
    "flow_submit_not_accepted",
    "flow_ui_unavailable",
    "credit_guard_blocked",
    "flow_auth_required",
    "flow_geo_blocked",
    "flow_quota_exhausted",
    "video_engine_disabled",
    "gemini_5h_rate_limited",
})

# Single-source-of-truth media/billing metadata contract shared across worker, server, TaskBus, and CLI.
MEDIA_STRING_META_KEYS: tuple[str, ...] = (
    "engine_used",
    "submit_state",
    "charged",
    "next_action",
    "fallback_reason",
)
MEDIA_INT_META_KEYS: tuple[str, ...] = (
    "quoted_credits",
    "credit_balance",
)
MEDIA_BOOL_META_KEYS: tuple[str, ...] = (
    "dry_run",
    "baseline_captured",
)
MEDIA_LIST_META_KEYS: tuple[str, ...] = (
    "baseline_media_urls",
)
BASELINE_MEDIA_MAX_ITEMS = 200


def is_task_harvestable(task: dict[str, Any]) -> tuple[bool, str]:
    """Fail-closed whitelist check for whether a task is eligible for zero-quota harvest."""
    if str(task.get("status") or "").strip() == "completed":
        return False, "already_completed"
    sub_st = str(task.get("submit_state") or "").strip()
    err_cd = str(task.get("error_code") or "").strip()
    if sub_st:
        if sub_st in HARVESTABLE_SUBMIT_STATES:
            return True, ""
        return False, f"submit_state:{sub_st}"
    if err_cd in NON_HARVESTABLE_ERROR_CODES:
        return False, f"error_code:{err_cd}"
    return True, ""


def extract_media_meta(src: dict[str, Any] | None, *, include_baseline: bool = True) -> dict[str, Any]:
    """Extract normalized media/billing metadata keys from a turn, request body, or task dict."""
    if not isinstance(src, dict):
        return {}
    out: dict[str, Any] = {}
    for k in MEDIA_STRING_META_KEYS:
        v = src.get(k)
        if v is not None and str(v) != "":
            out[k] = str(v)
    for k in MEDIA_INT_META_KEYS:
        if src.get(k) is not None:
            out[k] = src[k]
    for k in MEDIA_BOOL_META_KEYS:
        if isinstance(src.get(k), bool):
            out[k] = src[k]
    if include_baseline:
        for k in MEDIA_LIST_META_KEYS:
            v = src.get(k)
            if isinstance(v, list):
                out[k] = [str(u) for u in v[:BASELINE_MEDIA_MAX_ITEMS] if u]
    return out


def merge_media_meta(
    dst: dict[str, Any],
    src: dict[str, Any] | None,
    *,
    overwrite: bool = False,
    include_baseline: bool = False,
) -> dict[str, Any]:
    """Merge normalized media/billing metadata into `dst` without duplicating key lists."""
    extracted = extract_media_meta(src, include_baseline=include_baseline)
    for k, v in extracted.items():
        if overwrite:
            dst[k] = v
        elif k in MEDIA_INT_META_KEYS or k in MEDIA_BOOL_META_KEYS or k in MEDIA_LIST_META_KEYS:
            if dst.get(k) is None:
                dst[k] = v
        elif not dst.get(k):
            dst[k] = v
    return dst


def _atomic_write_text(path: Path, raw: str, *, retries: int = 3) -> None:
    fs_atomic.atomic_write_text(path, raw, retries=retries, dot_prefix=False)


def _atomic_write_json(path: Path, data: Any, *, retries: int = 3) -> None:
    fs_atomic.atomic_write_json(path, data, indent=2, retries=retries, dot_prefix=False)


def _match_write_glob(rel_posix: str, pattern: str) -> bool:
    """Case-insensitive glob matching on Windows where `*` never crosses `/`."""
    norm_path = rel_posix.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./").strip()
    if not norm_pat:
        return False
    if os.name == "nt":
        norm_path = norm_path.lower()
        norm_pat = norm_pat.lower()

    # Translate glob to regex so `*` does not cross `/` while `**` crosses `/`
    i = 0
    n = len(norm_pat)
    regex_parts: list[str] = ["^"]
    while i < n:
        c = norm_pat[i]
        if c == "*":
            if i + 1 < n and norm_pat[i + 1] == "*":
                if i + 2 < n and norm_pat[i + 2] == "/":
                    regex_parts.append("(?:.*/)?")
                    i += 3
                    continue
                regex_parts.append(".*")
                i += 2
                continue
            regex_parts.append("[^/]*")
            i += 1
        elif c == "?":
            regex_parts.append("[^/]")
            i += 1
        else:
            regex_parts.append(re.escape(c))
            i += 1
    regex_parts.append("$")
    return re.match("".join(regex_parts), norm_path) is not None


def check_write_fence(
    target_path: str | Path,
    workspace_root: str | Path,
    allow_write: list[str] | tuple[str, ...] = (),
    forbid_write: list[str] | tuple[str, ...] = (),
) -> tuple[bool, str]:
    """Validate target_path against task-level allow_write and forbid_write globs."""
    if not allow_write and not forbid_write:
        return True, ""
    try:
        rel = Path(target_path).resolve().relative_to(Path(workspace_root).resolve())
        rel_posix = rel.as_posix()
    except Exception:
        # Outside workspace_root: let outer sandbox handle, or block if allow_write is set
        if allow_write:
            return False, f"任务级写围栏拒绝：路径 {target_path} 不在任务工作区 {workspace_root} 内"
        return True, ""

    for pat in forbid_write or ():
        if _match_write_glob(rel_posix, pat):
            return False, f"任务级写围栏拒绝：{rel_posix} 命中禁止规则 ({pat})"

    if allow_write:
        if not any(_match_write_glob(rel_posix, pat) for pat in allow_write):
            return False, f"任务级写围栏拒绝：{rel_posix} 未命中任何允许规则 ({', '.join(allow_write)})"

    return True, ""


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        p = psutil.Process(int(pid))
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


class TaskBus:
    """Thread-safe persistent duplex task bus and global cooldown tracker."""

    DEFAULT_MIN_TASK_INTERVAL_SEC: float = 25.0

    def __init__(self, runtime_dir: Path, redactor: SecretRedactor | None = None) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.tasks_file = self.runtime_dir / "tasks.json"
        self.cooldowns_file = self.runtime_dir / "cooldowns.json"
        self.reports_dir = self.runtime_dir / "reports"
        self.redactor = redactor or SecretRedactor(enabled=True)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self._tasks: dict[str, dict[str, Any]] = {}
        self._cooldowns: dict[str, dict[str, Any]] = {}
        self._last_account_done_ts: dict[str, float] = {}
        self._last_reap_ts: float = 0.0
        self._last_hb_persist: dict[str, float] = {}
        self.heartbeat_persist_interval_sec: float = 25.0
        # v0.4.0 MediaPacingGuard state (global/per-account stagger + consecutive soft-failure breaker)
        self._last_media_global_ts: float = 0.0
        self._last_media_account_ts: dict[str, float] = {}
        self._last_flow_media_global_ts: float = 0.0
        self._last_flow_media_account_ts: dict[str, float] = {}
        self._media_consecutive_soft_fails: int = 0
        self._media_circuit_open_until: float = 0.0
        self._media_circuit_reason: str = ""
        # v0.6.1 multi-task concurrency: per-account slots, exclusive tab leases, and refcounted temp_pass
        self._account_slots: dict[str, set[str]] = {}
        self._tab_leases: dict[tuple[int, str], str] = {}
        self._task_tab_key: dict[str, tuple[int, str]] = {}
        self._temp_pass_refs: dict[tuple[str, str], set[str]] = {}
        self._temp_pass_display: dict[tuple[str, str], tuple[str, str]] = {}
        self._load()

    @staticmethod
    def _compact_terminal_task(task: dict[str, Any]) -> bool:
        """Preserve a short prompt_preview and strip bulky full prompt once a task is terminal."""
        if task.get("status") not in TERMINAL_STATES:
            return False
        if "prompt" not in task:
            return False
        p = str(task.get("prompt") or "")
        if p and not task.get("prompt_preview"):
            task["prompt_preview"] = (p[:140] + "...") if len(p) > 140 else p
        task.pop("prompt", None)
        return True

    def _load(self) -> None:
        with self._lock:
            compacted = False
            if self.tasks_file.exists():
                try:
                    data = json.loads(self.tasks_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self._tasks = data
                        for t in self._tasks.values():
                            if isinstance(t, dict) and self._compact_terminal_task(t):
                                compacted = True
                except Exception:
                    self._tasks = {}
            if compacted:
                try:
                    self._save_tasks_locked()
                except OSError as exc:
                    sys.stderr.write(f"[task_bus] WARN: failed to persist compacted tasks.json: {exc}\n")
            self._rebuild_concurrency_indexes_locked()
            if self.cooldowns_file.exists():
                try:
                    data = json.loads(self.cooldowns_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self._cooldowns = data
                except Exception:
                    self._cooldowns = {}

    def _save_tasks_locked(self, *, redact: bool = False) -> None:
        # Prune oldest terminal tasks beyond 100 entries
        if len(self._tasks) > 100:
            items = sorted(self._tasks.items(), key=lambda kv: float(kv[1].get("created_at", 0)))
            kept: dict[str, dict[str, Any]] = {}
            drop_budget = len(self._tasks) - 100
            for tid, t in items:
                if drop_budget > 0 and t.get("status") in TERMINAL_STATES:
                    drop_budget -= 1
                    continue
                kept[tid] = t
            self._tasks = kept
        # Mutation methods redact incoming fields once on entry; avoid O(N) full-bus regex re-scan on heartbeats.
        payload = self.redactor.redact_json(self._tasks)[0] if redact else self._tasks
        _atomic_write_text(self.tasks_file, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    def _save_cooldowns_locked(self) -> None:
        now = time.time()
        self._cooldowns = {
            k: v for k, v in self._cooldowns.items()
            if float(v.get("until", 0)) > now
        }
        _atomic_write_json(self.cooldowns_file, self._cooldowns)

    def _rebuild_concurrency_indexes_locked(self) -> None:
        self._account_slots.clear()
        self._tab_leases.clear()
        self._task_tab_key.clear()
        self._temp_pass_refs.clear()
        self._temp_pass_display.clear()
        for tid, t in self._tasks.items():
            if not isinstance(t, dict) or t.get("status") not in ACTIVE_STATES:
                continue
            acc_raw = str(t.get("resolved_account") or "").strip()
            if not acc_raw:
                req_acc = str(t.get("account_id") or "").strip()
                if req_acc and req_acc.lower() != "auto":
                    acc_raw = req_acc
            acc_k = _norm_account_key(acc_raw)
            if acc_k:
                self._account_slots.setdefault(acc_k, set()).add(tid)
            tab_id = str(t.get("tab_id") or "").strip()
            tab_port = int(t.get("tab_port") or 0)
            if tab_id:
                tk = _norm_tab_key(tab_port, tab_id)
                if tk not in self._tab_leases:
                    self._tab_leases[tk] = tid
                    self._task_tab_key[tid] = tk
            self._sync_temp_pass_locked(tid)

    def _sync_temp_pass_locked(self, task_id: str) -> None:
        """Maintain task-scoped refcount table for `(host_agent, norm_cwd)`."""
        t = self._tasks.get(task_id)
        # First drop any existing ref owned by this task_id (handles cwd updates & terminal transitions)
        for key in list(self._temp_pass_refs.keys()):
            holders = self._temp_pass_refs[key]
            if task_id in holders:
                holders.discard(task_id)
                if not holders:
                    self._temp_pass_refs.pop(key, None)
                    self._temp_pass_display.pop(key, None)
        if not t or t.get("status") not in ACTIVE_STATES:
            return
        host = str(t.get("host_agent") or "cli").strip().lower()
        cwd_s = str(t.get("effective_cwd") or t.get("cwd") or "").strip()
        cwd_k = _norm_cwd_key(cwd_s)
        if not cwd_k:
            return
        key = (host, cwd_k)
        self._temp_pass_refs.setdefault(key, set()).add(task_id)
        if key not in self._temp_pass_display:
            self._temp_pass_display[key] = (host, cwd_s)

    def _release_task_leases_locked(self, task_id: str) -> None:
        """Release account slot, exclusive tab lease, and temp_pass refcount for a task."""
        for acc_k in list(self._account_slots.keys()):
            holders = self._account_slots[acc_k]
            if task_id in holders:
                holders.discard(task_id)
                if not holders:
                    self._account_slots.pop(acc_k, None)
        old_tk = self._task_tab_key.pop(task_id, None)
        if old_tk is not None and self._tab_leases.get(old_tk) == task_id:
            self._tab_leases.pop(old_tk, None)
        self._sync_temp_pass_locked(task_id)

    def _active_account_holders_locked(self, account_id: str, *, exclude_task_id: str = "") -> set[str]:
        acc_k = _norm_account_key(account_id)
        if not acc_k:
            return set()
        holders = set(self._account_slots.get(acc_k, ()))
        # Keep in sync with any task whose status transitioned without going through slot API
        for tid in list(holders):
            t = self._tasks.get(tid)
            if t is not None and t.get("status") not in ACTIVE_STATES:
                holders.discard(tid)
        for tid, t in self._tasks.items():
            if t.get("status") not in ACTIVE_STATES:
                continue
            resolved = _norm_account_key(t.get("resolved_account") or "")
            if resolved == acc_k:
                holders.add(tid)
        if exclude_task_id:
            holders.discard(exclude_task_id)
        return holders

    def acquire_account_slot(
        self,
        task_id: str,
        account_id: str,
        *,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT_PER_ACCOUNT,
        wait_timeout_sec: float = 0.0,
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically acquire a concurrency slot on `account_id` for `task_id`."""
        acc_k = _norm_account_key(account_id)
        limit = max(1, int(max_concurrent or DEFAULT_MAX_CONCURRENT_PER_ACCOUNT))
        if not acc_k or acc_k == "auto":
            return True, {"ok": True, "account_id": account_id, "active_count": 0, "max_concurrent": limit}
        deadline = time.time() + max(0.0, float(wait_timeout_sec or 0.0))
        with self._cond:
            while True:
                holders = self._active_account_holders_locked(acc_k)
                if task_id in holders:
                    return True, {
                        "ok": True,
                        "task_id": task_id,
                        "account_id": account_id,
                        "active_count": len(holders),
                        "max_concurrent": limit,
                        "already_held": True,
                    }
                if len(holders) < limit:
                    # Release any slot this task held on a previous account (failover)
                    for old_acc in list(self._account_slots.keys()):
                        if old_acc != acc_k and task_id in self._account_slots[old_acc]:
                            self._account_slots[old_acc].discard(task_id)
                            if not self._account_slots[old_acc]:
                                self._account_slots.pop(old_acc, None)
                    self._account_slots.setdefault(acc_k, set()).add(task_id)
                    t = self._tasks.get(task_id)
                    if t is not None and t.get("status") in ACTIVE_STATES:
                        t["resolved_account"] = str(account_id)
                        t["updated_at"] = time.time()
                        self._save_tasks_locked()
                    self._cond.notify_all()
                    return True, {
                        "ok": True,
                        "task_id": task_id,
                        "account_id": account_id,
                        "active_count": len(holders) + 1,
                        "max_concurrent": limit,
                    }
                remaining = deadline - time.time()
                if remaining <= 0:
                    err = AccountConcurrencyLimitError(account_id, len(holders), limit)
                    return False, err.to_payload()
                self._cond.wait(timeout=min(remaining, 0.5))

    def release_account_slot(self, task_id: str) -> dict[str, Any]:
        """Release any concurrency slot held by `task_id` (idempotent)."""
        released_accounts: list[str] = []
        with self._cond:
            for acc_k in list(self._account_slots.keys()):
                if task_id in self._account_slots[acc_k]:
                    self._account_slots[acc_k].discard(task_id)
                    released_accounts.append(acc_k)
                    if not self._account_slots[acc_k]:
                        self._account_slots.pop(acc_k, None)
            if released_accounts:
                self._cond.notify_all()
        return {"ok": True, "task_id": task_id, "released_accounts": released_accounts}

    def get_account_concurrency_state(
        self,
        account_id: str = "",
        *,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT_PER_ACCOUNT,
    ) -> dict[str, Any]:
        limit = max(1, int(max_concurrent or DEFAULT_MAX_CONCURRENT_PER_ACCOUNT))
        with self._lock:
            if account_id:
                holders = sorted(self._active_account_holders_locked(account_id))
                return {
                    "ok": True,
                    "account_id": account_id,
                    "active_count": len(holders),
                    "max_concurrent": limit,
                    "task_ids": holders,
                }
            counts: dict[str, dict[str, Any]] = {}
            all_keys: set[str] = set(self._account_slots.keys())
            for t in self._tasks.values():
                if t.get("status") in ACTIVE_STATES:
                    rk = _norm_account_key(t.get("resolved_account") or "")
                    if rk:
                        all_keys.add(rk)
            for ak in sorted(all_keys):
                holders = sorted(self._active_account_holders_locked(ak))
                if holders:
                    counts[ak] = {"active_count": len(holders), "max_concurrent": limit, "task_ids": holders}
            return {"ok": True, "max_concurrent": limit, "accounts": counts}

    def claim_tab_lease(
        self,
        task_id: str,
        tab_id: str,
        *,
        cdp_port: int = 0,
        account_id: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically reserve `(cdp_port, tab_id)` exclusively for `task_id`."""
        tid_clean = str(tab_id or "").strip()
        if not tid_clean:
            return False, {"ok": False, "error_code": "invalid_tab_id", "message": "tab_id 不能为空"}
        tk = _norm_tab_key(cdp_port, tid_clean)
        with self._lock:
            owner = self._tab_leases.get(tk)
            if owner and owner != task_id:
                owner_task = self._tasks.get(owner)
                if owner_task is None or owner_task.get("status") in ACTIVE_STATES:
                    return False, {
                        "ok": False,
                        "error_code": "tab_already_leased",
                        "owner_task_id": owner,
                        "tab_id": tid_clean,
                        "cdp_port": int(cdp_port or 0),
                        "message": f"标签页 {tid_clean} (CDP:{int(cdp_port or 0)}) 已被任务 {owner} 独占。",
                    }
                # Stale owner reached terminal state; reclaim safely
                self._task_tab_key.pop(owner, None)
            old_tk = self._task_tab_key.get(task_id)
            if old_tk is not None and old_tk != tk and self._tab_leases.get(old_tk) == task_id:
                self._tab_leases.pop(old_tk, None)
            self._tab_leases[tk] = task_id
            self._task_tab_key[task_id] = tk
            t = self._tasks.get(task_id)
            if t is not None and t.get("status") in ACTIVE_STATES:
                t["tab_id"] = tid_clean
                t["tab_port"] = int(cdp_port or 0)
                t["updated_at"] = time.time()
                self._save_tasks_locked()
            return True, {
                "ok": True,
                "task_id": task_id,
                "tab_id": tid_clean,
                "cdp_port": int(cdp_port or 0),
                "account_id": account_id,
            }

    def release_tab_lease(self, task_id: str) -> bool:
        """Release any tab lease held by `task_id` (idempotent)."""
        with self._lock:
            old_tk = self._task_tab_key.pop(task_id, None)
            if old_tk is None:
                return False
            if self._tab_leases.get(old_tk) == task_id:
                self._tab_leases.pop(old_tk, None)
                return True
            return False

    def get_leased_tab_ids(self, *, cdp_port: int = 0, exclude_task_id: str = "") -> list[str]:
        """Return currently leased tab IDs (optionally filtered by CDP port and excluding one task)."""
        port_i = int(cdp_port or 0)
        with self._lock:
            out: list[str] = []
            for (p, tid), owner in self._tab_leases.items():
                if port_i and p != port_i:
                    continue
                if exclude_task_id and owner == exclude_task_id:
                    continue
                owner_task = self._tasks.get(owner)
                if owner_task is not None and owner_task.get("status") not in ACTIVE_STATES:
                    continue
                out.append(tid)
            return out

    def get_temp_pass_refcount(self, cwd: str, host_agent: str = "") -> int:
        """Return active task reference count holding a temp_pass on `cwd` (optionally scoped by `host_agent`)."""
        cwd_k = _norm_cwd_key(cwd)
        if not cwd_k:
            return 0
        host_filter = str(host_agent or "").strip().lower()
        with self._lock:
            holders: set[str] = set()
            for (h, ck), tids in self._temp_pass_refs.items():
                if ck != cwd_k:
                    continue
                if host_filter and h != host_filter:
                    continue
                holders.update(tids)
            return len(holders)

    def create_task(
        self,
        *,
        prompt: str,
        cwd: str,
        host_agent: str = "cli",
        requested_mode: str = "auto",
        account_id: str = "auto",
        model_candidates: list[str] | None = None,
        session_preset: str = "inherit",
        ui_mode: str = "inherit",
        thinking_level: str = "inherit",
        allow_write: list[str] | None = None,
        forbid_write: list[str] | None = None,
        isolate: bool = False,
        base_ref: str = "HEAD",
        export_patch_only: bool = False,
        attach_files: list[str] | None = None,
        verify_cmd: str = "",
        output_dir: str = "",
        filename: str = "",
        aspect: str = "",
        style: str = "",
        no_text: bool = False,
        no_manifest: bool = False,
        loop_id: str = "",
        loop_readonly: bool = False,
        worker_pid: int | None = None,
        max_concurrent_per_account: int | None = None,
        wait_slot_timeout_sec: float = 0.0,
    ) -> dict[str, Any]:
        now = time.time()
        tid = f"dl_{time.strftime('%Y%m%d_%H%M%S', time.localtime(now))}_{uuid.uuid4().hex[:6]}"
        task: dict[str, Any] = {
            "task_id": tid,
            "status": "queued",
            "host_agent": host_agent or "cli",
            "prompt": prompt,
            "cwd": str(cwd),
            "requested_mode": requested_mode or "auto",
            "execution_mode": "pending",
            "downgraded": False,
            "downgrade_reason": "",
            "downgrade_message": "",
            "fix_hint": "",
            "account_id": account_id or "auto",
            "resolved_account": "",
            "model_candidates": list(model_candidates or []),
            "resolved_model": "",
            "session_preset": session_preset or "inherit",
            "resolved_preset": "",
            "ui_mode": ui_mode or "inherit",
            "resolved_ui_mode": "",
            "thinking_level": thinking_level or "inherit",
            "resolved_thinking_level": "",
            "ui_mode_fallback_reason": "",
            "mode_escalated_reason": "",
            "allow_write": list(allow_write or []),
            "forbid_write": list(forbid_write or []),
            "isolate": bool(isolate),
            "base_ref": base_ref or "HEAD",
            "export_patch_only": bool(export_patch_only),
            "effective_cwd": str(cwd),
            "isolation_branch": "",
            "worktree_path": "",
            "commit_sha": "",
            "cherry_pick_cmd": "",
            "patch_path": "",
            "attach_files": list(attach_files or []),
            "verify_cmd": verify_cmd or "",
            "output_dir": str(output_dir or ""),
            "filename": str(filename or ""),
            "aspect": str(aspect or ""),
            "style": str(style or ""),
            "no_text": bool(no_text),
            "no_manifest": bool(no_manifest),
            "loop_id": str(loop_id or "").strip(),
            "loop_readonly": bool(loop_readonly),
            "images": [],
            "manifest_path": "",
            "image_tool_activated": None,
            "verify_gate_rejects": 0,
            "verify_gate_tripped": False,
            "last_verify_gate_output": "",
            "worker_pid": int(worker_pid) if worker_pid else os.getpid(),
            "created_at": now,
            "updated_at": now,
            "heartbeat_at": now,
            "started_at": 0.0,
            "finished_at": 0.0,
            "human_event": None,
            "summary": "",
            "files_changed": [],
            "commands_run": [],
            "next_steps": "",
            "report_path": "",
            "report_lines": 0,
            "conversation_url": "",
            "diag_path": "",
            "error": "",
            "exit_code": 0,
            "redacted_secrets": 0,
        }
        task, red_count = self.redactor.redact_json(task)
        task["redacted_secrets"] = red_count
        req_acc_k = _norm_account_key(account_id or "")
        enforce_limit = (
            max_concurrent_per_account is not None
            and req_acc_k != ""
            and req_acc_k != "auto"
        )
        deadline = time.time() + max(0.0, float(wait_slot_timeout_sec or 0.0))
        with self._cond:
            if enforce_limit:
                limit = max(1, int(max_concurrent_per_account or DEFAULT_MAX_CONCURRENT_PER_ACCOUNT))
                while True:
                    holders = self._active_account_holders_locked(req_acc_k)
                    if len(holders) < limit:
                        break
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise AccountConcurrencyLimitError(account_id, len(holders), limit)
                    self._cond.wait(timeout=min(remaining, 0.5))
            self._tasks[tid] = task
            if req_acc_k and req_acc_k != "auto":
                self._account_slots.setdefault(req_acc_k, set()).add(tid)
            self._sync_temp_pass_locked(tid)
            self._save_tasks_locked()
            self._cond.notify_all()
        return dict(task)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            t = self._tasks.get(task_id)
            return dict(t) if t else None

    def list_tasks(self, *, limit: int = 30, include_prompt: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            self.reap_orphaned_tasks()
            items = sorted(self._tasks.values(), key=lambda x: float(x.get("created_at", 0)), reverse=True)[:limit]
            out: list[dict[str, Any]] = []
            for t in items:
                copy = dict(t)
                if not include_prompt:
                    if not copy.get("prompt_preview"):
                        p = str(copy.get("prompt", ""))
                        copy["prompt_preview"] = (p[:140] + "...") if len(p) > 140 else p
                    copy.pop("prompt", None)
                out.append(copy)
            return out

    def update_task(self, task_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            t = self._tasks.get(task_id)
            if not t:
                return None
            red_fields, red_c = self.redactor.redact_json(fields)
            t.update(red_fields)
            t["updated_at"] = time.time()
            if red_c:
                t["redacted_secrets"] = int(t.get("redacted_secrets", 0)) + red_c
            if t.get("status") in TERMINAL_STATES:
                self._compact_terminal_task(t)
                self._last_hb_persist.pop(task_id, None)
                self._release_task_leases_locked(task_id)
            else:
                self._sync_temp_pass_locked(task_id)
            self._save_tasks_locked()
            self._cond.notify_all()
            return dict(t)

    def mark_downgraded(
        self,
        task_id: str,
        reason_code: str,
        *,
        custom_message: str = "",
        custom_fix_hint: str = "",
    ) -> dict[str, Any] | None:
        default_msg, default_hint = DOWNGRADE_REASONS.get(
            reason_code,
            (
                f"无法满足 MCP 实时双工前提 ({reason_code})，已降级为本地打包上传模式。",
                "请运行 `wincontrol doctor` 查看详细诊断并修复对应项。",
            ),
        )
        return self.update_task(
            task_id,
            execution_mode="bundle_fallback",
            downgraded=True,
            downgrade_reason=reason_code,
            downgrade_message=custom_message or default_msg,
            fix_hint=custom_fix_hint or default_hint,
        )

    def claim_pending_task(self, task_id: str = "") -> dict[str, Any] | None:
        """Called by Gemini Web via `win_get_pending_task` MCP tool."""
        with self._lock:
            target: dict[str, Any] | None = None
            if task_id:
                t = self._tasks.get(task_id)
                if t and t.get("status") in ("queued", "dispatched", "running", "awaiting_human"):
                    target = t
            else:
                # Pick most recently dispatched/queued MCP task
                candidates = [
                    t for t in self._tasks.values()
                    if t.get("status") in ("dispatched", "queued")
                    and t.get("execution_mode") in ("mcp_duplex", "pending")
                ]
                candidates.sort(key=lambda x: float(x.get("created_at", 0)), reverse=True)
                if candidates:
                    target = candidates[0]
            if not target:
                return None
            now = time.time()
            target["status"] = "running"
            target["execution_mode"] = "mcp_duplex"
            target["started_at"] = target.get("started_at") or now
            target["updated_at"] = now
            target["heartbeat_at"] = now
            self._save_tasks_locked()
            self._cond.notify_all()
            return dict(target)

    def record_verify_gate_reject(
        self,
        task_id: str,
        *,
        output: str,
        exit_code: int,
        max_rejects: int = 5,
    ) -> dict[str, Any] | None:
        """Record a failed Stop-Hook verify gate attempt without closing the task."""
        red_out, c_red = self.redactor.redact_text((output or "")[:6000])
        now = time.time()
        with self._lock:
            t = self._tasks.get(task_id)
            if not t:
                return None
            cnt = int(t.get("verify_gate_rejects", 0) or 0) + 1
            tripped = cnt >= max(1, int(max_rejects))
            t["verify_gate_rejects"] = cnt
            t["verify_gate_tripped"] = tripped
            t["last_verify_gate_output"] = red_out
            t["last_verify_gate_exit_code"] = int(exit_code)
            t["updated_at"] = now
            t["redacted_secrets"] = int(t.get("redacted_secrets", 0)) + c_red
            self._save_tasks_locked()
            return dict(t)

    def report_task_done(
        self,
        task_id: str,
        *,
        status: str = "completed",
        summary: str = "",
        files_changed: list[str] | None = None,
        commands_run: list[str] | None = None,
        next_steps: str = "",
        full_markdown: str = "",
        error: str = "",
        error_code: str = "",
        exit_code: int | None = None,
        images: list[dict[str, Any]] | None = None,
        videos: list[dict[str, Any]] | None = None,
        manifest_path: str = "",
        image_tool_activated: bool | None = None,
        engine_used: str = "",
        submit_state: str = "",
        charged: str = "",
        next_action: str = "",
        quoted_credits: int | None = None,
        credit_balance: int | None = None,
        fallback_reason: str = "",
        dry_run: bool | None = None,
        baseline_captured: bool | None = None,
        baseline_media_urls: list[str] | None = None,
        tool_requested: str = "",
        tool_used: str = "",
        tool_fallback_reason: str = "",
        artifacts: list[dict[str, Any]] | None = None,
        sources: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Called by Gemini Web (`win_report_task_done`) or Bundle Fallback runner."""
        norm_status = status if status in TERMINAL_STATES else "completed"
        now = time.time()
        report_file = self.reports_dir / f"{task_id}.md"
        max_full_bytes = 256 * 1024
        raw_full = full_markdown or summary
        if raw_full and len(raw_full.encode("utf-8", errors="replace")) > max_full_bytes:
            raw_full = raw_full.encode("utf-8", errors="replace")[: max_full_bytes - 64].decode("utf-8", errors="ignore") + "\n\n... [truncated at 256KB cap] ..."
        red_summary, c1 = self.redactor.redact_text(summary)
        red_full, c2 = self.redactor.redact_text(raw_full)
        red_error, c3 = self.redactor.redact_text(error)
        red_next, c4 = self.redactor.redact_text(next_steps)
        red_files, c5 = self.redactor.redact_json(list(files_changed or []))
        red_cmds, c6 = self.redactor.redact_json(list(commands_run or []))
        red_images, c7 = self.redactor.redact_json(list(images)) if images is not None else (None, 0)
        red_videos, c8 = self.redactor.redact_json(list(videos)) if videos is not None else (None, 0)
        red_artifacts, c9 = self.redactor.redact_json(list(artifacts)) if artifacts is not None else (None, 0)
        red_sources, c10 = self.redactor.redact_json(list(sources)) if sources is not None else (None, 0)

        with self._lock:
            if task_id not in self._tasks:
                return None

        report_lines = 0
        if red_full:
            _atomic_write_text(report_file, red_full)
            report_lines = red_full.count("\n") + 1

        if exit_code is None:
            if norm_status == "completed":
                exit_code = 0
            elif norm_status == "needs_human":
                exit_code = 4
            elif norm_status == "rate_limited":
                exit_code = 15
            else:
                exit_code = 1

        with self._lock:
            t = self._tasks.get(task_id)
            if not t:
                return None
            t["status"] = norm_status
            t["summary"] = red_summary
            t["files_changed"] = red_files
            t["commands_run"] = red_cmds
            t["next_steps"] = red_next
            t["report_path"] = str(report_file) if red_full else t.get("report_path", "")
            if report_lines:
                t["report_lines"] = report_lines
            t["error"] = red_error
            if error_code:
                t["error_code"] = str(error_code)
            elif norm_status == "completed":
                t["error_code"] = ""
            if red_images is not None:
                t["images"] = red_images
            if red_videos is not None:
                t["videos"] = red_videos
            if tool_requested:
                t["tool_requested"] = str(tool_requested)
            if tool_used:
                t["tool_used"] = str(tool_used)
            if tool_fallback_reason:
                t["tool_fallback_reason"] = str(tool_fallback_reason)
            if red_artifacts is not None:
                t["artifacts"] = red_artifacts
            if red_sources is not None:
                t["sources"] = red_sources
            if manifest_path:
                t["manifest_path"] = str(manifest_path)
            if image_tool_activated is not None:
                t["image_tool_activated"] = bool(image_tool_activated)
            merge_media_meta(
                t,
                {
                    "engine_used": engine_used,
                    "submit_state": submit_state,
                    "charged": charged,
                    "next_action": next_action,
                    "quoted_credits": quoted_credits,
                    "credit_balance": credit_balance,
                    "fallback_reason": fallback_reason,
                    "dry_run": dry_run,
                    "baseline_captured": baseline_captured,
                    "baseline_media_urls": baseline_media_urls,
                },
                overwrite=True,
                include_baseline=True,
            )
            t["exit_code"] = int(exit_code)
            t["human_event"] = None
            t["finished_at"] = now
            t["updated_at"] = now
            t["redacted_secrets"] = int(t.get("redacted_secrets", 0)) + c1 + c2 + c3 + c4 + c5 + c6 + c7 + c8 + c9 + c10
            self._compact_terminal_task(t)
            if norm_status in ("completed", "failed", "needs_human") and str(t.get("execution_mode") or "") not in ("image_gen", "video_gen"):
                done_acc = str(t.get("account_id") or t.get("resolved_account") or "").strip()
                if done_acc:
                    self._last_account_done_ts[done_acc] = now
            self._last_hb_persist.pop(task_id, None)
            self._release_task_leases_locked(task_id)
            self._save_tasks_locked()
            self._cond.notify_all()
            return dict(t)

    def set_awaiting_human(
        self,
        task_id: str,
        *,
        kind: str,
        message: str,
        window_hint: str = "",
        page_url: str = "",
        account_id: str = "",
        grace_sec: int = 120,
    ) -> dict[str, Any] | None:
        now = time.time()
        event = {
            "kind": kind,
            "message": message,
            "window_hint": window_hint,
            "page_url": page_url,
            "account_id": account_id,
            "created_at": now,
            "grace_until": now + max(10, int(grace_sec)),
        }
        return self.update_task(
            task_id,
            status="awaiting_human",
            human_event=event,
            heartbeat_at=now,
        )

    def clear_awaiting_human(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            t = self._tasks.get(task_id)
            if not t:
                return None
            if t.get("status") == "awaiting_human":
                t["status"] = "running"
            t["human_event"] = None
            t["updated_at"] = time.time()
            t["heartbeat_at"] = t["updated_at"]
            self._save_tasks_locked()
            self._cond.notify_all()
            return dict(t)

    def get_active_human_events(self) -> list[dict[str, Any]]:
        with self._lock:
            events: list[dict[str, Any]] = []
            for t in self._tasks.values():
                if t.get("status") == "awaiting_human" and isinstance(t.get("human_event"), dict):
                    ev = dict(t["human_event"])
                    ev["task_id"] = t["task_id"]
                    ev["host_agent"] = t.get("host_agent", "cli")
                    events.append(ev)
            return events

    def get_active_worktree_paths(self) -> list[str]:
        """Pure in-memory fast path for `_safe_path` (no disk I/O, no psutil calls)."""
        with self._lock:
            out: list[str] = []
            for t in self._tasks.values():
                if t.get("status") in ACTIVE_STATES and t.get("worktree_path"):
                    wp = str(t["worktree_path"])
                    if wp not in out:
                        out.append(wp)
            return out

    def get_active_delegate_cwds(self) -> list[str]:
        """Pure in-memory fast path returning active delegated task working directories (refcounted temp pass)."""
        with self._lock:
            out: list[str] = []
            seen_keys: set[str] = set()
            for (host_k, cwd_k), holders in self._temp_pass_refs.items():
                if not holders or cwd_k in seen_keys:
                    continue
                _, disp_cwd = self._temp_pass_display.get((host_k, cwd_k), (host_k, ""))
                if disp_cwd:
                    seen_keys.add(cwd_k)
                    out.append(disp_cwd)
            return out

    def get_active_delegate_temp_pass_entries(self) -> list[tuple[str, str]]:
        """Return [(host_agent, cwd), ...] for active delegated tasks (refcounted, case-normalized dedup)."""
        with self._lock:
            out: list[tuple[str, str]] = []
            for key, holders in self._temp_pass_refs.items():
                if not holders:
                    continue
                disp = self._temp_pass_display.get(key)
                if disp and disp[1]:
                    out.append(disp)
            return out

    def get_last_verified_success(self) -> dict[str, Any] | None:
        """Return metadata of the most recent completed delegated task, if any."""
        with self._lock:
            completed = [
                t for t in self._tasks.values()
                if t.get("status") == "completed" and float(t.get("finished_at", 0) or 0) > 0
            ]
            if not completed:
                return None
            latest = max(completed, key=lambda x: float(x.get("finished_at", 0) or 0))
            return {
                "task_id": latest.get("task_id", ""),
                "host_agent": latest.get("host_agent", "cli"),
                "execution_mode": latest.get("execution_mode", ""),
                "finished_at": float(latest.get("finished_at", 0) or 0),
            }

    def get_active_write_fences(self) -> list[dict[str, Any]]:
        """Return active tasks that carry write fences so server.py can enforce them."""
        with self._lock:
            fences: list[dict[str, Any]] = []
            for t in self._tasks.values():
                if t.get("status") in ("dispatched", "running", "awaiting_human"):
                    if t.get("allow_write") or t.get("forbid_write"):
                        fences.append({
                            "task_id": t["task_id"],
                            "cwd": t.get("effective_cwd") or t.get("cwd", ""),
                            "allow_write": list(t.get("allow_write") or []),
                            "forbid_write": list(t.get("forbid_write") or []),
                        })
            return fences

    def get_active_readonly_loop_roots(self) -> list[str]:
        """Return effective_cwd paths of active `loop_readonly=True` Beta loop Web turns."""
        with self._lock:
            roots: list[str] = []
            seen: set[str] = set()
            for t in self._tasks.values():
                if t.get("status") in ACTIVE_STATES and bool(t.get("loop_readonly", False)):
                    cwd = str(t.get("effective_cwd") or t.get("cwd", "") or "").strip()
                    if cwd:
                        key = cwd.lower()
                        if key not in seen:
                            seen.add(key)
                            roots.append(cwd)
            return roots

    def heartbeat(self, task_id: str) -> None:
        with self._lock:
            t = self._tasks.get(task_id)
            if t and t.get("status") in ACTIVE_STATES:
                now = time.time()
                t["heartbeat_at"] = now
                t["updated_at"] = now
                last_p = self._last_hb_persist.get(task_id, 0.0)
                if now - last_p >= self.heartbeat_persist_interval_sec:
                    self._last_hb_persist[task_id] = now
                    self._save_tasks_locked()

    def wait_for_task(self, task_id: str, timeout_sec: float = 30.0) -> dict[str, Any] | None:
        deadline = time.time() + max(0.1, float(timeout_sec))
        with self._cond:
            while True:
                t = self._tasks.get(task_id)
                if not t:
                    return None
                if t.get("status") in TERMINAL_STATES:
                    return dict(t)
                remaining = deadline - time.time()
                if remaining <= 0:
                    return dict(t)
                self._cond.wait(timeout=min(remaining, 1.0))

    def reap_orphaned_tasks(self, stale_heartbeat_sec: float = 180.0, *, force: bool = False) -> list[str]:
        """Recover tasks whose detached worker died without closing its lease (throttled to 15s)."""
        reaped: list[str] = []
        now = time.time()
        with self._lock:
            if not force and (now - self._last_reap_ts) < 15.0:
                return reaped
            self._last_reap_ts = now
            changed = False
            for tid, t in self._tasks.items():
                if t.get("status") not in ACTIVE_STATES:
                    continue
                pid = t.get("worker_pid")
                hb = float(t.get("heartbeat_at", t.get("updated_at", 0)))
                if pid and pid != os.getpid() and not _pid_alive(pid) and (now - hb) > 15.0:
                    t["status"] = "failed"
                    t["error"] = f"后台委派进程 (PID {pid}) 异常退出，网关已自动回收孤立租约。"
                    t["exit_code"] = 1
                    t["human_event"] = None
                    t["finished_at"] = now
                    t["updated_at"] = now
                    self._compact_terminal_task(t)
                    self._last_hb_persist.pop(tid, None)
                    self._release_task_leases_locked(tid)
                    reaped.append(tid)
                    changed = True
                elif (now - hb) > stale_heartbeat_sec and t.get("status") == "queued":
                    t["status"] = "failed"
                    t["error"] = "任务长时间未调度，已自动回收。"
                    t["exit_code"] = 1
                    t["finished_at"] = now
                    t["updated_at"] = now
                    self._compact_terminal_task(t)
                    self._last_hb_persist.pop(tid, None)
                    self._release_task_leases_locked(tid)
                    reaped.append(tid)
                    changed = True
            if changed:
                self._save_tasks_locked()
                self._cond.notify_all()
        return reaped

    # --- Global Model / Account Cooldowns ---

    def set_cooldown(self, key: str, retry_after_sec: float, reason: str = "rate_limited") -> dict[str, Any]:
        now = time.time()
        entry = {
            "key": key,
            "reason": reason,
            "until": now + max(1.0, float(retry_after_sec)),
            "set_at": now,
        }
        with self._lock:
            self._cooldowns[key] = entry
            self._save_cooldowns_locked()
        return entry

    def get_account_pacing_wait(self, account_id: str, min_interval_sec: float) -> float:
        """Return seconds remaining before the next web turn for `account_id`."""
        acc = str(account_id or "").strip()
        interval = max(0.0, float(min_interval_sec or 0.0))
        if not acc or interval <= 0.0:
            return 0.0
        with self._lock:
            last_ts = float(self._last_account_done_ts.get(acc, 0.0) or 0.0)
        if last_ts <= 0.0:
            return 0.0
        return round(max(0.0, last_ts + interval - time.time()), 2)

    def clear_cooldown(self, key: str) -> bool:
        k = str(key or "").strip()
        if not k:
            return False
        with self._lock:
            existed = k in self._cooldowns
            if existed:
                self._cooldowns.pop(k, None)
                self._save_cooldowns_locked()
            return existed

    def clear_account_cooldowns(self, account_id: str) -> int:
        acc = str(account_id or "").strip()
        if not acc:
            return 0
        exact = f"account:{acc}"
        prefix = f"account:{acc}:"
        with self._lock:
            to_rm = [k for k in list(self._cooldowns.keys()) if k == exact or k.startswith(prefix)]
            for k in to_rm:
                self._cooldowns.pop(k, None)
            if to_rm:
                self._save_cooldowns_locked()
            return len(to_rm)

    def get_cooldown_remaining(self, key: str) -> int:
        with self._lock:
            entry = self._cooldowns.get(key)
            if not entry:
                return 0
            rem = int(float(entry.get("until", 0)) - time.time())
            return max(0, rem)

    def list_cooldowns(self) -> dict[str, dict[str, Any]]:
        now = time.time()
        with self._lock:
            active: dict[str, dict[str, Any]] = {}
            for k, v in self._cooldowns.items():
                rem = int(float(v.get("until", 0)) - now)
                if rem > 0:
                    copy = dict(v)
                    copy["remaining_sec"] = rem
                    active[k] = copy
            return active

    # --- v0.4.0 / v0.6.2 MediaPacingGuard (Serial Stagger + Flow Decoupling + Soft-Failure Circuit Breaker) ---

    FLOW_GLOBAL_STAGGER_SEC: float = 2.0
    FLOW_ACCOUNT_INTERVAL_SEC: float = 4.0
    GEMINI_GLOBAL_STAGGER_SEC: float = 12.0
    GEMINI_ACCOUNT_INTERVAL_SEC: float = 25.0

    @staticmethod
    def _is_flow_media_engine(engine: str) -> bool:
        return str(engine or "").strip().lower() == "flow"

    def get_media_guard_state(
        self,
        *,
        account_id: str = "",
        global_stagger_sec: float | None = None,
        account_interval_sec: float | None = None,
        engine: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        is_flow = self._is_flow_media_engine(engine)
        eff_global = (
            float(global_stagger_sec)
            if global_stagger_sec is not None
            else (self.FLOW_GLOBAL_STAGGER_SEC if is_flow else self.GEMINI_GLOBAL_STAGGER_SEC)
        )
        eff_account = (
            float(account_interval_sec)
            if account_interval_sec is not None
            else (self.FLOW_ACCOUNT_INTERVAL_SEC if is_flow else self.GEMINI_ACCOUNT_INTERVAL_SEC)
        )
        with self._lock:
            circuit_rem = max(0.0, self._media_circuit_open_until - now)
            last_global = self._last_flow_media_global_ts if is_flow else self._last_media_global_ts
            acc_map = self._last_flow_media_account_ts if is_flow else self._last_media_account_ts
            global_wait = max(0.0, last_global + max(0.0, eff_global) - now) if last_global > 0 else 0.0
            acc_last = acc_map.get(account_id, 0.0) if account_id else 0.0
            acc_wait = max(0.0, acc_last + max(0.0, eff_account) - now) if acc_last > 0 else 0.0
            return {
                "engine": "flow" if is_flow else "gemini",
                "circuit_open": circuit_rem > 0,
                "circuit_remaining_sec": int(round(circuit_rem)),
                "circuit_reason": self._media_circuit_reason if circuit_rem > 0 else "",
                "consecutive_soft_fails": self._media_consecutive_soft_fails,
                "wait_sec": round(max(global_wait, acc_wait), 2),
                "global_wait_sec": round(global_wait, 2),
                "account_wait_sec": round(acc_wait, 2),
            }

    def record_media_start(self, account_id: str, *, engine: str = "") -> None:
        now = time.time()
        is_flow = self._is_flow_media_engine(engine)
        with self._lock:
            if is_flow:
                self._last_flow_media_global_ts = now
                if account_id:
                    self._last_flow_media_account_ts[account_id] = now
            else:
                self._last_media_global_ts = now
                if account_id:
                    self._last_media_account_ts[account_id] = now

    def record_media_success(self, account_id: str = "", *, engine: str = "") -> None:
        is_flow = self._is_flow_media_engine(engine)
        with self._lock:
            self._media_consecutive_soft_fails = 0
            if account_id:
                if is_flow:
                    self._last_flow_media_account_ts[account_id] = time.time()
                else:
                    self._last_media_account_ts[account_id] = time.time()

    def record_media_guard_event(
        self,
        action: str,
        *,
        account_id: str = "",
        engine: str = "",
        reason: str = "",
        threshold: int = 2,
        breaker_sec: float = 300.0,
    ) -> dict[str, Any]:
        act = str(action or "start").strip().lower()
        if act == "reset":
            return self.reset_media_guard()
        if act == "start":
            self.record_media_start(account_id, engine=engine)
            return {"ok": True, "engine": "flow" if self._is_flow_media_engine(engine) else "gemini"}
        if act == "success":
            self.record_media_success(account_id, engine=engine)
            return {"ok": True, "engine": "flow" if self._is_flow_media_engine(engine) else "gemini"}
        if act == "soft_failure":
            return self.record_media_soft_failure(reason, threshold=threshold, breaker_sec=breaker_sec)
        return self.get_media_guard_state(account_id=account_id, engine=engine)

    def record_media_soft_failure(self, reason: str, *, threshold: int = 2, breaker_sec: float = 300.0) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._media_consecutive_soft_fails += 1
            tripped = False
            if self._media_consecutive_soft_fails >= max(1, int(threshold)):
                self._media_circuit_open_until = now + max(30.0, float(breaker_sec))
                self._media_circuit_reason = (reason or "consecutive_soft_refusal")[:240]
                tripped = True
            return {
                "tripped": tripped,
                "consecutive_soft_fails": self._media_consecutive_soft_fails,
                "circuit_remaining_sec": int(max(0.0, self._media_circuit_open_until - now)),
                "circuit_reason": self._media_circuit_reason,
            }

    def reset_media_guard(self) -> dict[str, Any]:
        with self._lock:
            self._media_consecutive_soft_fails = 0
            self._media_circuit_open_until = 0.0
            self._media_circuit_reason = ""
            return {"ok": True, "circuit_open": False, "consecutive_soft_fails": 0}

    # --- Compact JSON Report (<= 3 KiB for Host Agent) ---

    @staticmethod
    def build_compact_report(task: dict[str, Any], *, max_bytes: int = 3072) -> dict[str, Any]:
        """Build a <= 3 KiB structured report for Antigravity / Codex / Claude / Cursor."""
        eff_ui_mode = str(task.get("resolved_ui_mode") or task.get("ui_mode") or "")
        if eff_ui_mode == "inherit":
            eff_ui_mode = ""
        eff_thinking = str(task.get("resolved_thinking_level") or "")
        eff_preset = str(task.get("resolved_preset") or "")
        rep_lines = int(task.get("report_lines", 0) or 0)
        if rep_lines <= 0 and task.get("report_path"):
            try:
                rp = Path(str(task["report_path"]))
                if rp.is_file():
                    rep_lines = rp.read_text(encoding="utf-8", errors="replace").count("\n") + 1
            except Exception:
                rep_lines = 0

        report: dict[str, Any] = {
            "ok": task.get("status") == "completed",
            "task_id": task.get("task_id", ""),
            "status": task.get("status", "unknown"),
            "exit_code": int(task.get("exit_code", 0)),
            "execution_mode": task.get("execution_mode", "pending"),
            "requested_mode": task.get("requested_mode", "auto"),
            "downgraded": bool(task.get("downgraded", False)),
            "account": task.get("resolved_account") or task.get("account_id", ""),
            "model": task.get("resolved_model", ""),
            "ui_mode": eff_ui_mode,
            "thinking_level": eff_thinking,
            "summary": str(task.get("summary", "") or ""),
            "files_changed": list(task.get("files_changed") or [])[:25],
            "report_path": str(task.get("report_path", "") or ""),
            "redacted_secrets": int(task.get("redacted_secrets", 0)),
        }
        if eff_preset:
            report["preset"] = eff_preset
        if rep_lines > 0:
            report["report_lines"] = rep_lines
            report["report_read_hint"] = "short_report_read_full" if rep_lines <= 180 else "read_by_section"
        if task.get("ui_mode_fallback_reason"):
            report["ui_mode_fallback_reason"] = str(task["ui_mode_fallback_reason"])
        if task.get("mode_escalated_reason"):
            report["mode_escalated_reason"] = str(task["mode_escalated_reason"])
        if report["downgraded"]:
            report["downgrade_reason"] = str(task.get("downgrade_reason", ""))
            report["downgrade_message"] = str(task.get("downgrade_message", ""))
            report["fix_hint"] = str(task.get("fix_hint", ""))
        if task.get("error"):
            report["error"] = str(task["error"])
        if task.get("error_code"):
            report["error_code"] = str(task["error_code"])
        if isinstance(task.get("images"), list) and task.get("images"):
            report["images"] = list(task["images"])[:12]
            if bool(task.get("degraded_thumbnail")) or any(
                isinstance(im, dict) and bool(im.get("degraded_thumbnail")) for im in report["images"]
            ):
                report["degraded_thumbnail"] = True
        if isinstance(task.get("videos"), list) and task.get("videos"):
            report["videos"] = list(task["videos"])[:12]
        if task.get("tool_requested"):
            report["tool_requested"] = str(task["tool_requested"])
        if task.get("tool_used"):
            report["tool_used"] = str(task["tool_used"])
        if task.get("tool_fallback_reason"):
            report["tool_fallback_reason"] = str(task["tool_fallback_reason"])
        if isinstance(task.get("artifacts"), list) and task.get("artifacts"):
            report["artifacts"] = list(task["artifacts"])[:12]
        if isinstance(task.get("sources"), list) and task.get("sources"):
            report["sources"] = list(task["sources"])[:20]
        merge_media_meta(report, task, overwrite=True, include_baseline=False)
        if task.get("manifest_path"):
            report["manifest_path"] = str(task["manifest_path"])
        if task.get("image_tool_activated") is not None:
            report["image_tool_activated"] = bool(task["image_tool_activated"])
        if task.get("output_dir"):
            report["output_dir"] = str(task["output_dir"])
        if task.get("isolation_branch"):
            report["isolation_branch"] = str(task["isolation_branch"])
        if task.get("commit_sha"):
            report["commit_sha"] = str(task["commit_sha"])
        if task.get("cherry_pick_cmd"):
            report["cherry_pick_cmd"] = str(task["cherry_pick_cmd"])
        if task.get("patch_path"):
            report["patch_path"] = str(task["patch_path"])
        if task.get("next_steps"):
            report["next_steps"] = str(task["next_steps"])
        if task.get("conversation_url"):
            report["conversation_url"] = str(task["conversation_url"])
            if task.get("task_id") and is_task_harvestable(task)[0]:
                report["harvest_cmd"] = f"wincontrol harvest {task['task_id']} --format json"
        if task.get("diag_path"):
            report["diag_path"] = str(task["diag_path"])

        # Enforce hard <= max_bytes UTF-8 cap by trimming summary first
        def _size(d: dict[str, Any]) -> int:
            return len(json.dumps(d, ensure_ascii=False).encode("utf-8"))

        if _size(report) > max_bytes:
            # Trim summary & non-essential fields progressively while keeping downgrade info, report_path, and images[] intact
            while _size(report) > max_bytes and len(report["summary"]) > 80:
                report["summary"] = report["summary"][: int(len(report["summary"]) * 0.65)] + "...(见 report_path)"
            if _size(report) > max_bytes and len(report["files_changed"]) > 8:
                report["files_changed"] = report["files_changed"][:8]
            if _size(report) > max_bytes and "next_steps" in report:
                report["next_steps"] = report["next_steps"][:100]
            if _size(report) > max_bytes and len(report["summary"]) > 40:
                report["summary"] = report["summary"][:40] + "..."
        return report
