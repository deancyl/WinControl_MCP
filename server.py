"""WinControl_MCP v0.3.11: Unified Duplex Windows MCP server for remote Gemini Web Task control & local agent delegation."""

from __future__ import annotations

import ast
import base64
from concurrent.futures import ThreadPoolExecutor
import contextvars
import copy
import datetime
import difflib
import fnmatch
import hashlib
import hmac
from html.parser import HTMLParser
import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fs_atomic

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("WINCONTROL_CONFIG", str(BASE_DIR / "config.json")))
LOG_DIR = BASE_DIR / ".logs"
APPROVAL_DIR = LOG_DIR / "approvals"
CHECKPOINT_DIR = BASE_DIR / ".checkpoints"
AUDIT_LOG = BASE_DIR / "audit.log"
LOG_DIR.mkdir(parents=True, exist_ok=True)
APPROVAL_DIR.mkdir(parents=True, exist_ok=True)

# Redirect None stdout/stderr under pythonw.exe BEFORE importing mcp/uvicorn so StreamHandler never binds None.
# Use os.devnull so we never hold a second open Windows handle on server.log that blocks RotatingFileHandler rollover.
if sys.stdout is None or sys.stderr is None:
    _null_stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = _null_stream
    if sys.stderr is None:
        sys.stderr = _null_stream

logger = logging.getLogger("wincontrol")

import psutil
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ImageContent, TextContent, ToolAnnotations
from starlette.responses import FileResponse, JSONResponse, Response

import adb_bridge
import checkpoints
import desktop_remote
import log_compactor
import redaction
import loop_bus
import task_bus
import vision_helper

CHECKPOINT_STORE = checkpoints.CheckpointStore(CHECKPOINT_DIR)
RUNTIME_DIR = BASE_DIR / ".runtime"


_CFG_CACHE = fs_atomic.CachedJsonFile(lambda: CONFIG_PATH, missing_raises=True)


def _load_config() -> dict[str, Any]:
    """Thread-safe hot-cached config loader keyed by (CONFIG_PATH, st_mtime_ns, st_size)."""
    return _CFG_CACHE.read()


def _invalidate_profile_cache() -> None:
    with _PROFILE_CACHE_LOCK:
        _PROFILE_CACHE["mtime_ns"] = -1
        _PROFILE_CACHE["size"] = -1


def _update_config_atomic(mutator: Any, *, retries: int = 3) -> bool:
    """Atomically mutate CONFIG_PATH using sibling temp + os.replace with WinError 32 retry."""
    changed = _CFG_CACHE.update(mutator, trailing_newline=True, retries=retries)
    if not changed:
        return False
    _invalidate_profile_cache()
    with _ALIASES_CACHE_LOCK:
        _ALIASES_CACHE["key"] = ("", -1, -1)
    return True


CFG = _load_config()
BIND_HOST: str = str(CFG.get("bind_host", "127.0.0.1"))
BIND_PORT: int = int(CFG.get("bind_port", 8767))
BEARER_TOKEN: str = str(CFG.get("bearer_token", ""))
CF_TUNNEL_TOKEN: str = str(CFG.get("cloudflare_tunnel_token", ""))
DEFAULT_ROOT: Path = Path(CFG.get("default_root", r"D:\Google\Gemini_Web")).resolve()
ALLOWED_ROOTS: list[Path] = [Path(p).resolve() for p in CFG.get("allowed_roots", [str(DEFAULT_ROOT)])]
REDACTOR = redaction.SecretRedactor.from_config(CFG)
TASK_BUS = task_bus.TaskBus(RUNTIME_DIR, redactor=REDACTOR)
LOOP_BUS = loop_bus.LoopBus(RUNTIME_DIR, redactor=REDACTOR)

_BUNDLED_RG = BASE_DIR / "bin" / "rg.exe"
RG_PATH: str = (
    str(_BUNDLED_RG)
    if _BUNDLED_RG.is_file()
    else (str(CFG.get("rg_path", "")).strip() or (shutil.which("rg") or ""))
)
MAX_SYNC_TIMEOUT: int = max(5, min(int(CFG.get("max_sync_timeout_sec", 45)), 60))
MAX_OUTPUT_CHARS: int = max(2000, min(int(CFG.get("max_output_chars", 8000)), 16000))

CREATE_NO_WINDOW = 0x08000000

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

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE_OP = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
EXEC_OP = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)

DEFAULT_L2_ALLOWLIST = ["py", "python", "git", "ffmpeg", "ffprobe", "rg", "adb", "dotnet", "cargo"]
SHELL_META_RE = re.compile(r"[;&|`$><\r\n]")
_READONLY_CHAIN_UNSAFE_RE = re.compile(r"[&|`><\r\n]|[$]\(")

_AUDIT_LOCK = threading.Lock()
_AUDIT_HANDLER: RotatingFileHandler | None = None
_PROFILE_CACHE_LOCK = threading.Lock()
_PROFILE_CACHE: dict[str, Any] = {
    "mtime_ns": -1,
    "size": -1,
    "profile": str(CFG.get("security_profile", "L0" if CFG.get("read_only_mode", False) else "L3")).upper(),
    "l2_allowlist": [str(x).lower() for x in CFG.get("l2_allowlist", DEFAULT_L2_ALLOWLIST)],
    "ui_remote_mode": str(CFG.get("ui_remote_mode", "off")).strip().lower(),
    "ui_remote_lease_until": float(CFG.get("ui_remote_lease_until", 0) or 0),
    "writes_paused": bool(CFG.get("writes_paused", False)),
    "vision_provider": vision_helper.normalize_vision_provider(CFG.get("vision_provider", vision_helper.DEFAULT_VISION_PROVIDER)),
    "vision_base_url": vision_helper.validate_vision_base_url(CFG.get("vision_base_url", "")),
    "vision_model": vision_helper.validate_vision_model(CFG.get("vision_model", "")),
    "vision_api_key": vision_helper.validate_vision_api_key(CFG.get("vision_api_key", "")),
}


def _get_security_state() -> tuple[str, list[str]]:
    """Hot-reload security_profile (with timed L3 lease auto-fallback), l2_allowlist, writes_paused & vision cfg."""
    try:
        st = CONFIG_PATH.stat()
        mt_ns, fsize = st.st_mtime_ns, st.st_size
        with _PROFILE_CACHE_LOCK:
            need_reload = (mt_ns != _PROFILE_CACHE["mtime_ns"] or fsize != _PROFILE_CACHE.get("size", -1))
        if need_reload:
            data = _load_config()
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
            with _PROFILE_CACHE_LOCK:
                _PROFILE_CACHE.update(updates)
    except (OSError, RuntimeError) as exc:
        logger.debug("Security profile cache refresh skipped: %s", exc)

    clear_l3 = False
    with _PROFILE_CACHE_LOCK:
        prof = str(_PROFILE_CACHE["profile"])
        lease_until = float(_PROFILE_CACHE.get("lease_until", 0.0))
        allow_copy = list(_PROFILE_CACHE["l2_allowlist"])
        if lease_until > time.time():
            prof = "L3"
        elif lease_until > 0:
            _PROFILE_CACHE["lease_until"] = 0.0
            clear_l3 = True
    if clear_l3:
        # Lease expired: clear it once in config.json so UI/status stays accurate
        try:
            def _clear_l3(data: dict[str, Any]) -> bool:
                if float(data.get("l3_lease_until", 0) or 0) > 0:
                    data["l3_lease_until"] = 0
                    return True
                return False
            _update_config_atomic(_clear_l3)
        except Exception as exc:
            logger.warning("Failed to clear expired L3 lease: %s", exc)
    return prof, allow_copy


def _is_writes_paused() -> bool:
    _get_security_state()
    with _PROFILE_CACHE_LOCK:
        return bool(_PROFILE_CACHE.get("writes_paused", False))


_CURRENT_SESSION_ID: contextvars.ContextVar[str] = contextvars.ContextVar("_CURRENT_SESSION_ID", default="")
_SESSION_RO_LOCK = threading.Lock()
_SESSION_READONLY_LOCKS: dict[str, dict[str, Any]] = {}


def _current_session_key() -> str:
    sid = (_CURRENT_SESSION_ID.get() or "").strip()
    if sid:
        return f"sid:{sid}"
    cid = (_CURRENT_CLIENT_ID.get() or "").strip() if "_CURRENT_CLIENT_ID" in globals() else ""
    return f"cid:{cid}" if cid else "local:default"


def _get_session_ro_lock(*, touch: bool = False) -> dict[str, Any] | None:
    key = _current_session_key()
    now = time.time()
    with _SESSION_RO_LOCK:
        entry = _SESSION_READONLY_LOCKS.get(key)
        if not entry:
            return None
        if float(entry.get("expires_at", 0.0)) <= now:
            _SESSION_READONLY_LOCKS.pop(key, None)
            return None
        if touch:
            ttl = float(entry.get("ttl_sec", 1800.0) or 1800.0)
            entry["expires_at"] = now + ttl
            entry["last_seen"] = now
        return dict(entry)


def _check_mutation_blocked(action_label: str, detail: str = "") -> str | None:
    """Unified write/exec fence: checks global writes_paused AND per-session Hard Read-Only Lock."""
    if _is_writes_paused():
        _audit(f"{action_label}_BLOCKED", f"writes_paused {detail}".strip())
        return "Blocked (Emergency Write Pause): writes/exec are currently paused in WinControl tray."
    lock = _get_session_ro_lock(touch=False)
    if lock:
        rem = max(1, int(float(lock["expires_at"]) - time.time()))
        reason = str(lock.get("reason", "") or "")
        r_tag = f" reason={reason}" if reason else ""
        _audit(f"{action_label}_BLOCKED", f"session_readonly_lock {detail}".strip())
        return (
            f"Blocked (Session Read-Only Lock, {rem}s remaining{r_tag}): "
            "this MCP session is locked in read-only planning/review mode. "
            "Call `win_session_mode(action='request_unlock', reason=...)` for explicit desktop approval before mutating."
        )
    return None


def _workspace_notes_base_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
    return Path(local_app) / "WinControl_MCP" / "workspaces"


def _resolve_workspace_note_dir(work_dir: Path) -> tuple[Path, str, str]:
    """Compute an isolated external directory under %LOCALAPPDATA% keyed by git common dir + branch."""
    git_common = ""
    branch = "default"
    try:
        r_dir = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=CREATE_NO_WINDOW,
        )
        if r_dir.returncode == 0 and r_dir.stdout.strip():
            gd = Path(r_dir.stdout.strip())
            git_common = str((work_dir / gd).resolve() if not gd.is_absolute() else gd.resolve())
        r_br = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=CREATE_NO_WINDOW,
        )
        if r_br.returncode == 0 and r_br.stdout.strip():
            branch = r_br.stdout.strip()
    except Exception as exc:
        logger.debug("git branch detection fallback for notes: %s", exc)
    key_src = (git_common or str(work_dir.resolve())).lower()
    repo_hash = hashlib.sha256(key_src.encode("utf-8", errors="ignore")).hexdigest()[:12]
    branch_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", branch).strip("_")[:48] or "default"
    out_dir = _workspace_notes_base_dir() / repo_hash / branch_slug
    return out_dir, repo_hash, branch_slug


def _set_writes_paused(paused: bool) -> bool:
    val = bool(paused)
    try:
        def _set_pause(data: dict[str, Any]) -> bool:
            data["writes_paused"] = val
            return True
        if _update_config_atomic(_set_pause):
            with _PROFILE_CACHE_LOCK:
                _PROFILE_CACHE["writes_paused"] = val
    except Exception as exc:
        logger.warning("Failed to persist writes_paused=%s: %s", val, exc)
    _audit("writes_paused", f"paused={val}")
    _bump_clients_version()
    return val


def _get_vision_cfg() -> dict[str, str]:
    _get_security_state()
    with _PROFILE_CACHE_LOCK:
        return {
            "vision_provider": str(_PROFILE_CACHE.get("vision_provider", vision_helper.DEFAULT_VISION_PROVIDER)),
            "vision_base_url": str(_PROFILE_CACHE.get("vision_base_url", "")),
            "vision_model": str(_PROFILE_CACHE.get("vision_model", "")),
            "vision_api_key": str(_PROFILE_CACHE.get("vision_api_key", "")),
        }


def _get_ui_remote_state() -> str:
    """Return effective UI Remote state ('off' | 'observe' | 'control') with lease expiry & L0 cap."""
    prof, _ = _get_security_state()
    clear_ui = False
    with _PROFILE_CACHE_LOCK:
        lease_until = float(_PROFILE_CACHE.get("ui_remote_lease_until", 0.0))
        mode = str(_PROFILE_CACHE.get("ui_remote_mode", "off"))
        if lease_until > time.time():
            mode = "control"
        elif lease_until > 0:
            _PROFILE_CACHE["ui_remote_lease_until"] = 0.0
            _PROFILE_CACHE["ui_remote_mode"] = "off"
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
            _update_config_atomic(_clear_ui_lease)
        except Exception as exc:
            logger.warning("Failed to clear expired UI remote lease: %s", exc)
    if prof == "L0" and mode == "control":
        return "observe"
    return mode if mode in {"off", "observe", "control"} else "off"


def _current_client_label() -> str:
    cid = _CURRENT_CLIENT_ID.get()
    if not cid:
        return ""
    with _CLIENTS_LOCK:
        rec = _CLIENTS.get(cid)
        if rec is not None:
            acc, task, assigned = _effective_account_for(rec)
            if assigned:
                return f"{acc} / {task}" if task else acc
            return f"[专属] {rec.label}" if rec.is_named else rec.label
    return cid


def _request_desktop_approval(tool: str, detail: str, timeout_sec: float = 30.0) -> tuple[bool, str]:
    """Wait up to timeout_sec for the local desktop tray UI to approve/deny an elevated action."""
    with _PROFILE_CACHE_LOCK:
        allow_interactive = bool(_PROFILE_CACHE.get("interactive_approval", True))
    if not allow_interactive:
        return False, "interactive approval disabled"
    req_id = f"apr_{uuid.uuid4().hex[:8]}"
    req_file = APPROVAL_DIR / f"{req_id}.json"
    client_lbl = _current_client_label()
    payload = {
        "id": req_id,
        "tool": tool,
        "client": client_lbl,
        "detail": detail[:500],
        "status": "pending",
        "created_at": time.time(),
    }
    fs_atomic.atomic_write_json(req_file, payload, indent=None, retries=3)
    _audit("approval_requested", f"id={req_id} tool={tool} detail={detail[:120]}")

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
                        _update_config_atomic(_grant_l3)
                    elif st == "allow_ui_lease_15m":
                        def _grant_ui(data: dict[str, Any]) -> bool:
                            data["ui_remote_mode"] = "control"
                            data["ui_remote_lease_until"] = time.time() + 900
                            return True
                        _update_config_atomic(_grant_ui)
                    _audit("approval_granted", f"id={req_id} decision={st}")
                    return True, st
                if st == "deny":
                    _audit("approval_denied", f"id={req_id}")
                    return False, "Denied by desktop user"
            except FileNotFoundError:
                break
            except Exception as exc:
                if not poll_err_logged:
                    poll_err_logged = True
                    logger.warning("Approval poll read error for %s: %s", req_id, exc)
            time.sleep(0.25)
        _audit("approval_timeout", f"id={req_id}")
        return False, "Approval timed out (30s) with no desktop confirmation"
    finally:
        req_file.unlink(missing_ok=True)


def _audit(tool: str, detail: str) -> None:
    global _AUDIT_HANDLER
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cid = _CURRENT_CLIENT_ID.get()
    c_prefix = f"[{cid}] " if cid else ""
    msg = f"[{ts}] {c_prefix}{tool} | {detail}"
    with _AUDIT_LOCK:
        if _AUDIT_HANDLER is None or Path(_AUDIT_HANDLER.baseFilename) != AUDIT_LOG.resolve():
            if _AUDIT_HANDLER is not None:
                try:
                    _AUDIT_HANDLER.close()
                except OSError:
                    pass
            AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                AUDIT_LOG,
                maxBytes=5 * 1024 * 1024,
                backupCount=1,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            _AUDIT_HANDLER = handler
        rec = logging.LogRecord("audit", logging.INFO, "", 0, msg, (), None)
        _AUDIT_HANDLER.emit(rec)


def _human_size(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)}{unit}" if unit == "B" else f"{val:.1f}{unit}"
        val /= 1024.0
    return f"{n}B"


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
    try:
        cfg_now = _load_config()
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
    roots = list(ALLOWED_ROOTS)
    try:
        for wp_str in TASK_BUS.get_active_worktree_paths():
            wp = Path(wp_str).resolve()
            if wp.exists() and wp not in roots:
                roots.append(wp)
    except Exception as exc:
        logger.debug("Active worktree root lookup failed: %s", exc)
    if _is_auto_temp_pass_enabled():
        try:
            entries = (
                TASK_BUS.get_active_delegate_temp_pass_entries()
                if hasattr(TASK_BUS, "get_active_delegate_temp_pass_entries")
                else [("cli", c) for c in TASK_BUS.get_active_delegate_cwds()]
            )
            for host_ag, cwd_str in entries:
                if not _is_host_agent_global_enabled(host_ag):
                    continue
                cp = Path(cwd_str).resolve()
                if _is_safe_temp_delegate_root(cp) and cp not in roots:
                    roots.append(cp)
        except Exception as exc:
            logger.debug("Temp-pass root lookup failed: %s", exc)
    return roots


def _is_delegate_enabled() -> bool:
    """Hot-read `delegate.enabled` from config.json (default False for fail-closed safety)."""
    try:
        cfg_now = _load_config()
        dcfg = cfg_now.get("delegate")
        if isinstance(dcfg, dict):
            return bool(dcfg.get("enabled", False))
    except Exception as exc:
        logger.debug("Failed reading delegate.enabled: %s", exc)
    return False


def _is_beta_loop_enabled() -> bool:
    """Hot-read `delegate.beta_loop_enabled` from config.json (default False for fail-closed Beta isolation)."""
    try:
        cfg_now = _load_config()
        dcfg = cfg_now.get("delegate")
        if isinstance(dcfg, dict):
            return bool(dcfg.get("beta_loop_enabled", False))
    except Exception as exc:
        logger.debug("Failed reading delegate.beta_loop_enabled: %s", exc)
    return False


def _check_readonly_loop_guard(tool_name: str, target_path: Path | None) -> str:
    """Block mutating/exec tools inside active `web_readonly` Beta loop workspaces (no new MCP tool needed)."""
    if target_path is None:
        return ""
    try:
        ro_roots = TASK_BUS.get_active_readonly_loop_roots()
        if not ro_roots:
            return ""
        tp = target_path.resolve()
        for r_str in ro_roots:
            r_res = Path(r_str).resolve()
            if _is_under_root(tp, r_res):
                return (
                    f"Blocked (Beta loop web_readonly): `{tool_name}` is disabled inside '{r_res}' "
                    "while a read-only dual-brain loop Web turn is active. "
                    "Use read-only tools (win_read/win_search/win_outline/win_git status|diff|log) "
                    "and return structured suggestions for the local agent to apply and verify."
                )
    except Exception as exc:
        logger.debug("Readonly loop guard evaluation error: %s", exc)
    return ""


def _set_delegate_enabled(enabled: bool) -> bool:
    val = bool(enabled)

    def _toggle(data: dict[str, Any]) -> bool:
        dcfg = data.setdefault("delegate", {})
        if not isinstance(dcfg, dict):
            dcfg = {}
            data["delegate"] = dcfg
        dcfg["enabled"] = val
        return True

    _update_config_atomic(_toggle)
    _audit("delegate_mode_toggle", f"enabled={val}")
    return val


def _check_task_write_fences(fp: Path) -> tuple[bool, str]:
    """Enforce active delegate task write fences ONLY for files inside that task's cwd."""
    try:
        fp_res = fp.resolve()
        fences = TASK_BUS.get_active_write_fences()
        for f in fences:
            cwd = f.get("cwd", "")
            if not cwd:
                continue
            cwd_res = Path(cwd).resolve()
            if not _is_under_root(fp_res, cwd_res):
                continue
            ok, msg = task_bus.check_write_fence(
                fp_res, cwd_res, allow_write=f.get("allow_write", []), forbid_write=f.get("forbid_write", [])
            )
            if not ok:
                return False, msg
    except Exception as exc:
        logger.debug("Task write fence evaluation error: %s", exc)
    return True, ""


def _safe_path(user_path: str) -> Path:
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
        p = DEFAULT_ROOT / p

    eff_roots = _effective_allowed_roots()

    # Check symlink/junction traversal strictly INSIDE allowed roots (never penalize mount/junction ancestors above root)
    matched_root_raw: Path | None = None
    try:
        p_abs = Path(os.path.abspath(str(p)))
        for root in eff_roots:
            if _is_under_root(p_abs, root):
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
                    if not any(_is_under_root(link_target, r) for r in eff_roots):
                        raise PermissionError(f"Symlink/junction escapes allowed workspace roots: {part}")
            except OSError:
                pass

    resolved = p.resolve()

    if not any(_is_under_root(resolved, root) for root in eff_roots):
        raise PermissionError(f"Path outside allowed workspace roots: {resolved}")

    if _is_under_root(resolved, BASE_DIR):
        raise PermissionError(f"Access denied to WinControl_MCP internal directory: {resolved}")

    for part in resolved.parts:
        if part.lower() in SENSITIVE_DIRS:
            raise PermissionError(f"Access denied to sensitive directory: {part}")

    if resolved == CONFIG_PATH.resolve() or _is_sensitive_filename(resolved.name):
        raise PermissionError(f"Access denied to protected credential file: {resolved.name}")

    ok_red, red_reason = REDACTOR.check_file_access(resolved)
    if not ok_red:
        raise PermissionError(red_reason)

    return resolved


def _rel_display(p: Path) -> str:
    try:
        rel = p.relative_to(DEFAULT_ROOT)
        s = str(rel).replace("\\", "/")
        return "." if s == "." else s
    except ValueError:
        return str(p)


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
    out = text
    with _PROFILE_CACHE_LOCK:
        v_key = str(_PROFILE_CACHE.get("vision_api_key", "") or "")
    for literal in (BEARER_TOKEN, CF_TUNNEL_TOKEN, v_key):
        if literal and len(literal) >= 12 and literal in out:
            out = out.replace(literal, "[REDACTED]")
    for pat in SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


_PATH_SECRET_RE = re.compile(r"(/s/)[^/\s\"']+(/)")
_QUERY_TOKEN_RE = re.compile(r"([?&]token=)[^&\s\"']+")


