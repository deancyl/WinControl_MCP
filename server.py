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
from runtime_common import CREATE_NO_WINDOW, NO_PROXY_OPENER
import server_internal_api
import server_security
import tools_git_fs

server_security.bind_server(sys.modules[__name__])
tools_git_fs.bind_server(sys.modules[__name__])
server_internal_api.bind_server(sys.modules[__name__])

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

# Re-exported security constants & guards from server_security.py
SENSITIVE_DIRS = server_security.SENSITIVE_DIRS
IGNORE_DIRS = server_security.IGNORE_DIRS
BINARY_EXTS = server_security.BINARY_EXTS
BLOCKED_FILENAMES = server_security.BLOCKED_FILENAMES
SAFE_TEMPLATE_EXEMPT_GLOBS = server_security.SAFE_TEMPLATE_EXEMPT_GLOBS
SENSITIVE_FILE_GLOBS = server_security.SENSITIVE_FILE_GLOBS
_is_sensitive_filename = server_security._is_sensitive_filename
DANGEROUS_CMD_PATTERNS = server_security.DANGEROUS_CMD_PATTERNS
ANSI_ESCAPE_RE = server_security.ANSI_ESCAPE_RE
SECRET_PATTERNS = server_security.SECRET_PATTERNS

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE_OP = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
EXEC_OP = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)

DEFAULT_L2_ALLOWLIST = server_security.DEFAULT_L2_ALLOWLIST
SHELL_META_RE = server_security.SHELL_META_RE
_READONLY_CHAIN_UNSAFE_RE = server_security._READONLY_CHAIN_UNSAFE_RE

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


_get_security_state = server_security._get_security_state
_is_writes_paused = server_security._is_writes_paused

_CURRENT_SESSION_ID: contextvars.ContextVar[str] = contextvars.ContextVar("_CURRENT_SESSION_ID", default="")
_SESSION_RO_LOCK = threading.Lock()
_SESSION_READONLY_LOCKS: dict[str, dict[str, Any]] = {}


_current_session_key = server_security._current_session_key
_get_session_ro_lock = server_security._get_session_ro_lock
_check_mutation_blocked = server_security._check_mutation_blocked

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


_set_writes_paused = server_security._set_writes_paused
_get_vision_cfg = server_security._get_vision_cfg
_get_ui_remote_state = server_security._get_ui_remote_state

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


_request_desktop_approval = server_security._request_desktop_approval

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


_is_under_root = server_security._is_under_root
_is_safe_temp_delegate_root = server_security._is_safe_temp_delegate_root
is_safe_output_dir = server_security.is_safe_output_dir
_is_auto_temp_pass_enabled = server_security._is_auto_temp_pass_enabled
_is_host_agent_global_enabled = server_security._is_host_agent_global_enabled
_effective_allowed_roots = server_security._effective_allowed_roots
_is_delegate_enabled = server_security._is_delegate_enabled
_is_beta_loop_enabled = server_security._is_beta_loop_enabled
_check_readonly_loop_guard = server_security._check_readonly_loop_guard
_set_delegate_enabled = server_security._set_delegate_enabled
_check_task_write_fences = server_security._check_task_write_fences
_safe_path = server_security._safe_path

def _rel_display(p: Path) -> str:
    try:
        rel = p.relative_to(DEFAULT_ROOT)
        s = str(rel).replace("\\", "/")
        return "." if s == "." else s
    except ValueError:
        return str(p)


_clean_terminal_output = server_security._clean_terminal_output
_scrub_secrets = server_security._scrub_secrets
_PATH_SECRET_RE = server_security._PATH_SECRET_RE
_QUERY_TOKEN_RE = server_security._QUERY_TOKEN_RE
_redact_log_text = server_security._redact_log_text
_RedactingFormatter = server_security._RedactingFormatter
_AccessLogFilter = server_security._AccessLogFilter
_McpNoiseFilter = server_security._McpNoiseFilter
_configure_server_logging = server_security._configure_server_logging
_l2_unsafe_arg_reason = server_security._l2_unsafe_arg_reason
_split_semicolon_segments = server_security._split_semicolon_segments
_try_readonly_single = server_security._try_readonly_single
_try_readonly_auto_exec = server_security._try_readonly_auto_exec
_run_readonly_chain = server_security._run_readonly_chain
_sign_transfer_token = server_security._sign_transfer_token
_verify_transfer_token = server_security._verify_transfer_token
_truncate_output = server_security._truncate_output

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


# File & Search MCP tools (delegated to tools_git_fs.py)
_GIT_RO_SUBCOMMANDS = tools_git_fs._GIT_RO_SUBCOMMANDS
_run_git_readonly = tools_git_fs._run_git_readonly
_RG_LINE_FILE_RE = tools_git_fs._RG_LINE_FILE_RE
_run_single_search = tools_git_fs._run_single_search
_outline_single = tools_git_fs._outline_single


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
    return tools_git_fs.win_list(path=path, depth=depth, dirs_only=dirs_only, pattern=pattern, sort_by=sort_by, limit=limit)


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
    return tools_git_fs.win_search(
        query=query, path=path, glob=glob, case_sensitive=case_sensitive, regex=regex,
        max_results=max_results, queries=queries, mode=mode, sort_by=sort_by,
    )


