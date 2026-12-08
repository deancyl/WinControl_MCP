"""WinControl_MCP v0.2.14: Hardened Windows MCP server for remote Gemini Web Task control."""

from __future__ import annotations

import ast
import base64
import contextvars
import datetime
import fnmatch
import hashlib
import hmac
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
import urllib.parse
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("WINCONTROL_CONFIG", str(BASE_DIR / "config.json")))
LOG_DIR = BASE_DIR / ".logs"
APPROVAL_DIR = LOG_DIR / "approvals"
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
from starlette.responses import FileResponse, JSONResponse

import adb_bridge
import desktop_remote


def _load_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        raise RuntimeError(f"Missing config file: {CONFIG_PATH}")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


CFG = _load_config()
BIND_HOST: str = str(CFG.get("bind_host", "127.0.0.1"))
BIND_PORT: int = int(CFG.get("bind_port", 8767))
BEARER_TOKEN: str = str(CFG.get("bearer_token", ""))
CF_TUNNEL_TOKEN: str = str(CFG.get("cloudflare_tunnel_token", ""))
DEFAULT_ROOT: Path = Path(CFG.get("default_root", r"D:\Google\Gemini_Web")).resolve()
ALLOWED_ROOTS: list[Path] = [Path(p).resolve() for p in CFG.get("allowed_roots", [str(DEFAULT_ROOT)])]

_BUNDLED_RG = BASE_DIR / "bin" / "rg.exe"
RG_PATH: str = (
    str(_BUNDLED_RG)
    if _BUNDLED_RG.is_file()
    else (str(CFG.get("rg_path", "")).strip() or (shutil.which("rg") or ""))
)
MAX_SYNC_TIMEOUT: int = max(5, min(int(CFG.get("max_sync_timeout_sec", 45)), 60))
MAX_OUTPUT_CHARS: int = max(2000, min(int(CFG.get("max_output_chars", 8000)), 16000))

CREATE_NO_WINDOW = 0x08000000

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
}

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
}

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
_PROFILE_CACHE: dict[str, Any] = {
    "mtime": 0.0,
    "profile": str(CFG.get("security_profile", "L0" if CFG.get("read_only_mode", False) else "L3")).upper(),
    "l2_allowlist": [str(x).lower() for x in CFG.get("l2_allowlist", DEFAULT_L2_ALLOWLIST)],
    "ui_remote_mode": str(CFG.get("ui_remote_mode", "off")).strip().lower(),
    "ui_remote_lease_until": float(CFG.get("ui_remote_lease_until", 0) or 0),
}


def _get_security_state() -> tuple[str, list[str]]:
    """Hot-reload security_profile (with timed L3 lease auto-fallback) & l2_allowlist."""
    try:
        mt = CONFIG_PATH.stat().st_mtime
        if mt != _PROFILE_CACHE["mtime"]:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            prof = str(data.get("security_profile", "")).strip().upper()
            if prof not in {"L0", "L1", "L2", "L3"}:
                prof = "L0" if data.get("read_only_mode", False) else "L3"
            allow = [str(x).strip().lower() for x in data.get("l2_allowlist", DEFAULT_L2_ALLOWLIST) if str(x).strip()]
            _PROFILE_CACHE["profile"] = prof
            _PROFILE_CACHE["l2_allowlist"] = allow or DEFAULT_L2_ALLOWLIST
            _PROFILE_CACHE["lease_until"] = float(data.get("l3_lease_until", 0) or 0)
            _PROFILE_CACHE["interactive_approval"] = bool(data.get("interactive_approval", True))
            rmode = str(data.get("ui_remote_mode", "off")).strip().lower()
            _PROFILE_CACHE["ui_remote_mode"] = rmode if rmode in {"off", "observe", "control"} else "off"
            _PROFILE_CACHE["ui_remote_lease_until"] = float(data.get("ui_remote_lease_until", 0) or 0)
            _PROFILE_CACHE["mtime"] = mt
    except OSError:
        pass

    prof = str(_PROFILE_CACHE["profile"])
    lease_until = float(_PROFILE_CACHE.get("lease_until", 0.0))
    if lease_until > time.time():
        prof = "L3"
    elif lease_until > 0:
        # Lease expired: clear it once in config.json so UI/status stays accurate
        _PROFILE_CACHE["lease_until"] = 0.0
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if float(data.get("l3_lease_until", 0) or 0) > 0:
                data["l3_lease_until"] = 0
                CONFIG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            pass
    return prof, list(_PROFILE_CACHE["l2_allowlist"])