def _redact_log_text(text: str) -> str:
    """Scrub tokens, path-secret segments, and transfer query tokens from service logs."""
    out = _scrub_secrets(text)
    out = _PATH_SECRET_RE.sub(r"\1[REDACTED]\2", out)
    out = _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", out)
    return out


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return _redact_log_text(super().format(record))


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
    handler = RotatingFileHandler(
        LOG_DIR / "server.log",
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
        logger.critical("Unhandled exception", exc_info=(exc_type, exc_val, exc_tb))

    def _log_thread_unhandled(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        logger.critical(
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

    if _l2_unsafe_arg_reason(exe, args):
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
        adb_exe = adb_bridge.resolve_adb_exe(_load_config())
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
    if exe == "rg" and RG_PATH:
        clean[0] = RG_PATH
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
    if _READONLY_CHAIN_UNSAFE_RE.search(cmd_str):
        return None
    segs = _split_semicolon_segments(cmd_str)
    if not segs:
        return None
    argvs: list[list[str]] = []
    for seg in segs:
        argv = _try_readonly_single(seg)
        if argv is None:
            return None
        argvs.append(argv)
    return argvs


def _run_readonly_chain(argvs: list[list[str]], work_dir: Path, cmd_label: str, wait_sec: int) -> str:
    """Execute 1 or more validated read-only argvs without a shell."""
    if len(argvs) == 1:
        return _launch_managed_process(argvs[0], work_dir, cmd_label, wait_sec)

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
            creationflags=CREATE_NO_WINDOW,
        )
        raw = (res.stdout or b"") + (res.stderr or b"")
        txt = _scrub_secrets(_clean_terminal_output(raw.decode("utf-8", errors="replace"))).strip()
        outputs.append(f"[{idx}] {' '.join(argv)}\n{txt}")
        last_rc = res.returncode
        if last_rc != 0:
            break
    joined = _truncate_output("\n".join(outputs), MAX_OUTPUT_CHARS)
    return f"status=finished exit_code={last_rc} chain_steps={len(outputs)}/{len(argvs)}\n{joined}"


def _sign_transfer_token(rel_path: str, exp: int) -> str:
    secret = (BEARER_TOKEN or "local_fallback_key").encode("utf-8")
    msg = f"{rel_path}|{exp}".encode("utf-8")
    sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    payload = json.dumps({"p": rel_path, "e": exp, "s": sig}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def _verify_transfer_token(token: str) -> str:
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
    secret = (BEARER_TOKEN or "local_fallback_key").encode("utf-8")
    expected = hmac.new(secret, f"{rel_path}|{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise PermissionError("Invalid transfer signature")
    return rel_path
def _truncate_output(text: str, max_chars: int) -> str:
    text, red_count = REDACTOR.redact_text(text)
    suffix = f"\n[redacted {red_count} secret(s)]" if red_count > 0 else ""
    budget = max(256, max_chars - len(suffix))
    if len(text) <= budget:
        return text + suffix
    head = budget // 2 - 40
    tail = budget - head - 80
    omitted = len(text) - head - tail
    return f"{text[:head]}\n\n... [{omitted} chars omitted] ...\n\n{text[-tail:]}{suffix}"


# ---------------------------------------------------------------------------
# Background Task Manager & Log Retention
# ---------------------------------------------------------------------------
@dataclass
class TaskRecord:
    task_id: str
    command: str
    cwd: str
    pid: int
    log_path: Path
    started_at: float
    proc: subprocess.Popen[bytes]
    cleanup_file: Path | None = None
    client_id: str = ""
    exit_code: int | None = None
    finished_at: float | None = None
    done_event: threading.Event = field(default_factory=threading.Event)
    cond: threading.Condition = field(default_factory=threading.Condition)
    bytes_written: int = 0


_TASKS: dict[str, TaskRecord] = {}
_TASKS_LOCK = threading.Lock()
MAX_RETAINED_TASKS = 50


def _prune_old_logs() -> None:
    cutoff = time.time() - 7 * 86400
    max_bytes = 5 * 1024 * 1024
    try:
        t_logs: list[tuple[float, Path]] = []
        for f in LOG_DIR.iterdir():
            if f.name.startswith("t_") and f.suffix == ".log":
                mtime = f.stat().st_mtime
                if mtime < cutoff:
                    f.unlink(missing_ok=True)
                else:
                    t_logs.append((mtime, f))
            elif f.name.startswith("_py_") and f.suffix == ".py":
                if f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)

        # Keep at most 100 most recent task logs
        if len(t_logs) > 100:
            t_logs.sort(key=lambda x: x[0], reverse=True)
            for _, old_f in t_logs[100:]:
                old_f.unlink(missing_ok=True)

        # Rotate cloudflared.log if >5MB (audit.log rotates automatically via RotatingFileHandler)
        cf_log = LOG_DIR / "cloudflared.log"
        if cf_log.is_file() and cf_log.stat().st_size > max_bytes:
            bak = cf_log.with_suffix(cf_log.suffix + ".1")
            try:
                bak.unlink(missing_ok=True)
                cf_log.replace(bak)
            except OSError:
                pass
    except OSError:
        pass


def _start_periodic_log_pruner(interval_sec: float = 3600.0) -> None:
    def _loop() -> None:
        while True:
            time.sleep(max(60.0, interval_sec))
            _prune_old_logs()

    threading.Thread(target=_loop, name="log-pruner", daemon=True).start()


def _prune_task_dict() -> None:
    with _TASKS_LOCK:
        if len(_TASKS) <= MAX_RETAINED_TASKS:
            return
        finished = sorted(
            [(tid, r) for tid, r in _TASKS.items() if r.exit_code is not None],
            key=lambda x: x[1].finished_at or x[1].started_at,
        )
        for tid, _ in finished[: max(0, len(_TASKS) - MAX_RETAINED_TASKS)]:
            _TASKS.pop(tid, None)


def _kill_process_tree(pid: int, proc: subprocess.Popen[bytes] | None = None) -> None:
    """Terminate a process and all its children on Windows with bounded wait."""
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass


def _pump_task_output(rec: TaskRecord) -> None:
    try:
        assert rec.proc.stdout is not None
        with rec.log_path.open("wb") as log_f:
            for chunk in iter(lambda: rec.proc.stdout.read(4096), b""):
                log_f.write(chunk)
                log_f.flush()
                with rec.cond:
                    rec.bytes_written += len(chunk)
                    rec.cond.notify_all()
    finally:
        rc = rec.proc.wait()
        if rec.cleanup_file is not None:
            rec.cleanup_file.unlink(missing_ok=True)
        with _TASKS_LOCK:
            rec.exit_code = rc
            rec.finished_at = time.time()
            rec.done_event.set()
        with rec.cond:
            rec.cond.notify_all()
        _prune_task_dict()


def _read_log_tail(log_path: Path, tail_lines: int = 50, max_chars: int = 6000) -> str:
    if not log_path.is_file():
        return ""
    raw = log_path.read_bytes().decode("utf-8", errors="replace")
    cleaned = _scrub_secrets(_clean_terminal_output(raw))
    lines = cleaned.splitlines()
    if len(lines) > tail_lines:
        omitted = len(lines) - tail_lines
        body = f"... ({omitted} earlier lines) ...\n" + "\n".join(lines[-tail_lines:])
    else:
        body = "\n".join(lines)
    return _truncate_output(body, max_chars)


def _utf8_safe_split_len(buf: bytes) -> int:
    """Trim trailing incomplete multi-byte UTF-8 sequence (at most 3 bytes) so byte cursors never split a char."""
    n = len(buf)
    if n == 0:
        return 0
    # Scan up to 3 trailing bytes to find a UTF-8 lead byte
    for back in range(1, min(4, n) + 1):
        b = buf[n - back]
        if b < 0x80:
            return n  # Ends on pure ASCII
        if (b & 0xC0) == 0xC0:
            # Lead byte found at n - back; compute expected sequence length
            if (b & 0xE0) == 0xC0:
                need = 2
            elif (b & 0xF0) == 0xE0:
                need = 3
            elif (b & 0xF8) == 0xF0:
                need = 4
            else:
                return n
            return n if back >= need else (n - back)
    return n


def _read_log_chunk_from_offset(
    log_path: Path,
    offset: int,
    *,
    max_bytes: int = 16384,
    max_chars: int = 6000,
) -> tuple[str, int, int]:
    """Read incremental cleaned output from raw file byte offset (strictly monotonic)."""
    if not log_path.is_file():
        return "", max(0, offset), 0
    total = log_path.stat().st_size
    start = max(0, min(int(offset), total))
    if start >= total:
        return "", start, total
    with log_path.open("rb") as f:
        f.seek(start)
        chunk = f.read(max_bytes)
    usable = _utf8_safe_split_len(chunk)
    # If we are at EOF and still have trailing invalid bytes, consume them so cursor doesn't stall
    if usable == 0 and start + len(chunk) >= total:
        usable = len(chunk)
    next_off = start + usable
    decoded = chunk[:usable].decode("utf-8", errors="replace")
    cleaned = _scrub_secrets(_clean_terminal_output(decoded))
    return _truncate_output(cleaned, max_chars), next_off, total


def _launch_managed_process(
    argv: list[str],
    work_dir: Path,
    label: str,
    wait_sec: int,
    cleanup_file: Path | None = None,
    compact: bool = False,
) -> str:
    task_id = f"t_{uuid.uuid4().hex[:8]}"
    log_path = LOG_DIR / f"{task_id}.log"

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    proc = subprocess.Popen(
        argv,
        cwd=str(work_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )

    rec = TaskRecord(
        task_id=task_id,
        command=label,
        cwd=str(work_dir),
        pid=proc.pid,
        log_path=log_path,
        started_at=time.time(),
        proc=proc,
        cleanup_file=cleanup_file,
        client_id=_CURRENT_CLIENT_ID.get(),
    )
    with _TASKS_LOCK:
        _TASKS[task_id] = rec

    t = threading.Thread(target=_pump_task_output, args=(rec,), daemon=True)
    t.start()
    _audit("win_exec", f"task={task_id} pid={proc.pid} cwd={_rel_display(work_dir)} cmd={label[:200]}")

    finished = rec.done_event.wait(timeout=wait_sec)
    if finished:
        if compact and log_path.is_file():
            raw = log_path.read_bytes().decode("utf-8", errors="replace")
            cleaned = _scrub_secrets(_clean_terminal_output(raw))
            out = log_compactor.compact_command_output(
                cleaned,
                int(rec.exit_code or 0),
                hint_cmd=label,
                max_chars=4500,
            )
        else:
            out = _read_log_tail(log_path, tail_lines=120, max_chars=6000)
        return f"status=finished exit_code={rec.exit_code} task_id={task_id}\n{out}"

    return (
        f"status=running task_id={task_id} pid={proc.pid} (exceeded {wait_sec}s sync wait; moved to background).\n"
        f"Use win_task_status(task_id='{task_id}', action='status', wait_sec=15, offset=0) for event-driven updates."
    )


# ---------------------------------------------------------------------------
# FastMCP Server & Tools
# ---------------------------------------------------------------------------
INSTRUCTIONS = (
    "Remote Windows workspace controller (v0.2.19, Antigravity-parity). Rules: "
    "1) Orient with win_list(depth=1) or win_search(queries=[...], mode='files'); if GEMINI.md / AGENTS.md / CLAUDE.md exists in the target folder, read and follow those project rules first; "
    "2) Batch code/doc structure checks with win_outline(paths=[...]), then read ranges via win_read_batch; "
    "3) Use win_edit(files=[...], dry_run=False, verify=..., rollback_on_fail=True) for atomic multi-file edits; "
    "4) Use win_exec(commands=[...], compact=True) to run multiple checks concurrently; "
    "5) Use win_git for full Git workflow (read-only status/diff/log/show/blame, safe stage/commit via stdin/restore with checkpoint, gated push/merge/reset); "
    "6) Use win_fs for mkdir/move/copy/recycle-bin delete, win_clipboard for desktop clipboard, win_fetch for local port/web GET; "
    "7) NEVER run pure sleep commands—poll background tasks with win_task_status(task_id=..., action='status', wait_sec=15, offset=0); "
    "8) For desktop/ADB UI, prefer win_ui_inspect / win_adb(ui_tree) first; screenshots include offline OCR text & clickable centers."
)

mcp = MCPServer(
    "WinControl",
    instructions=INSTRUCTIONS,
)


@mcp.tool(annotations=READ_ONLY)
def win_list(
    path: str = ".",
    depth: int = 1,
    dirs_only: bool = False,
    pattern: str = "",
    sort_by: str = "mtime",
    limit: int = 60,
) -> str:
    """List workspace directory contents (depth 1-4, auto-collapses large leaf folders)."""
    try:
        base = _safe_path(path)
        if not base.is_dir():
            return f"Directory not found: {path}"
        depth = max(1, min(int(depth), 4))
        limit = max(1, min(int(limit), 150))
        pat_low = pattern.strip().lower()
        base_parts = len(base.parts)
        entries: list[tuple[float, str, str]] = []

        _audit("win_list", f"path={_rel_display(base)} depth={depth} dirs_only={dirs_only}")

        for root, dirs, files in os.walk(base):
            cur = Path(root)
            rel_depth = len(cur.parts) - base_parts

            dirs[:] = sorted([d for d in dirs if d not in IGNORE_DIRS and d.lower() not in SENSITIVE_DIRS and not d.startswith("~$") and not (cur / d).is_symlink()])
            if rel_depth >= depth:
                dirs[:] = []

            kept_dirs: list[str] = []
            for d in dirs:
                dp = cur / d
                rel = _rel_display(dp)
                should_collapse = False
                child_files = 0
                child_bytes = 0
                has_subdir = False
                try:
                    with os.scandir(dp) as it:
                        for entry in it:
                            if entry.name.startswith("~$"):
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name not in IGNORE_DIRS:
                                    has_subdir = True
                            elif entry.is_file(follow_symlinks=False):
                                child_files += 1
                                child_bytes += entry.stat(follow_symlinks=False).st_size
                    if (not has_subdir and child_files > 25) or (d.endswith("_extracted") and child_files > 10):
                        should_collapse = True
                except OSError:
                    pass

                if not pat_low or pat_low in d.lower():
                    try:
                        mt = dp.stat().st_mtime
                    except OSError:
                        mt = 0.0
                    if should_collapse:
                        entries.append((mt, rel, f"D {rel}/ ({child_files} files, {_human_size(child_bytes)}, collapsed)"))
                    else:
                        entries.append((mt, rel, f"D {rel}/"))
                if not should_collapse:
                    kept_dirs.append(d)
            dirs[:] = kept_dirs

            if not dirs_only:
                for fn in sorted(files):
                    if fn.startswith("~$") or fn == ".DS_Store":
                        continue
                    fp = cur / fn
                    if fp.resolve() == CONFIG_PATH.resolve() or _is_sensitive_filename(fn):
                        continue
                    if pat_low and pat_low not in fn.lower():
                        continue
                    rel = _rel_display(fp)
                    try:
                        st = fp.stat()
                        ts = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M")
                        entries.append((st.st_mtime, rel, f"F {rel} ({_human_size(st.st_size)}, {ts})"))
                    except OSError:
                        entries.append((0.0, rel, f"F {rel}"))

        if sort_by == "name":
            entries.sort(key=lambda x: x[1].lower())
        else:
            entries.sort(key=lambda x: x[0], reverse=True)

        total = len(entries)
        shown = entries[:limit]
        lines = [item[2] for item in shown]
        if total > limit:
            lines.append(f"... ({total - limit} more entries truncated; pass subpath or pattern to narrow)")

        rule_files = [
            rf for rf in ("GEMINI.md", "AGENTS.md", "CLAUDE.md", ".cursorrules")
            if (base / rf).is_file() and not (base / rf).is_symlink()
        ]
        if rule_files:
            lines.insert(
                0,
                f"[Project Rules Detected] {', '.join(rule_files)} in {_rel_display(base)} — read and follow before editing.",
            )
        return "\n".join(lines) if lines else "(empty directory)"
    except Exception as exc:
        return f"Error: {exc}"


_GIT_RO_SUBCOMMANDS = {"status", "diff", "log", "show", "branch", "rev-parse"}


def _run_git_readonly(base: Path, pattern: str, max_results: int) -> str:
    tokens = shlex.split(pattern.strip())
    if not tokens:
        return "Error: git query cannot be empty"
    if tokens[0].lower() == "git":
        tokens = tokens[1:]
    if not tokens or tokens[0].lower() not in _GIT_RO_SUBCOMMANDS:
        return f"Blocked: git query only allows read-only subcommands {sorted(_GIT_RO_SUBCOMMANDS)}"
    for tok in tokens[1:]:
        low = tok.lower()
        if low.startswith(("--exec", "--ext-diff", "--output=", "-o")):
            return f"Blocked: disallowed git flag '{tok}'"
    res = subprocess.run(
        ["git", *tokens],
        cwd=str(base),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        creationflags=CREATE_NO_WINDOW,
    )
    out = _scrub_secrets((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
    lines = out.splitlines()
    cap = max(max_results * 3, 60)
    if len(lines) > cap:
        lines = lines[:cap] + [f"... ({len(lines) - cap} more lines)"]
    return _truncate_output("\n".join(lines), 4500) if lines else "(empty git output)"


_RG_LINE_FILE_RE = re.compile(r"^((?:[A-Za-z]:)?[^:]+):\d+:")


def _run_single_search(
    query: str,
    path: str = ".",
    glob: str = "",
    case_sensitive: bool = True,
    regex: bool = False,
    max_results: int = 25,
    qtype: str = "",
    mode: str = "content",
    sort_by: str = "path",
) -> str:
    if not query:
        return "Error: query cannot be empty"
    base = _safe_path(path)
    max_results = max(1, min(int(max_results), 50))
    qt = (qtype or ("regex" if regex else "text")).strip().lower()
    qm = (mode or "content").strip().lower()
    qs = (sort_by or "path").strip().lower()

    if qt == "git":
        return _run_git_readonly(base, query, max_results)

    if qt == "glob":
        matched: list[tuple[float, str]] = []
        if RG_PATH:
            cmd = [RG_PATH, "--files", "--glob", query]
            for ig in IGNORE_DIRS:
                cmd.extend(["--glob", f"!{ig}/**"])
            for sg in SENSITIVE_FILE_GLOBS:
                cmd.extend(["--glob", f"!{sg}"])
            cmd.extend(["--glob", "!~$*", str(base)])
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, creationflags=CREATE_NO_WINDOW)
            for ln in res.stdout.splitlines():
                fp = Path(ln.strip())
                if _is_sensitive_filename(fp.name):
                    continue
                try:
                    mt = fp.stat().st_mtime if qs == "mtime" else 0.0
                except OSError:
                    mt = 0.0
                matched.append((mt, _rel_display(fp)))
        else:
            for root, dirs, files in os.walk(base):
                cur_r = Path(root)
                dirs[:] = [d for d in dirs if d not in IGNORE_DIRS and d.lower() not in SENSITIVE_DIRS and not d.startswith("~$") and not (cur_r / d).is_symlink()]
                for fn in files:
                    if fn.startswith("~$") or _is_sensitive_filename(fn):
                        continue
                    if fnmatch.fnmatch(fn, query):
                        fp = cur_r / fn
                        try:
                            mt = fp.stat().st_mtime if qs == "mtime" else 0.0
                        except OSError:
                            mt = 0.0
                        matched.append((mt, _rel_display(fp)))
        if qs == "mtime":
            matched.sort(key=lambda x: -x[0])
        else:
            matched.sort(key=lambda x: x[1])
        out_rows = [x[1] for x in matched[:max_results]]
        return _truncate_output("\n".join(out_rows), 5000) if out_rows else "No files matched."

    is_regex = qt == "regex" or regex
    if RG_PATH:
        cmd = [RG_PATH, "--max-filesize", "5M"]
        if qm == "files":
            cmd.append("-l")
        elif qm == "count":
            cmd.append("-c")
        else:
            cmd.extend(["-n", "--no-heading", "--max-count", "3"])
        if not case_sensitive:
            cmd.append("-i")
        if not is_regex:
            cmd.append("-F")
        if glob.strip():
            cmd.extend(["--glob", glob.strip()])
        for ig in IGNORE_DIRS:
            cmd.extend(["--glob", f"!{ig}/**"])
        for sg in SENSITIVE_FILE_GLOBS:
            cmd.extend(["--glob", f"!{sg}"])
        cmd.extend(["--glob", "!~$*", query, str(base)])
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        out_lines = res.stdout.splitlines()
        cleaned: list[tuple[float, str]] = []
        prefix = str(DEFAULT_ROOT)
        for ln in out_lines:
            if qm in ("files", "count"):
                raw_fp = ln.rsplit(":", 1)[0] if qm == "count" else ln
                fp_obj = Path(raw_fp.strip())
                if _is_sensitive_filename(fp_obj.name):
                    continue
                mt = 0.0
                if qs == "mtime":
                    try:
                        mt = fp_obj.stat().st_mtime
                    except OSError:
                        mt = 0.0
                disp = ln
                if disp.lower().startswith(prefix.lower()):
                    disp = disp[len(prefix):].lstrip("\\/").replace("\\", "/")
                cleaned.append((mt, _scrub_secrets(disp)))
            else:
                m_fp = _RG_LINE_FILE_RE.match(ln)
                if m_fp and _is_sensitive_filename(Path(m_fp.group(1)).name):
                    continue
                if ln.lower().startswith(prefix.lower()):
                    ln = ln[len(prefix):].lstrip("\\/").replace("\\", "/")
                ln = _scrub_secrets(ln)
                cleaned.append((0.0, ln[:220] + ("..." if len(ln) > 220 else "")))
                if qs != "mtime" and len(cleaned) >= max_results:
                    break
        if qs == "mtime" and qm in ("files", "count"):
            cleaned.sort(key=lambda x: -x[0])
        rows = [x[1] for x in cleaned[:max_results]]
        return _truncate_output("\n".join(rows), 6000) if rows else "No matches found."

    flags = 0 if case_sensitive else re.IGNORECASE
    pat = re.compile(query if is_regex else re.escape(query), flags)
    hits: list[str] = []
    glob_pat = glob.strip()
    for root, dirs, files in os.walk(base):
        cur_r = Path(root)
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS and d.lower() not in SENSITIVE_DIRS and not d.startswith("~$") and not (cur_r / d).is_symlink()]
        for fn in files:
            if fn.startswith("~$") or (glob_pat and not fnmatch.fnmatch(fn, glob_pat)):
                continue
            fp = cur_r / fn
            if fp.suffix.lower() in BINARY_EXTS or fp.resolve() == CONFIG_PATH.resolve() or _is_sensitive_filename(fn):
                continue
            try:
                if fp.stat().st_size > 5 * 1024 * 1024:
                    continue
                rel = _rel_display(fp)
                file_hits = 0
                with fp.open("r", encoding="utf-8", errors="replace") as f:
                    for idx, line in enumerate(f, 1):
                        if pat.search(line):
                            if qm == "files":
                                hits.append(rel)
                                file_hits = 1
                                break
                            file_hits += 1
                            if qm == "content":
                                snippet = _scrub_secrets(line.rstrip("\r\n"))
                                if len(snippet) > 200:
                                    snippet = snippet[:200] + "..."
                                hits.append(f"{rel}:{idx}: {snippet}")
                                if len(hits) >= max_results or file_hits >= 3:
                                    break
                if qm == "count" and file_hits > 0:
                    hits.append(f"{rel}:{file_hits}")
            except OSError:
                continue
            if len(hits) >= max_results:
                break
        if len(hits) >= max_results:
            break
    return _truncate_output("\n".join(hits), 6000) if hits else "No matches found."


@mcp.tool(annotations=READ_ONLY)
def win_search(
    query: str = "",
    path: str = ".",
    glob: str = "",
    case_sensitive: bool = True,
    regex: bool = False,
    max_results: int = 25,
    queries: list[dict[str, Any]] | None = None,
    mode: str = "content",
    sort_by: str = "path",
) -> str:
    """Search text/regex/glob/read-only git in workspace (single query or concurrent batch `queries`, supports `mode='content'|'files'|'count'` & `sort_by='path'|'mtime'`)."""
    try:
        if queries:
            q_list = list(queries)[:12]
            _audit("win_search_batch", f"count={len(q_list)} mode={mode}")

            def _run_q(item: tuple[int, dict[str, Any]]) -> tuple[int, str, str]:
                idx, qd = item
                q_str = str(qd.get("query") or qd.get("pattern") or "")
                q_type = str(qd.get("type", ""))
                q_path = str(qd.get("path", path) or ".")
                q_glob = str(qd.get("glob", glob) or "")
                q_cs = bool(qd.get("case_sensitive", case_sensitive))
                q_rx = bool(qd.get("regex", regex))
                q_mr = int(qd.get("max_results", max_results))
                q_mode = str(qd.get("mode", mode) or "content")
                q_sort = str(qd.get("sort_by", sort_by) or "path")
                try:
                    res_txt = _run_single_search(q_str, q_path, q_glob, q_cs, q_rx, q_mr, qtype=q_type, mode=q_mode, sort_by=q_sort)
                except Exception as exc:
                    res_txt = f"Error: {exc}"
                return idx, f"[{q_type or ('regex' if q_rx else 'text')}] {q_str[:60]}", res_txt

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_run_q, enumerate(q_list, 1)))
            blocks = [f"## Query #{i} {lbl}\n{txt}" for i, lbl, txt in results]
            return _truncate_output("\n\n".join(blocks), 9000)

        _audit("win_search", f"path={path!r} query={query!r} mode={mode} engine={'rg' if RG_PATH else 'py'}")
        return _run_single_search(query, path, glob, case_sensitive, regex, max_results, mode=mode, sort_by=sort_by)
    except Exception as exc:
        return f"Error: {exc}"


def _outline_single(path: str) -> str:
    fp = _safe_path(path)
    if not fp.is_file():
        return f"File not found: {path}"
    sz = _human_size(fp.stat().st_size)
    ext = fp.suffix.lower()

    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(fp))
        total_pages = len(reader.pages)
        out = [f"File: {_rel_display(fp)} | Size: {sz} | Pages: {total_pages}"]
        for i in range(min(total_pages, 40)):
            first = (reader.pages[i].extract_text() or "").strip().splitlines()
            preview = first[0][:100] if first else "(blank/scanned)"
            out.append(f"  Page {i + 1}: {preview}")
        if total_pages > 40:
            out.append(f"  ... ({total_pages - 40} more pages)")
        return _truncate_output("\n".join(out), 5000)

    if ext == ".docx":
        from docx import Document
        doc = Document(str(fp))
        out = [f"File: {_rel_display(fp)} | Size: {sz} | Paragraphs: {len(doc.paragraphs)} | Tables: {len(doc.tables)}"]
        for idx, p in enumerate(doc.paragraphs, 1):
            txt = p.text.strip()
            if txt and (p.style and "Heading" in (p.style.name or "") or len(out) < 12):
                out.append(f"  P{idx} [{p.style.name if p.style else ''}]: {txt[:110]}")
            if len(out) >= 80:
                break
        return _truncate_output("\n".join(out), 5000)

    if ext == ".xlsx":
        from openpyxl import load_workbook
        wb = load_workbook(str(fp), read_only=True, data_only=True)
        out = [f"File: {_rel_display(fp)} | Size: {sz} | Sheets: {len(wb.sheetnames)}"]
        for name in wb.sheetnames[:30]:
            ws = wb[name]
            out.append(f"  Sheet '{name}': {ws.max_row} rows x {ws.max_column} cols")
        wb.close()
        return _truncate_output("\n".join(out), 5000)

    text = fp.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    header = f"File: {_rel_display(fp)} | Size: {sz} | Lines: {len(lines)}"
    out = [header]

    if ext == ".py":
        try:
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    kind = "class" if isinstance(node, ast.ClassDef) else "def"
                    end = getattr(node, "end_lineno", node.lineno)
                    out.append(f"  {kind} {node.name} (L{node.lineno}-L{end})")
        except SyntaxError as se:
            out.append(f"  [AST parse error at L{se.lineno}: {se.msg}]")
    elif ext == ".md":
        for i, ln in enumerate(lines, 1):
            if ln.lstrip().startswith("#"):
                out.append(f"  L{i}: {ln.strip()[:120]}")
    elif ext in {".ps1", ".js", ".ts", ".jsx", ".tsx"}:
        rx = re.compile(r"^\s*(export\s+)?(async\s+)?(function|class|interface|type)\s+([A-Za-z0-9_$-]+)")
        for i, ln in enumerate(lines, 1):
            m = rx.match(ln)
            if m:
                out.append(f"  L{i}: {ln.strip()[:120]}")
    elif ext == ".json":
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                out.append("  JSON keys: " + ", ".join(list(obj.keys())[:40]))
            elif isinstance(obj, list):
                out.append(f"  JSON array length: {len(obj)}")
        except json.JSONDecodeError as je:
            out.append(f"  [JSON error: {je}]")

    return _truncate_output("\n".join(out), 5000)


@mcp.tool(annotations=READ_ONLY)
def win_outline(path: str = "", paths: list[str] | None = None) -> str:
    """Get file size, line/page count, and structural outline for one `path` or batch `paths` (up to 20 files)."""
    try:
        if paths:
            targets = [str(p) for p in list(paths)[:20] if str(p).strip()]
            if not targets:
                return "Error: paths list cannot be empty"
            _audit("win_outline_batch", f"count={len(targets)}")
            blocks: list[str] = []
            for p_str in targets:
                try:
                    blocks.append(_outline_single(p_str))
                except Exception as exc:
                    blocks.append(f"File: {p_str}\n  Error: {exc}")
            return _truncate_output("\n\n".join(blocks), 8500)
        if not path:
            return "Error: provide path or paths"
        _audit("win_outline", f"path={path!r}")
        return _outline_single(path)
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_read(
    path: str,
    start_line: int = 1,
    end_line: int = 100,
    page_start: int = 1,
    page_end: int = 3,
    archive_entry: str = "",
) -> str:
    """Read text lines [start_line..end_line], .pdf/.docx/.xlsx, or .zip archive listing/entry (cap 8000 chars)."""
    try:
        fp = _safe_path(path)
        if not fp.is_file():
            return f"File not found: {path}"
        ext = fp.suffix.lower()
        _audit("win_read", f"path={_rel_display(fp)} {start_line}-{end_line}")

        if ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(str(fp))
            total_pages = len(reader.pages)
            ps = max(1, int(page_start))
            pe = max(ps, min(int(page_end), total_pages, ps + 9))
            parts = [f"--- {_rel_display(fp)} (pages {ps}-{pe} of {total_pages}) ---"]
            for idx in range(ps - 1, pe):
                txt = (reader.pages[idx].extract_text() or "").strip()
                parts.append(f"[Page {idx + 1}]\n{txt}")
            return _truncate_output("\n\n".join(parts), MAX_OUTPUT_CHARS)

        if ext == ".docx":
            from docx import Document
            doc = Document(str(fp))
            lines_doc = [p.text for p in doc.paragraphs if p.text.strip()]
            for t in doc.tables[:10]:
                for row in t.rows[:30]:
                    lines_doc.append(" | ".join(c.text.strip().replace("\n", " ") for c in row.cells))
            sl = max(1, int(start_line))
            el = max(sl, min(int(end_line), sl + 249, len(lines_doc)))
            slice_lines = [f"{i}: {lines_doc[i - 1][:500]}" for i in range(sl, el + 1)]
            header = f"--- {_rel_display(fp)} (paragraphs {sl}-{el} of {len(lines_doc)}) ---"
            return _truncate_output(header + "\n" + "\n".join(slice_lines), MAX_OUTPUT_CHARS)

        if ext == ".xlsx":
            from openpyxl import load_workbook
            wb = load_workbook(str(fp), read_only=True, data_only=True)
            parts = [f"--- {_rel_display(fp)} (sheets: {', '.join(wb.sheetnames[:10])}) ---"]
            for sname in wb.sheetnames[:5]:
                ws = wb[sname]
                parts.append(f"[Sheet: {sname}]")
                for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
                    if r_idx > 60:
                        parts.append("... (rows truncated at 60)")
                        break
                    vals = ["" if v is None else str(v) for v in row[:15]]
                    if any(vals):
                        parts.append(f"R{r_idx}: " + " | ".join(vals))
            wb.close()
            return _truncate_output("\n".join(parts), MAX_OUTPUT_CHARS)

        if ext == ".zip":
            entry_q = (archive_entry or "").strip().lstrip("/\\").replace("\\", "/")
            with zipfile.ZipFile(fp, "r") as zf:
                infos = zf.infolist()
                if not entry_q:
                    lines_zip = [f"--- {_rel_display(fp)} (zip entries: {len(infos)}) ---"]
                    for zi in infos[:200]:
                        if not zi.is_dir():
                            lines_zip.append(f"  {zi.filename} ({_human_size(zi.file_size)})")
                    if len(infos) > 200:
                        lines_zip.append(f"... ({len(infos) - 200} more entries)")
                    lines_zip.append("Tip: Pass archive_entry='<path_inside_zip>' to read a text/log file inside.")
                    return _truncate_output("\n".join(lines_zip), MAX_OUTPUT_CHARS)
                target_info = next(
                    (zi for zi in infos if zi.filename.replace("\\", "/").lstrip("/") == entry_q and not zi.is_dir()),
                    None,
                )
                if target_info is None:
                    return f"Archive entry not found in {_rel_display(fp)}: {archive_entry}"
                max_zip_bytes = 10 * 1024 * 1024
                if target_info.file_size > max_zip_bytes:
                    return f"Error: archive entry '{entry_q}' exceeds 10 MB safety limit ({_human_size(target_info.file_size)})."
                with zf.open(target_info, "r") as zstream:
                    raw_bytes = zstream.read(max_zip_bytes + 1)
                if len(raw_bytes) > max_zip_bytes:
                    return f"Error: archive entry '{entry_q}' stream exceeds 10 MB safety limit."
            text_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
            sl = max(1, int(start_line))
            el = max(sl, min(int(end_line), sl + 249, len(text_lines)))
            selected_z = [f"{i}: {text_lines[i - 1][:500]}" for i in range(sl, el + 1)]
            header_z = f"--- {_rel_display(fp)}::{entry_q} (lines {sl}-{el} of {len(text_lines)}) ---"
            return _truncate_output(header_z + "\n" + ("\n".join(selected_z) if selected_z else "(empty)"), MAX_OUTPUT_CHARS)

        start_line = max(1, int(start_line))
        end_line = max(start_line, min(int(end_line), start_line + 249))

        raw_bytes = fp.read_bytes()
        sha16 = hashlib.sha256(raw_bytes).hexdigest()[:16]
        decoded = raw_bytes.decode("utf-8", errors="replace")
        redacted_full, red_count = REDACTOR.redact_text(decoded)
        all_lines = redacted_full.splitlines()
        total_lines = len(all_lines)
        selected: list[str] = []
        for idx in range(start_line, min(end_line, total_lines) + 1):
            s = all_lines[idx - 1]
            if len(s) > 500:
                s = s[:500] + "... [line truncated]"
            selected.append(f"{idx}: {s}")

        red_tag = f" [redacted {red_count} secret(s)]" if red_count > 0 else ""
        header = f"--- {_rel_display(fp)} (lines {start_line}-{min(end_line, total_lines)} of {total_lines}, sha256:{sha16}){red_tag} ---"
        body = header + "\n" + ("\n".join(selected) if selected else "(no lines in range)")
        return _truncate_output(body, MAX_OUTPUT_CHARS)
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_create_transfer_url(path: str, ttl_sec: int = 300) -> str:
    """Create a time-limited HMAC-signed download URL for a workspace file (PDF/image/archive/etc.)."""
    try:
        fp = _safe_path(path)
        if not fp.is_file():
            return f"File not found: {path}"
        ttl = max(30, min(int(ttl_sec), 3600))
        exp = int(time.time()) + ttl
        rel = _rel_display(fp)
        token = _sign_transfer_token(rel, exp)
        pub = str(_load_config().get("public_url", "")).strip().rstrip("/")
        base_url = pub if pub else f"http://{BIND_HOST}:{BIND_PORT}"
        url = f"{base_url}/transfer?token={urllib.parse.quote(token, safe='')}"
        _audit("win_create_transfer_url", f"path={rel} ttl={ttl}s size={fp.stat().st_size}")
        return f"url={url}\nexpires_in={ttl}s\nsize={_human_size(fp.stat().st_size)}"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_read_batch(items: list[dict[str, Any]]) -> str:
    """Batch read up to 8 file ranges: [{'path': ..., 'start_line': 1, 'end_line': 60}]."""
    try:
        if not items:
            return "Error: items list is empty"
        chunks: list[str] = []
        budget = 12000
        used = 0
        for item in items[:8]:
            p = str(item.get("path", ""))
            sl = int(item.get("start_line", 1))
            el = int(item.get("end_line", sl + 59))
            part = win_read(p, sl, el)
            if used + len(part) > budget:
                remain = max(200, budget - used)
                chunks.append(part[:remain] + "\n... [batch budget reached]")
                break
            chunks.append(part)
            used += len(part)
        return "\n\n".join(chunks)
    except Exception as exc:
        return f"Error: {exc}"


def _prepare_exec_plan(
    cmd_str: str,
    work_dir: Path,
    *,
    action_label: str = "win_exec",
    approval_prefix: str = "",
) -> tuple[bool, dict[str, Any] | str]:
    """Validate security profile, writes_paused, dangerous patterns, and pure-sleep before execution.

    Returns (True, plan_dict) or (False, blocked_message).
    """
    blk = _check_mutation_blocked(action_label, f"cmd={cmd_str[:140]}")
    if blk:
        return False, blk

    for pat in DANGEROUS_CMD_PATTERNS:
        if pat.search(cmd_str):
            _audit(f"{action_label}_BLOCKED", cmd_str[:300])
            return False, "Blocked: potentially destructive or obfuscated system command detected."

    if log_compactor.is_pure_sleep_command(cmd_str):
        _audit(f"{action_label}_BLOCKED", f"sleep_rejected cmd={cmd_str[:120]}")
        return False, (
            "Blocked (sleep_rejected): Do not waste a shell call sleeping. "
            "Use win_task_status(task_id='...', action='status', wait_sec=15, offset=0) "
            "to wait event-driven for a background task."
        )

    prof, allowlist = _get_security_state()

    def _build_ps_plan() -> dict[str, Any]:
        wrapped = (
            "$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"{cmd_str}"
        )
        return {
            "mode": "argv",
            "argv": ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped],
        }

    if prof in {"L0", "L1"}:
        if prof == "L1":
            ro_argvs = _try_readonly_auto_exec(cmd_str)
            if ro_argvs is not None:
                return True, {"mode": "readonly_chain", "argvs": ro_argvs, "auto_ro_profile": "L1"}
        detail = f"{approval_prefix}[{_rel_display(work_dir)}] {cmd_str}"
        ok, msg = _request_desktop_approval(action_label, detail)
        if not ok:
            _audit(f"{action_label}_BLOCKED", f"profile={prof} ({msg}) cmd={cmd_str[:120]}")
            return False, f"Blocked (profile {prof}): {msg}"
        return True, _build_ps_plan()

    if prof == "L2":
        ro_argvs = _try_readonly_auto_exec(cmd_str)
        if ro_argvs is not None:
            return True, {"mode": "readonly_chain", "argvs": ro_argvs, "auto_ro_profile": "L2"}
        need_approval = False
        reason = ""
        if SHELL_META_RE.search(cmd_str):
            need_approval = True
            reason = "shell chaining/redirection"
        else:
            tokens = shlex.split(cmd_str, posix=False)
            if not tokens:
                return False, "Error: invalid command"
            clean_argv = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t for t in tokens]
            exe_name = Path(clean_argv[0]).stem.lower()
            if exe_name not in allowlist:
                need_approval = True
                reason = f"'{exe_name}' not in L2 allowlist"
            else:
                unsafe_reason = _l2_unsafe_arg_reason(exe_name, clean_argv[1:])
                if unsafe_reason:
                    need_approval = True
                    reason = unsafe_reason
                else:
                    if exe_name == "rg" and RG_PATH:
                        clean_argv[0] = RG_PATH
                    elif exe_name == "adb":
                        adb_exe = adb_bridge.resolve_adb_exe(_load_config())
                        if adb_exe:
                            clean_argv[0] = adb_exe
                    return True, {"mode": "argv", "argv": clean_argv}
        if need_approval:
            detail = f"{approval_prefix}[{reason}] {cmd_str}"
            ok, msg = _request_desktop_approval(action_label, detail)
            if not ok:
                _audit(f"{action_label}_BLOCKED", f"profile=L2 ({reason}: {msg}) cmd={cmd_str[:160]}")
                return False, f"Blocked (profile L2, {reason}): {msg}"
            return True, _build_ps_plan()

    return True, _build_ps_plan()


