"""WinControl_MCP: Lightweight Windows MCP server for remote Gemini Web Task control."""

from __future__ import annotations

import ast
import datetime
import fnmatch
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import JSONResponse

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("WINCONTROL_CONFIG", str(BASE_DIR / "config.json")))
LOG_DIR = BASE_DIR / ".logs"
AUDIT_LOG = BASE_DIR / "audit.log"
LOG_DIR.mkdir(parents=True, exist_ok=True)


def _load_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        raise RuntimeError(f"Missing config file: {CONFIG_PATH}")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


CFG = _load_config()
BIND_HOST: str = str(CFG.get("bind_host", "127.0.0.1"))
BIND_PORT: int = int(CFG.get("bind_port", 8767))
BEARER_TOKEN: str = str(CFG.get("bearer_token", ""))
DEFAULT_ROOT: Path = Path(CFG.get("default_root", r"d:\Google\Workspace")).resolve()
ALLOWED_ROOTS: list[Path] = [Path(p).resolve() for p in CFG.get("allowed_roots", [str(DEFAULT_ROOT)])]
RG_PATH: str = str(CFG.get("rg_path", "")).strip() or (shutil.which("rg") or "")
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
]

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE_OP = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
EXEC_OP = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)

_AUDIT_LOCK = threading.Lock()