def _get_ui_remote_state() -> str:
    """Return effective UI Remote state ('off' | 'observe' | 'control') with lease expiry & L0 cap."""
    prof, _ = _get_security_state()
    lease_until = float(_PROFILE_CACHE.get("ui_remote_lease_until", 0.0))
    mode = str(_PROFILE_CACHE.get("ui_remote_mode", "off"))
    if lease_until > time.time():
        mode = "control"
    elif lease_until > 0:
        _PROFILE_CACHE["ui_remote_lease_until"] = 0.0
        _PROFILE_CACHE["ui_remote_mode"] = "off"
        mode = "off"
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if float(data.get("ui_remote_lease_until", 0) or 0) > 0 or data.get("ui_remote_mode") == "control":
                data["ui_remote_lease_until"] = 0
                data["ui_remote_mode"] = "off"
                CONFIG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            pass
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
    if not _PROFILE_CACHE.get("interactive_approval", True):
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
    req_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    _audit("approval_requested", f"id={req_id} tool={tool} detail={detail[:120]}")

    deadline = time.time() + timeout_sec
    try:
        while time.time() < deadline:
            try:
                cur = json.loads(req_file.read_text(encoding="utf-8"))
                st = cur.get("status", "pending")
                if st in ("allow_once", "allow_lease_15m", "allow_ui_lease_15m"):
                    if st == "allow_lease_15m":
                        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                        data["l3_lease_until"] = time.time() + 900
                        CONFIG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                        _PROFILE_CACHE["mtime"] = 0.0
                    elif st == "allow_ui_lease_15m":
                        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                        data["ui_remote_mode"] = "control"
                        data["ui_remote_lease_until"] = time.time() + 900
                        CONFIG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                        _PROFILE_CACHE["mtime"] = 0.0
                    _audit("approval_granted", f"id={req_id} decision={st}")
                    return True, st
                if st == "deny":
                    _audit("approval_denied", f"id={req_id}")
                    return False, "Denied by desktop user"
            except Exception:
                pass
            time.sleep(0.25)
        _audit("approval_timeout", f"id={req_id}")
        return False, "Approval timed out (30s) with no desktop confirmation"
    finally:
        req_file.unlink(missing_ok=True)


def _audit(tool: str, detail: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cid = _CURRENT_CLIENT_ID.get()
    c_prefix = f"[{cid}] " if cid else ""
    line = f"[{ts}] {c_prefix}{tool} | {detail}\n"
    with _AUDIT_LOCK:
        with AUDIT_LOG.open("a", encoding="utf-8") as f:
            f.write(line)


def _human_size(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)}{unit}" if unit == "B" else f"{val:.1f}{unit}"
        val /= 1024.0
    return f"{n}B"


def _is_under_root(target: Path, root: Path) -> bool:
    return target == root or root in target.parents