def _run_verify_sync(
    plan: dict[str, Any],
    work_dir: Path,
    cmd_str: str,
    timeout_sec: int,
    compact: bool,
) -> tuple[bool, int, str]:
    """Run inline verify command synchronously with process-tree cleanup on timeout."""
    t_sec = max(5, min(int(timeout_sec), 45))
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if plan.get("mode") == "readonly_chain":
        argvs: list[list[str]] = plan["argvs"]
        chunks: list[str] = []
        last_rc = 0
        for argv in argvs:
            proc = subprocess.Popen(
                argv,
                cwd=str(work_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=CREATE_NO_WINDOW,
            )
            try:
                raw_out, _ = proc.communicate(timeout=t_sec)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc.pid, proc)
                try:
                    raw_out, _ = proc.communicate(timeout=2)
                except Exception:
                    raw_out = b""
                cleaned = _scrub_secrets(_clean_terminal_output((raw_out or b"").decode("utf-8", errors="replace")))
                return False, -1, f"verify timed out after {t_sec}s\n{cleaned[:1500]}"
            last_rc = int(proc.returncode or 0)
            chunks.append((raw_out or b"").decode("utf-8", errors="replace"))
            if last_rc != 0:
                break
        cleaned = _scrub_secrets(_clean_terminal_output("\n".join(chunks)))
    else:
        proc = subprocess.Popen(
            plan["argv"],
            cwd=str(work_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
        try:
            raw_out, _ = proc.communicate(timeout=t_sec)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc.pid, proc)
            try:
                raw_out, _ = proc.communicate(timeout=2)
            except Exception:
                raw_out = b""
            time.sleep(0.15)  # Allow Windows file handles from killed child tree to release before rollback
            cleaned = _scrub_secrets(_clean_terminal_output((raw_out or b"").decode("utf-8", errors="replace")))
            return False, -1, f"verify timed out after {t_sec}s (process tree terminated)\n{cleaned[:1500]}"
        last_rc = int(proc.returncode or 0)
        cleaned = _scrub_secrets(_clean_terminal_output((raw_out or b"").decode("utf-8", errors="replace")))

    if compact:
        out_txt = log_compactor.compact_command_output(cleaned, last_rc, hint_cmd=cmd_str, max_chars=3600)
    else:
        out_txt = _truncate_output(cleaned, 4500)
    return (last_rc == 0), last_rc, out_txt


def _make_compact_diff(rel_path: str, old_text: str, new_text: str, max_lines: int = 50) -> str:
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=2,
            lineterm="",
        )
    )
    if not diff_lines:
        return ""
    if len(diff_lines) > max_lines:
        diff_lines = diff_lines[:max_lines] + [f"... ({len(diff_lines) - max_lines} more diff lines)"]
    return "\n".join(diff_lines)


def _prepare_file_edit(
    fp: Path,
    target: str = "",
    replacement: str = "",
    replace_all: bool = False,
    hunks: list[dict[str, Any]] | None = None,
    expected_sha256: str = "",
) -> tuple[bool, str, str, bool, str, str]:
    """Validate edits in memory. Returns (ok, err_msg, old_text, has_bom, new_text, ops_summary)."""
    raw_bytes = fp.read_bytes()
    exp = (expected_sha256 or "").strip().lower()
    if exp:
        if exp.startswith("sha256:"):
            exp = exp[7:]
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if not actual_sha.startswith(exp):
            return (
                False,
                f"CAS conflict (expected_sha256 mismatch): expected={exp}, actual={actual_sha[:16]}",
                "",
                False,
                "",
                "",
            )
    text, has_bom, dominant_eol = checkpoints.detect_bom_and_eol(raw_bytes)
    if hunks:
        errors: list[str] = []
        resolved: list[tuple[str, str, bool]] = []
        for idx, h in enumerate(hunks, 1):
            t_raw = str(h.get("target", ""))
            r_raw = str(h.get("replacement", ""))
            ra = bool(h.get("replace_all", False))
            if not t_raw:
                errors.append(f"hunk #{idx}: empty target")
                continue
            t_eff, r_eff = checkpoints.adapt_patch_eol(text, t_raw, r_raw, dominant_eol)
            cnt = text.count(t_eff)
            if cnt == 0:
                hint = log_compactor.find_closest_patch_hint(text, t_raw)
                errors.append(f"hunk #{idx}: target not found{hint}")
            elif cnt > 1 and not ra:
                errors.append(f"hunk #{idx}: target matched {cnt} times (ambiguous)")
            else:
                resolved.append((t_eff, r_eff, ra))
        if errors:
            return False, "; ".join(errors), text, has_bom, text, ""
        new_text = text
        for t_eff, r_eff, ra in resolved:
            new_text = new_text.replace(t_eff, r_eff) if ra else new_text.replace(t_eff, r_eff, 1)
        if redaction.has_new_redacted_placeholder(text, new_text):
            return False, "REDACTED_PLACEHOLDER_WRITEBACK: refused to write `[REDACTED` placeholder into file", text, has_bom, text, ""
        return True, "", text, has_bom, new_text, f"{len(resolved)} atomic hunk(s)"

    if not target:
        return False, "provide either (target, replacement) or edits/hunks list", text, has_bom, text, ""
    t_eff, r_eff = checkpoints.adapt_patch_eol(text, target, replacement, dominant_eol)
    count = text.count(t_eff)
    if count == 0:
        hint = log_compactor.find_closest_patch_hint(text, target)
        return False, f"target text not found in {_rel_display(fp)}{hint}", text, has_bom, text, ""
    if count > 1 and not replace_all:
        return False, f"target matched {count} times; provide more context or set replace_all=True", text, has_bom, text, ""
    new_text = text.replace(t_eff, r_eff) if replace_all else text.replace(t_eff, r_eff, 1)
    if redaction.has_new_redacted_placeholder(text, new_text):
        return False, "REDACTED_PLACEHOLDER_WRITEBACK: refused to write `[REDACTED` placeholder into file", text, has_bom, text, ""
    return True, "", text, has_bom, new_text, f"{count if replace_all else 1} replacement(s)"


@mcp.tool(annotations=WRITE_OP)
def win_edit(
    path: str = "",
    target: str = "",
    replacement: str = "",
    replace_all: bool = False,
    edits: list[dict[str, Any]] | None = None,
    files: list[dict[str, Any]] | None = None,
    expected_sha256: str = "",
    dry_run: bool = False,
    diff: bool = True,
    verify: str = "",
    verify_cwd: str = "",
    verify_timeout_sec: int = 25,
    rollback_on_fail: bool = False,
    compact: bool = True,
) -> str:
    """Exact text replacement (single file or atomic multi-file `files`=[{path, hunks}]) with `dry_run`, compact diff, auto checkpoints, EOL/BOM preservation & inline `verify` + `rollback_on_fail`."""
    try:
        if not dry_run:
            blk = _check_mutation_blocked("win_edit", f"path={path or '[batch]'}")
            if blk:
                return blk

        # Build normalized plan list: [(fp, rel_disp, old_text, has_bom, new_text, ops_summary)]
        planned: list[tuple[Path, str, str, bool, str, str]] = []
        if files:
            batch_items = list(files)[:15]
            if not batch_items:
                return "Error: files list cannot be empty"
            batch_errors: list[str] = []
            seen_paths: set[Path] = set()
            for idx, item in enumerate(batch_items, 1):
                p_str = str(item.get("path", "") or "").strip()
                if not p_str:
                    batch_errors.append(f"file #{idx}: empty path")
                    continue
                fp_i = _safe_path(p_str)
                if not fp_i.is_file():
                    batch_errors.append(f"file #{idx} ({p_str}): file not found")
                    continue
                ro_blk_i = _check_readonly_loop_guard("win_edit", fp_i)
                if ro_blk_i:
                    batch_errors.append(f"{_rel_display(fp_i)}: {ro_blk_i}")
                    continue
                if fp_i.resolve() in seen_paths:
                    batch_errors.append(f"file #{idx} ({p_str}): duplicate path in batch")
                    continue
                seen_paths.add(fp_i.resolve())
                ok_fence, fence_msg = _check_task_write_fences(fp_i)
                if not ok_fence:
                    batch_errors.append(f"{_rel_display(fp_i)}: {fence_msg}")
                    continue
                h_list = item.get("hunks") or item.get("edits")
                ok_p, err_p, old_t, bom_p, new_t, ops_p = _prepare_file_edit(
                    fp_i,
                    target=str(item.get("target", "")),
                    replacement=str(item.get("replacement", "")),
                    replace_all=bool(item.get("replace_all", False)),
                    hunks=h_list if isinstance(h_list, list) else None,
                    expected_sha256=str(item.get("expected_sha256", "") or ""),
                )
                if not ok_p:
                    batch_errors.append(f"{_rel_display(fp_i)}: {err_p}")
                else:
                    planned.append((fp_i, _rel_display(fp_i), old_t, bom_p, new_t, ops_p))
            if batch_errors:
                return f"Multi-file atomic edit aborted (0 files modified): {'; '.join(batch_errors)}"
        else:
            if not path:
                return "Error: provide either `path` or `files`"
            fp = _safe_path(path)
            if not fp.is_file():
                return f"File not found: {path}"
            ro_blk = _check_readonly_loop_guard("win_edit", fp)
            if ro_blk:
                return ro_blk
            ok_fence, fence_msg = _check_task_write_fences(fp)
            if not ok_fence:
                return f"Blocked: {fence_msg}"
            ok_p, err_p, old_t, bom_p, new_t, ops_p = _prepare_file_edit(
                fp,
                target=target,
                replacement=replacement,
                replace_all=replace_all,
                hunks=edits,
                expected_sha256=expected_sha256,
            )
            if not ok_p:
                return f"Atomic edit aborted (0 changes applied): {err_p}"
            planned.append((fp, _rel_display(fp), old_t, bom_p, new_t, ops_p))

        if dry_run:
            _audit("win_edit_dry_run", f"files={len(planned)}")
            preview_blocks = [f"DRY RUN OK ({len(planned)} file(s), 0 bytes written):"]
            for _, rel_d, old_t, _, new_t, ops_p in planned:
                d_txt = _make_compact_diff(rel_d, old_t, new_t) if diff else ""
                preview_blocks.append(f"- {rel_d}: {ops_p}" + (f"\n```diff\n{d_txt}\n```" if d_txt else ""))
            return _truncate_output("\n".join(preview_blocks), 8500)

        # 2. Pre-flight verify validation + single combined approval BEFORE mutating disk
        verify_cmd = (verify or "").strip()
        verify_plan: dict[str, Any] | None = None
        verify_dir: Path = DEFAULT_ROOT
        prof, _ = _get_security_state()
        target_desc = planned[0][1] if len(planned) == 1 else f"{len(planned)} files ({planned[0][1]}, ...)"

        if verify_cmd:
            v_cwd_str = (verify_cwd or "").strip()
            verify_dir = _safe_path(v_cwd_str) if v_cwd_str else (planned[0][0].parent if len(planned) == 1 else DEFAULT_ROOT)
            if not verify_dir.is_dir():
                return f"Edit aborted (0 changes applied): verify_cwd not found: {verify_cwd}"
            ok_plan, plan_or_msg = _prepare_exec_plan(
                verify_cmd,
                verify_dir,
                action_label="win_edit+verify",
                approval_prefix=f"Edit {target_desc} + verify: ",
            )
            if not ok_plan:
                return f"Edit aborted before write (0 changes applied): {plan_or_msg}"
            assert isinstance(plan_or_msg, dict)
            verify_plan = plan_or_msg
        elif prof == "L0":
            ok, msg = _request_desktop_approval("win_edit", f"Edit file(s): {target_desc}")
            if not ok:
                _audit("win_edit_BLOCKED", f"profile=L0 target={target_desc} ({msg})")
                return f"Blocked (profile L0): {msg}"

        # 3. Pre-mutation checkpoints for every file (fail-closed if rollback_on_fail=True)
        batch_cp_id = f"batch_{int(time.time())}_{uuid.uuid4().hex[:6]}" if len(planned) > 1 else ""
        cp_ids: list[tuple[Path, str, str]] = []
        for fp_i, rel_d, _, _, _, _ in planned:
            cp_id, cp_note = "", ""
            try:
                cp_id, cp_note = CHECKPOINT_STORE.create_checkpoint(
                    fp_i,
                    display_path=rel_d,
                    action="win_edit",
                    client=_current_client_label(),
                    batch_id=batch_cp_id,
                )
            except Exception as cp_exc:
                cp_note = f"checkpoint_error: {cp_exc}"
                logger.warning("Checkpoint creation failed for %s: %s", rel_d, cp_exc)
            if rollback_on_fail and verify_cmd and not cp_id:
                return f"Edit aborted (0 changes applied): rollback_on_fail=True requires valid checkpoints ({rel_d}: {cp_note or 'unavailable'})."
            cp_ids.append((fp_i, rel_d, cp_id))

        # 4. Atomic write all files preserving BOM and untouched EOLs
        written_cps: list[tuple[str, str]] = []
        try:
            for idx, (fp_i, rel_d, _, bom_p, new_t, _) in enumerate(planned):
                out_bytes = checkpoints.encode_preserving_bom(new_t, bom_p)
                checkpoints._atomic_write_bytes(fp_i, out_bytes, retries=3)
                cp_id = cp_ids[idx][2]
                if cp_id:
                    written_cps.append((rel_d, cp_id))
                    try:
                        CHECKPOINT_STORE.finalize_checkpoint(cp_id, fp_i)
                    except Exception as exc:
                        logger.warning("Checkpoint finalize failed for %s: %s", cp_id, exc)
        except Exception as w_exc:
            # Roll back already-written files in this batch on partial write failure
            rb_failed: list[str] = []
            for _, rb_cp in written_cps:
                try:
                    CHECKPOINT_STORE.restore_checkpoint(rb_cp, _safe_path, force=True)
                except Exception as rb_exc:
                    rb_failed.append(rb_cp)
                    logger.warning("Rollback restore failed for checkpoint %s: %s", rb_cp, rb_exc)
            if rb_failed:
                return f"Error during batch write (partial rollback failed for {', '.join(rb_failed)}): {w_exc}"
            return f"Error during batch write (rolled back partial writes): {w_exc}"

        _audit("win_edit", f"files={len(planned)} target={target_desc}")
        res_lines: list[str] = []
        if len(planned) == 1:
            _, rel_d, old_t, _, new_t, ops_p = planned[0]
            cp_id = cp_ids[0][2]
            cp_tag = f" checkpoint_id={cp_id}" if cp_id else ""
            res_lines.append(f"Edited {rel_d} ({ops_p} applied).{cp_tag}")
            if diff:
                d_txt = _make_compact_diff(rel_d, old_t, new_t)
                if d_txt:
                    res_lines.append(f"```diff\n{d_txt}\n```")
        else:
            b_tag = f" batch_checkpoint_id={batch_cp_id}" if batch_cp_id else ""
            res_lines.append(f"Edited {len(planned)} files atomically:{b_tag}")
            for idx, (_, rel_d, old_t, _, new_t, ops_p) in enumerate(planned):
                cp_id = cp_ids[idx][2]
                res_lines.append(f"- {rel_d} ({ops_p}) checkpoint_id={cp_id or '-'}")
                if diff:
                    d_txt = _make_compact_diff(rel_d, old_t, new_t, max_lines=25)
                    if d_txt:
                        res_lines.append(f"```diff\n{d_txt}\n```")

        if not verify_cmd or verify_plan is None:
            return _truncate_output("\n".join(res_lines), 8500)

        # 5. Inline verify + optional atomic rollback of ALL batch files
        v_ok, v_rc, v_out = _run_verify_sync(verify_plan, verify_dir, verify_cmd, verify_timeout_sec, compact)
        _audit("win_edit_verify", f"target={target_desc} rc={v_rc} rollback_on_fail={rollback_on_fail}")
        if v_ok:
            res_lines.append(f"verify=PASSED (exit_code=0)\n{v_out}")
            return _truncate_output("\n".join(res_lines), 8500)

        rb_msgs: list[str] = []
        if rollback_on_fail:
            for rel_d, cp_id in written_cps:
                rb_res = CHECKPOINT_STORE.restore_checkpoint(cp_id, _safe_path, force=False)
                if rb_res.get("ok"):
                    rb_msgs.append(f"{rel_d}:restored")
                else:
                    rb_msgs.append(f"{rel_d}:FAILED({rb_res.get('error', '?')})")
        rb_line = f"rolled_back=True ({', '.join(rb_msgs)})" if rb_msgs else "rolled_back=False"
        return _truncate_output(
            f"Error: Edited {target_desc} but verify FAILED (exit_code={v_rc}).\n{rb_line}\n{v_out}",
            8500,
        )
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=WRITE_OP)
def win_write(
    path: str,
    content: str,
    overwrite: bool = False,
    append: bool = False,
    expected_sha256: str = "",
) -> str:
    """Create, overwrite (overwrite=True), or append (append=True) a UTF-8 file (auto checkpoint, CAS expected_sha256, redaction guard & EOL/BOM preservation)."""
    try:
        blk = _check_mutation_blocked("win_write", f"path={path}")
        if blk:
            return blk

        if redaction.contains_redacted_placeholder(content):
            return "Blocked (REDACTED_PLACEHOLDER_WRITEBACK): refused to write `[REDACTED` placeholder into file."

        prof, _ = _get_security_state()
        if prof == "L0":
            ok, msg = _request_desktop_approval("win_write", f"Write file: {path}")
            if not ok:
                _audit("win_write_BLOCKED", f"profile=L0 path={path} ({msg})")
                return f"Blocked (profile L0): {msg}"
        fp = _safe_path(path)
        ro_blk = _check_readonly_loop_guard("win_write", fp)
        if ro_blk:
            return ro_blk
        ok_fence, fence_msg = _check_task_write_fences(fp)
        if not ok_fence:
            return f"Blocked: {fence_msg}"
        existed = fp.exists()
        if existed and not overwrite and not append:
            return f"Refused: {_rel_display(fp)} already exists. Pass overwrite=True or append=True."
        if expected_sha256.strip() and existed and fp.is_file():
            exp = expected_sha256.strip().lower()
            if exp.startswith("sha256:"):
                exp = exp[7:]
            actual_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
            if not actual_sha.startswith(exp):
                return f"Refused (CAS expected_sha256 mismatch): expected={exp}, actual={actual_sha[:16]}"
        fp.parent.mkdir(parents=True, exist_ok=True)

        has_bom = False
        dominant_eol = "\n"
        if existed and fp.is_file():
            try:
                _, has_bom, dominant_eol = checkpoints.detect_bom_and_eol(fp.read_bytes())
            except Exception:
                has_bom = False
                dominant_eol = "\n"

        cp_id = ""
        cp_note = ""
        try:
            cp_id, cp_note = CHECKPOINT_STORE.create_checkpoint(
                fp,
                display_path=_rel_display(fp),
                action="win_write",
                client=_current_client_label(),
            )
        except Exception as cp_exc:
            cp_note = f"checkpoint_error: {cp_exc}"
            logger.warning("Checkpoint creation failed for %s: %s", _rel_display(fp), cp_exc)

        if append:
            with fp.open("a", encoding="utf-8", newline="\n") as f:
                f.write(content)
            mode = "appended"
        else:
            body_txt = content
            if existed and dominant_eol == "\r\n" and "\r\n" not in body_txt and "\n" in body_txt:
                body_txt = body_txt.replace("\n", "\r\n")
            checkpoints._atomic_write_bytes(fp, checkpoints.encode_preserving_bom(body_txt, has_bom), retries=3)
            mode = "overwritten" if existed else "created"

        if cp_id:
            try:
                CHECKPOINT_STORE.finalize_checkpoint(cp_id, fp)
            except Exception as exc:
                logger.warning("Checkpoint finalize failed for %s: %s", cp_id, exc)

        _audit("win_write", f"path={_rel_display(fp)} mode={mode} bytes={len(content.encode('utf-8'))} cp={cp_id or '-'}")
        cp_tag = f" checkpoint_id={cp_id}" if cp_id else (f" ({cp_note})" if cp_note else "")
        return f"File {mode}: {_rel_display(fp)} ({len(content)} chars).{cp_tag}"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=WRITE_OP)