def _audit(tool: str, detail: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {tool} | {detail}\n"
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

    # Prevent remote exfiltration of server credentials / private keys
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


def _truncate_output(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    head = max_chars // 2 - 40
    tail = max_chars - head - 80
    omitted = len(text) - head - tail
    return f"{text[:head]}\n\n... [{omitted} chars omitted] ...\n\n{text[-tail:]}"


# ---------------------------------------------------------------------------
# Background Task Manager for long-running commands (Cloudflare 100s safe)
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
    exit_code: int | None = None
    finished_at: float | None = None
    done_event: threading.Event = field(default_factory=threading.Event)


_TASKS: dict[str, TaskRecord] = {}
_TASKS_LOCK = threading.Lock()


def _pump_task_output(rec: TaskRecord) -> None:
    try:
        assert rec.proc.stdout is not None
        with rec.log_path.open("wb") as log_f:
            for chunk in iter(lambda: rec.proc.stdout.read(4096), b""):
                log_f.write(chunk)
                log_f.flush()
    finally:
        rc = rec.proc.wait()
        with _TASKS_LOCK:
            rec.exit_code = rc
            rec.finished_at = time.time()
            rec.done_event.set()


def _read_log_tail(log_path: Path, tail_lines: int = 50, max_chars: int = 6000) -> str:
    if not log_path.is_file():
        return ""
    text = log_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    if len(lines) > tail_lines:
        omitted = len(lines) - tail_lines
        body = f"... ({omitted} earlier lines) ...\n" + "\n".join(lines[-tail_lines:])
    else:
        body = "\n".join(lines)
    return _truncate_output(body, max_chars)


# ---------------------------------------------------------------------------
# FastMCP Server & Tools
# ---------------------------------------------------------------------------
INSTRUCTIONS = (
    "Remote Windows workspace controller. Rules: "
    "1) Start with win_list(depth=1) to orient; "
    "2) For code/docs >100 lines, call win_outline first, then win_read(start_line, end_line); "
    "3) Batch multi-file reads with win_read_batch; "
    "4) Use win_edit for targeted changes instead of rewriting whole files; "
    "5) Never inline complex multi-line/quoted Python in win_exec—write a .py file with win_write then run `py -3 <file>`; "
    "6) If win_exec returns status=running with a task_id, poll via win_task_status."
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
                # Inspect immediate children to auto-collapse noisy flat directories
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
    """Search text or regex in workspace files (skips binaries & ignored dirs)."""
    try:
        if not query:
            return "Error: query cannot be empty"
        base = _safe_path(path)
        max_results = max(1, min(int(max_results), 50))
        _audit("win_search", f"path={_rel_display(base)} query={query!r}")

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
            for ln in out_lines:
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
                                snippet = line.rstrip("\r\n")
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
    """Get file size, line count, and structural outline (.py, .md, .ps1, .js/.ts, .json)."""
    try:
        fp = _safe_path(path)
        if not fp.is_file():
            return f"File not found: {path}"
        _audit("win_outline", f"path={_rel_display(fp)}")
        sz = _human_size(fp.stat().st_size)
        text = fp.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        ext = fp.suffix.lower()
        header = f"File: {_rel_display(fp)} | Size: {sz} | Lines: {len(lines)}"
        out: list[str] = [header]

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
def win_read(path: str, start_line: int = 1, end_line: int = 100) -> str:
    """Read file lines [start_line..end_line] (1-based, max span 250 lines, cap 8000 chars)."""
    try:
        fp = _safe_path(path)
        if not fp.is_file():
            return f"File not found: {path}"
        _audit("win_read", f"path={_rel_display(fp)} {start_line}-{end_line}")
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
def win_edit(path: str, target: str, replacement: str, replace_all: bool = False) -> str:
    """Replace exact target text in a file (requires unique match unless replace_all=True)."""
    try:
        fp = _safe_path(path)
        if not fp.is_file():
            return f"File not found: {path}"
        if not target:
            return "Error: target cannot be empty"

        raw_bytes = fp.read_bytes()
        text = raw_bytes.decode("utf-8")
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
        fp = _safe_path(path)
        if fp.exists() and not overwrite and not append:
            return f"Refused: {_rel_display(fp)} already exists. Pass overwrite=True or append=True."
        fp.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with fp.open("a", encoding="utf-8", newline="\n") as f:
                f.write(content)
            mode = "appended"
        else:
            fp.write_text(content, encoding="utf-8", newline="\n")
            mode = "overwritten" if fp.exists() else "created"
        _audit("win_write", f"path={_rel_display(fp)} mode={mode} bytes={len(content.encode('utf-8'))}")
        return f"File {mode}: {_rel_display(fp)} ({len(content)} chars)."
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=EXEC_OP)
def win_exec(command: str, cwd: str = ".", timeout_sec: int = 20) -> str:
    """Run a PowerShell command (UTF-8, no console window). Auto-backgrounds if > timeout_sec."""
    try:
        cmd_str = (command or "").strip()
        if not cmd_str:
            return "Error: command cannot be empty"
        for pat in DANGEROUS_CMD_PATTERNS:
            if pat.search(cmd_str):
                _audit("win_exec_BLOCKED", cmd_str[:300])
                return "Blocked: potentially destructive system command detected."

        work_dir = _safe_path(cwd)
        if not work_dir.is_dir():
            return f"Working directory not found: {cwd}"

        wait_sec = max(1, min(int(timeout_sec), MAX_SYNC_TIMEOUT))
        task_id = f"t_{uuid.uuid4().hex[:8]}"
        log_path = LOG_DIR / f"{task_id}.log"

        wrapped = (
            "$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"{cmd_str}"
        )
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped],
            cwd=str(work_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )

        rec = TaskRecord(
            task_id=task_id,
            command=cmd_str,
            cwd=str(work_dir),
            pid=proc.pid,
            log_path=log_path,
            started_at=time.time(),
            proc=proc,
        )
        with _TASKS_LOCK:
            _TASKS[task_id] = rec

        t = threading.Thread(target=_pump_task_output, args=(rec,), daemon=True)
        t.start()
        _audit("win_exec", f"task={task_id} pid={proc.pid} cwd={_rel_display(work_dir)} cmd={cmd_str[:200]}")

        finished = rec.done_event.wait(timeout=wait_sec)
        if finished:
            out = _read_log_tail(log_path, tail_lines=120, max_chars=6000)
            return f"status=finished exit_code={rec.exit_code} task_id={task_id}\n{out}"

        return (
            f"status=running task_id={task_id} pid={proc.pid} (exceeded {wait_sec}s sync wait; moved to background).\n"
            f"Use win_task_status(task_id='{task_id}', action='status') to check progress/logs."
        )
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool(annotations=READ_ONLY)
def win_task_status(task_id: str = "", action: str = "list", tail_lines: int = 50) -> str:
    """Manage background tasks launched by win_exec: action='list'|'status'|'kill'."""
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
        lines = [
            f"CPU: {cpu:.1f}% | RAM: {_human_size(mem.used)}/{_human_size(mem.total)} ({mem.percent:.1f}%)"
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


# ---------------------------------------------------------------------------
# ASGI Wrapper with Bearer Auth & /health
# ---------------------------------------------------------------------------
_mcp_app = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    json_response=True,
    stateless_http=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    host=BIND_HOST,
)


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] == "http":
        path = scope.get("path", "")
        if path == "/health":
            resp = JSONResponse({"status": "ok", "service": "WinControl_MCP"})
            await resp(scope, receive, send)
            return

        if BEARER_TOKEN:
            authed = False
            # 1) Support URL path secret: /s/<token>/mcp (for clients without static Bearer header UI)
            if path.startswith("/s/"):
                rest = path[3:]
                parts = rest.split("/", 1)
                if len(parts) == 2 and hmac.compare_digest(parts[0], BEARER_TOKEN):
                    authed = True
                    new_path = "/" + parts[1]
                    scope = dict(scope)
                    scope["path"] = new_path
                    scope["raw_path"] = new_path.encode("utf-8")

            # 2) Support standard Authorization: Bearer <token> header
            if not authed:
                headers = dict(scope.get("headers", []))
                auth_val = headers.get(b"authorization", b"").decode("latin-1")
                expected = f"Bearer {BEARER_TOKEN}"
                if hmac.compare_digest(auth_val, expected):
                    authed = True

            if not authed:
                resp = JSONResponse({"error": "Unauthorized"}, status_code=401)
                await resp(scope, receive, send)
                return

    await _mcp_app(scope, receive, send)


if __name__ == "__main__":
    if sys.stdout is None or sys.stderr is None:
        _srv_log = (LOG_DIR / "server.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = _srv_log
        if sys.stderr is None:
            sys.stderr = _srv_log
    uvicorn.run(app, host=BIND_HOST, port=BIND_PORT, log_level="warning", log_config=None)