def _safe_path(user_path: str) -> Path:
    raw = (user_path or ".").strip()
    p = Path(raw)
    if not p.is_absolute():
        p = DEFAULT_ROOT / p
    resolved = p.resolve()

    if not any(_is_under_root(resolved, root) for root in ALLOWED_ROOTS):
        raise PermissionError(f"Path outside allowed workspace roots: {resolved}")

    if _is_under_root(resolved, BASE_DIR):
        raise PermissionError(f"Access denied to WinControl_MCP internal directory: {resolved}")

    if resolved == CONFIG_PATH.resolve() or resolved.name.lower() in BLOCKED_FILENAMES:
        raise PermissionError(f"Access denied to protected credential file: {resolved.name}")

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
    """Redact common API/OAuth/private-key secrets before returning terminal output."""
    out = text
    for literal in (BEARER_TOKEN, CF_TUNNEL_TOKEN):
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
                if str(args[2]) in ("/health", "/_internal/clients") and int(args[4]) == 200:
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
    if len(text) <= max_chars:
        return text
    head = max_chars // 2 - 40
    tail = max_chars - head - 80
    omitted = len(text) - head - tail
    return f"{text[:head]}\n\n... [{omitted} chars omitted] ...\n\n{text[-tail:]}"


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

        # Rotate audit.log & cloudflared.log if >5MB
        for log_fp in (AUDIT_LOG, LOG_DIR / "cloudflared.log"):
            if log_fp.is_file() and log_fp.stat().st_size > max_bytes:
                bak = log_fp.with_suffix(log_fp.suffix + ".1")
                if log_fp == AUDIT_LOG:
                    with _AUDIT_LOCK:
                        if log_fp.is_file() and log_fp.stat().st_size > max_bytes:
                            bak.unlink(missing_ok=True)
                            log_fp.replace(bak)
                else:
                    try:
                        bak.unlink(missing_ok=True)
                        log_fp.replace(bak)
                    except OSError:
                        pass
    except OSError:
        pass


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


def _pump_task_output(rec: TaskRecord) -> None:
    try:
        assert rec.proc.stdout is not None
        with rec.log_path.open("wb") as log_f:
            for chunk in iter(lambda: rec.proc.stdout.read(4096), b""):
                log_f.write(chunk)
                log_f.flush()
    finally:
        rc = rec.proc.wait()
        if rec.cleanup_file is not None:
            rec.cleanup_file.unlink(missing_ok=True)
        with _TASKS_LOCK:
            rec.exit_code = rc
            rec.finished_at = time.time()
            rec.done_event.set()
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