def win_checkpoints(
    action: str = "list",
    checkpoint_id: str = "",
    path: str = "",
    limit: int = 20,
    force: bool = False,
) -> str:
    """Inspect or restore automatic pre-mutation file checkpoints: action='list'|'diff'|'restore'."""
    try:
        act = (action or "list").strip().lower()
        if act == "list":
            rows = CHECKPOINT_STORE.list_checkpoints(path_filter=path, limit=limit)
            if not rows:
                return "No file checkpoints recorded yet."
            lines = [f"File checkpoints ({len(rows)}):"]
            for r in rows:
                ts = datetime.datetime.fromtimestamp(r["created_at"]).strftime("%m-%d %H:%M:%S")
                kind = "edit" if r["existed"] else "new_file"
                cli = f" by={r['client']}" if r["client"] else ""
                lines.append(
                    f"{r['id']} | {ts} | {r['action']}({kind}) | {r['display_path']} "
                    f"({r['before_size']}B->{r['after_size']}B){cli}"
                )
            return "\n".join(lines)

        if act == "diff":
            if not checkpoint_id.strip():
                return "Error: checkpoint_id is required for action='diff'"
            res = CHECKPOINT_STORE.diff_checkpoint(checkpoint_id.strip(), _safe_path)
            if not res.get("ok"):
                return f"Error: {res.get('error', 'diff failed')}"
            return str(res["diff"])

        if act in ("restore", "restore_batch"):
            blk = _check_mutation_blocked("win_checkpoints", f"cp={checkpoint_id}")
            if blk:
                return blk
            if not checkpoint_id.strip():
                return f"Error: checkpoint_id (or batch_checkpoint_id) is required for action='{act}'"
            prof, _ = _get_security_state()
            if prof == "L0":
                ok, msg = _request_desktop_approval("win_checkpoints", f"Restore checkpoint {checkpoint_id.strip()}")
                if not ok:
                    _audit("win_checkpoints_BLOCKED", f"profile=L0 cp={checkpoint_id} ({msg})")
                    return f"Blocked (profile L0): {msg}"
            cid = checkpoint_id.strip()
            if act == "restore_batch" or cid.startswith("batch_"):
                res = CHECKPOINT_STORE.restore_batch(cid, _safe_path, force=force)
            else:
                res = CHECKPOINT_STORE.restore_checkpoint(cid, _safe_path, force=force)
            if not res.get("ok"):
                return f"Error: {res.get('error', 'restore failed')}"
            _audit("win_checkpoints_restore", f"cp={cid} path={res.get('display_path', res.get('batch_id', ''))} force={force}")
            return str(res["message"])

        return f"Error: unknown action '{action}'. Use 'list', 'diff', 'restore', or 'restore_batch'."
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=EXEC_OP)
def win_exec(
    command: str = "",
    commands: list[str] | None = None,
    cwd: str = ".",
    timeout_sec: int = 20,
    compact: bool = False,
) -> str:
    """Run one `command` or up to 8 concurrent `commands` (UTF-8, ANSI-cleaned, secret-scrubbed, optional compact=True). Respects L0-L3 & writes_paused."""
    try:
        work_dir = _safe_path(cwd)
        if not work_dir.is_dir():
            return f"Working directory not found: {cwd}"
        ro_blk = _check_readonly_loop_guard("win_exec", work_dir)
        if ro_blk:
            return ro_blk
        wait_sec = max(1, min(int(timeout_sec), MAX_SYNC_TIMEOUT))

        if commands:
            cmd_list = [str(c).strip() for c in list(commands)[:8] if str(c).strip()]
            if not cmd_list:
                return "Error: commands list cannot be empty"
            plans: list[tuple[str, dict[str, Any]]] = []
            for c_str in cmd_list:
                ok_p, plan_or_msg = _prepare_exec_plan(c_str, work_dir, action_label="win_exec_batch")
                if not ok_p:
                    return f"Batch blocked at '{c_str[:80]}': {plan_or_msg}"
                assert isinstance(plan_or_msg, dict)
                plans.append((c_str, plan_or_msg))

            _audit("win_exec_batch", f"count={len(plans)} cwd={_rel_display(work_dir)}")

            def _exec_one(item: tuple[int, str, dict[str, Any]]) -> tuple[int, str, bool, str]:
                idx, c_str, plan = item
                t0 = time.monotonic()
                try:
                    if plan.get("mode") == "readonly_chain":
                        out = _run_readonly_chain(plan["argvs"], work_dir, c_str, wait_sec)
                        rc_m = re.search(r"exit_code=(-?\d+)", out.splitlines()[0] if out else "")
                        rc_val = int(rc_m.group(1)) if rc_m else 0
                        _, _, body = out.partition("\n")
                    else:
                        env_u = os.environ.copy()
                        env_u["PYTHONIOENCODING"] = "utf-8"
                        env_u["PYTHONUTF8"] = "1"
                        res = subprocess.run(
                            plan["argv"],
                            cwd=str(work_dir),
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=wait_sec,
                            env=env_u,
                            creationflags=CREATE_NO_WINDOW,
                        )
                        rc_val = res.returncode
                        raw_body = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
                        body = _scrub_secrets(_clean_terminal_output(raw_body))
                    ms = int((time.monotonic() - t0) * 1000)
                    if compact:
                        body = log_compactor.compact_command_output(body, rc_val, hint_cmd=c_str)
                    else:
                        body = _truncate_output(body.strip(), 2200)
                    ok_flag = rc_val == 0
                    tag = "PASS" if ok_flag else f"FAIL(rc={rc_val})"
                    return idx, c_str, ok_flag, f"[{tag} {ms}ms] {c_str}\n{body}" if (not ok_flag or not compact) else f"[{tag} {ms}ms] {c_str}"
                except subprocess.TimeoutExpired:
                    return idx, c_str, False, f"[TIMEOUT {wait_sec}s] {c_str}"
                except Exception as exc:
                    return idx, c_str, False, f"[ERROR] {c_str}: {exc}"

            with ThreadPoolExecutor(max_workers=4) as pool:
                rows = list(pool.map(_exec_one, [(i, c, p) for i, (c, p) in enumerate(plans, 1)]))
            passed = sum(1 for _, _, ok_f, _ in rows if ok_f)
            header = f"Checks: {passed}/{len(rows)} passed"
            return _truncate_output(header + "\n" + "\n\n".join(r[3] for r in rows), 8500)

        cmd_str = (command or "").strip()
        if not cmd_str:
            return "Error: provide either `command` or `commands`"
        ok_plan, plan_or_msg = _prepare_exec_plan(cmd_str, work_dir, action_label="win_exec")
        if not ok_plan:
            return str(plan_or_msg)
        assert isinstance(plan_or_msg, dict)

        if plan_or_msg.get("mode") == "readonly_chain":
            _audit("win_exec_auto_ro", f"profile={plan_or_msg.get('auto_ro_profile', 'L1')} cmd={cmd_str[:160]}")
            out = _run_readonly_chain(plan_or_msg["argvs"], work_dir, cmd_str, wait_sec)
            if compact:
                rc_m = re.search(r"exit_code=(-?\d+)", out.splitlines()[0] if out else "")
                rc_val = int(rc_m.group(1)) if rc_m else 0
                hdr, _, body = out.partition("\n")
                return f"{hdr}\n{log_compactor.compact_command_output(body, rc_val, hint_cmd=cmd_str)}"
            return out

        return _launch_managed_process(plan_or_msg["argv"], work_dir, cmd_str, wait_sec, compact=compact)
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=EXEC_OP)
def win_run_python(code: str, cwd: str = ".", timeout_sec: int = 20, compact: bool = False) -> str:
    """Execute a multi-line Python 3 script cleanly (avoids PowerShell quoting issues; auto-backgrounds on timeout)."""
    try:
        blk = _check_mutation_blocked("win_run_python")
        if blk:
            return blk

        prof, _ = _get_security_state()
        src = (code or "").strip()
        if not src:
            return "Error: code cannot be empty"
        if prof != "L3":
            ok, msg = _request_desktop_approval("win_run_python", src[:300])
            if not ok:
                _audit("win_run_python_BLOCKED", f"profile={prof} ({msg})")
                return f"Blocked (profile {prof}): {msg}"
        work_dir = _safe_path(cwd)
        if not work_dir.is_dir():
            return f"Working directory not found: {cwd}"
        ro_blk = _check_readonly_loop_guard("win_run_python", work_dir)
        if ro_blk:
            return ro_blk

        wait_sec = max(1, min(int(timeout_sec), MAX_SYNC_TIMEOUT))
        tmp_script = LOG_DIR / f"_py_{uuid.uuid4().hex[:8]}.py"
        tmp_script.write_text(src + "\n", encoding="utf-8", newline="\n")
        py_bin = shutil.which("py") or sys.executable
        argv = [py_bin, "-3", str(tmp_script)] if Path(py_bin).name.lower().startswith("py.") or Path(py_bin).name.lower() == "py" else [py_bin, str(tmp_script)]
        return _launch_managed_process(
            argv,
            work_dir,
            f"python:{tmp_script.name}",
            wait_sec,
            cleanup_file=tmp_script,
            compact=compact,
        )
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_task_status(
    task_id: str = "",
    action: str = "list",
    tail_lines: int = 50,
    wait_sec: int = 0,
    offset: int = -1,
    compact: bool = False,
) -> str:
    """Manage background tasks: action='list'|'status'|'kill'. Supports event-driven wait_sec (0-20) and monotonic byte offset (>=0)."""
    try:
        act = action.strip().lower()
        tail_lines = max(5, min(int(tail_lines), 200))
        with _TASKS_LOCK:
            if act == "list" or not task_id.strip():
                if not _TASKS:
                    return "No tasks recorded in current session."
                lines = []
                now = time.time()
                for tid, rec in list(_TASKS.items())[-20:]:
                    st = "running" if rec.exit_code is None else f"exited({rec.exit_code})"
                    elapsed = int((rec.finished_at or now) - rec.started_at)
                    lines.append(f"{tid} | {st} | {elapsed}s | pid={rec.pid} | {rec.command[:80]}")
                return "\n".join(lines)

            rec = _TASKS.get(task_id.strip())
            if not rec:
                return f"Task not found: {task_id}"

        if act == "kill":
            blk = _check_mutation_blocked("win_task_kill", f"task={rec.task_id}")
            if blk:
                return blk
            prof, _ = _get_security_state()
            if prof in {"L0", "L1"}:
                return f"Blocked: security profile {prof} prohibits killing processes."
            if rec.exit_code is None:
                _kill_process_tree(rec.pid, rec.proc)
                _audit("win_task_kill", f"task={rec.task_id} pid={rec.pid}")
                return f"Kill signal sent to task {rec.task_id} (PID {rec.pid})."
            return f"Task {rec.task_id} already exited with code {rec.exit_code}."

        # Event-driven wait (0..20s) for running tasks: wakes immediately on exit or (with offset>=0) new bytes
        w_sec = max(0, min(int(wait_sec), 20))
        use_offset = int(offset) >= 0
        if w_sec > 0 and rec.exit_code is None:
            deadline = time.monotonic() + float(w_sec)
            with rec.cond:
                while rec.exit_code is None:
                    if use_offset and rec.bytes_written > int(offset):
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    rec.cond.wait(timeout=rem)

        elapsed = int((rec.finished_at or time.time()) - rec.started_at)
        state = "running" if rec.exit_code is None else f"finished (exit_code={rec.exit_code})"

        if use_offset:
            chunk_txt, next_off, total_bytes = _read_log_chunk_from_offset(rec.log_path, int(offset))
            if compact and rec.exit_code is not None and chunk_txt:
                chunk_txt = log_compactor.compact_command_output(
                    chunk_txt,
                    int(rec.exit_code),
                    hint_cmd=rec.command,
                    max_chars=4500,
                )
            return (
                f"task_id={rec.task_id} | state={state} | elapsed={elapsed}s | pid={rec.pid} | "
                f"offset={int(offset)} next_offset={next_off} total_bytes={total_bytes}\n{chunk_txt}"
            )

        if compact and rec.exit_code is not None and rec.log_path.is_file():
            raw = rec.log_path.read_bytes().decode("utf-8", errors="replace")
            cleaned = _scrub_secrets(_clean_terminal_output(raw))
            tail = log_compactor.compact_command_output(
                cleaned,
                int(rec.exit_code),
                hint_cmd=rec.command,
                max_chars=4500,
            )
        else:
            tail = _read_log_tail(rec.log_path, tail_lines=tail_lines, max_chars=6000)
        return f"task_id={rec.task_id} | state={state} | elapsed={elapsed}s | pid={rec.pid}\n{tail}"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_sysinfo(
    include_ports: bool = False,
    process_filter: str = "",
    service_filter: str = "",
    event_log_minutes: int = 0,
) -> str:
    """Get Windows CPU, RAM, disk usage, filtered processes, optional listening ports, Windows services (`service_filter`), and recent System Error events (`event_log_minutes`)."""
    try:
        _audit(
            "win_sysinfo",
            f"ports={include_ports} filter={process_filter!r} svc={service_filter!r} evt_min={event_log_minutes}",
        )
        cpu = psutil.cpu_percent(interval=0.2)
        mem = psutil.virtual_memory()
        prof, _ = _get_security_state()
        lines = [
            f"CPU: {cpu:.1f}% | RAM: {_human_size(mem.used)}/{_human_size(mem.total)} ({mem.percent:.1f}%)",
            f"Profile: {prof} | Search: {'ripgrep' if RG_PATH else 'python'} | ADB: {adb_bridge.resolve_adb_exe(_load_config()) or 'not found'}",
        ]
        for part in psutil.disk_partitions(all=False):
            if "cdrom" in part.opts.lower() or not part.fstype:
                continue
            try:
                du = psutil.disk_usage(part.mountpoint)
                lines.append(f"Disk {part.mountpoint}: {_human_size(du.free)} free / {_human_size(du.total)}")
            except OSError:
                continue

        flt = process_filter.strip().lower()
        procs: list[tuple[float, str]] = []
        for p in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                name = p.info["name"] or ""
                if flt and flt not in name.lower():
                    continue
                rss = p.info["memory_info"].rss if p.info["memory_info"] else 0
                procs.append((rss, f"  PID {p.info['pid']} | {name} | {_human_size(rss)}"))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        procs.sort(key=lambda x: x[0], reverse=True)
        lines.append("Top processes:" if not flt else f"Processes matching '{flt}':")
        lines.extend(x[1] for x in procs[:15])

        if include_ports:
            lines.append("Listening TCP ports:")
            seen: set[tuple[str, int, int | None]] = set()
            for conn in psutil.net_connections(kind="tcp"):
                if conn.status == "LISTEN" and conn.laddr:
                    key = (conn.laddr.ip, conn.laddr.port, conn.pid)
                    if key not in seen:
                        seen.add(key)
                        lines.append(f"  {conn.laddr.ip}:{conn.laddr.port} (pid={conn.pid})")
                        if len(seen) >= 25:
                            break

        svc_flt = service_filter.strip().lower()
        if svc_flt:
            lines.append(f"Windows services matching '{svc_flt}':")
            svc_rows: list[str] = []
            for svc in psutil.win_service_iter():
                try:
                    info = svc.as_dict()
                    nm = str(info.get("name", ""))
                    disp = str(info.get("display_name", ""))
                    if svc_flt == "*" or svc_flt in nm.lower() or svc_flt in disp.lower():
                        svc_rows.append(f"  {nm} | {info.get('status', '?')} | {info.get('start_type', '?')} | {disp[:60]}")
                        if len(svc_rows) >= 25:
                            break
                except Exception:
                    continue
            lines.extend(svc_rows or ["  (no matching services)"])

        if event_log_minutes and int(event_log_minutes) > 0:
            mins = max(1, min(int(event_log_minutes), 1440))
            ms = mins * 60 * 1000
            lines.append(f"System Critical/Error events (last {mins}m):")
            try:
                ev_res = subprocess.run(
                    [
                        "wevtutil",
                        "qe",
                        "System",
                        f"/q:*[System[(Level=1 or Level=2) and TimeCreated[timediff(@SystemTime) <= {ms}]]]",
                        "/c:10",
                        "/rd:true",
                        "/f:text",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    creationflags=CREATE_NO_WINDOW,
                )
                ev_txt = _scrub_secrets((ev_res.stdout or "").strip())
                if ev_txt:
                    lines.extend("  " + ln for ln in ev_txt.splitlines()[:45])
                else:
                    lines.append("  (no Critical/Error events in window)")
            except Exception as ev_exc:
                lines.append(f"  (event query failed: {ev_exc})")

        return _truncate_output("\n".join(lines), 7000)
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_ui_inspect(
    mode: str = "windows",
    hwnd: int = 0,
    title_contains: str = "",
    max_depth: int = 3,
    limit: int = 60,
) -> str:
    """Inspect visible Windows desktop windows (mode='windows') or UIAutomation control tree (mode='tree'). Low-token primary remote track."""
    try:
        ui_state = _get_ui_remote_state()
        if ui_state == "off":
            return "Blocked: UI Remote is OFF (enable 'Observe' or 'Control' in WinControl tray)."
        m = (mode or "windows").strip().lower()
        _audit("win_ui_inspect", f"mode={m} hwnd={hwnd} title={title_contains!r}")
        if m == "windows":
            return _truncate_output(desktop_remote.inspect_windows(limit=limit), MAX_OUTPUT_CHARS)
        if m == "tree":
            return _truncate_output(
                desktop_remote.inspect_ui_tree(hwnd=hwnd, title_contains=title_contains, max_depth=max_depth, limit=limit),
                MAX_OUTPUT_CHARS,
            )
        return "Error: mode must be 'windows' or 'tree'."
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_ui_screen(
    hwnd: int = 0,
    title_contains: str = "",
    max_width: int = 1280,
    quality: int = 75,
    fmt: str = "jpeg",
    save_path: str = "",
    capture_mode: str = "auto",
    ocr: bool | None = None,
    vision_question: str = "",
) -> list[TextContent | ImageContent]:
    """On-demand compressed desktop/window screenshot (auto PrintWindow/screen). Returns metadata, optional OCR/Vision text with clickable image centers, + ImageContent."""
    try:
        ui_state = _get_ui_remote_state()
        if ui_state == "off":
            return [TextContent(type="text", text="Blocked: UI Remote is OFF (enable 'Observe' or 'Control' in WinControl tray).")]
        save_fp = _safe_path(save_path) if (save_path or "").strip() else None
        _audit("win_ui_screen", f"hwnd={hwnd} title={title_contains!r} max_width={max_width} fmt={fmt} cm={capture_mode}")
        meta, b64, mime = desktop_remote.capture_screen(
            hwnd=hwnd,
            title_contains=title_contains,
            max_width=max_width,
            quality=quality,
            fmt=fmt,
            save_file=save_fp,
            capture_mode=capture_mode,
        )
        if save_fp is not None:
            meta += f"\nsaved_to={_rel_display(save_fp)}"
        img_bytes = base64.b64decode(b64)
        extra_txt = vision_helper.analyze_image_bytes(
            img_bytes,
            mime,
            _get_vision_cfg(),
            LOG_DIR,
            ocr_override=ocr,
            question=vision_question,
            include_coords=True,
            coord_space_label="image",
            scale_x=1.0,
            scale_y=1.0,
            scrub_fn=_scrub_secrets,
        )
        if extra_txt:
            meta += extra_txt
        return [
            TextContent(type="text", text=meta),
            ImageContent(type="image", data=b64, mimeType=mime),
        ]
    except Exception as exc:
        return [TextContent(type="text", text=f"Error: {exc}")]


@mcp.tool(annotations=EXEC_OP)
def win_ui_act(
    action: str,
    hwnd: int = 0,
    title_contains: str = "",
    x: int | None = None,
    y: int | None = None,
    coord_space: str = "screen",
    capture_id: str = "",
    uia_name: str = "",
    element_id: str = "",
    mode: str = "auto",
    intent: str = "",
    text: str = "",
    keys: str = "",
    delta: int = 0,
) -> str:
    """Execute desktop UI action (UIA background-first in auto/background mode): focus|click|double_click|right_click|move|scroll|type|set_value|uia_invoke|hotkey|notify."""
    try:
        blk = _check_mutation_blocked("win_ui_act", f"action={action}")
        if blk:
            return blk
        prof, _ = _get_security_state()
        if prof == "L0":
            return "Blocked (profile L0): read-only mode forbids UI input."
        if (action or "").strip().lower() == "notify":
            _audit("win_ui_act", f"action=notify title={title_contains!r} text_len={len(text)}")
            return desktop_remote.send_toast_notification(title_contains or "WinControl MCP", text or intent)
        ui_state = _get_ui_remote_state()
        if ui_state == "off":
            return "Blocked: UI Remote is OFF (enable 'Observe' or 'Control' in WinControl tray)."

        intent_clean = (intent or "").strip().replace("\n", " ")[:160]
        pre_hwnd = hwnd
        if ui_state == "observe":
            # Record real target window (element_id first, then title/foreground) before approval popup
            if not pre_hwnd and (element_id or "").strip():
                el_meta = desktop_remote._get_element(element_id)
                if el_meta is not None:
                    desktop_remote._check_window_allowed(el_meta.hwnd)
                    pre_hwnd = el_meta.hwnd
            if not pre_hwnd:
                try:
                    pre_hwnd = desktop_remote.resolve_window(hwnd=0, title_contains=title_contains)
                except Exception:
                    pre_hwnd = 0
            detail = (
                f"intent={intent_clean or '(none)'} | action={action} mode={mode} "
                f"target={title_contains or pre_hwnd or 'foreground'} "
                f"el={element_id or uia_name or '-'} pos=({x},{y})[{coord_space}] "
                f"keys={keys!r} text_len={len(text)}"
            )
            ok, msg = _request_desktop_approval("win_ui_act", detail)
            if not ok:
                _audit("win_ui_act_BLOCKED", f"state=observe ({msg}) {detail[:160]}")
                return f"Blocked (UI Remote observe): {msg}"

        _audit(
            "win_ui_act",
            f"state={ui_state} action={action} mode={mode} hwnd={pre_hwnd} title={title_contains!r} "
            f"el={element_id!r} uia={uia_name!r} pos=({x},{y})[{coord_space}] keys={keys!r} "
            f"text_len={len(text)} intent={intent_clean!r}",
        )
        return desktop_remote.perform_ui_action(
            action=action,
            hwnd=pre_hwnd,
            title_contains=title_contains,
            x=x,
            y=y,
            coord_space=coord_space,
            capture_id=capture_id,
            uia_name=uia_name,
            element_id=element_id,
            mode=mode,
            text=text,
            keys=keys,
            delta=delta,
        )
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_read_image(
    path: str,
    max_width: int = 1280,
    quality: int = 75,
    fmt: str = "jpeg",
    crop: str = "",
    ocr: bool | None = None,
    vision_question: str = "",
) -> list[TextContent | ImageContent]:
    """Read a workspace image (.png/.jpg/.webp/.bmp) with optional crop, compression, and offline OCR / Vision text fallback."""
    try:
        fp = _safe_path(path)
        if not fp.is_file():
            return [TextContent(type="text", text=f"Image not found: {path}")]
        if fp.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}:
            return [TextContent(type="text", text=f"Unsupported image extension: {fp.suffix}")]

        from PIL import Image
        import io as _io

        img = Image.open(fp)
        orig_w, orig_h = img.size
        crop_s = (crop or "").strip()
        if crop_s:
            parts = [int(p.strip()) for p in crop_s.split(",")]
            if len(parts) != 4:
                return [TextContent(type="text", text="Error: crop must be 'x1,y1,x2,y2'")]
            x1 = max(0, min(parts[0], orig_w - 1))
            y1 = max(0, min(parts[1], orig_h - 1))
            x2 = max(x1 + 1, min(parts[2], orig_w))
            y2 = max(y1 + 1, min(parts[3], orig_h))
            img = img.crop((x1, y1, x2, y2))

        cw, ch = img.size
        mw = max(200, min(int(max_width), 1920))
        if cw > mw or ch > mw:
            ratio = min(mw / float(cw), mw / float(ch))
            img = img.resize((max(1, int(round(cw * ratio))), max(1, int(round(ch * ratio)))), Image.Resampling.LANCZOS)

        out_w, out_h = img.size
        buf = _io.BytesIO()
        if (fmt or "jpeg").strip().lower() == "png":
            img.save(buf, format="PNG", optimize=True)
            mime = "image/png"
        else:
            q = max(40, min(int(quality), 92))
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.save(buf, format="JPEG", quality=q, optimize=True)
            mime = "image/jpeg"

        raw_bytes = buf.getvalue()
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        _audit("win_read_image", f"path={_rel_display(fp)} crop={crop_s!r} out=[{out_w},{out_h}]")
        meta = f"path={_rel_display(fp)} orig=[{orig_w},{orig_h}] image_size=[{out_w},{out_h}] format={mime} bytes={len(raw_bytes)}"
        extra_txt = vision_helper.analyze_image_bytes(
            raw_bytes,
            mime,
            _get_vision_cfg(),
            LOG_DIR,
            ocr_override=ocr,
            question=vision_question,
            include_coords=False,
            scrub_fn=_scrub_secrets,
        )
        if extra_txt:
            meta += extra_txt
        return [
            TextContent(type="text", text=meta),
            ImageContent(type="image", data=b64, mimeType=mime),
        ]
    except Exception as exc:
        return [TextContent(type="text", text=f"Error: {exc}")]


