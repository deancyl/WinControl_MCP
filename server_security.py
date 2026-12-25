"""Security profiles (L0-L3), L2 allowlist validation, path/redaction guards, desktop approval & lease state."""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import adb_bridge
import fs_atomic
import redaction
import task_bus
import vision_helper

_SERVER_MOD: Any = None


def bind_server(mod: Any) -> None:
    """Bind the host `server` module (supports both `import server` and `__main__`)."""
    global _SERVER_MOD
    _SERVER_MOD = mod


def _srv() -> Any:
    if _SERVER_MOD is not None:
        return _SERVER_MOD
    return sys.modules.get("server") or sys.modules["__main__"]


SENSITIVE_DIRS = {
    ".ssh",
    ".aws",
    ".kube",
    ".docker",
    ".gnupg",
    ".cloudflared",
    ".checkpoints",
    ".runtime",
}

IGNORE_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    "$RECYCLE.BIN",
    "System Volume Information",
} | SENSITIVE_DIRS

BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico",
    ".mp4", ".mkv", ".mov", ".avi", ".mp3", ".wav", ".flac",
    ".zip", ".7z", ".rar", ".tar", ".gz", ".exe", ".dll", ".pyd",
    ".so", ".apk", ".pdf", ".docx", ".xlsx", ".pptx", ".db",
    ".sqlite", ".sqlite3", ".pyc", ".woff", ".woff2", ".ttf",
}

BLOCKED_FILENAMES = {
    ".git-credentials",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "_netrc",
    ".env",
    ".envrc",
}

SAFE_TEMPLATE_EXEMPT_GLOBS = (
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
    "*.example",
    "*.sample",
    "*.template",
    "config.example.json",
)

SENSITIVE_FILE_GLOBS = (
    ".env",
    ".env.*",
    "*.env",
    ".envrc",
    "*.pem",
    "*.key",
    "*.ppk",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "*.cred",
    "*.secret",
    "*.secrets",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "_netrc",
    ".git-credentials",
)

DANGEROUS_CMD_PATTERNS = [
    re.compile(r"\bformat(\.com|\.exe)?\s+[a-z]:", re.I),
    re.compile(r"\bdiskpart\b", re.I),
    re.compile(r"\bbcdedit\b", re.I),
    re.compile(r"\bcipher\s+/w\b", re.I),
    re.compile(r"\b(stop-computer|restart-computer)\b", re.I),
    re.compile(r"\bshutdown(\.exe)?\s+/[sr]\b", re.I),
    re.compile(r"\breg(\.exe)?\s+(delete|add)\s+hklm\\", re.I),
    re.compile(r"\b(remove-item|ri|del|erase|rd|rmdir)\b[^\n]*([a-z]:\\(windows|users|program files)|[a-z]:\\['\"\s]*$)", re.I),
    re.compile(r"(?:^|\s)-(?:e|en|enc|enco|encod|encode|encoded|encodedcommand)\b", re.I),
    re.compile(r"\b(invoke-expression|iex)\b", re.I),
    re.compile(r"\b(downloadstring|downloadfile)\b", re.I),
]

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")