def _launch_managed_process(
    argv: list[str],
    work_dir: Path,
    label: str,
    wait_sec: int,
    cleanup_file: Path | None = None,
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
        out = _read_log_tail(log_path, tail_lines=120, max_chars=6000)
        return f"status=finished exit_code={rec.exit_code} task_id={task_id}\n{out}"

    return (
        f"status=running task_id={task_id} pid={proc.pid} (exceeded {wait_sec}s sync wait; moved to background).\n"
        f"Use win_task_status(task_id='{task_id}', action='status') to check progress/logs."
    )


# ---------------------------------------------------------------------------
# FastMCP Server & Tools
# ---------------------------------------------------------------------------
INSTRUCTIONS = (
    "Remote Windows workspace controller. Rules: "
    "1) Start with win_list(depth=1) to orient; "
    "2) For code/docs >100 lines, call win_outline first, then win_read(start_line, end_line); "
    "3) Batch multi-file reads with win_read_batch; "
    "4) Use win_edit (supports single target or atomic multi-hunk `edits`) instead of rewriting whole files; "
    "5) Prefer win_run_python for multi-line Python scripts instead of quoting inside PowerShell; "
    "6) If win_exec/win_run_python returns status=running with a task_id, poll via win_task_status; "
    "7) For desktop UI remote (win_ui_*), start with win_ui_inspect(mode='windows'|'tree') to save tokens; "
    "only call win_ui_screen when UIA lacks controls or visual confirmation is needed, and pass coord_space='image'+capture_id (or 'norm1000') to win_ui_act."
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

            dirs[:] = sorted([d for d in dirs if d not in IGNORE_DIRS and not d.startswith("~$")])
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
                    if fp.resolve() == CONFIG_PATH.resolve() or fn.lower() in BLOCKED_FILENAMES:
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
        return "\n".join(lines) if lines else "(empty directory)"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_search(
    query: str,
    path: str = ".",
    glob: str = "",
    case_sensitive: bool = True,
    regex: bool = False,
    max_results: int = 25,
) -> str:
    """Search text or regex in workspace files (uses bundled ripgrep when available)."""
    try:
        if not query:
            return "Error: query cannot be empty"
        base = _safe_path(path)
        max_results = max(1, min(int(max_results), 50))
        _audit("win_search", f"path={_rel_display(base)} query={query!r} engine={'rg' if RG_PATH else 'py'}")

        if RG_PATH:
            cmd = [RG_PATH, "-n", "--no-heading", "--max-count", "3", "--max-filesize", "5M"]
            if not case_sensitive:
                cmd.append("-i")
            if not regex:
                cmd.append("-F")
            if glob.strip():
                cmd.extend(["--glob", glob.strip()])
            for ig in IGNORE_DIRS:
                cmd.extend(["--glob", f"!{ig}/**"])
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
            out_lines = res.stdout.splitlines()[:max_results]
            cleaned = []
            prefix = str(DEFAULT_ROOT)
            for ln in out_lines:
                if ln.lower().startswith(prefix.lower()):
                    ln = ln[len(prefix):].lstrip("\\/").replace("\\", "/")
                ln = _scrub_secrets(ln)
                cleaned.append(ln[:220] + ("..." if len(ln) > 220 else ""))
            return _truncate_output("\n".join(cleaned), 6000) if cleaned else "No matches found."

        flags = 0 if case_sensitive else re.IGNORECASE
        pat = re.compile(query if regex else re.escape(query), flags)
        hits: list[str] = []
        glob_pat = glob.strip()

        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in IGNORE_DIRS and not d.startswith("~$")]
            for fn in files:
                if fn.startswith("~$"):
                    continue
                if glob_pat and not fnmatch.fnmatch(fn, glob_pat):
                    continue
                fp = Path(root) / fn
                if fp.suffix.lower() in BINARY_EXTS:
                    continue
                if fp.resolve() == CONFIG_PATH.resolve() or fn.lower() in BLOCKED_FILENAMES:
                    continue
                try:
                    if fp.stat().st_size > 5 * 1024 * 1024:
                        continue
                    rel = _rel_display(fp)
                    file_hits = 0
                    with fp.open("r", encoding="utf-8", errors="replace") as f:
                        for idx, line in enumerate(f, 1):
                            if pat.search(line):
                                snippet = _scrub_secrets(line.rstrip("\r\n"))
                                if len(snippet) > 200:
                                    snippet = snippet[:200] + "..."
                                hits.append(f"{rel}:{idx}: {snippet}")
                                file_hits += 1
                                if len(hits) >= max_results or file_hits >= 3:
                                    break
                except OSError:
                    continue
                if len(hits) >= max_results:
                    break
            if len(hits) >= max_results:
                break

        return _truncate_output("\n".join(hits), 6000) if hits else "No matches found."
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_outline(path: str) -> str:
    """Get file size, line/page count, and structural outline (.py, .md, .ps1, .js/.ts, .json, .pdf, .docx, .xlsx)."""
    try:
        fp = _safe_path(path)
        if not fp.is_file():
            return f"File not found: {path}"
        _audit("win_outline", f"path={_rel_display(fp)}")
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

        selected: list[str] = []
        total_lines = 0
        with fp.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f, 1):
                total_lines = idx
                if start_line <= idx <= end_line:
                    s = line.rstrip("\r\n")
                    if len(s) > 500:
                        s = s[:500] + "... [line truncated]"
                    selected.append(f"{idx}: {s}")

        header = f"--- {_rel_display(fp)} (lines {start_line}-{min(end_line, total_lines)} of {total_lines}) ---"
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