@mcp.tool(annotations=EXEC_OP)
def win_adb(
    action: str,
    serial: str = "",
    args: str = "",
    local_path: str = "",
    remote_path: str = "",
    max_width: int = 1080,
    quality: int = 75,
    timeout_sec: int = 20,
    ocr: bool | None = None,
    vision_question: str = "",
) -> list[TextContent | ImageContent]:
    """Android ADB bridge. Read-only: devices|logcat|dumpsys|getprop|ui_tree|screen (with OCR/Vision coordinates). Controlled: tap|swipe|keyevent|text|pull|push|install|shell."""
    try:
        cfg = _load_config()
        adb_exe = adb_bridge.resolve_adb_exe(cfg)
        if not adb_exe:
            return [TextContent(type="text", text="Error: adb.exe not found. Set 'adb_path' in WinControl_MCP config or tray settings.")]

        act = (action or "").strip().lower()
        if act not in (adb_bridge.READ_ONLY_ACTIONS | adb_bridge.WRITE_ACTIONS):
            return [TextContent(type="text", text=f"Error: unknown adb action '{action}'.")]

        prof, allowlist = _get_security_state()
        if act in adb_bridge.WRITE_ACTIONS:
            blk = _check_mutation_blocked("win_adb", f"action={act}")
            if blk:
                return [TextContent(type="text", text=blk)]
            if prof == "L0":
                return [TextContent(type="text", text="Blocked (profile L0): read-only mode forbids ADB device control/transfer.")]
            need_approval = False
            reason = ""
            if prof == "L1":
                need_approval = True
                reason = "profile L1 requires approval"
            elif prof == "L2":
                if "adb" not in allowlist:
                    need_approval = True
                    reason = "'adb' not in L2 allowlist"
                elif act == "shell" and adb_bridge.SU_SHELL_RE.search(args or ""):
                    need_approval = True
                    reason = "root shell ('su') requires approval in L2"

            if need_approval:
                detail = f"action={act} serial={serial or 'default'} args={args[:120]!r} local={local_path!r} remote={remote_path!r} ({reason})"
                ok, msg = _request_desktop_approval("win_adb", detail)
                if not ok:
                    _audit("win_adb_BLOCKED", f"profile={prof} ({msg}) {detail[:140]}")
                    return [TextContent(type="text", text=f"Blocked (profile {prof}): {msg}")]

        _audit("win_adb", f"profile={prof} action={act} serial={serial or '-'} args={args[:120]!r}")

        if act == "screen":
            save_fp = _safe_path(local_path) if (local_path or "").strip() else None
            meta, b64, mime = adb_bridge.capture_adb_screen(
                adb_exe,
                serial=serial,
                max_width=max_width,
                quality=quality,
                save_file=save_fp,
                timeout_sec=timeout_sec,
            )
            if save_fp is not None:
                meta += f"\nsaved_to={_rel_display(save_fp)}"
            sx, sy = 1.0, 1.0
            m_orig = re.search(r"orig=\[(\d+),\s*(\d+)\]", meta)
            m_out = re.search(r"image_size=\[(\d+),\s*(\d+)\]", meta)
            if m_orig and m_out:
                ow, oh = max(1, int(m_out.group(1))), max(1, int(m_out.group(2)))
                sx = float(int(m_orig.group(1))) / float(ow)
                sy = float(int(m_orig.group(2))) / float(oh)
            img_bytes = base64.b64decode(b64)
            extra_txt = vision_helper.analyze_image_bytes(
                img_bytes,
                mime,
                _get_vision_cfg(),
                LOG_DIR,
                ocr_override=ocr,
                question=vision_question,
                include_coords=True,
                coord_space_label="adb_device_px",
                scale_x=sx,
                scale_y=sy,
                scrub_fn=_scrub_secrets,
            )
            if extra_txt:
                meta += extra_txt
            return [
                TextContent(type="text", text=meta),
                ImageContent(type="image", data=b64, mimeType=mime),
            ]

        res_txt = adb_bridge.execute_adb_text(
            adb_exe,
            action=act,
            serial=serial,
            args=args,
            local_path=local_path,
            remote_path=remote_path,
            timeout_sec=timeout_sec,
            safe_path_fn=_safe_path,
        )
        return [TextContent(type="text", text=_truncate_output(res_txt, MAX_OUTPUT_CHARS))]
    except Exception as exc:
        return [TextContent(type="text", text=f"Error: {exc}")]


def _recycle_path_win32(fp: Path) -> tuple[bool, str]:
    """Send file/folder to Windows Recycle Bin via SHFileOperationW (FO_DELETE + FOF_ALLOWUNDO)."""
    import ctypes
    from ctypes import wintypes

    class _SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = 3  # FO_DELETE
    op.pFrom = str(fp) + "\0\0"
    op.pTo = None
    op.fFlags = 0x0040 | 0x0010 | 0x0004  # FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc == 0 and not op.fAnyOperationsAborted:
        return True, "moved to Recycle Bin"
    return False, f"SHFileOperationW rc={rc}"


@mcp.tool(annotations=WRITE_OP)
def win_fs(
    action: str,
    path: str,
    dest: str = "",
    overwrite: bool = False,
    trash: bool = True,
) -> str:
    """Managed workspace filesystem operations: `mkdir`, `move`, `copy`, `delete` (trash=True moves to Recycle Bin). Respects _safe_path, writes_paused & L0."""
    try:
        act = (action or "").strip().lower()
        if act not in {"mkdir", "move", "copy", "delete"}:
            return "Error: action must be 'mkdir', 'move', 'copy', or 'delete'"
        blk = _check_mutation_blocked("win_fs", f"action={act} path={path}")
        if blk:
            return blk

        fp = _safe_path(path)
        ro_blk = _check_readonly_loop_guard(f"win_fs({act})", fp)
        if ro_blk:
            return ro_blk
        prof, _ = _get_security_state()
        if prof == "L0":
            ok, msg = _request_desktop_approval("win_fs", f"{act} {path}" + (f" -> {dest}" if dest else ""))
            if not ok:
                _audit("win_fs_BLOCKED", f"profile=L0 action={act} path={path} ({msg})")
                return f"Blocked (profile L0): {msg}"

        if act == "mkdir":
            fp.mkdir(parents=True, exist_ok=True)
            _audit("win_fs", f"action=mkdir path={_rel_display(fp)}")
            return f"Directory ready: {_rel_display(fp)}"

        if act in {"move", "copy"}:
            if not fp.exists():
                return f"Source not found: {path}"
            if not (dest or "").strip():
                return f"Error: dest is required for '{act}'"
            dp = _safe_path(dest)
            if dp.exists() and not overwrite:
                return f"Destination already exists (set overwrite=True to replace): {_rel_display(dp)}"
            dp.parent.mkdir(parents=True, exist_ok=True)
            if act == "copy":
                if fp.is_dir():
                    shutil.copytree(fp, dp, dirs_exist_ok=overwrite)
                else:
                    shutil.copy2(fp, dp)
                _audit("win_fs", f"action=copy src={_rel_display(fp)} dest={_rel_display(dp)}")
                return f"Copied {_rel_display(fp)} -> {_rel_display(dp)}"
            if overwrite and dp.exists():
                if dp.is_dir() and not fp.is_dir():
                    return "Error: cannot overwrite directory with file"
                if dp.is_file():
                    dp.unlink()
                elif dp.is_dir():
                    shutil.rmtree(dp)
            shutil.move(str(fp), str(dp))
            _audit("win_fs", f"action=move src={_rel_display(fp)} dest={_rel_display(dp)}")
            return f"Moved {_rel_display(fp)} -> {_rel_display(dp)}"

        if not fp.exists():
            return f"Path not found: {path}"
        resolved_fp = fp.resolve()
        if any(resolved_fp == r.resolve() for r in ALLOWED_ROOTS):
            return "Blocked: refusing to delete workspace root directory."
        if trash:
            ok_t, msg_t = _recycle_path_win32(fp)
            if not ok_t:
                return f"Delete failed: {msg_t}"
            _audit("win_fs", f"action=delete(trash) path={_rel_display(fp)}")
            return f"Deleted {_rel_display(fp)} ({msg_t})."

        cp_tag = ""
        if fp.is_file():
            try:
                cp_id, _ = CHECKPOINT_STORE.create_checkpoint(
                    fp, display_path=_rel_display(fp), action="win_fs_delete", client=_current_client_label()
                )
                if cp_id:
                    cp_tag = f" checkpoint_id={cp_id}"
            except Exception as exc:
                logger.warning("Failed to create delete checkpoint for %s: %s", _rel_display(fp), exc)
            fp.unlink()
        else:
            import stat

            def _rm_ro(func, p_err, exc_info):
                try:
                    os.chmod(p_err, stat.S_IWRITE)
                    func(p_err)
                except Exception:
                    pass

            shutil.rmtree(fp, onerror=_rm_ro)
        _audit("win_fs", f"action=delete(perm) path={_rel_display(fp)}{cp_tag}")
        return f"Permanently deleted {_rel_display(fp)}.{cp_tag}"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=EXEC_OP)
def win_clipboard(action: str = "read", text: str = "") -> str:
    """Read (`action='read'`, L0-safe) or write (`action='write'`) Windows desktop clipboard text/file-drop list."""
    import ctypes
    from ctypes import wintypes

    try:
        act = (action or "read").strip().lower()
        if act not in {"read", "write"}:
            return "Error: action must be 'read' or 'write'"

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        shell32 = ctypes.windll.shell32
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = ctypes.c_void_p
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = wintypes.BOOL
        user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = wintypes.BOOL

        def _open_cb() -> bool:
            for _ in range(6):
                if user32.OpenClipboard(None):
                    return True
                time.sleep(0.03)
            return False

        if act == "read":
            _audit("win_clipboard", "action=read")
            if not _open_cb():
                return "Error: failed to open Windows clipboard (locked by another app)"
            try:
                h_txt = user32.GetClipboardData(13)  # CF_UNICODETEXT
                if h_txt:
                    ptr = kernel32.GlobalLock(h_txt)
                    if ptr:
                        try:
                            val = ctypes.wstring_at(ptr)
                        finally:
                            kernel32.GlobalUnlock(h_txt)
                        cleaned = _scrub_secrets(val)
                        return _truncate_output(cleaned, 6000) if cleaned else "(clipboard text is empty)"
                h_drop = user32.GetClipboardData(15)  # CF_HDROP
                if h_drop:
                    shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
                    shell32.DragQueryFileW.restype = wintypes.UINT
                    cnt = shell32.DragQueryFileW(h_drop, 0xFFFFFFFF, None, 0)
                    paths_out: list[str] = []
                    buf = ctypes.create_unicode_buffer(520)
                    for i in range(min(cnt, 30)):
                        shell32.DragQueryFileW(h_drop, i, buf, 520)
                        paths_out.append(buf.value)
                    return "Clipboard files:\n" + "\n".join(paths_out)
                return "(clipboard has no text or file paths)"
            finally:
                user32.CloseClipboard()

        blk = _check_mutation_blocked("win_clipboard", "action=write")
        if blk:
            return blk
        prof, _ = _get_security_state()
        if prof == "L0":
            ok, msg = _request_desktop_approval("win_clipboard", f"Write {len(text)} chars to clipboard")
            if not ok:
                return f"Blocked (profile L0): {msg}"

        data_bytes = (text or "").encode("utf-16-le") + b"\x00\x00"
        h_mem = kernel32.GlobalAlloc(0x0002, len(data_bytes))  # GMEM_MOVEABLE
        if not h_mem:
            return "Error: GlobalAlloc failed"
        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            return "Error: GlobalLock failed"
        try:
            ctypes.memmove(ptr, data_bytes, len(data_bytes))
        finally:
            kernel32.GlobalUnlock(h_mem)

        if not _open_cb():
            return "Error: failed to open Windows clipboard"
        try:
            user32.EmptyClipboard()
            if not user32.SetClipboardData(13, h_mem):
                return "Error: SetClipboardData failed"
        finally:
            user32.CloseClipboard()
        _audit("win_clipboard", f"action=write chars={len(text)}")
        return f"Copied {len(text)} character(s) to Windows clipboard."
    except Exception as exc:
        return f"Error: {exc}"