@mcp.tool(annotations=READ_ONLY)
def win_outline(path: str = "", paths: list[str] | None = None) -> str:
    """Get file size, line/page count, and structural outline for one `path` or batch `paths` (up to 20 files)."""
    return tools_git_fs.win_outline(path=path, paths=paths)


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
    return tools_git_fs.win_read(
        path=path, start_line=start_line, end_line=end_line,
        page_start=page_start, page_end=page_end, archive_entry=archive_entry,
    )


@mcp.tool(annotations=READ_ONLY)
def win_create_transfer_url(path: str, ttl_sec: int = 300) -> str:
    """Create a time-limited HMAC-signed download URL for a workspace file (PDF/image/archive/etc.)."""
    return tools_git_fs.win_create_transfer_url(path=path, ttl_sec=ttl_sec)


@mcp.tool(annotations=READ_ONLY)
def win_read_batch(items: list[dict[str, Any]]) -> str:
    """Batch read up to 8 file ranges: [{'path': ..., 'start_line': 1, 'end_line': 60}]."""
    return tools_git_fs.win_read_batch(items=items)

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


# File Edit, Write & Checkpoint MCP tools (delegated to tools_git_fs.py)
_make_compact_diff = tools_git_fs._make_compact_diff
_prepare_file_edit = tools_git_fs._prepare_file_edit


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
    return tools_git_fs.win_edit(
        path=path, target=target, replacement=replacement, replace_all=replace_all,
        edits=edits, files=files, expected_sha256=expected_sha256, dry_run=dry_run,
        diff=diff, verify=verify, verify_cwd=verify_cwd, verify_timeout_sec=verify_timeout_sec,
        rollback_on_fail=rollback_on_fail, compact=compact,
    )


@mcp.tool(annotations=WRITE_OP)
def win_write(
    path: str,
    content: str,
    overwrite: bool = False,
    append: bool = False,
    expected_sha256: str = "",
) -> str:
    """Create, overwrite (overwrite=True), or append (append=True) a UTF-8 file (auto checkpoint, CAS expected_sha256, redaction guard & EOL/BOM preservation)."""
    return tools_git_fs.win_write(
        path=path, content=content, overwrite=overwrite, append=append, expected_sha256=expected_sha256,
    )


@mcp.tool(annotations=WRITE_OP)
def win_checkpoints(
    action: str = "list",
    checkpoint_id: str = "",
    path: str = "",
    limit: int = 20,
    force: bool = False,
) -> str:
    """Inspect or restore automatic pre-mutation file checkpoints: action='list'|'diff'|'restore'."""
    return tools_git_fs.win_checkpoints(
        action=action, checkpoint_id=checkpoint_id, path=path, limit=limit, force=force,
    )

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


# Managed Filesystem MCP tool (delegated to tools_git_fs.py)
_recycle_path_win32 = tools_git_fs._recycle_path_win32


@mcp.tool(annotations=WRITE_OP)
def win_fs(
    action: str,
    path: str,
    dest: str = "",
    overwrite: bool = False,
    trash: bool = True,
) -> str:
    """Managed workspace filesystem operations: `mkdir`, `move`, `copy`, `delete` (trash=True moves to Recycle Bin). Respects _safe_path, writes_paused & L0."""
    return tools_git_fs.win_fs(action=action, path=path, dest=dest, overwrite=overwrite, trash=trash)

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


# Git Workflow MCP tool (delegated to tools_git_fs.py)
_GIT_RO_ACTIONS = tools_git_fs._GIT_RO_ACTIONS
_GIT_LOCAL_ACTIONS = tools_git_fs._GIT_LOCAL_ACTIONS
_GIT_GATED_ACTIONS = tools_git_fs._GIT_GATED_ACTIONS
_safe_git_ref = tools_git_fs._safe_git_ref
_run_git_cmd = tools_git_fs._run_git_cmd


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
    return tools_git_fs.win_git(
        action=action, repo_path=repo_path, paths=paths, path=path, message=message,
        branch=branch, remote=remote, commit=commit, staged=staged, all=all,
        create=create, rebase=rebase, force=force, tags=tags, set_upstream=set_upstream,
        mode=mode, limit=limit, oneline=oneline,
    )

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


_build_clients_snapshot = server_internal_api._build_clients_snapshot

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


# Internal loopback API & /transfer handlers (delegated to server_internal_api.py)
_INTERNAL_PATHS = server_internal_api._INTERNAL_PATHS
_read_json_body = server_internal_api._read_json_body
_handle_transfer_request = server_internal_api._handle_transfer_request
_handle_internal_clients_or_cp = server_internal_api._handle_internal_clients_or_cp
_handle_internal_delegate_ensure_chrome = server_internal_api._handle_internal_delegate_ensure_chrome
_handle_internal_delegate = server_internal_api._handle_internal_delegate
_build_clients_etag_response = server_internal_api._build_clients_etag_response
_handle_internal_loop = server_internal_api._handle_internal_loop
_handle_internal_request = server_internal_api._handle_internal_request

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