@mcp.tool(annotations=WRITE_OP)
def win_edit(
    path: str,
    target: str = "",
    replacement: str = "",
    replace_all: bool = False,
    edits: list[dict[str, str]] | None = None,
) -> str:
    """Exact text replacement: pass single (target, replacement) or atomic multi-hunk `edits` list."""
    try:
        prof, _ = _get_security_state()
        if prof == "L0":
            ok, msg = _request_desktop_approval("win_edit", f"Edit file: {path}")
            if not ok:
                _audit("win_edit_BLOCKED", f"profile=L0 path={path} ({msg})")
                return f"Blocked (profile L0): {msg}"
        fp = _safe_path(path)
        if not fp.is_file():
            return f"File not found: {path}"

        text = fp.read_bytes().decode("utf-8")

        if edits:
            # Validate all hunks first so multi-edit is atomic
            errors: list[str] = []
            for idx, h in enumerate(edits, 1):
                t = str(h.get("target", ""))
                if not t:
                    errors.append(f"hunk #{idx}: empty target")
                    continue
                cnt = text.count(t)
                if cnt == 0:
                    errors.append(f"hunk #{idx}: target not found")
                elif cnt > 1:
                    errors.append(f"hunk #{idx}: target matched {cnt} times (ambiguous)")
            if errors:
                return f"Atomic edit aborted (0 changes applied): {'; '.join(errors)}"
            new_text = text
            for h in edits:
                new_text = new_text.replace(str(h["target"]), str(h.get("replacement", "")), 1)
            fp.write_bytes(new_text.encode("utf-8"))
            _audit("win_edit", f"path={_rel_display(fp)} atomic_hunks={len(edits)}")
            return f"Edited {_rel_display(fp)} ({len(edits)} atomic hunk(s) applied)."

        if not target:
            return "Error: provide either (target, replacement) or edits list"

        count = text.count(target)
        if count == 0:
            return f"Edit failed: target text not found in {_rel_display(fp)}"
        if count > 1 and not replace_all:
            return f"Edit failed: target matched {count} times; provide more context or set replace_all=True"

        new_text = text.replace(target, replacement) if replace_all else text.replace(target, replacement, 1)
        fp.write_bytes(new_text.encode("utf-8"))
        _audit("win_edit", f"path={_rel_display(fp)} replacements={count if replace_all else 1}")
        return f"Edited {_rel_display(fp)} ({count if replace_all else 1} replacement(s) applied)."
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=WRITE_OP)
def win_write(path: str, content: str, overwrite: bool = False, append: bool = False) -> str:
    """Create, overwrite (overwrite=True), or append (append=True) a UTF-8 file."""
    try:
        prof, _ = _get_security_state()
        if prof == "L0":
            ok, msg = _request_desktop_approval("win_write", f"Write file: {path}")
            if not ok:
                _audit("win_write_BLOCKED", f"profile=L0 path={path} ({msg})")
                return f"Blocked (profile L0): {msg}"
        fp = _safe_path(path)
        existed = fp.exists()
        if existed and not overwrite and not append:
            return f"Refused: {_rel_display(fp)} already exists. Pass overwrite=True or append=True."
        fp.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with fp.open("a", encoding="utf-8", newline="\n") as f:
                f.write(content)
            mode = "appended"
        else:
            fp.write_text(content, encoding="utf-8", newline="\n")
            mode = "overwritten" if existed else "created"
        _audit("win_write", f"path={_rel_display(fp)} mode={mode} bytes={len(content.encode('utf-8'))}")
        return f"File {mode}: {_rel_display(fp)} ({len(content)} chars)."
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=EXEC_OP)
def win_exec(command: str, cwd: str = ".", timeout_sec: int = 20) -> str:
    """Run a command (UTF-8, ANSI-cleaned, secret-scrubbed). Respects L0-L3 security profile."""
    try:
        prof, allowlist = _get_security_state()
        cmd_str = (command or "").strip()
        if not cmd_str:
            return "Error: command cannot be empty"
        for pat in DANGEROUS_CMD_PATTERNS:
            if pat.search(cmd_str):
                _audit("win_exec_BLOCKED", cmd_str[:300])
                return "Blocked: potentially destructive or obfuscated system command detected."

        work_dir = _safe_path(cwd)
        if not work_dir.is_dir():
            return f"Working directory not found: {cwd}"

        wait_sec = max(1, min(int(timeout_sec), MAX_SYNC_TIMEOUT))

        if prof in {"L0", "L1"}:
            if prof == "L1":
                ro_argvs = _try_readonly_auto_exec(cmd_str)
                if ro_argvs is not None:
                    _audit("win_exec_auto_ro", f"profile=L1 cmd={cmd_str[:160]}")
                    return _run_readonly_chain(ro_argvs, work_dir, cmd_str, wait_sec)
            ok, msg = _request_desktop_approval("win_exec", f"[{_rel_display(work_dir)}] {cmd_str}")
            if not ok:
                _audit("win_exec_BLOCKED", f"profile={prof} ({msg}) cmd={cmd_str[:120]}")
                return f"Blocked (profile {prof}): {msg}"
            # Approved once by user -> run as requested
        elif prof == "L2":
            ro_argvs = _try_readonly_auto_exec(cmd_str)
            if ro_argvs is not None:
                _audit("win_exec_auto_ro", f"profile=L2 cmd={cmd_str[:160]}")
                return _run_readonly_chain(ro_argvs, work_dir, cmd_str, wait_sec)
            need_approval = False
            reason = ""
            if SHELL_META_RE.search(cmd_str):
                need_approval = True
                reason = "shell chaining/redirection"
            else:
                tokens = shlex.split(cmd_str, posix=False)
                if not tokens:
                    return "Error: invalid command"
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
                        return _launch_managed_process(clean_argv, work_dir, cmd_str, wait_sec)
            if need_approval:
                ok, msg = _request_desktop_approval("win_exec", f"[{reason}] {cmd_str}")
                if not ok:
                    _audit("win_exec_BLOCKED", f"profile=L2 ({reason}: {msg}) cmd={cmd_str[:160]}")
                    return f"Blocked (profile L2, {reason}): {msg}"

        wrapped = (
            "$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"{cmd_str}"
        )
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped]
        return _launch_managed_process(argv, work_dir, cmd_str, wait_sec)
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=EXEC_OP)
def win_run_python(code: str, cwd: str = ".", timeout_sec: int = 20) -> str:
    """Execute a multi-line Python 3 script cleanly (avoids PowerShell quoting issues; auto-backgrounds on timeout)."""
    try:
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

        wait_sec = max(1, min(int(timeout_sec), MAX_SYNC_TIMEOUT))
        tmp_script = LOG_DIR / f"_py_{uuid.uuid4().hex[:8]}.py"
        tmp_script.write_text(src + "\n", encoding="utf-8", newline="\n")
        py_bin = shutil.which("py") or sys.executable
        argv = [py_bin, "-3", str(tmp_script)] if Path(py_bin).name.lower().startswith("py.") or Path(py_bin).name.lower() == "py" else [py_bin, str(tmp_script)]
        return _launch_managed_process(argv, work_dir, f"python:{tmp_script.name}", wait_sec, cleanup_file=tmp_script)
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_task_status(task_id: str = "", action: str = "list", tail_lines: int = 50) -> str:
    """Manage background tasks launched by win_exec/win_run_python: action='list'|'status'|'kill'."""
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
            prof, _ = _get_security_state()
            if prof in {"L0", "L1"}:
                return f"Blocked: security profile {prof} prohibits killing processes."
            if rec.exit_code is None:
                subprocess.run(
                    ["taskkill", "/PID", str(rec.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=CREATE_NO_WINDOW,
                )
                _audit("win_task_kill", f"task={rec.task_id} pid={rec.pid}")
                return f"Kill signal sent to task {rec.task_id} (PID {rec.pid})."
            return f"Task {rec.task_id} already exited with code {rec.exit_code}."

        elapsed = int((rec.finished_at or time.time()) - rec.started_at)
        state = "running" if rec.exit_code is None else f"finished (exit_code={rec.exit_code})"
        tail = _read_log_tail(rec.log_path, tail_lines=tail_lines, max_chars=6000)
        return f"task_id={rec.task_id} | state={state} | elapsed={elapsed}s | pid={rec.pid}\n{tail}"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_sysinfo(include_ports: bool = False, process_filter: str = "") -> str:
    """Get Windows CPU, RAM, disk usage, filtered processes, and optional listening ports."""
    try:
        _audit("win_sysinfo", f"ports={include_ports} filter={process_filter!r}")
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

        return _truncate_output("\n".join(lines), 6000)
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
) -> list[TextContent | ImageContent]:
    """On-demand compressed desktop/window screenshot (auto PrintWindow/screen). Returns metadata + ImageContent."""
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
    """Execute desktop UI action (UIA background-first in auto/background mode): focus|click|double_click|right_click|move|scroll|type|set_value|uia_invoke|hotkey."""
    try:
        prof, _ = _get_security_state()
        if prof == "L0":
            return "Blocked (profile L0): read-only mode forbids UI input."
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
) -> list[TextContent | ImageContent]:
    """Read a workspace image (.png/.jpg/.webp/.bmp) with optional pixel crop='x1,y1,x2,y2' and compression."""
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
) -> list[TextContent | ImageContent]:
    """Android ADB bridge. Read-only: devices|logcat|dumpsys|getprop|ui_tree|screen. Controlled: tap|swipe|keyevent|text|pull|push|install|shell."""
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
_ALIASES_CACHE: dict[str, Any] = {"mtime": 0.0, "data": {}}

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
    "win_exec": ("exec", "命令与脚本", "执行系统命令"),
    "win_run_python": ("exec", "命令与脚本", "运行 Python 脚本"),
    "win_task_status": ("exec", "命令与脚本", "查看/管理后台任务"),
    "win_sysinfo": ("sys", "系统观测", "查看电脑性能与进程"),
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
        return skey, slabel, act_zh
    m_zh = _RPC_METHOD_ZH.get(rpc_method, rpc_method or "协议交互")
    return "mcp", "连接同步", m_zh