class _HtmlToMarkdownParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg"}:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t in {"h1", "h2", "h3", "h4"}:
            self._parts.append("\n" + "#" * int(t[1]) + " ")
        elif t in {"p", "div", "section", "article", "tr", "br"}:
            self._parts.append("\n")
        elif t == "li":
            self._parts.append("\n- ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg"} and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if not self._skip_depth and t in {"h1", "h2", "h3", "h4", "p"}:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth and data:
            self._parts.append(data)

    def get_markdown(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        compact = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
        return compact.strip()


def _validate_fetch_url(url: str) -> tuple[bool, str, bool]:
    """Validate URL scheme & block metadata/multicast IPs. Returns (ok, err_or_host, is_local_or_lan)."""
    import socket

    parsed = urllib.parse.urlsplit((url or "").strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return False, "Only http:// and https:// URLs with a valid hostname are allowed", False
    host = parsed.hostname
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except Exception as exc:
        return False, f"DNS resolution failed for {host}: {exc}", False

    is_local_lan = host.lower() == "localhost"
    for info in infos:
        ip_str = info[4][0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
            if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
                return False, f"Blocked link-local/metadata/multicast IP: {ip_str}", False
            if ip_obj.is_loopback or ip_obj.is_private:
                is_local_lan = True
        except ValueError:
            continue
    return True, host, is_local_lan


@mcp.tool(annotations=READ_ONLY)
def win_fetch(
    url: str,
    method: str = "GET",
    extract: str = "markdown",
    timeout_sec: int = 12,
    max_chars: int = 8000,
) -> str:
    """Read-only HTTP GET/HEAD probe for local dev servers (127.0.0.1/localhost) or web pages; strips HTML to clean Markdown and scrubs secrets."""
    try:
        m = (method or "GET").strip().upper()
        if m not in {"GET", "HEAD"}:
            return "Error: win_fetch only supports read-only GET or HEAD"
        ok_u, info_u, is_local_lan = _validate_fetch_url(url)
        if not ok_u:
            return f"Blocked: {info_u}"

        _audit("win_fetch", f"method={m} url={_redact_log_text(url)[:140]}")
        timeout = max(2, min(int(timeout_sec), 30))
        cap = max(500, min(int(max_chars), 16000))

        class _SafeRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                ok_r, err_r, _ = _validate_fetch_url(newurl)
                if not ok_r:
                    raise urllib.error.URLError(f"Blocked redirect: {err_r}")
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        handlers: list[Any] = [_SafeRedirect()]
        if is_local_lan:
            handlers.insert(0, urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers={"User-Agent": "WinControl-MCP/0.2.17"}, method=m)

        status = 200
        ctype = ""
        raw_bytes = b""
        try:
            with opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                ctype = str(resp.headers.get("Content-Type", "") or "")
                if m != "HEAD":
                    raw_bytes = resp.read(262144)
        except urllib.error.HTTPError as he:
            status = he.code
            ctype = str(he.headers.get("Content-Type", "") or "")
            if m != "HEAD":
                raw_bytes = he.read(65536)

        hdr_line = f"HTTP {status} | Content-Type: {ctype or 'unknown'} | Bytes: {len(raw_bytes)}"
        if m == "HEAD" or not raw_bytes:
            return hdr_line

        text = raw_bytes.decode("utf-8", errors="replace")
        ext_mode = (extract or "markdown").strip().lower()
        if "json" in ctype.lower():
            try:
                text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
            except Exception:
                pass
        elif "html" in ctype.lower() and ext_mode == "markdown":
            parser = _HtmlToMarkdownParser()
            parser.feed(text)
            text = parser.get_markdown()

        return _truncate_output(f"{hdr_line}\n\n{_scrub_secrets(text)}", cap)
    except Exception as exc:
        return f"Error: {exc}"


_GIT_RO_ACTIONS = {
    "status", "diff", "log", "show", "branch_list", "tag_list", "stash_list", "remote_list", "blame"
}
_GIT_LOCAL_ACTIONS = {"stage", "unstage", "commit", "switch", "branch_create", "stash", "restore", "tag", "fetch"}
_GIT_GATED_ACTIONS = {"pull", "push", "merge", "reset"}


def _safe_git_ref(val: str, label: str) -> str:
    s = (val or "").strip()
    if s.startswith("-"):
        raise ValueError(f"Blocked: {label} cannot start with '-'")
    if any(ch in s for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"Blocked: invalid characters in {label}")
    return s


def _run_git_cmd(repo_dir: Path, args: list[str], stdin_text: str | None = None, timeout: int = 25) -> tuple[int, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C.UTF-8"
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )
    out = _scrub_secrets(((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip())
    return res.returncode, out


@mcp.tool(annotations=EXEC_OP)
def win_git(
    action: str = "status",
    repo_path: str = ".",
    paths: list[str] | None = None,
    path: str = "",
    message: str = "",
    branch: str = "",
    remote: str = "origin",
    commit: str = "",
    staged: bool = False,
    all: bool = False,
    create: bool = False,
    rebase: bool = False,
    force: bool = False,
    tags: bool = False,
    set_upstream: bool = False,
    mode: str = "",
    limit: int = 15,
    oneline: bool = True,
) -> str:
    """Antigravity-grade Git workflow: read-only (`status`/`diff`/`log`/`show`/`branch_list`/`tag_list`/`stash_list`/`remote_list`/`blame`), local writes (`stage`/`unstage`/`commit`/`switch`/`branch_create`/`stash`/`restore`/`tag`/`fetch`), and gated remote/destructive ops (`pull`/`push`/`merge`/`reset`)."""
    try:
        act = (action or "status").strip().lower()
        all_acts = _GIT_RO_ACTIONS | _GIT_LOCAL_ACTIONS | _GIT_GATED_ACTIONS
        if act not in all_acts:
            return f"Error: unknown action '{act}'. Allowed: {sorted(all_acts)}"

        repo_dir = _safe_path(repo_path)
        if not repo_dir.is_dir():
            return f"Repository directory not found: {repo_path}"

        rc_top, top_out = _run_git_cmd(repo_dir, ["rev-parse", "--show-toplevel"], timeout=8)
        if rc_top != 0 or not top_out:
            return f"Error: not a git repository: {_rel_display(repo_dir)}"
        top_resolved = Path(top_out.splitlines()[0].strip()).resolve()
        if not any(_is_under_root(top_resolved, r) for r in _effective_allowed_roots()):
            return f"Blocked: git repository root ({top_resolved}) is outside allowed workspace roots."

        # Normalize path targets inside workspace
        target_rels: list[str] = []
        raw_paths = list(paths or [])
        if (path or "").strip():
            raw_paths.append(path.strip())
        for p_item in raw_paths:
            fp_p = _safe_path(str(p_item))
            try:
                rel_p = fp_p.resolve().relative_to(top_resolved).as_posix()
            except ValueError:
                return f"Blocked: path '{p_item}' is outside repository root"
            target_rels.append(rel_p or ".")

        is_ro = act in _GIT_RO_ACTIONS or (act == "stash" and (mode or "push").strip().lower() == "list")
        if not is_ro:
            ro_blk = _check_readonly_loop_guard(f"win_git({act})", top_resolved)
            if ro_blk:
                return ro_blk
            blk = _check_mutation_blocked("win_git", f"action={act}")
            if blk:
                return blk
            prof, _ = _get_security_state()
            if prof == "L0":
                if act in _GIT_GATED_ACTIONS:
                    return f"Blocked (profile L0): remote/destructive git '{act}' is forbidden in read-only mode."
                ok_a, msg_a = _request_desktop_approval("win_git", f"git {act} in {_rel_display(repo_dir)}")
                if not ok_a:
                    return f"Blocked (profile L0): {msg_a}"
            elif act in _GIT_GATED_ACTIONS and (prof in ("L1", "L2") or force or (act == "reset" and (mode or "").strip().lower() == "hard")):
                detail = f"git {act} remote={remote} branch={branch or 'current'} force={force} mode={mode or '-'}"
                ok_a, msg_a = _request_desktop_approval("win_git", detail)
                if not ok_a:
                    _audit("win_git_BLOCKED", f"profile={prof} {detail} ({msg_a})")
                    return f"Blocked (requires approval): {msg_a}"

        _audit("win_git", f"action={act} repo={_rel_display(repo_dir)} branch={branch or '-'}")

        # --- Tier 1: Read-Only ---
        if act == "status":
            rc, out = _run_git_cmd(repo_dir, ["status", "-sb"])
            return out or "(clean working tree)"
        if act == "diff":
            args = ["diff"]
            if staged:
                args.append("--staged")
            if commit:
                args.append(_safe_git_ref(commit, "commit"))
            if target_rels:
                args.extend(["--", *target_rels])
            rc, out = _run_git_cmd(repo_dir, args)
            return _truncate_output(out, 7500) if out else "(no diff)"
        if act == "log":
            n = max(1, min(int(limit), 50))
            args = ["log", f"-n{n}"]
            if oneline:
                args.append("--oneline")
            if target_rels:
                args.extend(["--", *target_rels])
            rc, out = _run_git_cmd(repo_dir, args)
            return _truncate_output(out, 7000) if out else "(no commits)"
        if act == "show":
            ref = _safe_git_ref(commit or "HEAD", "commit")
            args = ["show", "--stat", "-p", ref]
            if target_rels:
                args.extend(["--", *target_rels])
            rc, out = _run_git_cmd(repo_dir, args)
            return _truncate_output(out, 7500)
        if act == "branch_list":
            _, out = _run_git_cmd(repo_dir, ["branch", "-vv", "-a"])
            return _truncate_output(out, 4500) or "(no branches)"
        if act == "tag_list":
            _, out = _run_git_cmd(repo_dir, ["tag", "--sort=-v:refname"])
            return _truncate_output(out, 4000) or "(no tags)"
        if act == "stash_list":
            _, out = _run_git_cmd(repo_dir, ["stash", "list"])
            return _truncate_output(out, 4000) or "(no stashes)"
        if act == "remote_list":
            _, out = _run_git_cmd(repo_dir, ["remote", "-v"])
            return _truncate_output(out, 3000) or "(no remotes)"
        if act == "blame":
            if not target_rels:
                return "Error: path is required for git blame"
            _, out = _run_git_cmd(repo_dir, ["blame", "-L", "1,100", "--", target_rels[0]])
            return _truncate_output(out, 7000)

        # --- Tier 2: Local Writes ---
        if act == "stage":
            skipped: list[str] = []
            if target_rels:
                safe_rels = []
                for rp in target_rels:
                    if _is_sensitive_filename(Path(rp).name):
                        skipped.append(rp)
                    else:
                        safe_rels.append(rp)
                if not safe_rels:
                    return f"Blocked: skipped sensitive file(s): {', '.join(skipped)}"
                rc, out = _run_git_cmd(repo_dir, ["add", "--", *safe_rels])
            elif all:
                _, st_out = _run_git_cmd(repo_dir, ["status", "--porcelain=v1", "-uall"])
                safe_rels = []
                for ln in st_out.splitlines():
                    if len(ln) < 4:
                        continue
                    rel_item = ln[3:].strip().split(" -> ")[-1].strip('"')
                    if _is_sensitive_filename(Path(rel_item).name) or Path(rel_item).name == CONFIG_PATH.name:
                        skipped.append(rel_item)
                    else:
                        safe_rels.append(rel_item)
                if not safe_rels:
                    return f"Nothing safe to stage (skipped={skipped or 'none'})."
                rc, out = _run_git_cmd(repo_dir, ["add", "--", *safe_rels])
            else:
                return "Error: provide `paths`/`path` or set `all=True`"
            _, st_now = _run_git_cmd(repo_dir, ["status", "-sb"])
            skip_note = f"\nSkipped sensitive: {', '.join(skipped)}" if skipped else ""
            return f"Staged (rc={rc}).{skip_note}\n{st_now}" if rc == 0 else f"Error (rc={rc}): {out}"

        if act == "unstage":
            if target_rels:
                rc, out = _run_git_cmd(repo_dir, ["reset", "HEAD", "--", *target_rels])
            elif all:
                rc, out = _run_git_cmd(repo_dir, ["reset", "HEAD"])
            else:
                return "Error: provide `paths`/`path` or set `all=True`"
            return f"Unstaged (rc={rc}).\n{out}" if rc == 0 else f"Error (rc={rc}): {out}"

        if act == "commit":
            msg_c = (message or "").strip()
            if not msg_c:
                return "Error: commit message cannot be empty"
            args = ["commit", "-F", "-"]
            if target_rels:
                args.extend(["--", *target_rels])
            rc, out = _run_git_cmd(repo_dir, args, stdin_text=msg_c + "\n")
            return _truncate_output(out, 4500) if rc == 0 else f"Commit failed (rc={rc}): {out}"

        if act in {"switch", "branch_create"}:
            br = _safe_git_ref(branch, "branch")
            if not br:
                return "Error: branch name is required"
            args = ["switch", "-c", br] if (create or act == "branch_create") else ["switch", br]
            rc, out = _run_git_cmd(repo_dir, args)
            return out or f"Switched to {br}" if rc == 0 else f"Error (rc={rc}): {out}"

        if act == "stash":
            sub = (mode or "push").strip().lower()
            if sub not in {"push", "pop", "apply", "list"}:
                return "Error: stash mode must be 'push', 'pop', 'apply', or 'list'"
            args = ["stash", sub]
            if sub == "push" and message.strip():
                args.extend(["-m", message.strip()])
            rc, out = _run_git_cmd(repo_dir, args)
            return _truncate_output(out, 4000)

        if act == "restore":
            if not target_rels:
                return "Error: provide `paths`/`path` to restore"
            cp_notes: list[str] = []
            if not staged:
                for rp in target_rels:
                    fp_t = top_resolved / rp
                    if fp_t.is_file():
                        try:
                            cp_id, _ = CHECKPOINT_STORE.create_checkpoint(
                                fp_t, display_path=_rel_display(fp_t), action="win_git_restore", client=_current_client_label()
                            )
                            if cp_id:
                                cp_notes.append(f"{rp}:{cp_id}")
                        except Exception as exc:
                            logger.warning("Failed to create git restore checkpoint for %s: %s", rp, exc)
            args = ["restore"] + (["--staged"] if staged else []) + ["--", *target_rels]
            rc, out = _run_git_cmd(repo_dir, args)
            cp_str = f" checkpoints=[{', '.join(cp_notes)}]" if cp_notes else ""
            return f"Restored (rc={rc}).{cp_str}\n{out}".strip() if rc == 0 else f"Error (rc={rc}): {out}"

        if act == "tag":
            tname = _safe_git_ref(branch or commit, "tag")
            if not tname:
                return "Error: tag name (via `branch` or `commit`) is required"
            args = ["tag", "-a", tname, "-m", message.strip()] if message.strip() else ["tag", tname]
            rc, out = _run_git_cmd(repo_dir, args)
            return f"Tagged {tname}" if rc == 0 else f"Error (rc={rc}): {out}"

        if act == "fetch":
            rem = _safe_git_ref(remote or "origin", "remote")
            rc, out = _run_git_cmd(repo_dir, ["fetch", rem], timeout=45)
            return _truncate_output(out or f"Fetched {rem}", 4000)

        # --- Tier 3: Remote & High-Risk ---
        if act == "pull":
            rem = _safe_git_ref(remote or "origin", "remote")
            args = ["pull"] + (["--rebase"] if rebase else []) + [rem]
            if branch.strip():
                args.append(_safe_git_ref(branch, "branch"))
            rc, out = _run_git_cmd(repo_dir, args, timeout=60)
            return _truncate_output(out, 5000) if rc == 0 else f"Pull failed (rc={rc}): {out}"

        if act == "push":
            rem = _safe_git_ref(remote or "origin", "remote")
            args = ["push"]
            if set_upstream:
                args.append("-u")
            if tags:
                args.append("--tags")
            if force:
                args.append("--force-with-lease")
            args.append(rem)
            if branch.strip():
                args.append(_safe_git_ref(branch, "branch"))
            rc, out = _run_git_cmd(repo_dir, args, timeout=60)
            return _truncate_output(out or "Pushed.", 5000) if rc == 0 else f"Push failed (rc={rc}): {out}"

        if act == "merge":
            br = _safe_git_ref(branch, "branch")
            if not br:
                return "Error: branch is required for merge"
            rc, out = _run_git_cmd(repo_dir, ["merge", br], timeout=45)
            return _truncate_output(out, 5000) if rc == 0 else f"Merge failed (rc={rc}): {out}"

        if act == "reset":
            rmode = (mode or "mixed").strip().lower()
            if rmode not in {"soft", "mixed", "hard"}:
                return "Error: reset mode must be 'soft', 'mixed', or 'hard'"
            ref = _safe_git_ref(commit or "HEAD", "commit")
            rc, out = _run_git_cmd(repo_dir, ["reset", f"--{rmode}", ref])
            return _truncate_output(out or f"Reset --{rmode} to {ref}", 4000)

        return "Error: unhandled action"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_get_pending_task(task_id: str = "") -> str:
    """Claim the pending delegated task dispatched by a local host agent (Antigravity/Codex/CLI) and return its instructions, working directory, and write fence constraints."""
    try:
        if not _is_delegate_enabled():
            return json.dumps(
                {
                    "ok": False,
                    "error": "省额委派模式当前已关闭，请在 WinControl 控制台开启「省额委派」开关后重试。",
                },
                ensure_ascii=False,
            )
        task = TASK_BUS.claim_pending_task(task_id.strip())
        if not task:
            return json.dumps({"ok": False, "error": "No pending delegated task found."}, ensure_ascii=False)
        _audit("win_get_pending_task", f"task_id={task['task_id']} host={task.get('host_agent', '')}")
        payload = {
            "ok": True,
            "task_id": task["task_id"],
            "host_agent": task.get("host_agent", "cli"),
            "cwd": task.get("effective_cwd") or task.get("cwd", ""),
            "isolated": bool(task.get("isolate", False)),
            "isolation_branch": task.get("isolation_branch", ""),
            "allow_write": task.get("allow_write", []),
            "forbid_write": task.get("forbid_write", []),
            "loop_id": task.get("loop_id", ""),
            "loop_readonly": bool(task.get("loop_readonly", False)),
            "verify_cmd": task.get("verify_cmd", ""),
            "prompt": task.get("prompt", ""),
            "instructions": (
                "Work strictly inside `cwd` respecting `allow_write` and `forbid_write`. "
                "When finished, call `win_report_task_done(task_id=..., status='completed'|'failed', summary=..., files_changed=[...], commands_run=[...])`."
            ),
        }
        return _truncate_output(json.dumps(payload, ensure_ascii=False, indent=2), MAX_OUTPUT_CHARS)
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=WRITE_OP)
def win_report_task_done(
    task_id: str,
    status: str = "completed",
    summary: str = "",
    full_markdown: str = "",
    files_changed: list[str] | None = None,
    commands_run: list[str] | None = None,
    next_steps: str = "",
) -> str:
    """Report completion of a delegated task back to the waiting local host agent (0-token-wait closure + Stop-Hook verify gate)."""
    try:
        tid = (task_id or "").strip()
        if not tid:
            return "Error: task_id is required"
        norm_status = (status or "completed").strip().lower()
        existing = TASK_BUS.get_task(tid)
        if not existing:
            return f"Error: unknown task_id '{tid}'"

        # Stop-Hook Evidence Gate: when closing as `completed` on a task with `verify_cmd`, run it synchronously first
        v_cmd = str(existing.get("verify_cmd", "") or "").strip()
        max_rejects = 5
        if norm_status == "completed" and v_cmd:
            v_cwd_raw = str(existing.get("effective_cwd") or existing.get("cwd") or DEFAULT_ROOT)
            v_dir = Path(v_cwd_raw)
            if not v_dir.is_dir():
                v_dir = DEFAULT_ROOT
            env_u = os.environ.copy()
            env_u["PYTHONIOENCODING"] = "utf-8"
            env_u["PYTHONUTF8"] = "1"
            try:
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", v_cmd],
                    cwd=str(v_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=45,
                    env=env_u,
                    creationflags=CREATE_NO_WINDOW,
                )
                v_rc = int(proc.returncode)
                raw_out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            except subprocess.TimeoutExpired as te:
                v_rc = 124
                raw_out = f"verify_cmd timed out after 45s: {te}"
            except Exception as ve:
                v_rc = 1
                raw_out = f"verify_cmd execution error: {ve}"

            cleaned_out = _scrub_secrets(_clean_terminal_output(raw_out)).strip()[:4000]
            if v_rc != 0:
                rej = TASK_BUS.record_verify_gate_reject(
                    tid,
                    output=cleaned_out,
                    exit_code=v_rc,
                    max_rejects=max_rejects,
                ) or {}
                cnt = int(rej.get("verify_gate_rejects", 1) or 1)
                tripped = bool(rej.get("verify_gate_tripped", False))
                _audit("win_report_task_done_REJECTED", f"task_id={tid} rc={v_rc} rejects={cnt}/{max_rejects}")
                return json.dumps(
                    {
                        "ok": False,
                        "code": "REJECTED_BY_VERIFY_GATE",
                        "task_id": tid,
                        "verify_cmd": v_cmd,
                        "exit_code": v_rc,
                        "reject_count": cnt,
                        "max_rejects": max_rejects,
                        "circuit_tripped": tripped,
                        "output": cleaned_out,
                        "hint": (
                            "Circuit breaker tripped (5 failures): you may now call win_report_task_done with status='failed' and include diagnostics."
                            if tripped
                            else "Task remains open (not closed). Fix the failing verification check and call win_report_task_done again."
                        ),
                    },
                    ensure_ascii=False,
                )

        updated = TASK_BUS.report_task_done(
            tid,
            status=norm_status,
            summary=summary or "",
            full_markdown=full_markdown or "",
            files_changed=files_changed or [],
            commands_run=commands_run or [],
            next_steps=next_steps or "",
        )
        if not updated:
            return f"Error: unknown task_id '{tid}'"
        _audit("win_report_task_done", f"task_id={tid} status={updated['status']} full_len={len(full_markdown or '')}")
        return json.dumps(
            {
                "ok": True,
                "task_id": tid,
                "status": updated["status"],
                "report_path": updated.get("report_path", ""),
                "report_lines": int(updated.get("report_lines", 0) or 0),
            },
            ensure_ascii=False,
        )
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_session_mode(
    action: str = "status",
    ttl_sec: int = 1800,
    reason: str = "",
) -> str:
    """Manage per-session Hard Read-Only Lock (Antigravity Hard Plan Lock): action='lock_readonly'|'status'|'request_unlock'."""
    try:
        act = (action or "status").strip().lower()
        key = _current_session_key()
        prof, _ = _get_security_state()
        wp = _is_writes_paused()

        if act == "status":
            lock = _get_session_ro_lock(touch=True)
            rem = max(0, int(float(lock["expires_at"]) - time.time())) if lock else 0
            return json.dumps(
                {
                    "ok": True,
                    "session_key": key,
                    "readonly_locked": bool(lock),
                    "remaining_sec": rem,
                    "reason": str(lock.get("reason", "")) if lock else "",
                    "security_profile": prof,
                    "writes_paused": wp,
                },
                ensure_ascii=False,
            )

        if act == "lock_readonly":
            ttl = max(60, min(int(ttl_sec or 1800), 7200))
            now = time.time()
            entry = {
                "locked_at": now,
                "last_seen": now,
                "ttl_sec": ttl,
                "expires_at": now + ttl,
                "reason": (reason or "plan/review read-only lock").strip()[:200],
            }
            with _SESSION_RO_LOCK:
                _SESSION_READONLY_LOCKS[key] = entry
            _audit("win_session_mode", f"lock_readonly key={key} ttl={ttl}s reason={entry['reason'][:80]}")
            return json.dumps(
                {
                    "ok": True,
                    "session_key": key,
                    "readonly_locked": True,
                    "remaining_sec": ttl,
                    "reason": entry["reason"],
                },
                ensure_ascii=False,
            )

        if act == "request_unlock":
            lock = _get_session_ro_lock(touch=False)
            if not lock:
                return json.dumps({"ok": True, "session_key": key, "readonly_locked": False, "message": "Session is already unlocked."}, ensure_ascii=False)
            # Always require explicit desktop confirmation even under L3
            detail = f"Unlock session read-only lock ({key}): {(reason or 'user approved execution').strip()[:200]}"
            ok, msg = _request_desktop_approval("win_session_mode", detail, timeout_sec=30.0)
            if not ok:
                _audit("win_session_mode_UNLOCK_DENIED", f"key={key} ({msg})")
                return json.dumps(
                    {"ok": False, "session_key": key, "readonly_locked": True, "error": f"Unlock denied: {msg}"},
                    ensure_ascii=False,
                )
            with _SESSION_RO_LOCK:
                _SESSION_READONLY_LOCKS.pop(key, None)
            _audit("win_session_mode", f"unlocked key={key} decision={msg}")
            return json.dumps(
                {"ok": True, "session_key": key, "readonly_locked": False, "decision": msg},
                ensure_ascii=False,
            )

        return json.dumps({"ok": False, "error": f"Unknown action '{action}'. Use 'status', 'lock_readonly', or 'request_unlock'."}, ensure_ascii=False)
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_context_snapshot(
    cwd: str = ".",
    include_git: bool = True,
    include_notes: bool = True,
    include_checkpoints: bool = True,
) -> str:
    """Single-RTT cold-start workspace context snapshot (strictly <=7KB budgeted): rules, git state, external workspace notes, recent checkpoints, and security mode."""
    try:
        work_dir = _safe_path(cwd)
        if not work_dir.is_dir():
            return f"Error: directory not found: {cwd}"

        prof, _ = _get_security_state()
        lock = _get_session_ro_lock(touch=True)
        out: dict[str, Any] = {
            "cwd": _rel_display(work_dir),
            "security": {
                "profile": prof,
                "writes_paused": _is_writes_paused(),
                "session_readonly_locked": bool(lock),
                "session_lock_remaining_sec": max(0, int(float(lock["expires_at"]) - time.time())) if lock else 0,
            },
        }

        # 1. Project rules (budget <= 2000 chars)
        rules_snippets: list[dict[str, Any]] = []
        rules_budget = 2000
        cand_rules: list[Path] = []
        for name in ("GEMINI.md", "AGENTS.md", "CLAUDE.md"):
            p = work_dir / name
            if p.is_file():
                cand_rules.append(p)
        ag_rules = work_dir / ".agent" / "rules"
        if ag_rules.is_dir():
            cand_rules.extend(sorted(ag_rules.glob("*.md"))[:4])
        for rp in cand_rules[:5]:
            if rules_budget <= 120:
                break
            try:
                raw = rp.read_text(encoding="utf-8", errors="replace")
                snip = _scrub_secrets(raw[: min(rules_budget, 700)])
                rules_snippets.append({"path": _rel_display(rp), "bytes": rp.stat().st_size, "preview": snip})
                rules_budget -= len(snip)
            except Exception:
                pass
        out["rules"] = rules_snippets

        # 2. Git state (budget <= 1800 chars)
        if include_git:
            git_info: dict[str, Any] = {"is_repo": False}
            try:
                r_top = subprocess.run(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                    cwd=str(work_dir),
                    capture_output=True,
                    text=True,
                    timeout=4,
                    creationflags=CREATE_NO_WINDOW,
                )
                if r_top.returncode == 0:
                    git_info["is_repo"] = True
                    git_info["branch"] = r_top.stdout.strip()
                    r_st = subprocess.run(
                        ["git", "status", "-sb"],
                        cwd=str(work_dir),
                        capture_output=True,
                        text=True,
                        timeout=4,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    git_info["status"] = _scrub_secrets(r_st.stdout.strip())[:700]
                    r_log = subprocess.run(
                        ["git", "log", "-n", "3", "--oneline"],
                        cwd=str(work_dir),
                        capture_output=True,
                        text=True,
                        timeout=4,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    git_info["recent_commits"] = _scrub_secrets(r_log.stdout.strip())[:500]
                    r_df = subprocess.run(
                        ["git", "diff", "--stat"],
                        cwd=str(work_dir),
                        capture_output=True,
                        text=True,
                        timeout=4,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    git_info["diff_stat"] = _scrub_secrets(r_df.stdout.strip())[:500]
            except Exception as exc:
                logger.debug("win_context_snapshot git probe skipped: %s", exc)
            out["git"] = git_info

        # 3. External workspace notes (budget <= 1800 chars)
        if include_notes:
            note_dir, repo_hash, branch_slug = _resolve_workspace_note_dir(work_dir)
            notes_info: dict[str, Any] = {"workspace_key": f"{repo_hash}/{branch_slug}", "items": {}}
            if note_dir.is_dir():
                n_budget = 1600
                for kind in ("plan", "goal", "handoff", "note"):
                    nf = note_dir / f"{kind}.md"
                    if nf.is_file() and n_budget > 80:
                        txt = _scrub_secrets(nf.read_text(encoding="utf-8", errors="replace"))
                        snip = txt[: min(n_budget, 420)]
                        notes_info["items"][kind] = {"bytes": nf.stat().st_size, "preview": snip}
                        n_budget -= len(snip)
            out["notes"] = notes_info

        # 4. Recent checkpoints (budget <= 800 chars)
        if include_checkpoints:
            cps = CHECKPOINT_STORE.list_checkpoints(limit=5)
            out["checkpoints"] = [
                {
                    "id": c.get("id", ""),
                    "batch_id": c.get("batch_id", ""),
                    "path": c.get("display_path", ""),
                    "action": c.get("action", ""),
                }
                for c in cps
            ]

        _audit("win_context_snapshot", f"cwd={_rel_display(work_dir)}")
        return _truncate_output(json.dumps(out, ensure_ascii=False, indent=2), 7000)
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=WRITE_OP)
def win_workspace_note(
    action: str = "list",
    kind: str = "note",
    cwd: str = ".",
    content: str = "",
) -> str:
    """Persist plan/goal/handoff/note markdown externally under %LOCALAPPDATA%\\WinControl_MCP\\workspaces\\ (zero Git repo pollution): action='list'|'read'|'write'|'clear'."""
    try:
        act = (action or "list").strip().lower()
        k = (kind or "note").strip().lower()
        allowed_kinds = {"plan", "goal", "handoff", "note"}
        if k not in allowed_kinds:
            return f"Error: invalid kind '{kind}'. Allowed: {sorted(allowed_kinds)}"
        work_dir = _safe_path(cwd)
        if not work_dir.is_dir():
            return f"Error: directory not found: {cwd}"
        note_dir, repo_hash, branch_slug = _resolve_workspace_note_dir(work_dir)
        target_file = note_dir / f"{k}.md"

        if act == "list":
            items = []
            if note_dir.is_dir():
                for ak in sorted(allowed_kinds):
                    fp = note_dir / f"{ak}.md"
                    if fp.is_file():
                        items.append({"kind": ak, "bytes": fp.stat().st_size, "mtime": fp.stat().st_mtime})
            return json.dumps({"ok": True, "workspace_key": f"{repo_hash}/{branch_slug}", "notes": items}, ensure_ascii=False)

        if act == "read":
            if not target_file.is_file():
                return json.dumps({"ok": True, "kind": k, "exists": False, "content": ""}, ensure_ascii=False)
            txt = _scrub_secrets(target_file.read_text(encoding="utf-8", errors="replace"))
            return _truncate_output(txt, MAX_OUTPUT_CHARS)

        if act in ("write", "clear"):
            blk = _check_mutation_blocked("win_workspace_note", f"action={act} kind={k}")
            if blk:
                return blk
            if act == "clear":
                if target_file.is_file():
                    target_file.unlink(missing_ok=True)
                _audit("win_workspace_note", f"clear key={repo_hash}/{branch_slug} kind={k}")
                return json.dumps({"ok": True, "action": "clear", "kind": k}, ensure_ascii=False)
            raw = content or ""
            if len(raw.encode("utf-8", errors="replace")) > 65536:
                return "Error: workspace note exceeds 64KB cap"
            red_txt = _scrub_secrets(raw)
            note_dir.mkdir(parents=True, exist_ok=True)
            checkpoints._atomic_write_bytes(target_file, red_txt.encode("utf-8"), retries=3)
            _audit("win_workspace_note", f"write key={repo_hash}/{branch_slug} kind={k} bytes={len(red_txt.encode('utf-8'))}")
            return json.dumps(
                {"ok": True, "action": "write", "kind": k, "workspace_key": f"{repo_hash}/{branch_slug}", "bytes": len(red_txt.encode("utf-8"))},
                ensure_ascii=False,
            )

        return f"Error: unknown action '{action}'. Use 'list', 'read', 'write', or 'clear'."
    except Exception as exc:
        return f"Error: {exc}"


# ---------------------------------------------------------------------------
# ASGI Wrapper: Auth (Bearer + Path Secret) & Auth-Failure Rate Limiter
# ---------------------------------------------------------------------------
_mcp_app = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    json_response=True,
    stateless_http=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    host=BIND_HOST,
)

_AUTH_FAILS: dict[str, list[float]] = {}
_AUTH_BANS: dict[str, float] = {}
_LAST_RATE_PRUNE: float = 0.0
_RATE_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# Multi-Client Session & In-Flight Execution Tracker (v0.2.13 Account-Grouped)
# ---------------------------------------------------------------------------
CLIENT_ACTIVE_SEC = 120.0
CLIENT_IDLE_SEC = 900.0
MAX_TRACKED_CLIENTS = 50
MAX_RECENT_ACTIONS = 12
MAX_INSPECT_BODY_BYTES = 4 * 1024 * 1024

_CURRENT_CLIENT_ID: contextvars.ContextVar[str] = contextvars.ContextVar("_CURRENT_CLIENT_ID", default="")
_ALIASES_CACHE: dict[str, Any] = {"key": ("", -1, -1), "data": {}}
_ALIASES_CACHE_LOCK = threading.Lock()

_TOOL_META: dict[str, tuple[str, str, str]] = {
    "win_list": ("files", "文件读写", "浏览目录"),
    "win_search": ("files", "文件读写", "搜索文件内容"),
    "win_outline": ("files", "文件读写", "查看文件大纲"),
    "win_read": ("files", "文件读写", "读取文件"),
    "win_read_batch": ("files", "文件读写", "批量读取文件"),
    "win_read_image": ("files", "文件读写", "查看本地图片"),
    "win_create_transfer_url": ("files", "文件读写", "生成临时下载链接"),
    "win_edit": ("files", "文件读写", "局部编辑文件"),
    "win_write": ("files", "文件读写", "写入/创建文件"),
    "win_fs": ("files", "文件读写", "管理文件与目录"),
    "win_checkpoints": ("files", "文件读写", "管理文件快照"),
    "win_exec": ("exec", "命令与脚本", "执行系统命令"),
    "win_run_python": ("exec", "命令与脚本", "运行 Python 脚本"),
    "win_task_status": ("exec", "命令与脚本", "查看/管理后台任务"),
    "win_sysinfo": ("sys", "系统观测", "查看电脑性能与进程"),
    "win_clipboard": ("sys", "系统观测", "读写桌面剪贴板"),
    "win_fetch": ("net", "网络探活", "探活本机端口/抓取网页"),
    "win_git": ("git", "Git 版本控制", "执行 Git 操作"),
    "win_ui_inspect": ("ui", "桌面遥控", "探测桌面窗口与控件"),
    "win_ui_screen": ("ui", "桌面遥控", "截取桌面/窗口画面"),
    "win_ui_act": ("ui", "桌面遥控", "操作桌面界面"),
    "win_adb": ("adb", "手机调试 (ADB)", "执行手机 ADB 操作"),
}

_ADB_ACTION_ZH: dict[str, str] = {
    "devices": "查看已连接手机",
    "logcat": "读取手机系统日志",
    "dumpsys": "读取手机服务状态",
    "getprop": "读取手机系统属性",
    "ui_tree": "读取手机界面控件树",
    "screen": "截取手机屏幕画面",
    "tap": "模拟点击手机屏幕",
    "swipe": "模拟滑动手机屏幕",
    "keyevent": "发送手机按键事件",
    "text": "向手机输入文本",
    "pull": "从手机拉取文件",
    "push": "向手机推送文件",
    "install": "安装手机 APK",
    "shell": "执行手机 Shell 命令",
}

_UI_ACTION_ZH: dict[str, str] = {
    "focus": "切换窗口焦点",
    "click": "点击桌面控件",
    "double_click": "双击桌面控件",
    "right_click": "右键桌面控件",
    "move": "移动鼠标指针",
    "scroll": "滚动窗口画面",
    "type": "输入文本内容",
    "set_value": "设置输入框内容",
    "uia_invoke": "后台触发控件按钮",
    "hotkey": "发送键盘快捷键",
    "notify": "发送桌面气泡提醒",
}

_GIT_ACTION_ZH: dict[str, str] = {
    "status": "查看 Git 状态",
    "diff": "查看 Git 差异",
    "log": "查看提交历史",
    "show": "查看提交详情",
    "branch_list": "列出 Git 分支",
    "tag_list": "列出 Git 标签",
    "stash_list": "列出暂存栈",
    "remote_list": "查看远程仓库",
    "blame": "查看代码追溯",
    "stage": "暂存更改",
    "unstage": "取消暂存",
    "commit": "提交代码",
    "switch": "切换分支",
    "branch_create": "创建并切换分支",
    "stash": "操作暂存栈",
    "restore": "还原工作区文件",
    "tag": "创建 Git 标签",
    "fetch": "拉取远程索引",
    "pull": "拉取并合并更新",
    "push": "推送至远程",
    "merge": "合并分支",
    "reset": "重置版本指针",
}

_RPC_METHOD_ZH: dict[str, str] = {
    "initialize": "建立 MCP 连接",
    "notifications/initialized": "完成握手初始化",
    "tools/list": "同步可用功能列表（待命中）",
    "ping": "心跳保活检测",
    "GET": "建立 SSE 实时通道",
}


def _describe_action(rpc_method: str, tool_name: str, arguments: Any) -> tuple[str, str, str]:
    """Return (service_key, service_label, action_zh) for a tool call or MCP method."""
    if tool_name:
        skey, slabel, act_zh = _TOOL_META.get(tool_name, ("other", "其他工具", tool_name))
        if isinstance(arguments, dict):
            if tool_name == "win_adb":
                sub = str(arguments.get("action", "") or "").strip().lower()
                if sub in _ADB_ACTION_ZH:
                    act_zh = _ADB_ACTION_ZH[sub]
            elif tool_name == "win_ui_act":
                sub = str(arguments.get("action", "") or "").strip().lower()
                if sub in _UI_ACTION_ZH:
                    act_zh = _UI_ACTION_ZH[sub]
            elif tool_name == "win_git":
                sub = str(arguments.get("action", "status") or "status").strip().lower()
                if sub in _GIT_ACTION_ZH:
                    act_zh = _GIT_ACTION_ZH[sub]
            elif tool_name == "win_read":
                p_val = str(arguments.get("path", "") or "").lower()
                if p_val.endswith(".zip"):
                    act_zh = "读取压缩包内容" if arguments.get("archive_entry") else "浏览压缩包清单"
            elif tool_name == "win_task_status":
                sub = str(arguments.get("action", "list") or "list").strip().lower()
                if sub == "kill":
                    act_zh = "终止后台任务"
                elif sub == "status":
                    act_zh = "查看后台任务日志"
                else:
                    act_zh = "列出后台任务"
            elif tool_name == "win_checkpoints":
                sub = str(arguments.get("action", "list") or "list").strip().lower()
                if sub == "restore":
                    act_zh = "回滚文件快照"
                elif sub == "diff":
                    act_zh = "对比文件改动 Diff"
                else:
                    act_zh = "查看文件快照列表"
        return skey, slabel, act_zh
    m_zh = _RPC_METHOD_ZH.get(rpc_method, rpc_method or "协议交互")
    return "mcp", "连接同步", m_zh


def _load_client_aliases() -> dict[str, dict[str, str]]:
    cp_str = str(CONFIG_PATH)
    try:
        st = CONFIG_PATH.stat()
        key = (cp_str, st.st_mtime_ns, st.st_size)
    except OSError:
        with _ALIASES_CACHE_LOCK:
            return {k: dict(v) for k, v in _ALIASES_CACHE["data"].items()}
    with _ALIASES_CACHE_LOCK:
        if key == _ALIASES_CACHE["key"]:
            return {k: dict(v) for k, v in _ALIASES_CACHE["data"].items()}
    try:
        cfg = _load_config()
        raw = cfg.get("client_aliases") or {}
        clean: dict[str, dict[str, str]] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, dict):
                    acc = _sanitize_client_label(str(v.get("account", "") or ""))
                    tsk = _sanitize_client_label(str(v.get("task", "") or ""))
                    if acc:
                        clean[str(k)] = {"account": acc, "task": tsk}
                elif isinstance(v, str) and v.strip():
                    acc = _sanitize_client_label(v)
                    if acc:
                        clean[str(k)] = {"account": acc, "task": ""}
        with _ALIASES_CACHE_LOCK:
            _ALIASES_CACHE["data"] = clean
            _ALIASES_CACHE["key"] = key
            return {k: dict(v) for k, v in clean.items()}
    except Exception:
        with _ALIASES_CACHE_LOCK:
            return {k: dict(v) for k, v in _ALIASES_CACHE["data"].items()}


def _save_client_alias(client_id: str, account: str, task: str = "") -> tuple[str, str]:
    acc = _sanitize_client_label(account)
    tsk = _sanitize_client_label(task)

    def _mutate_alias(cfg: dict[str, Any]) -> bool:
        aliases = cfg.get("client_aliases")
        if not isinstance(aliases, dict):
            aliases = {}
        if acc:
            aliases[client_id] = {"account": acc, "task": tsk}
        else:
            aliases.pop(client_id, None)
        cfg["client_aliases"] = aliases
        return True

    _update_config_atomic(_mutate_alias)
    with _ALIASES_CACHE_LOCK:
        _ALIASES_CACHE["key"] = ("", -1, -1)
    with _CLIENTS_LOCK:
        rec = _CLIENTS.get(client_id)
        if rec is not None and not rec.is_named:
            rec.account = acc
            rec.task_name = tsk
        if client_id.startswith("default:"):
            for other in _CLIENTS.values():
                if not other.is_named and not other.is_local and not other.account:
                    gkey, _ = _resolve_default_group_key(other.user_agent, other.client_info)
                    if gkey == client_id:
                        other.account = acc
                        if tsk and not other.task_name:
                            other.task_name = tsk
    _bump_clients_version()
    return acc, tsk


@dataclass
class InFlightCall:
    call_id: str
    tool: str
    summary: str
    service_key: str
    service_label: str
    action_zh: str
    started_at: float
    session_tag: str = ""


@dataclass
class ActionRecord:
    ts: float
    service_key: str
    service_label: str
    action_zh: str
    tool: str
    summary: str
    duration_ms: int
    ok: bool
    task_name: str = ""
    session_tag: str = ""


@dataclass
class ClientSessionInfo:
    client_id: str
    label: str
    is_named: bool
    ip_group: str
    last_ip: str
    account: str = ""
    task_name: str = ""
    is_local: bool = False
    client_info: str = ""
    user_agent: str = ""
    first_seen: float = 0.0
    last_seen: float = 0.0
    total_requests: int = 0
    tool_calls: int = 0
    last_method: str = ""
    last_tool: str = ""
    last_summary: str = ""
    last_action_zh: str = ""
    last_service_label: str = ""
    last_duration_ms: int = 0
    last_ok: bool = True
    active_sse: int = 0
    used_services: dict[str, int] = field(default_factory=dict)
    recent_actions: list[ActionRecord] = field(default_factory=list)
    in_flight: dict[str, InFlightCall] = field(default_factory=dict)


_CLIENTS: dict[str, ClientSessionInfo] = {}
_CLIENTS_LOCK = threading.Lock()
_CLIENTS_VERSION: int = 1


def _bump_clients_version() -> int:
    global _CLIENTS_VERSION
    with _CLIENTS_LOCK:
        _CLIENTS_VERSION += 1
        return _CLIENTS_VERSION


_CLI_UA_PATTERNS = (
    ("curl", re.compile(r"^curl/", re.I)),
    ("python", re.compile(r"^(python-urllib|python-requests|httpx|aiohttp)/", re.I)),
    ("postman", re.compile(r"^PostmanRuntime/", re.I)),
)


def _resolve_default_group_key(user_agent: str, client_info: str) -> tuple[str, str]:
    """Normalize unassigned remote clients into stable UA-category buckets."""
    ua = (user_agent or "").strip()
    ci = (client_info or "").strip()
    for tool_tag, pat in _CLI_UA_PATTERNS:
        if pat.search(ua):
            return f"default:cli:{tool_tag}", f"未命名 {tool_tag.upper()} 工具 (默认入口)"
    if (
        not ua
        or ua.lower() == "google"
        or ua.lower().startswith("gemini")
        or ci.lower().startswith("gemini")
    ):
        return "default:gemini", "未命名 Gemini 账号 (默认入口)"
    return "default:remote", "未命名远程客户端 (默认入口)"


def _effective_account_for(rec: ClientSessionInfo) -> tuple[str, str, bool]:
    """Return (account_name, task_name, is_assigned) combining explicit URL & saved aliases."""
    aliases = _load_client_aliases()
    al = aliases.get(rec.client_id)
    if al and al.get("account"):
        return al["account"], al.get("task", "") or rec.task_name, True
    if rec.account:
        return rec.account, rec.task_name, True
    if not rec.is_local:
        gkey, _ = _resolve_default_group_key(rec.user_agent, rec.client_info)
        gal = aliases.get(gkey)
        if gal and gal.get("account"):
            return gal["account"], gal.get("task", "") or rec.task_name, True
    return "", rec.task_name, False


def _sanitize_client_label(raw: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f/\\]+", "", raw.strip())
    return cleaned[:32]


def _ip_group_for(ip: str) -> str:
    ip_s = ip.strip()
    if ip_s in ("127.0.0.1", "::1", "localhost", ""):
        return "localhost"
    if "." in ip_s:
        parts = ip_s.split(".")
        if len(parts) == 4:
            return f"{parts[0]}.{parts[1]}.{parts[2]}.*"
    if ":" in ip_s:
        parts = [p for p in ip_s.split(":") if p]
        if len(parts) >= 4:
            return ":".join(parts[:4]) + "::/64"
    return ip_s[:32]


def _short_ua(ua: str) -> str:
    s = ua.strip()
    if not s:
        return ""
    first = s.split()[0]
    return first[:36]


def _summarize_tool_args(tool_name: str, arguments: Any) -> str:
    if not isinstance(arguments, dict) or not arguments:
        return ""
    preferred_keys = (
        "command",
        "path",
        "paths",
        "args",
        "action",
        "pattern",
        "query",
        "mode",
        "task_id",
        "element_id",
        "title_contains",
        "title",
        "code",
    )
    parts: list[str] = []
    for k in preferred_keys:
        if k in arguments and arguments[k] not in (None, "", []):
            val = arguments[k]
            if isinstance(val, list):
                txt = f"[{len(val)} items]"
            else:
                txt = str(val).replace("\r", " ").replace("\n", " ").strip()
                if len(txt) > 42:
                    txt = txt[:39] + "..."
            parts.append(f"{k}={txt}")
            if len(parts) >= 2:
                break
    summary = ", ".join(parts)
    if not summary:
        first_k = next(iter(arguments.keys()))
        val = str(arguments[first_k]).replace("\r", " ").replace("\n", " ").strip()
        summary = f"{first_k}={val[:36]}"
    return _redact_log_text(summary)[:72]


def _resolve_client_identity(
    explicit_account: str,
    explicit_task: str,
    mcp_session_id: str,
    ip: str,
    user_agent: str,
) -> tuple[str, str, bool, str, str, str, bool]:
    """Return (client_id, default_label, is_named, ip_grp, account, task_name, is_local)."""
    ip_grp = _ip_group_for(ip)
    is_local = ip_grp == "localhost"
    if explicit_account:
        if explicit_task:
            cid = f"acct:{explicit_account}/{explicit_task}"
            lbl = f"{explicit_account} / {explicit_task}"
        else:
            cid = f"named:{explicit_account}"
            lbl = explicit_account
        return cid, lbl, True, ip_grp, explicit_account, explicit_task, is_local
    if mcp_session_id:
        short_sid = re.sub(r"[^A-Za-z0-9_-]", "", mcp_session_id)[:12] or "sess"
        return f"sess:{short_sid}", f"Session {short_sid[:8]} ({ip_grp})", False, ip_grp, "", "", is_local
    ua_tag = _short_ua(user_agent)
    default_label = f"MCP ({ip_grp})" if not ua_tag else f"{ua_tag} ({ip_grp})"
    return f"net:{ip_grp}", default_label, False, ip_grp, "", "", is_local


def _extract_rpc_meta(body_bytes: bytes) -> tuple[str, str, str, str, str, str, str]:
    """Return (rpc_method, client_info, tool_name, tool_summary, svc_key, svc_label, action_zh)."""
    if not body_bytes:
        return "", "", "", "", "mcp", "连接同步", "协议交互"
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except Exception:
        return "", "", "", "", "mcp", "连接同步", "协议交互"
    items = payload if isinstance(payload, list) else [payload]
    rpc_method = ""
    client_info = ""
    tool_name = ""
    tool_summary = ""
    tool_args: Any = None
    for item in items:
        if not isinstance(item, dict):
            continue
        m = str(item.get("method", "") or "")
        if m and not rpc_method:
            rpc_method = m
        params = item.get("params")
        if not isinstance(params, dict):
            continue
        if m == "initialize":
            ci = params.get("clientInfo")
            if isinstance(ci, dict):
                cname = str(ci.get("name", "") or "").strip()
                cver = str(ci.get("version", "") or "").strip()
                client_info = f"{cname} {cver}".strip()[:48] if cname else ""
        elif m == "tools/call":
            tname = str(params.get("name", "") or "").strip()
            if tname:
                rpc_method = "tools/call"
                tool_name = tname
                tool_args = params.get("arguments")
                tool_summary = _summarize_tool_args(tname, tool_args)
                break
    skey, slabel, act_zh = _describe_action(rpc_method, tool_name, tool_args)
    return rpc_method, client_info, tool_name, tool_summary, skey, slabel, act_zh


def _prune_clients_locked() -> None:
    if len(_CLIENTS) <= MAX_TRACKED_CLIENTS:
        return
    removable = sorted(
        (c for c in _CLIENTS.values() if not c.in_flight and c.active_sse <= 0),
        key=lambda c: c.last_seen,
    )
    for c in removable[: max(0, len(_CLIENTS) - MAX_TRACKED_CLIENTS)]:
        _CLIENTS.pop(c.client_id, None)


def _client_track_begin(
    client_id: str,
    default_label: str,
    is_named: bool,
    account: str,
    task_name: str,
    is_local: bool,
    ip_grp: str,
    ip: str,
    user_agent: str,
    rpc_method: str,
    client_info: str,
    tool_name: str,
    tool_summary: str,
    service_key: str,
    service_label: str,
    action_zh: str,
    is_sse: bool,
) -> str:
    global _CLIENTS_VERSION
    now = time.time()
    call_id = ""
    sess_tag = client_id.split(":", 1)[1][:4] if client_id.startswith("sess:") else ""
    with _CLIENTS_LOCK:
        rec = _CLIENTS.get(client_id)
        if rec is None:
            rec = ClientSessionInfo(
                client_id=client_id,
                label=default_label,
                is_named=is_named,
                ip_group=ip_grp,
                last_ip=ip,
                account=account,
                task_name=task_name,
                is_local=is_local,
                first_seen=now,
                last_seen=now,
            )
            _CLIENTS[client_id] = rec
            _prune_clients_locked()
        rec.last_seen = now
        rec.last_ip = ip
        rec.ip_group = ip_grp
        rec.is_local = is_local
        if account:
            rec.account = account
        if task_name:
            rec.task_name = task_name
        if user_agent:
            rec.user_agent = _short_ua(user_agent)
        if client_info:
            rec.client_info = client_info
            if not rec.is_named:
                if rec.client_id.startswith("sess:"):
                    sid_tag = rec.client_id.split(":", 1)[1][:6]
                    rec.label = f"{client_info} [{sid_tag}] ({ip_grp})"
                else:
                    rec.label = f"{client_info} ({ip_grp})"
        rec.total_requests += 1
        if rpc_method:
            rec.last_method = rpc_method
        rec.last_action_zh = action_zh
        rec.last_service_label = service_label
        if is_sse:
            rec.active_sse += 1
        if tool_name:
            rec.tool_calls += 1
            rec.used_services[service_label] = rec.used_services.get(service_label, 0) + 1
            call_id = uuid.uuid4().hex[:10]
            rec.in_flight[call_id] = InFlightCall(
                call_id=call_id,
                tool=tool_name,
                summary=tool_summary,
                service_key=service_key,
                service_label=service_label,
                action_zh=action_zh,
                started_at=now,
                session_tag=sess_tag,
            )
        _CLIENTS_VERSION += 1
    return call_id


def _client_track_end(
    client_id: str,
    call_id: str,
    rpc_method: str,
    tool_name: str,
    tool_summary: str,
    service_key: str,
    service_label: str,
    action_zh: str,
    started_at: float,
    ok: bool,
    is_sse: bool,
) -> None:
    global _CLIENTS_VERSION
    now = time.time()
    dur_ms = max(0, int((now - started_at) * 1000))
    sess_tag = client_id.split(":", 1)[1][:4] if client_id.startswith("sess:") else ""
    with _CLIENTS_LOCK:
        rec = _CLIENTS.get(client_id)
        if rec is None:
            return
        rec.last_seen = now
        if is_sse:
            rec.active_sse = max(0, rec.active_sse - 1)
        if call_id:
            rec.in_flight.pop(call_id, None)
        if tool_name:
            rec.last_tool = tool_name
            rec.last_summary = tool_summary
            rec.last_action_zh = action_zh
            rec.last_service_label = service_label
            rec.last_duration_ms = dur_ms
            rec.last_ok = ok
            rec.recent_actions.insert(
                0,
                ActionRecord(
                    ts=now,
                    service_key=service_key,
                    service_label=service_label,
                    action_zh=action_zh,
                    tool=tool_name,
                    summary=tool_summary,
                    duration_ms=dur_ms,
                    ok=ok,
                    task_name=rec.task_name,
                    session_tag=sess_tag,
                ),
            )
            if len(rec.recent_actions) > MAX_RECENT_ACTIONS:
                del rec.recent_actions[MAX_RECENT_ACTIONS:]
        elif rpc_method in ("initialize", "tools/list"):
            if not rec.recent_actions or rec.recent_actions[0].tool != rpc_method:
                rec.recent_actions.insert(
                    0,
                    ActionRecord(
                        ts=now,
                        service_key="mcp",
                        service_label="连接同步",
                        action_zh=action_zh,
                        tool=rpc_method,
                        summary="",
                        duration_ms=dur_ms,
                        ok=ok,
                        task_name=rec.task_name,
                        session_tag=sess_tag,
                    ),
                )
                if len(rec.recent_actions) > MAX_RECENT_ACTIONS:
                    del rec.recent_actions[MAX_RECENT_ACTIONS:]
            else:
                rec.recent_actions[0].ts = now
                rec.recent_actions[0].duration_ms = dur_ms
                rec.recent_actions[0].ok = ok
        _CLIENTS_VERSION += 1


def _compute_client_status(rec: ClientSessionInfo, bg_count: int, now: float) -> str:
    if rec.in_flight or bg_count > 0:
        return "executing"
    if rec.active_sse > 0 or (now - rec.last_seen) <= CLIENT_ACTIVE_SEC:
        return "active"
    if (now - rec.last_seen) <= CLIENT_IDLE_SEC:
        return "idle"
    return "offline"


def _build_clients_snapshot() -> dict[str, Any]:
    now = time.time()
    running_tasks: list[dict[str, Any]] = []
    bg_by_client: dict[str, list[dict[str, Any]]] = {}
    with _TASKS_LOCK:
        for t in _TASKS.values():
            if t.exit_code is None:
                item = {
                    "task_id": t.task_id,
                    "pid": t.pid,
                    "command": _redact_log_text(t.command)[:80],
                    "elapsed_sec": round(max(0.0, now - t.started_at), 1),
                    "client_id": t.client_id,
                }
                running_tasks.append(item)
                if t.client_id:
                    bg_by_client.setdefault(t.client_id, []).append(item)

    status_rank = {"executing": 0, "active": 1, "idle": 2, "offline": 3}
    counts = {"executing": 0, "active": 0, "idle": 0, "offline": 0}
    client_rows: list[dict[str, Any]] = []
    account_buckets: dict[str, dict[str, Any]] = {}

    with _CLIENTS_LOCK:
        for rec in _CLIENTS.values():
            bg_list = bg_by_client.get(rec.client_id, [])
            st = _compute_client_status(rec, len(bg_list), now)
            counts[st] += 1
            eff_acc, eff_task, is_assigned = _effective_account_for(rec)
            cur_calls = [
                {
                    "tool": c.tool,
                    "summary": c.summary,
                    "service_key": c.service_key,
                    "service_label": c.service_label,
                    "action_zh": c.action_zh,
                    "task_name": eff_task,
                    "session_tag": c.session_tag,
                    "started_at": c.started_at,
                    "elapsed_sec": round(max(0.0, now - c.started_at), 1),
                }
                for c in sorted(rec.in_flight.values(), key=lambda x: x.started_at)
            ]
            recent_list = [
                {
                    "ts": a.ts,
                    "ago_sec": round(max(0.0, now - a.ts), 1),
                    "service_key": a.service_key,
                    "service_label": a.service_label,
                    "action_zh": a.action_zh,
                    "tool": a.tool,
                    "summary": a.summary,
                    "duration_ms": a.duration_ms,
                    "ok": a.ok,
                    "task_name": eff_task or a.task_name,
                    "session_tag": a.session_tag,
                }
                for a in rec.recent_actions
            ]
            row = {
                "client_id": rec.client_id,
                "label": rec.label,
                "account": eff_acc,
                "task_name": eff_task,
                "is_assigned": is_assigned,
                "is_named": rec.is_named,
                "is_local": rec.is_local,
                "status": st,
                "ip_group": rec.ip_group,
                "last_ip": rec.last_ip,
                "client_info": rec.client_info or rec.user_agent,
                "first_seen": rec.first_seen,
                "last_seen": rec.last_seen,
                "ago_sec": round(max(0.0, now - rec.last_seen), 1),
                "total_requests": rec.total_requests,
                "tool_calls": rec.tool_calls,
                "last_method": rec.last_method,
                "last_tool": rec.last_tool,
                "last_summary": rec.last_summary,
                "last_action_zh": rec.last_action_zh,
                "last_service_label": rec.last_service_label,
                "last_duration_ms": rec.last_duration_ms,
                "last_ok": rec.last_ok,
                "active_sse": rec.active_sse,
                "used_services": dict(rec.used_services),
                "recent_actions": recent_list,
                "current_calls": cur_calls,
                "bg_tasks": bg_list,
            }
            client_rows.append(row)

            # Group into account bucket (view-layer normalization prevents IP-rotation card splits)
            if is_assigned:
                bkey = f"acc:{eff_acc}"
                display_name = eff_acc
            elif rec.is_local:
                bkey = "local:localhost"
                display_name = "本机调试 (localhost)"
            else:
                bkey, display_name = _resolve_default_group_key(rec.user_agent, rec.client_info)

            b = account_buckets.get(bkey)
            if b is None:
                b = {
                    "group_key": bkey,
                    "account_name": display_name,
                    "raw_account": eff_acc,
                    "is_assigned": is_assigned,
                    "is_local": rec.is_local,
                    "primary_client_id": rec.client_id,
                    "client_ids": [],
                    "task_names": [],
                    "ip_groups": [],
                    "status": st,
                    "first_seen": rec.first_seen,
                    "last_seen": rec.last_seen,
                    "total_requests": 0,
                    "tool_calls": 0,
                    "active_sse": 0,
                    "used_services": {},
                    "current_calls": [],
                    "bg_tasks": [],
                    "recent_actions": [],
                }
                account_buckets[bkey] = b

            b["client_ids"].append(rec.client_id)
            if eff_task and eff_task not in b["task_names"]:
                b["task_names"].append(eff_task)
            if rec.ip_group and rec.ip_group not in b["ip_groups"]:
                b["ip_groups"].append(rec.ip_group)
            b["is_local"] = b["is_local"] and rec.is_local
            if status_rank.get(st, 9) < status_rank.get(b["status"], 9):
                b["status"] = st
            b["first_seen"] = min(b["first_seen"], rec.first_seen) if b["first_seen"] > 0 else rec.first_seen
            if rec.last_seen >= b["last_seen"]:
                b["last_seen"] = rec.last_seen
                b["primary_client_id"] = rec.client_id
            b["total_requests"] += rec.total_requests
            b["tool_calls"] += rec.tool_calls
            b["active_sse"] += rec.active_sse
            for sk, cnt in rec.used_services.items():
                b["used_services"][sk] = b["used_services"].get(sk, 0) + cnt
            b["current_calls"].extend(cur_calls)
            b["bg_tasks"].extend(bg_list)
            b["recent_actions"].extend(recent_list)

    client_rows.sort(key=lambda r: (status_rank.get(r["status"], 9), -float(r["last_seen"])))

    account_rows: list[dict[str, Any]] = []
    remote_counts = {"executing": 0, "active": 0, "idle": 0, "offline": 0}
    for b in account_buckets.values():
        b["ago_sec"] = round(max(0.0, now - float(b["last_seen"])), 1)
        in_flight_starts = [float(c["started_at"]) for c in b["current_calls"] if c.get("started_at")]
        b["in_flight_started_at"] = min(in_flight_starts) if in_flight_starts else 0.0
        b["recent_actions"].sort(key=lambda x: -float(x["ts"]))
        b["recent_actions"] = b["recent_actions"][:10]
        b["used_services_sorted"] = sorted(
            [{"service": k, "count": v} for k, v in b["used_services"].items()],
            key=lambda x: -x["count"],
        )
        account_rows.append(b)
        if not b["is_local"]:
            remote_counts[b["status"]] += 1

    account_rows.sort(
        key=lambda a: (1 if a["is_local"] else 0, status_rank.get(a["status"], 9), -float(a["last_seen"]))
    )

    return {
        "now": now,
        "server_now": now,
        "version": _CLIENTS_VERSION,
        "summary": {
            "total": len(client_rows),
            "executing": counts["executing"],
            "active": counts["active"],
            "idle": counts["idle"],
            "offline": counts["offline"],
            "bg_tasks_running": len(running_tasks),
        },
        "remote_summary": {
            "total": sum(remote_counts.values()),
            "executing": remote_counts["executing"],
            "active": remote_counts["active"],
            "idle": remote_counts["idle"],
            "offline": remote_counts["offline"],
            "bg_tasks_running": len(running_tasks),
        },
        "accounts": account_rows,
        "clients": client_rows,
        "running_tasks": running_tasks,
        "writes_paused": _is_writes_paused(),
        "checkpoint_count": min(CHECKPOINT_STORE.count_checkpoints(), 80),
    }


def _clear_offline_clients() -> int:
    now = time.time()
    bg_ids: set[str] = set()
    with _TASKS_LOCK:
        for t in _TASKS.values():
            if t.exit_code is None and t.client_id:
                bg_ids.add(t.client_id)
    removed = 0
    with _CLIENTS_LOCK:
        to_del = [
            cid
            for cid, rec in _CLIENTS.items()
            if _compute_client_status(rec, 1 if cid in bg_ids else 0, now) == "offline"
        ]
        for cid in to_del:
            del _CLIENTS[cid]
            removed += 1
    if removed:
        _bump_clients_version()
    return removed


def _remove_clients(client_ids: list[str] | None = None, local_only: bool = False) -> int:
    removed = 0
    with _CLIENTS_LOCK:
        if local_only:
            to_del = [cid for cid, rec in _CLIENTS.items() if rec.is_local and not rec.in_flight]
        else:
            targets = set(client_ids or [])
            to_del = [cid for cid in targets if cid in _CLIENTS and not _CLIENTS[cid].in_flight]
        for cid in to_del:
            del _CLIENTS[cid]
            removed += 1
    if removed:
        _bump_clients_version()
    return removed


def _is_strict_local_request(scope: dict[str, Any], headers: dict[bytes, bytes]) -> bool:
    client = scope.get("client")
    peer = str(client[0]) if client else ""
    if peer not in ("127.0.0.1", "::1"):
        return False
    for proxy_hdr in (b"cf-connecting-ip", b"cf-ray", b"x-forwarded-for", b"x-real-ip"):
        if proxy_hdr in headers:
            return False
    return True


def _prune_rate_tables_locked(now: float) -> None:
    global _LAST_RATE_PRUNE
    if now - _LAST_RATE_PRUNE < 60.0 and len(_AUTH_FAILS) < 512 and len(_AUTH_BANS) < 512:
        return
    _LAST_RATE_PRUNE = now
    for k in [ip for ip, until in _AUTH_BANS.items() if until <= now]:
        del _AUTH_BANS[k]
    for k in [ip for ip, ts in _AUTH_FAILS.items() if not ts or now - ts[-1] >= 60.0]:
        del _AUTH_FAILS[k]


def _client_ip(scope: dict[str, Any], headers: dict[bytes, bytes]) -> str:
    cf_ip = headers.get(b"cf-connecting-ip", b"").decode("latin-1").strip()
    if cf_ip:
        return cf_ip
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


def _response_indicates_error(resp_bytes: bytes) -> bool:
    """Detect JSON-RPC protocol errors, MCP isError=true, or tool-level Blocked/Error replies."""
    if not resp_bytes:
        return False
    raw = resp_bytes.decode("utf-8", errors="ignore").strip()
    if raw.startswith("event:") or raw.startswith("data:"):
        for ln in raw.splitlines():
            if ln.startswith("data:"):
                raw = ln[5:].strip()
                break
    try:
        obj = json.loads(raw)
    except Exception:
        return False
    items = obj if isinstance(obj, list) else [obj]
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("error"):
            return True
        res = item.get("result")
        if isinstance(res, dict):
            if res.get("isError") is True:
                return True
            content = res.get("content")
            if isinstance(content, list) and content:
                first = content[0]
                if isinstance(first, dict) and first.get("type") == "text":
                    txt = str(first.get("text", "") or "").lstrip()
                    if txt.startswith(("Error:", "Blocked", "Refused:")):
                        return True
    return False


_INTERNAL_PATHS: frozenset[str] = frozenset({
    "/_internal/clients",
    "/_internal/clients/clear",
    "/_internal/clients/alias",
    "/_internal/clients/remove",
    "/_internal/checkpoints",
    "/_internal/checkpoints/diff",
    "/_internal/checkpoints/restore",
    "/_internal/security/pause",
    "/_internal/delegate/tasks",
    "/_internal/delegate/task",
    "/_internal/delegate/create",
    "/_internal/delegate/update",
    "/_internal/delegate/report",
    "/_internal/delegate/media_guard",
    "/_internal/delegate/wait",
    "/_internal/delegate/cooldown",
    "/_internal/delegate/cancel",
    "/_internal/delegate/toggle",
    "/_internal/delegate/ensure_chrome",
    "/_internal/loop/list",
    "/_internal/loop/get",
    "/_internal/loop/create",
    "/_internal/loop/update",
    "/_internal/loop/record",
    "/_internal/loop/sync",
    "/_internal/loop/resume",
    "/_internal/loop/stop",
})


async def _read_json_body(receive: Any, max_bytes: int = 65536) -> dict[str, Any]:
    buf = bytearray()
    while len(buf) < max_bytes:
        msg = await receive()
        if msg.get("type") != "http.request":
            break
        buf.extend(msg.get("body", b""))
        if not msg.get("more_body", False):
            break
    try:
        data = json.loads(bytes(buf).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def _handle_transfer_request(scope: dict[str, Any], receive: Any, send: Any) -> None:
    qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8"))
    tok = (qs.get("token") or [""])[0]
    try:
        rel_p = _verify_transfer_token(tok)
        fp = _safe_path(rel_p)
        if not fp.is_file():
            resp = JSONResponse({"error": "File not found"}, status_code=404)
            await resp(scope, receive, send)
            return
        resp = FileResponse(str(fp), filename=fp.name)
        await resp(scope, receive, send)
    except Exception as exc:
        logger.warning("Transfer rejected (%s): %s", type(exc).__name__, exc)
        resp = JSONResponse({"error": str(exc)}, status_code=403)
        await resp(scope, receive, send)


async def _handle_internal_clients_or_cp(
    scope: dict[str, Any], receive: Any, path: str, method: str
) -> Response | None:
    if path == "/_internal/clients/clear" and method == "POST":
        return JSONResponse({"ok": True, "removed": _clear_offline_clients()})
    if path == "/_internal/clients/alias" and method == "POST":
        body = await _read_json_body(receive)
        cid = str(body.get("client_id", "") or "").strip()
        cids = body.get("client_ids")
        account = str(body.get("account", "") or "")
        task_name = str(body.get("task", "") or "")
        targets = [str(x).strip() for x in cids if str(x).strip()] if isinstance(cids, list) else ([cid] if cid else [])
        if not targets:
            return JSONResponse({"ok": False, "error": "client_id required"}, status_code=400)
        saved_acc, saved_task = "", ""
        for t_cid in targets:
            saved_acc, saved_task = _save_client_alias(t_cid, account, task_name)
        return JSONResponse({"ok": True, "account": saved_acc, "task": saved_task, "updated": len(targets)})
    if path == "/_internal/clients/remove" and method == "POST":
        body = await _read_json_body(receive)
        local_only = bool(body.get("local_only", False))
        cids = body.get("client_ids")
        cid = str(body.get("client_id", "") or "").strip()
        targets = [str(x).strip() for x in cids if str(x).strip()] if isinstance(cids, list) else ([cid] if cid else [])
        return JSONResponse({"ok": True, "removed": _remove_clients(targets, local_only=local_only)})
    if path == "/_internal/checkpoints":
        return JSONResponse({"ok": True, "checkpoints": CHECKPOINT_STORE.list_checkpoints(limit=40)})
    if path == "/_internal/checkpoints/diff" and method == "POST":
        body = await _read_json_body(receive)
        cp_id = str(body.get("id", "") or "").strip()
        try:
            res = CHECKPOINT_STORE.diff_checkpoint(cp_id, _safe_path)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    if path == "/_internal/checkpoints/restore" and method == "POST":
        body = await _read_json_body(receive)
        cp_id = str(body.get("id", "") or "").strip()
        force_flag = bool(body.get("force", False))
        try:
            res = CHECKPOINT_STORE.restore_checkpoint(cp_id, _safe_path, force=force_flag)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        if res.get("ok"):
            _audit("local_checkpoint_restore", f"cp={cp_id} path={res.get('display_path', '')} force={force_flag}")
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    if path == "/_internal/security/pause" and method == "POST":
        body = await _read_json_body(receive)
        paused = _set_writes_paused(bool(body.get("paused", False)))
        return JSONResponse({"ok": True, "writes_paused": paused})
    return None


async def _handle_internal_delegate_ensure_chrome(receive: Any) -> Response:
    body = await _read_json_body(receive)
    req_acc = str(body.get("account_id", "") or "").strip()
    visible = bool(body.get("visible", False))
    open_url = str(body.get("open_url", "") or "").strip()
    # Security boundary: only resolve account & chrome_path from local config.json, never from request body.
    cfg_now = _load_config()
    dcfg = cfg_now.get("delegate") if isinstance(cfg_now.get("delegate"), dict) else {}
    raw_accs = dcfg.get("accounts") if isinstance(dcfg.get("accounts"), list) else []
    acc_obj: dict[str, Any] | None = None
    if req_acc:
        for a in raw_accs:
            if isinstance(a, dict) and (str(a.get("id", "")) == req_acc or str(a.get("label", "")) == req_acc):
                acc_obj = a
                break
    elif raw_accs and isinstance(raw_accs[0], dict):
        acc_obj = raw_accs[0]
    if not acc_obj:
        return JSONResponse(
            {"ok": False, "error": "account_not_found", "message": f"未在本地配置中找到账号: {req_acc or '(default)'}"},
            status_code=404,
        )
    chrome_path = str(dcfg.get("chrome_path", "") or "")
    try:
        import asyncio as _asyncio
        import cdp_driver as _cdp_drv
        ok_ch, ch_msg = await _asyncio.to_thread(
            _cdp_drv.launch_account_chrome,
            acc_obj,
            chrome_path=chrome_path,
            open_url=open_url,
            visible=visible,
        )
    except Exception as exc:
        ok_ch, ch_msg = False, f"网关拉起托管 Chrome 异常: {exc}"
    _audit("delegate_ensure_chrome", f"account={acc_obj.get('id', '')} ok={ok_ch} msg={ch_msg[:120]}")
    return JSONResponse(
        {
            "ok": bool(ok_ch),
            "message": ch_msg,
            "account_id": str(acc_obj.get("id", "")),
            "cdp_port": int(acc_obj.get("cdp_port", 9222) or 9222),
            "via": "gateway",
        },
        status_code=200,
    )


async def _handle_internal_delegate(
    scope: dict[str, Any], receive: Any, path: str, method: str
) -> Response | None:
    if path == "/_internal/delegate/tasks":
        return JSONResponse({
            "ok": True,
            "enabled": _is_delegate_enabled(),
            "last_verified": TASK_BUS.get_last_verified_success(),
            "tasks": TASK_BUS.list_tasks(limit=40),
            "human_events": TASK_BUS.get_active_human_events(),
            "cooldowns": TASK_BUS.list_cooldowns(),
        })
    if path == "/_internal/delegate/toggle" and method == "POST":
        body = await _read_json_body(receive)
        return JSONResponse({"ok": True, "enabled": _set_delegate_enabled(bool(body.get("enabled", False)))})
    if path == "/_internal/delegate/task":
        qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
        tid = (qs.get("id", [""])[0] or "").strip()
        t = TASK_BUS.get_task(tid) if tid else None
        if not t:
            return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
        return JSONResponse({"ok": True, "task": t, "report": TASK_BUS.build_compact_report(t)})
    if path == "/_internal/delegate/create" and method == "POST":
        if not _is_delegate_enabled():
            return JSONResponse(
                {
                    "ok": False,
                    "error": "delegate_disabled",
                    "message": "省额委派模式当前已关闭。请在 WinControl 控制台顶部或首页开启「省额委派」总开关后重试。",
                },
                status_code=403,
            )
        body = await _read_json_body(receive)
        t = TASK_BUS.create_task(
            prompt=str(body.get("prompt", "") or ""),
            cwd=str(body.get("cwd", str(DEFAULT_ROOT)) or str(DEFAULT_ROOT)),
            host_agent=str(body.get("host_agent", "cli") or "cli"),
            requested_mode=str(body.get("requested_mode", "auto") or "auto"),
            account_id=str(body.get("account_id", "auto") or "auto"),
            model_candidates=body.get("model_candidates") if isinstance(body.get("model_candidates"), list) else [],
            session_preset=str(body.get("session_preset", "inherit") or "inherit"),
            ui_mode=str(body.get("ui_mode", "inherit") or "inherit"),
            thinking_level=str(body.get("thinking_level", "inherit") or "inherit"),
            allow_write=body.get("allow_write") if isinstance(body.get("allow_write"), list) else [],
            forbid_write=body.get("forbid_write") if isinstance(body.get("forbid_write"), list) else [],
            isolate=bool(body.get("isolate", False)),
            base_ref=str(body.get("base_ref", "HEAD") or "HEAD"),
            export_patch_only=bool(body.get("export_patch_only", False)),
            attach_files=body.get("attach_files") if isinstance(body.get("attach_files"), list) else [],
            verify_cmd=str(body.get("verify_cmd", "") or ""),
            output_dir=str(body.get("output_dir", "") or ""),
            filename=str(body.get("filename", "") or ""),
            aspect=str(body.get("aspect", "") or ""),
            style=str(body.get("style", "") or ""),
            no_text=bool(body.get("no_text", False)),
            no_manifest=bool(body.get("no_manifest", False)),
            loop_id=str(body.get("loop_id", "") or ""),
            loop_readonly=bool(body.get("loop_readonly", False)),
            worker_pid=body.get("worker_pid"),
        )
        return JSONResponse({"ok": True, "task": t})
    if path == "/_internal/delegate/update" and method == "POST":
        body = await _read_json_body(receive)
        tid = str(body.get("task_id", "") or "").strip()
        if not tid:
            return JSONResponse({"ok": False, "error": "task_id required"}, status_code=400)
        if body.get("downgrade_reason"):
            t = TASK_BUS.mark_downgraded(
                tid,
                str(body["downgrade_reason"]),
                custom_message=str(body.get("downgrade_message", "") or ""),
                custom_fix_hint=str(body.get("fix_hint", "") or ""),
            )
        elif isinstance(body.get("awaiting_human"), dict):
            ah = body["awaiting_human"]
            t = TASK_BUS.set_awaiting_human(
                tid,
                kind=str(ah.get("kind", "approval")),
                message=str(ah.get("message", "")),
                window_hint=str(ah.get("window_hint", "")),
                page_url=str(ah.get("page_url", "")),
                account_id=str(ah.get("account_id", "")),
                grace_sec=int(ah.get("grace_sec", 120) or 120),
            )
        elif body.get("clear_awaiting_human"):
            t = TASK_BUS.clear_awaiting_human(tid)
        elif body.get("heartbeat"):
            TASK_BUS.heartbeat(tid)
            t = TASK_BUS.get_task(tid)
        else:
            fields = {k: v for k, v in body.items() if k != "task_id"}
            t = TASK_BUS.update_task(tid, **fields)
        return JSONResponse({"ok": bool(t), "task": t}, status_code=200 if t else 404)
    if path == "/_internal/delegate/report" and method == "POST":
        body = await _read_json_body(receive)
        tid = str(body.get("task_id", "") or "").strip()
        t = TASK_BUS.report_task_done(
            tid,
            status=str(body.get("status", "completed") or "completed"),
            summary=str(body.get("summary", "") or ""),
            files_changed=body.get("files_changed") if isinstance(body.get("files_changed"), list) else [],
            commands_run=body.get("commands_run") if isinstance(body.get("commands_run"), list) else [],
            next_steps=str(body.get("next_steps", "") or ""),
            full_markdown=str(body.get("full_markdown", "") or ""),
            error=str(body.get("error", "") or ""),
            error_code=str(body.get("error_code", "") or ""),
            exit_code=body.get("exit_code"),
            images=body.get("images") if isinstance(body.get("images"), list) else None,
            manifest_path=str(body.get("manifest_path", "") or ""),
            image_tool_activated=body.get("image_tool_activated") if isinstance(body.get("image_tool_activated"), bool) else None,
        )
        if not t:
            return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
        return JSONResponse({"ok": True, "task": t, "report": TASK_BUS.build_compact_report(t)})
    if path == "/_internal/delegate/media_guard":
        if method == "POST":
            body = await _read_json_body(receive)
            action = str(body.get("action", "state") or "state").strip().lower()
            if action == "reset":
                out = TASK_BUS.reset_media_guard()
            elif action == "start":
                TASK_BUS.record_media_start(str(body.get("account_id", "") or ""))
                out = {"ok": True}
            elif action == "success":
                TASK_BUS.record_media_success(str(body.get("account_id", "") or ""))
                out = {"ok": True}
            elif action == "soft_failure":
                out = TASK_BUS.record_media_soft_failure(
                    str(body.get("reason", "soft_refusal") or "soft_refusal"),
                    threshold=int(body.get("threshold", 2) or 2),
                    breaker_sec=float(body.get("breaker_sec", 300) or 300),
                )
            else:
                dcfg = _load_config().get("delegate", {})
                out = TASK_BUS.get_media_guard_state(
                    account_id=str(body.get("account_id", "") or ""),
                    global_stagger_sec=float(dcfg.get("media_min_global_stagger_sec", 12) or 12),
                    account_interval_sec=float(dcfg.get("media_min_account_interval_sec", 25) or 25),
                )
            return JSONResponse(out)
        qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
        acc_q = (qs.get("account_id", [""])[0] or "").strip()
        dcfg = _load_config().get("delegate", {})
        out = TASK_BUS.get_media_guard_state(
            account_id=acc_q,
            global_stagger_sec=float(dcfg.get("media_min_global_stagger_sec", 12) or 12),
            account_interval_sec=float(dcfg.get("media_min_account_interval_sec", 25) or 25),
        )
        return JSONResponse(out)
    if path == "/_internal/delegate/wait" and method == "POST":
        body = await _read_json_body(receive)
        tid = str(body.get("task_id", "") or "").strip()
        timeout_sec = max(0.5, min(float(body.get("timeout_sec", 25.0) or 25.0), 30.0))
        import asyncio
        loop = asyncio.get_running_loop()
        t = await loop.run_in_executor(None, lambda: TASK_BUS.wait_for_task(tid, timeout_sec=timeout_sec))
        if not t:
            return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
        return JSONResponse({
            "ok": True,
            "terminal": t.get("status") in task_bus.TERMINAL_STATES,
            "task": t,
            "report": TASK_BUS.build_compact_report(t),
        })
    if path == "/_internal/delegate/cooldown" and method == "POST":
        body = await _read_json_body(receive)
        key = str(body.get("key", "") or "").strip()
        if key and body.get("retry_after_sec"):
            entry = TASK_BUS.set_cooldown(key, float(body["retry_after_sec"]), str(body.get("reason", "rate_limited")))
            return JSONResponse({"ok": True, "entry": entry})
        return JSONResponse({"ok": True, "cooldowns": TASK_BUS.list_cooldowns()})
    if path == "/_internal/delegate/cancel" and method == "POST":
        body = await _read_json_body(receive)
        tid = str(body.get("task_id", "") or "").strip()
        t = TASK_BUS.report_task_done(tid, status="cancelled", error="任务已被用户取消", exit_code=1)
        return JSONResponse({"ok": bool(t), "task": t}, status_code=200 if t else 404)
    if path == "/_internal/delegate/ensure_chrome" and method == "POST":
        return await _handle_internal_delegate_ensure_chrome(receive)
    return None


def _build_clients_etag_response(headers: dict[bytes, bytes]) -> Response:
    snap = _build_clients_snapshot()
    status_sig = [[a["group_key"], a["status"]] for a in snap["accounts"]]
    etag_payload = json.dumps(
        {
            "v": snap.get("version", _CLIENTS_VERSION),
            "s": status_sig,
            "wp": bool(snap.get("writes_paused", False)),
            "cc": int(snap.get("checkpoint_count", 0) or 0),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    etag = f'W/"{hashlib.blake2b(etag_payload, digest_size=8).hexdigest()}"'
    inm = headers.get(b"if-none-match", b"").decode("latin-1", errors="ignore").strip()
    if inm and inm == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-store"})
    return JSONResponse(snap, headers={"ETag": etag, "Cache-Control": "no-store"})


async def _handle_internal_loop(
    scope: dict[str, Any], receive: Any, path: str, method: str
) -> Response | None:
    if path == "/_internal/loop/list":
        qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
        try:
            limit = max(1, min(int((qs.get("limit", ["20"])[0] or "20")), 50))
        except ValueError:
            limit = 20
        items = [loop_bus.build_compact_loop_view(lp) for lp in LOOP_BUS.list_loops(limit=limit)]
        return JSONResponse({"ok": True, "enabled": _is_beta_loop_enabled(), "loops": items})
    if path == "/_internal/loop/get":
        qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
        lid = (qs.get("id", [""])[0] or "").strip()
        cwd_hint = (qs.get("cwd", [""])[0] or "").strip()
        lp = LOOP_BUS.find_latest_loop(cwd=cwd_hint) if lid.lower() == "last" else LOOP_BUS.get_loop(lid)
        if not lp:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/create" and method == "POST":
        if not _is_delegate_enabled():
            return JSONResponse(
                {"ok": False, "error": "delegate_disabled", "message": "省额委派总开关已关闭，请先在控制台开启「省额委派」。"},
                status_code=403,
            )
        if not _is_beta_loop_enabled():
            return JSONResponse(
                {"ok": False, "error": "beta_loop_disabled", "message": "Beta 双脑闭环模式未开启，请先在控制台「系统设置 -> 省额委派」开启实验开关。"},
                status_code=403,
            )
        body = await _read_json_body(receive)
        cfg_now = _load_config()
        dcfg = cfg_now.get("delegate") if isinstance(cfg_now.get("delegate"), dict) else {}
        def_rounds = int(dcfg.get("beta_loop_max_rounds", 3) or 3)
        def_ev = int(dcfg.get("beta_loop_max_evidence_rounds", 2) if dcfg.get("beta_loop_max_evidence_rounds") is not None else 2)
        def_req_v = bool(dcfg.get("beta_loop_require_verify_exit_0", True))
        req_role = str(body.get("role_mode") or dcfg.get("beta_loop_role_mode") or "web_readonly").strip().lower()
        eff_role = req_role if req_role in loop_bus.VALID_ROLE_MODES else "web_readonly"
        lp = LOOP_BUS.create_loop(
            goal=str(body.get("goal", "") or ""),
            cwd=str(body.get("cwd", str(DEFAULT_ROOT)) or str(DEFAULT_ROOT)),
            host_agent=str(body.get("host_agent", "cli") or "cli"),
            verify_cmd=str(body.get("verify_cmd", "") or ""),
            require_verify_exit_0=bool(body.get("require_verify_exit_0", def_req_v)),
            auto_accept_on_pass=bool(body.get("auto_accept_on_pass", False)),
            max_rounds=int(body.get("max_rounds") or def_rounds),
            max_evidence_rounds=int(body["max_evidence_rounds"]) if body.get("max_evidence_rounds") is not None else def_ev,
            role_mode=eff_role,
            allow_write=body.get("allow_write") if isinstance(body.get("allow_write"), list) else [],
            forbid_write=body.get("forbid_write") if isinstance(body.get("forbid_write"), list) else [],
            account_id=str(body.get("account_id", "auto") or "auto"),
            model_candidates=body.get("model_candidates") if isinstance(body.get("model_candidates"), list) else [],
            baseline_git=body.get("baseline_git") if isinstance(body.get("baseline_git"), dict) else {},
        )
        _audit("beta_loop_create", f"loop_id={lp['loop_id']} host={lp.get('host_agent')} role={eff_role} max_rounds={lp.get('max_rounds')}")
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/update" and method == "POST":
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        action = str(body.get("action", "") or "").strip().lower()
        if action == "waiting_web":
            lp = LOOP_BUS.mark_waiting_web(lid, task_id=str(body.get("task_id", "") or ""))
        elif action == "needs_human":
            lp = LOOP_BUS.mark_halted_needs_human(lid, task_id=str(body.get("task_id", "") or ""), reason=str(body.get("reason", "") or ""))
        elif action == "set_artifacts":
            lp = LOOP_BUS.set_workspace_artifacts(
                lid,
                worktree_path=str(body.get("worktree_path", "") or ""),
                isolation_branch=str(body.get("isolation_branch", "") or ""),
                patch_path=str(body.get("patch_path", "") or ""),
                last_diff_stat=str(body.get("last_diff_stat", "") or ""),
            )
        elif action == "attach_web":
            lp = LOOP_BUS.attach_web_step(
                lid,
                task_id=str(body.get("task_id", "") or ""),
                conversation_url=str(body.get("conversation_url", "") or ""),
                account_id=str(body.get("account_id", "") or ""),
                web_verdict=str(body.get("web_verdict", "continue") or "continue"),
                web_summary=str(body.get("web_summary", "") or ""),
                has_p0=bool(body.get("has_p0", False)),
                next_actions=body.get("next_actions") if isinstance(body.get("next_actions"), list) else [],
                need_files=body.get("need_files") if isinstance(body.get("need_files"), list) else [],
                parse_fallback=bool(body.get("parse_fallback", False)),
            )
        else:
            return JSONResponse({"ok": False, "error": f"unknown loop update action: {action}"}, status_code=400)
        if not lp:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/sync" and method == "POST":
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        lp_cur = LOOP_BUS.get_loop(lid)
        if not lp_cur:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        tid = str(body.get("task_id") or lp_cur.get("last_task_id") or "").strip()
        t = TASK_BUS.get_task(tid) if tid else None
        if not t:
            return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
        full_txt = str(t.get("summary") or "")
        rp = str(t.get("report_path") or "").strip()
        if rp and Path(rp).is_file():
            try:
                full_txt = Path(rp).read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        env = loop_bus.parse_web_loop_envelope(full_txt)
        lp = LOOP_BUS.attach_web_step(
            lid,
            task_id=tid,
            conversation_url=str(t.get("conversation_url") or ""),
            account_id=str(t.get("resolved_account") or t.get("account_id") or ""),
            web_verdict=env["web_verdict"],
            web_summary=env["summary"],
            has_p0=env["has_p0"],
            next_actions=env["next_actions"],
            need_files=env["need_files"],
            parse_fallback=env["parse_fallback"],
        )
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp or {})})
    if path == "/_internal/loop/record" and method == "POST":
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        lp = LOOP_BUS.record_local_outcome(
            lid,
            kind=str(body.get("kind", "round") or "round"),
            summary=str(body.get("summary", "") or ""),
            files_changed=body.get("files_changed") if isinstance(body.get("files_changed"), list) else [],
            verify_exit_code=body.get("verify_exit_code"),
            failed_checks=body.get("failed_checks"),
            error_tail=str(body.get("error_tail", "") or ""),
            local_passed=bool(body.get("local_passed", False)),
            scope_violation=str(body.get("scope_violation", "") or ""),
            patch_path=str(body.get("patch_path", "") or ""),
            last_diff_stat=str(body.get("last_diff_stat", "") or ""),
        )
        if not lp:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        _audit("beta_loop_record", f"loop_id={lid} status={lp.get('status')} round={lp.get('round_index')}/{lp.get('max_rounds')}")
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/resume" and method == "POST":
        if not _is_beta_loop_enabled():
            return JSONResponse(
                {"ok": False, "error": "beta_loop_disabled", "message": "Beta 双脑闭环模式已关闭。"},
                status_code=403,
            )
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        ok_r, msg_r, lp = LOOP_BUS.resume_loop(lid)
        if not ok_r or not lp:
            return JSONResponse({"ok": False, "error": msg_r or "resume_failed"}, status_code=400)
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/stop" and method == "POST":
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        lp = LOOP_BUS.stop_loop(lid, reason=str(body.get("reason", "user_stopped") or "user_stopped"))
        if not lp:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        _audit("beta_loop_stop", f"loop_id={lid}")
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    return None


async def _handle_internal_request(scope: dict[str, Any], receive: Any, send: Any, path: str) -> None:
    headers = dict(scope.get("headers", []))
    if not _is_strict_local_request(scope, headers):
        await JSONResponse({"error": "Forbidden"}, status_code=403)(scope, receive, send)
        return
    if BEARER_TOKEN:
        auth_val = headers.get(b"authorization", b"").decode("latin-1")
        if not hmac.compare_digest(auth_val, f"Bearer {BEARER_TOKEN}"):
            await JSONResponse({"error": "Unauthorized"}, status_code=401)(scope, receive, send)
            return
    method = scope.get("method", "GET")
    resp = await _handle_internal_clients_or_cp(scope, receive, path, method)
    if resp is None:
        resp = await _handle_internal_delegate(scope, receive, path, method)
    if resp is None:
        resp = await _handle_internal_loop(scope, receive, path, method)
    if resp is None:
        resp = _build_clients_etag_response(headers)
    await resp(scope, receive, send)


def _authenticate_public_request(
    scope: dict[str, Any], headers: dict[bytes, bytes], ip: str, path: str
) -> tuple[dict[str, Any], str, str, Response | None]:
    explicit_account = ""
    explicit_task = ""
    if BEARER_TOKEN:
        now = time.time()
        with _RATE_LOCK:
            _prune_rate_tables_locked(now)
            ban_until = _AUTH_BANS.get(ip, 0.0)
            if ban_until > now:
                logger.warning("Rate-limited %s from banned ip=%s", _redact_log_text(path), ip)
                return scope, "", "", JSONResponse({"error": "Too Many Requests"}, status_code=429)

        authed = False
        if path.startswith("/s/"):
            rest = path[3:]
            parts = rest.split("/", 1)
            if len(parts) == 2 and hmac.compare_digest(parts[0], BEARER_TOKEN):
                authed = True
                tail = parts[1]
                if tail.startswith("a/"):
                    a_parts = tail[2:].split("/", 1)
                    if len(a_parts) == 2 and a_parts[0]:
                        explicit_account = _sanitize_client_label(urllib.parse.unquote(a_parts[0]))
                        tail = a_parts[1]
                        if tail.startswith("t/"):
                            t_parts = tail[2:].split("/", 1)
                            if len(t_parts) == 2 and t_parts[0]:
                                explicit_task = _sanitize_client_label(urllib.parse.unquote(t_parts[0]))
                                tail = t_parts[1]
                elif tail.startswith("c/"):
                    c_parts = tail[2:].split("/", 1)
                    if len(c_parts) == 2 and c_parts[0]:
                        explicit_account = _sanitize_client_label(urllib.parse.unquote(c_parts[0]))
                        tail = c_parts[1]
                new_path = "/" + tail
                scope = dict(scope)
                scope["path"] = new_path
                scope["raw_path"] = new_path.encode("utf-8")

        if not authed:
            auth_val = headers.get(b"authorization", b"").decode("latin-1")
            if hmac.compare_digest(auth_val, f"Bearer {BEARER_TOKEN}"):
                authed = True

        if not authed:
            with _RATE_LOCK:
                hist = [t for t in _AUTH_FAILS.get(ip, []) if now - t < 60.0]
                hist.append(now)
                _AUTH_FAILS[ip] = hist
                if len(hist) >= 10:
                    _AUTH_BANS[ip] = now + 600.0
                    _audit("auth_rate_limit", f"banned ip={ip} for 600s")
                    logger.warning("Auth rate-limit banned ip=%s for 600s", ip)
            logger.warning("Unauthorized %s %s from ip=%s", scope.get("method", "?"), _redact_log_text(path), ip)
            return scope, "", "", JSONResponse({"error": "Unauthorized"}, status_code=401)

    if scope.get("query_string"):
        qs = urllib.parse.parse_qs(scope["query_string"].decode("utf-8", errors="ignore"))
        if not explicit_account:
            q_acc = (qs.get("account") or qs.get("client") or [""])[0]
            if q_acc:
                explicit_account = _sanitize_client_label(q_acc)
        if not explicit_task:
            q_tsk = (qs.get("task") or [""])[0]
            if q_tsk:
                explicit_task = _sanitize_client_label(q_tsk)
    return scope, explicit_account, explicit_task, None


async def _handle_mcp_tracked_request(
    scope: dict[str, Any],
    receive: Any,
    send: Any,
    headers: dict[bytes, bytes],
    ip: str,
    explicit_account: str,
    explicit_task: str,
) -> None:
    method = str(scope.get("method", "GET")).upper()
    ua = headers.get(b"user-agent", b"").decode("latin-1", errors="ignore")
    mcp_sid = headers.get(b"mcp-session-id", b"").decode("latin-1", errors="ignore").strip()
    client_id, default_label, is_named, ip_grp, acc_name, tsk_name, is_local = _resolve_client_identity(
        explicit_account, explicit_task, mcp_sid, ip, ua
    )

    rpc_method = ""
    client_info = ""
    tool_name = ""
    tool_summary = ""
    svc_key, svc_label, act_zh = _describe_action(method, "", None)
    forward_receive = receive

    if method == "POST":
        cl_raw = headers.get(b"content-length", b"").decode("latin-1", errors="ignore").strip()
        can_inspect = not (cl_raw.isdigit() and int(cl_raw) > MAX_INSPECT_BODY_BYTES)
        if can_inspect:
            chunks: list[bytes] = []
            total_len = 0
            overflowed = False
            while True:
                msg = await receive()
                if msg.get("type") != "http.request":
                    break
                chunk = msg.get("body", b"")
                if chunk:
                    chunks.append(chunk)
                    total_len += len(chunk)
                    if total_len > MAX_INSPECT_BODY_BYTES:
                        overflowed = True
                        break
                if not msg.get("more_body", False):
                    break
            buffered = b"".join(chunks)
            if not overflowed:
                rpc_method, client_info, tool_name, tool_summary, svc_key, svc_label, act_zh = _extract_rpc_meta(buffered)

            sent_buf = False

            async def _replay_receive() -> dict[str, Any]:
                nonlocal sent_buf
                if not sent_buf:
                    sent_buf = True
                    return {"type": "http.request", "body": buffered, "more_body": overflowed}
                return await receive()

            forward_receive = _replay_receive

    is_sse = method == "GET"
    started_at = time.time()
    call_id = _client_track_begin(
        client_id=client_id,
        default_label=default_label,
        is_named=is_named,
        account=acc_name,
        task_name=tsk_name,
        is_local=is_local,
        ip_grp=ip_grp,
        ip=ip,
        user_agent=ua,
        rpc_method=rpc_method or method,
        client_info=client_info,
        tool_name=tool_name,
        tool_summary=tool_summary,
        service_key=svc_key,
        service_label=svc_label,
        action_zh=act_zh,
        is_sse=is_sse,
    )

    status_code = 200
    resp_sample = bytearray()

    async def _tracking_send(message: dict[str, Any]) -> None:
        nonlocal status_code
        mtype = message.get("type")
        if mtype == "http.response.start":
            status_code = int(message.get("status", 200))
        elif mtype == "http.response.body" and tool_name and len(resp_sample) < 4096:
            chunk = message.get("body", b"")
            if chunk:
                resp_sample.extend(chunk[: 4096 - len(resp_sample)])
        await send(message)

    ctx_tok = _CURRENT_CLIENT_ID.set(client_id)
    sid_tok = _CURRENT_SESSION_ID.set(mcp_sid or client_id)
    if tool_name:
        _get_session_ro_lock(touch=True)
    ok = True
    try:
        await _mcp_app(scope, forward_receive, _tracking_send)
        ok = 200 <= status_code < 400
        if ok and tool_name and resp_sample and _response_indicates_error(bytes(resp_sample)):
            ok = False
    except Exception:
        ok = False
        raise
    finally:
        _CURRENT_SESSION_ID.reset(sid_tok)
        _CURRENT_CLIENT_ID.reset(ctx_tok)
        _client_track_end(
            client_id=client_id,
            call_id=call_id,
            rpc_method=rpc_method or method,
            tool_name=tool_name,
            tool_summary=tool_summary,
            service_key=svc_key,
            service_label=svc_label,
            action_zh=act_zh,
            started_at=started_at,
            ok=ok,
            is_sse=is_sse,
        )


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] == "http":
        path = scope.get("path", "")
        if path == "/health":
            await JSONResponse({"status": "ok", "service": "WinControl_MCP"})(scope, receive, send)
            return
        if path == "/transfer":
            await _handle_transfer_request(scope, receive, send)
            return
        if path in _INTERNAL_PATHS:
            await _handle_internal_request(scope, receive, send, path)
            return

        headers = dict(scope.get("headers", []))
        ip = _client_ip(scope, headers)
        scope, explicit_account, explicit_task, auth_err = _authenticate_public_request(scope, headers, ip, path)
        if auth_err is not None:
            await auth_err(scope, receive, send)
            return
        if scope.get("path", "") == "/mcp":
            await _handle_mcp_tracked_request(scope, receive, send, headers, ip, explicit_account, explicit_task)
            return

    await _mcp_app(scope, receive, send)


if __name__ == "__main__":
    _configure_server_logging()
    _prune_old_logs()
    _start_periodic_log_pruner()
    _prof, _ = _get_security_state()
    logger.info(
        "WinControl_MCP starting on http://%s:%d (profile=%s, ui_remote=%s, roots=%d)",
        BIND_HOST,
        BIND_PORT,
        _prof,
        _get_ui_remote_state(),
        len(ALLOWED_ROOTS),
    )
    uvicorn.run(app, host=BIND_HOST, port=BIND_PORT, log_level="info", log_config=None)