SECRET_PATTERNS = [
    re.compile(r"\b(?:gho|ghp|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bwk_[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]{10,})?\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
]

DEFAULT_L2_ALLOWLIST = ["py", "python", "git", "ffmpeg", "ffprobe", "rg", "adb", "dotnet", "cargo"]
SHELL_META_RE = re.compile(r"[;&|`$><\r\n]")
_READONLY_CHAIN_UNSAFE_RE = re.compile(r"[&|`><\r\n]|[$]\(")
_PATH_SECRET_RE = re.compile(r"(/s/)[^/\s\"']+(/)")
_QUERY_TOKEN_RE = re.compile(r"([?&]token=)[^&\s\"']+")


def _is_sensitive_filename(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    for pat in SAFE_TEMPLATE_EXEMPT_GLOBS:
        if fnmatch.fnmatch(low, pat):
            return False
    if low in BLOCKED_FILENAMES:
        return True
    return any(fnmatch.fnmatch(low, pat) for pat in SENSITIVE_FILE_GLOBS)


def _get_security_state() -> tuple[str, list[str]]:
    """Hot-reload security_profile (with timed L3 lease auto-fallback), l2_allowlist, writes_paused & vision cfg."""
    s = _srv()
    try:
        st = s.CONFIG_PATH.stat()
        mt_ns, fsize = st.st_mtime_ns, st.st_size
        with s._PROFILE_CACHE_LOCK:
            need_reload = (mt_ns != s._PROFILE_CACHE["mtime_ns"] or fsize != s._PROFILE_CACHE.get("size", -1))
        if need_reload:
            data = s._load_config()
            prof_new = str(data.get("security_profile", "")).strip().upper()
            if prof_new not in {"L0", "L1", "L2", "L3"}:
                prof_new = "L0" if data.get("read_only_mode", False) else "L3"
            allow = [str(x).strip().lower() for x in data.get("l2_allowlist", DEFAULT_L2_ALLOWLIST) if str(x).strip()]
            rmode = str(data.get("ui_remote_mode", "off")).strip().lower()
            updates = {
                "profile": prof_new,
                "l2_allowlist": allow or list(DEFAULT_L2_ALLOWLIST),
                "lease_until": float(data.get("l3_lease_until", 0) or 0),
                "interactive_approval": bool(data.get("interactive_approval", True)),
                "ui_remote_mode": rmode if rmode in {"off", "observe", "control"} else "off",
                "ui_remote_lease_until": float(data.get("ui_remote_lease_until", 0) or 0),
                "writes_paused": bool(data.get("writes_paused", False)),
                "vision_provider": vision_helper.normalize_vision_provider(
                    data.get("vision_provider", vision_helper.DEFAULT_VISION_PROVIDER)
                ),
                "vision_base_url": vision_helper.validate_vision_base_url(data.get("vision_base_url", "")),
                "vision_model": vision_helper.validate_vision_model(data.get("vision_model", "")),
                "vision_api_key": vision_helper.validate_vision_api_key(data.get("vision_api_key", "")),
                "mtime_ns": mt_ns,
                "size": fsize,
            }
            with s._PROFILE_CACHE_LOCK:
                s._PROFILE_CACHE.update(updates)
    except (OSError, RuntimeError) as exc:
        s.logger.debug("Security profile cache refresh skipped: %s", exc)

    clear_l3 = False
    with s._PROFILE_CACHE_LOCK:
        prof = str(s._PROFILE_CACHE["profile"])
        lease_until = float(s._PROFILE_CACHE.get("lease_until", 0.0))
        allow_copy = list(s._PROFILE_CACHE["l2_allowlist"])
        if lease_until > time.time():
            prof = "L3"
        elif lease_until > 0:
            s._PROFILE_CACHE["lease_until"] = 0.0
            clear_l3 = True
    if clear_l3:
        # Lease expired: clear it once in config.json so UI/status stays accurate
        try:
            def _clear_l3(data: dict[str, Any]) -> bool:
                if float(data.get("l3_lease_until", 0) or 0) > 0:
                    data["l3_lease_until"] = 0
                    return True
                return False
            s._update_config_atomic(_clear_l3)
        except Exception as exc:
            s.logger.warning("Failed to clear expired L3 lease: %s", exc)
    return prof, allow_copy


def _is_writes_paused() -> bool:
    s = _srv()
    s._get_security_state()
    with s._PROFILE_CACHE_LOCK:
        return bool(s._PROFILE_CACHE.get("writes_paused", False))


def _current_session_key() -> str:
    s = _srv()
    sid = (s._CURRENT_SESSION_ID.get() or "").strip()
    if sid:
        return f"sid:{sid}"
    cid_var = getattr(s, "_CURRENT_CLIENT_ID", None)
    cid = (cid_var.get() or "").strip() if cid_var is not None else ""
    return f"cid:{cid}" if cid else "local:default"


def _get_session_ro_lock(*, touch: bool = False) -> dict[str, Any] | None:
    s = _srv()
    key = s._current_session_key()
    now = time.time()
    with s._SESSION_RO_LOCK:
        entry = s._SESSION_READONLY_LOCKS.get(key)
        if not entry:
            return None
        if float(entry.get("expires_at", 0.0)) <= now:
            s._SESSION_READONLY_LOCKS.pop(key, None)
            return None
        if touch:
            ttl = float(entry.get("ttl_sec", 1800.0) or 1800.0)
            entry["expires_at"] = now + ttl
            entry["last_seen"] = now
        return dict(entry)


def _check_mutation_blocked(action_label: str, detail: str = "") -> str | None:
    """Unified write/exec fence: checks global writes_paused AND per-session Hard Read-Only Lock."""
    s = _srv()
    if s._is_writes_paused():
        s._audit(f"{action_label}_BLOCKED", f"writes_paused {detail}".strip())
        return "Blocked (Emergency Write Pause): writes/exec are currently paused in WinControl tray."
    lock = s._get_session_ro_lock(touch=False)
    if lock:
        rem = max(1, int(float(lock["expires_at"]) - time.time()))
        reason = str(lock.get("reason", "") or "")
        r_tag = f" reason={reason}" if reason else ""
        s._audit(f"{action_label}_BLOCKED", f"session_readonly_lock {detail}".strip())
        return (
            f"Blocked (Session Read-Only Lock, {rem}s remaining{r_tag}): "
            "this MCP session is locked in read-only planning/review mode. "
            "Call `win_session_mode(action='request_unlock', reason=...)` for explicit desktop approval before mutating."
        )
    return None


def _set_writes_paused(paused: bool) -> bool:
    s = _srv()
    val = bool(paused)
    try:
        def _set_pause(data: dict[str, Any]) -> bool:
            data["writes_paused"] = val
            return True
        if s._update_config_atomic(_set_pause):
            with s._PROFILE_CACHE_LOCK:
                s._PROFILE_CACHE["writes_paused"] = val
    except Exception as exc:
        s.logger.warning("Failed to persist writes_paused=%s: %s", val, exc)
    s._audit("writes_paused", f"paused={val}")
    s._bump_clients_version()
    return val


def _get_vision_cfg() -> dict[str, str]:
    s = _srv()
    s._get_security_state()
    with s._PROFILE_CACHE_LOCK:
        return {
            "vision_provider": str(s._PROFILE_CACHE.get("vision_provider", vision_helper.DEFAULT_VISION_PROVIDER)),
            "vision_base_url": str(s._PROFILE_CACHE.get("vision_base_url", "")),
            "vision_model": str(s._PROFILE_CACHE.get("vision_model", "")),
            "vision_api_key": str(s._PROFILE_CACHE.get("vision_api_key", "")),
        }


def _get_ui_remote_state() -> str:
    """Return effective UI Remote state ('off' | 'observe' | 'control') with lease expiry & L0 cap."""
    s = _srv()
    prof, _ = s._get_security_state()
    clear_ui = False
    with s._PROFILE_CACHE_LOCK:
        lease_until = float(s._PROFILE_CACHE.get("ui_remote_lease_until", 0.0))
        mode = str(s._PROFILE_CACHE.get("ui_remote_mode", "off"))
        if lease_until > time.time():
            mode = "control"
        elif lease_until > 0:
            s._PROFILE_CACHE["ui_remote_lease_until"] = 0.0
            s._PROFILE_CACHE["ui_remote_mode"] = "off"
            mode = "off"
            clear_ui = True
    if clear_ui:
        try:
            def _clear_ui_lease(data: dict[str, Any]) -> bool:
                if float(data.get("ui_remote_lease_until", 0) or 0) > 0 or data.get("ui_remote_mode") == "control":
                    data["ui_remote_lease_until"] = 0
                    data["ui_remote_mode"] = "off"
                    return True
                return False
            s._update_config_atomic(_clear_ui_lease)
        except Exception as exc:
            s.logger.warning("Failed to clear expired UI remote lease: %s", exc)
    if prof == "L0" and mode == "control":
        return "observe"
    return mode if mode in {"off", "observe", "control"} else "off"


def _request_desktop_approval(tool: str, detail: str, timeout_sec: float = 30.0) -> tuple[bool, str]:
    """Wait up to timeout_sec for the local desktop tray UI to approve/deny an elevated action."""
    s = _srv()
    with s._PROFILE_CACHE_LOCK:
        allow_interactive = bool(s._PROFILE_CACHE.get("interactive_approval", True))
    if not allow_interactive:
        return False, "interactive approval disabled"
    req_id = f"apr_{uuid.uuid4().hex[:8]}"
    req_file = s.APPROVAL_DIR / f"{req_id}.json"
    client_lbl = s._current_client_label()
    payload = {
        "id": req_id,
        "tool": tool,
        "client": client_lbl,
        "detail": detail[:500],
        "status": "pending",
        "created_at": time.time(),
    }
    fs_atomic.atomic_write_json(req_file, payload, indent=None, retries=3)
    s._audit("approval_requested", f"id={req_id} tool={tool} detail={detail[:120]}")

    deadline = time.time() + timeout_sec
    poll_err_logged = False
    try:
        while time.time() < deadline:
            try:
                cur = json.loads(req_file.read_text(encoding="utf-8"))
                st = cur.get("status", "pending")
                if st in ("allow_once", "allow_lease_15m", "allow_ui_lease_15m"):
                    if st == "allow_lease_15m":
                        def _grant_l3(data: dict[str, Any]) -> bool:
                            data["l3_lease_until"] = time.time() + 900
                            return True
                        s._update_config_atomic(_grant_l3)
                    elif st == "allow_ui_lease_15m":
                        def _grant_ui(data: dict[str, Any]) -> bool:
                            data["ui_remote_mode"] = "control"
                            data["ui_remote_lease_until"] = time.time() + 900
                            return True
                        s._update_config_atomic(_grant_ui)
                    s._audit("approval_granted", f"id={req_id} decision={st}")
                    return True, st
                if st == "deny":
                    s._audit("approval_denied", f"id={req_id}")
                    return False, "Denied by desktop user"
            except FileNotFoundError:
                break
            except Exception as exc:
                if not poll_err_logged:
                    poll_err_logged = True
                    s.logger.warning("Approval poll read error for %s: %s", req_id, exc)
            time.sleep(0.25)
        s._audit("approval_timeout", f"id={req_id}")
        return False, "Approval timed out (30s) with no desktop confirmation"
    finally:
        req_file.unlink(missing_ok=True)


def _is_under_root(target: Path, root: Path) -> bool:
    return redaction._is_under_root(target, root)


def _is_safe_temp_delegate_root(target: Path) -> bool:
    """Return True if `target` is a concrete project directory eligible for a task-scoped temporary pass."""
    return redaction.is_safe_temp_delegate_root(target)


def is_safe_output_dir(target: Path, *, app_dir: Path | None = None) -> bool:
    """Validate an image output directory path (does NOT require target to exist yet)."""
    return redaction.is_safe_output_dir(target, app_dir=app_dir)


def _is_auto_temp_pass_enabled() -> bool:
    """Hot-read `delegate.auto_temp_pass` from config.json (default True for ergonomic global-switch UX)."""
    s = _srv()
    try:
        cfg_now = s._load_config()
        dcfg = cfg_now.get("delegate")
        if isinstance(dcfg, dict) and "auto_temp_pass" in dcfg:
            return bool(dcfg.get("auto_temp_pass"))
        return True
    except Exception:
        return True


def _is_host_agent_global_enabled(host_agent: str) -> bool:
    """Return True only when the caller host agent has its global Skill switch turned ON.

    For known 5 global-capable hosts (antigravity/codex/claude/trae/workbuddy), requires that exact
    host's global SKILL.md to exist. For generic `cli`/`mcp_bridge`, requires at least one global switch ON.
    """
    home = Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME", "").strip() or (home / ".codex"))
    trae_home = home / ".trae-cn"
    if not trae_home.exists() and (home / ".trae").exists():
        trae_home = home / ".trae"
    wb_home = home / ".workbuddy"
    skill_map: dict[str, Path] = {
        "antigravity": home / ".gemini" / "config" / "skills" / "wincontrol" / "SKILL.md",
        "codex": codex_home / "skills" / "wincontrol" / "SKILL.md",
        "claude": home / ".claude" / "skills" / "wincontrol" / "SKILL.md",
        "trae": trae_home / "skills" / "wincontrol" / "SKILL.md",
        "workbuddy": wb_home / "skills" / "wincontrol" / "SKILL.md",
    }
    ag = (host_agent or "").strip().lower()
    if ag in skill_map:
        return skill_map[ag].is_file()
    return any(p.is_file() for p in skill_map.values())


def _effective_allowed_roots() -> list[Path]:
    """Return configured ALLOWED_ROOTS plus active worktrees and optional task-scoped temp-pass cwds (only when global switch is ON)."""
    s = _srv()
    roots = list(s.ALLOWED_ROOTS)
    try:
        for wp_str in s.TASK_BUS.get_active_worktree_paths():
            wp = Path(wp_str).resolve()
            if wp.exists() and wp not in roots:
                roots.append(wp)
    except Exception as exc:
        s.logger.debug("Active worktree root lookup failed: %s", exc)
    if s._is_auto_temp_pass_enabled():
        try:
            entries = (
                s.TASK_BUS.get_active_delegate_temp_pass_entries()
                if hasattr(s.TASK_BUS, "get_active_delegate_temp_pass_entries")
                else [("cli", c) for c in s.TASK_BUS.get_active_delegate_cwds()]
            )
            for host_ag, cwd_str in entries:
                if not s._is_host_agent_global_enabled(host_ag):
                    continue
                cp = Path(cwd_str).resolve()
                if s._is_safe_temp_delegate_root(cp) and cp not in roots:
                    roots.append(cp)
        except Exception as exc:
            s.logger.debug("Temp-pass root lookup failed: %s", exc)
    return roots


def _is_delegate_enabled() -> bool:
    """Hot-read `delegate.enabled` from config.json (default False for fail-closed safety)."""
    s = _srv()
    try:
        cfg_now = s._load_config()
        dcfg = cfg_now.get("delegate")
        if isinstance(dcfg, dict):
            return bool(dcfg.get("enabled", False))
    except Exception as exc:
        s.logger.debug("Failed reading delegate.enabled: %s", exc)
    return False


def _is_beta_loop_enabled() -> bool:
    """Hot-read `delegate.beta_loop_enabled` from config.json (default False for fail-closed Beta isolation)."""
    s = _srv()
    try:
        cfg_now = s._load_config()
        dcfg = cfg_now.get("delegate")
        if isinstance(dcfg, dict):
            return bool(dcfg.get("beta_loop_enabled", False))
    except Exception as exc:
        s.logger.debug("Failed reading delegate.beta_loop_enabled: %s", exc)
    return False


def _check_readonly_loop_guard(tool_name: str, target_path: Path | None) -> str:
    """Block mutating/exec tools inside active `web_readonly` Beta loop workspaces (no new MCP tool needed)."""
    if target_path is None:
        return ""
    s = _srv()
    try:
        ro_roots = s.TASK_BUS.get_active_readonly_loop_roots()
        if not ro_roots:
            return ""
        tp = target_path.resolve()
        for r_str in ro_roots:
            r_res = Path(r_str).resolve()
            if s._is_under_root(tp, r_res):
                return (
                    f"Blocked (Beta loop web_readonly): `{tool_name}` is disabled inside '{r_res}' "
                    "while a read-only dual-brain loop Web turn is active. "
                    "Use read-only tools (win_read/win_search/win_outline/win_git status|diff|log) "
                    "and return structured suggestions for the local agent to apply and verify."
                )
    except Exception as exc:
        s.logger.debug("Readonly loop guard evaluation error: %s", exc)
    return ""


def _set_delegate_enabled(enabled: bool) -> bool:
    s = _srv()
    val = bool(enabled)

    def _toggle(data: dict[str, Any]) -> bool:
        dcfg = data.setdefault("delegate", {})
        if not isinstance(dcfg, dict):
            dcfg = {}
            data["delegate"] = dcfg
        dcfg["enabled"] = val
        return True

    s._update_config_atomic(_toggle)
    s._audit("delegate_mode_toggle", f"enabled={val}")
    return val


def _check_task_write_fences(fp: Path) -> tuple[bool, str]:
    """Enforce active delegate task write fences ONLY for files inside that task's cwd."""
    s = _srv()
    try:
        fp_res = fp.resolve()
        fences = s.TASK_BUS.get_active_write_fences()
        for f in fences:
            cwd = f.get("cwd", "")
            if not cwd:
                continue
            cwd_res = Path(cwd).resolve()
            if not s._is_under_root(fp_res, cwd_res):
                continue
            ok, msg = task_bus.check_write_fence(
                fp_res, cwd_res, allow_write=f.get("allow_write", []), forbid_write=f.get("forbid_write", [])
            )
            if not ok:
                return False, msg
    except Exception as exc:
        s.logger.debug("Task write fence evaluation error: %s", exc)
    return True, ""


def _safe_path(user_path: str) -> Path:
    s = _srv()
    raw = (user_path or ".").strip()
    if "\x00" in raw:
        raise PermissionError("Path contains NUL byte")

    # Reject NTFS Alternate Data Streams (e.g. foo.txt:hidden) & Windows trailing dot/space ambiguity
    raw_norm = raw.replace("/", "\\")
    raw_segments = [seg for seg in raw_norm.split("\\") if seg]
    for idx, seg in enumerate(raw_segments):
        if ":" in seg:
            # Allow only a Windows drive prefix like "D:" as the first segment
            if not (idx == 0 and len(seg) == 2 and seg[0].isalpha() and seg[1] == ":"):
                raise PermissionError(f"NTFS alternate data stream / colon syntax forbidden: {seg}")
        if seg not in (".", "..") and (seg.endswith(".") or seg.endswith(" ")):
            raise PermissionError(f"Trailing dot or space in path segment forbidden: {seg!r}")
        if seg.lower() in SENSITIVE_DIRS:
            raise PermissionError(f"Access denied to sensitive directory: {seg}")

    p = Path(raw)
    if not p.is_absolute():
        p = s.DEFAULT_ROOT / p

    eff_roots = s._effective_allowed_roots()

    # Check symlink/junction traversal strictly INSIDE allowed roots (never penalize mount/junction ancestors above root)
    matched_root_raw: Path | None = None
    try:
        p_abs = Path(os.path.abspath(str(p)))
        for root in eff_roots:
            if s._is_under_root(p_abs, root):
                matched_root_raw = root
                break
    except OSError:
        matched_root_raw = None

    if matched_root_raw is not None:
        rel_parts = p_abs.relative_to(matched_root_raw).parts
        cur = matched_root_raw
        for part in rel_parts:
            cur = cur / part
            if part.lower() in SENSITIVE_DIRS:
                raise PermissionError(f"Access denied to sensitive directory: {part}")
            try:
                if cur.is_symlink():
                    link_target = cur.resolve()
                    if not any(s._is_under_root(link_target, r) for r in eff_roots):
                        raise PermissionError(f"Symlink/junction escapes allowed workspace roots: {part}")
            except OSError:
                pass

    resolved = p.resolve()

    if not any(s._is_under_root(resolved, root) for root in eff_roots):
        raise PermissionError(f"Path outside allowed workspace roots: {resolved}")

    if s._is_under_root(resolved, s.BASE_DIR):
        raise PermissionError(f"Access denied to WinControl_MCP internal directory: {resolved}")

    for part in resolved.parts:
        if part.lower() in SENSITIVE_DIRS:
            raise PermissionError(f"Access denied to sensitive directory: {part}")

    if resolved == s.CONFIG_PATH.resolve() or s._is_sensitive_filename(resolved.name):
        raise PermissionError(f"Access denied to protected credential file: {resolved.name}")

    ok_red, red_reason = s.REDACTOR.check_file_access(resolved)
    if not ok_red:
        raise PermissionError(red_reason)

    return resolved


def _clean_terminal_output(text: str) -> str:
    """Strip ANSI color escapes and collapse carriage-return progress bar spam."""
    normalized = text.replace("\r\n", "\n")
    cleaned_lines: list[str] = []
    for raw_line in normalized.split("\n"):
        if "\r" in raw_line:
            parts = [p for p in raw_line.split("\r") if p]
            raw_line = parts[-1] if parts else ""
        cleaned_lines.append(ANSI_ESCAPE_RE.sub("", raw_line))
    return "\n".join(cleaned_lines)


def _scrub_secrets(text: str) -> str:
    """Redact common API/OAuth/private-key secrets before returning terminal or OCR output."""
    s = _srv()
    out = text
    with s._PROFILE_CACHE_LOCK:
        v_key = str(s._PROFILE_CACHE.get("vision_api_key", "") or "")
    for literal in (s.BEARER_TOKEN, s.CF_TUNNEL_TOKEN, v_key):
        if literal and len(literal) >= 12 and literal in out:
            out = out.replace(literal, "[REDACTED]")
    for pat in SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _redact_log_text(text: str) -> str:
    """Scrub tokens, path-secret segments, and transfer query tokens from service logs."""
    s = _srv()
    out = s._scrub_secrets(text)
    out = _PATH_SECRET_RE.sub(r"\1[REDACTED]\2", out)
    out = _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", out)
    return out


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return _srv()._redact_log_text(super().format(record))


class _AccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if isinstance(args, tuple) and len(args) >= 5:
                if str(args[2]) in ("/health", "/_internal/clients", "/_internal/delegate/tasks") and int(args[4]) == 200:
                    return False
        except Exception:
            pass
        return True


class _McpNoiseFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.WARNING and record.getMessage() == "Terminating session: None":
            return False
        return True


def _configure_server_logging() -> None:
    s = _srv()
    handler = RotatingFileHandler(
        s.LOG_DIR / "server.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=1,
        encoding="utf-8",
    )
    handler.setFormatter(_RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("uvicorn.access").addFilter(_AccessLogFilter())
    logging.getLogger("mcp.server.streamable_http").addFilter(_McpNoiseFilter())
    for noisy in ("httpx", "httpcore", "watchfiles"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    def _log_unhandled(exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_val, exc_tb)
            return
        s.logger.critical("Unhandled exception", exc_info=(exc_type, exc_val, exc_tb))

    def _log_thread_unhandled(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        s.logger.critical(
            "Unhandled exception in thread %s",
            getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _log_unhandled
    threading.excepthook = _log_thread_unhandled


def _l2_unsafe_arg_reason(exe: str, args: list[str]) -> str | None:
    """Return a human-readable reason if allowlisted executable args can bypass sandbox/approval."""
    if exe == "rg":
        for a in args:
            al = a.lower()
            if al in {"--pre", "--pre-glob"} or al.startswith(("--pre=", "--pre-glob=")):
                return "ripgrep --pre preprocessor"
    elif exe == "git":
        unsafe_prefixes = (
            "--exec",
            "-c",
            "--upload-pack",
            "--receive-pack",
            "--ext-diff",
            "--textconv",
            "--output",
            "--git-dir",
            "--work-tree",
        )
        for a in args:
            if a.lower().startswith(unsafe_prefixes):
                return f"git dangerous flag ({a.split('=', 1)[0]})"
    elif exe in {"py", "python"}:
        rest = args[1:] if (exe == "py" and args and args[0] == "-3") else args
        for a in rest:
            if a == "-c" or a.startswith("-c"):
                return "inline python (-c)"
    elif exe == "adb":
        joined = " ".join(args)
        if adb_bridge.SU_SHELL_RE.search(joined):
            return "adb root shell ('su'/'magisk')"
        for pat in adb_bridge.DANGEROUS_ADB_SHELL_PATTERNS:
            if pat.search(joined):
                return "adb destructive shell command"
        rest = args[2:] if (len(args) >= 2 and args[0] == "-s") else args
        if rest and rest[0].lower() == "logcat" and "-d" not in rest:
            return "blocking adb logcat without -d"
    return None


def _split_semicolon_segments(cmd_str: str) -> list[str] | None:
    """Split cmd_str on unquoted ';' while rejecting empty/excessive chains."""
    segs: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for ch in cmd_str:
        if quote:
            if ch == quote:
                quote = None
            buf.append(ch)
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == ";":
            part = "".join(buf).strip()
            if not part:
                return None
            segs.append(part)
            buf = []
        else:
            buf.append(ch)
    if quote is not None:
        return None
    tail = "".join(buf).strip()
    if not tail:
        return None
    segs.append(tail)
    return segs if 1 <= len(segs) <= 6 else None


def _try_readonly_single(seg: str) -> list[str] | None:
    """Return safe argv if a single non-chained segment is strictly read-only."""
    s_mod = _srv()
    s = seg.strip()
    if not s:
        return None

    # Fixed no-arg read-only PowerShell/system queries (never interpolate user input)
    fixed_map: dict[str, list[str]] = {
        "whoami": ["whoami.exe"],
        "hostname": ["hostname.exe"],
        "get-date": ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Get-Date"],
        "get-location": ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "(Get-Location).Path"],
        "pwd": ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "(Get-Location).Path"],
        "$psversiontable.psversion": ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "$PSVersionTable.PSVersion.ToString()"],
        "$psversiontable.psversion.tostring()": ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "$PSVersionTable.PSVersion.ToString()"],
    }
    sl = s.lower()
    if sl in fixed_map:
        return fixed_map[sl]

    if SHELL_META_RE.search(s):
        return None
    try:
        tokens = shlex.split(s, posix=False)
    except ValueError:
        return None
    if not tokens:
        return None

    clean = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t for t in tokens]
    exe = Path(clean[0]).stem.lower()
    args = clean[1:]

    if s_mod._l2_unsafe_arg_reason(exe, args):
        return None

    if exe == "where" and len(args) == 1 and re.fullmatch(r"[A-Za-z0-9._-]+", args[0]):
        return ["where.exe", args[0]]
    if exe in {"node", "npm"} and args in (["-v"], ["--version"]):
        return clean
    if exe == "dotnet" and args in (["--version"], ["--info"]):
        return clean
    if exe == "go" and args == ["version"]:
        return clean
    if exe in {"cargo", "rustc"} and args in (["-V"], ["--version"]):
        return clean
    if exe == "java" and args == ["-version"]:
        return clean
    if exe == "adb":
        adb_exe = adb_bridge.resolve_adb_exe(s_mod._load_config())
        if not adb_exe:
            return None
        rest = args[2:] if (len(args) >= 2 and args[0] == "-s") else args
        if rest in (["devices"], ["devices", "-l"], ["version"], ["get-state"], ["get-serialno"]):
            clean[0] = adb_exe
            return clean
        if rest and rest[0] == "logcat" and "-d" in rest and not any(t in {"-c", "--clear", "-f", "-r", "-n"} or t.startswith("-f") for t in rest):
            clean[0] = adb_exe
            return clean
        if rest and rest[0] == "getprop":
            clean[0] = adb_exe
            return clean
        if len(rest) >= 2 and rest[0] == "shell" and rest[1] in {"dumpsys", "getprop"}:
            clean[0] = adb_exe
            return clean
        return None
    if exe == "rg" and s_mod.RG_PATH:
        clean[0] = s_mod.RG_PATH
        return clean
    if exe == "git" and args and args[0].lower() in {"status", "diff", "log", "show", "branch", "rev-parse"}:
        return clean
    if exe in {"py", "python"}:
        rest = args[1:] if (exe == "py" and args and args[0] == "-3") else args
        if rest in (["--version"], ["-V"]):
            return clean
    if exe == "ffprobe":
        return clean
    if exe == "ffmpeg" and args and args[0].lower() in {"-version", "-formats", "-codecs"}:
        return clean
    return None


def _try_readonly_auto_exec(cmd_str: str) -> list[list[str]] | None:
    """Return list of safe argvs if every ';'-separated segment is strictly read-only."""
    s = _srv()
    if _READONLY_CHAIN_UNSAFE_RE.search(cmd_str):
        return None
    segs = s._split_semicolon_segments(cmd_str)
    if not segs:
        return None
    argvs: list[list[str]] = []
    for seg in segs:
        argv = s._try_readonly_single(seg)
        if argv is None:
            return None
        argvs.append(argv)
    return argvs


def _run_readonly_chain(argvs: list[list[str]], work_dir: Path, cmd_label: str, wait_sec: int) -> str:
    """Execute 1 or more validated read-only argvs without a shell."""
    s = _srv()
    if len(argvs) == 1:
        return s._launch_managed_process(argvs[0], work_dir, cmd_label, wait_sec)

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    outputs: list[str] = []
    last_rc = 0
    for idx, argv in enumerate(argvs, 1):
        res = subprocess.run(
            argv,
            cwd=str(work_dir),
            capture_output=True,
            env=env,
            timeout=wait_sec,
            creationflags=s.CREATE_NO_WINDOW,
        )
        raw = (res.stdout or b"") + (res.stderr or b"")
        txt = s._scrub_secrets(s._clean_terminal_output(raw.decode("utf-8", errors="replace"))).strip()
        outputs.append(f"[{idx}] {' '.join(argv)}\n{txt}")
        last_rc = res.returncode
        if last_rc != 0:
            break
    joined = s._truncate_output("\n".join(outputs), s.MAX_OUTPUT_CHARS)
    return f"status=finished exit_code={last_rc} chain_steps={len(outputs)}/{len(argvs)}\n{joined}"


def _sign_transfer_token(rel_path: str, exp: int) -> str:
    s = _srv()
    secret = (s.BEARER_TOKEN or "local_fallback_key").encode("utf-8")
    msg = f"{rel_path}|{exp}".encode("utf-8")
    sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    payload = json.dumps({"p": rel_path, "e": exp, "s": sig}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def _verify_transfer_token(token: str) -> str:
    s = _srv()
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise PermissionError("Malformed transfer token")
    padded = token + "=" * (-len(token) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    obj = json.loads(raw)
    rel_path = str(obj["p"])
    exp = int(obj["e"])
    sig = str(obj["s"])
    if time.time() > exp:
        raise PermissionError("Transfer link expired")
    secret = (s.BEARER_TOKEN or "local_fallback_key").encode("utf-8")
    expected = hmac.new(secret, f"{rel_path}|{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise PermissionError("Invalid transfer signature")
    return rel_path


def _truncate_output(text: str, max_chars: int) -> str:
    s = _srv()
    text, red_count = s.REDACTOR.redact_text(text)
    suffix = f"\n[redacted {red_count} secret(s)]" if red_count > 0 else ""
    budget = max(256, max_chars - len(suffix))
    if len(text) <= budget:
        return text + suffix
    head = budget // 2 - 40
    tail = budget - head - 80
    omitted = len(text) - head - tail
    return f"{text[:head]}\n\n... [{omitted} chars omitted] ...\n\n{text[-tail:]}{suffix}"