def _load_client_aliases() -> dict[str, dict[str, str]]:
    try:
        mt = CONFIG_PATH.stat().st_mtime
        if mt != _ALIASES_CACHE["mtime"]:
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
            _ALIASES_CACHE["data"] = clean
            _ALIASES_CACHE["mtime"] = mt
    except Exception:
        pass
    return _ALIASES_CACHE["data"]


def _save_client_alias(client_id: str, account: str, task: str = "") -> tuple[str, str]:
    acc = _sanitize_client_label(account)
    tsk = _sanitize_client_label(task)
    cfg = _load_config()
    aliases = cfg.get("client_aliases")
    if not isinstance(aliases, dict):
        aliases = {}
    if acc:
        aliases[client_id] = {"account": acc, "task": tsk}
    else:
        aliases.pop(client_id, None)
    cfg["client_aliases"] = aliases
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    _ALIASES_CACHE["mtime"] = 0.0
    _PROFILE_CACHE["mtime"] = 0.0
    with _CLIENTS_LOCK:
        rec = _CLIENTS.get(client_id)
        if rec is not None and not rec.is_named:
            rec.account = acc
            rec.task_name = tsk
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


def _effective_account_for(rec: ClientSessionInfo) -> tuple[str, str, bool]:
    """Return (account_name, task_name, is_assigned) combining explicit URL & saved aliases."""
    aliases = _load_client_aliases()
    al = aliases.get(rec.client_id)
    if al and al.get("account"):
        return al["account"], al.get("task", "") or rec.task_name, True
    if rec.account:
        return rec.account, rec.task_name, True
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
    now = time.time()
    call_id = ""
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
            )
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
    now = time.time()
    dur_ms = max(0, int((now - started_at) * 1000))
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
                    ),
                )
                if len(rec.recent_actions) > MAX_RECENT_ACTIONS:
                    del rec.recent_actions[MAX_RECENT_ACTIONS:]
            else:
                rec.recent_actions[0].ts = now
                rec.recent_actions[0].duration_ms = dur_ms
                rec.recent_actions[0].ok = ok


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

            # Group into account bucket
            if is_assigned:
                bkey = f"acc:{eff_acc}"
                display_name = eff_acc
            else:
                bkey = f"unassigned:{rec.client_id}"
                display_name = f"本机调试 ({rec.label})" if rec.is_local else f"未命名 Gemini 账号 ({rec.ip_group})"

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


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] == "http":
        path = scope.get("path", "")
        if path == "/health":
            resp = JSONResponse({"status": "ok", "service": "WinControl_MCP"})
            await resp(scope, receive, send)
            return

        if path == "/transfer":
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
            return

        if path in (
            "/_internal/clients",
            "/_internal/clients/clear",
            "/_internal/clients/alias",
            "/_internal/clients/remove",
        ):
            headers = dict(scope.get("headers", []))
            if not _is_strict_local_request(scope, headers):
                resp = JSONResponse({"error": "Forbidden"}, status_code=403)
                await resp(scope, receive, send)
                return
            if BEARER_TOKEN:
                auth_val = headers.get(b"authorization", b"").decode("latin-1")
                if not hmac.compare_digest(auth_val, f"Bearer {BEARER_TOKEN}"):
                    resp = JSONResponse({"error": "Unauthorized"}, status_code=401)
                    await resp(scope, receive, send)
                    return

            async def _read_json_body() -> dict[str, Any]:
                buf = bytearray()
                while len(buf) < 65536:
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

            if path == "/_internal/clients/clear" and scope.get("method", "GET") == "POST":
                removed = _clear_offline_clients()
                resp = JSONResponse({"ok": True, "removed": removed})
                await resp(scope, receive, send)
                return
            if path == "/_internal/clients/alias" and scope.get("method", "GET") == "POST":
                body = await _read_json_body()
                cid = str(body.get("client_id", "") or "").strip()
                cids = body.get("client_ids")
                account = str(body.get("account", "") or "")
                task_name = str(body.get("task", "") or "")
                targets = [str(x).strip() for x in cids if str(x).strip()] if isinstance(cids, list) else ([cid] if cid else [])
                if not targets:
                    resp = JSONResponse({"ok": False, "error": "client_id required"}, status_code=400)
                    await resp(scope, receive, send)
                    return
                saved_acc, saved_task = "", ""
                for t_cid in targets:
                    saved_acc, saved_task = _save_client_alias(t_cid, account, task_name)
                resp = JSONResponse({"ok": True, "account": saved_acc, "task": saved_task, "updated": len(targets)})
                await resp(scope, receive, send)
                return
            if path == "/_internal/clients/remove" and scope.get("method", "GET") == "POST":
                body = await _read_json_body()
                local_only = bool(body.get("local_only", False))
                cids = body.get("client_ids")
                cid = str(body.get("client_id", "") or "").strip()
                targets = [str(x).strip() for x in cids if str(x).strip()] if isinstance(cids, list) else ([cid] if cid else [])
                removed = _remove_clients(targets, local_only=local_only)
                resp = JSONResponse({"ok": True, "removed": removed})
                await resp(scope, receive, send)
                return
            resp = JSONResponse(_build_clients_snapshot())
            await resp(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        ip = _client_ip(scope, headers)
        explicit_account = ""
        explicit_task = ""

        if BEARER_TOKEN:
            now = time.time()

            with _RATE_LOCK:
                _prune_rate_tables_locked(now)
                ban_until = _AUTH_BANS.get(ip, 0.0)
                if ban_until > now:
                    logger.warning("Rate-limited %s from banned ip=%s", _redact_log_text(path), ip)
                    resp = JSONResponse({"error": "Too Many Requests"}, status_code=429)
                    await resp(scope, receive, send)
                    return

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
                expected = f"Bearer {BEARER_TOKEN}"
                if hmac.compare_digest(auth_val, expected):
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
                resp = JSONResponse({"error": "Unauthorized"}, status_code=401)
                await resp(scope, receive, send)
                return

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

        effective_path = scope.get("path", "")
        if effective_path == "/mcp":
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
                can_inspect = True
                if cl_raw.isdigit() and int(cl_raw) > MAX_INSPECT_BODY_BYTES:
                    can_inspect = False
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
                        remain = 4096 - len(resp_sample)
                        resp_sample.extend(chunk[:remain])
                await send(message)

            ctx_tok = _CURRENT_CLIENT_ID.set(client_id)
            ok = True
            try:
                await _mcp_app(scope, forward_receive, _tracking_send)
                ok = 200 <= status_code < 400
                if ok and tool_name and resp_sample:
                    if _response_indicates_error(bytes(resp_sample)):
                        ok = False
            except Exception:
                ok = False
                raise
            finally:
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
            return

    await _mcp_app(scope, receive, send)


if __name__ == "__main__":
    _configure_server_logging()
    _prune_old_logs()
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
