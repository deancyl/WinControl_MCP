"""Filesystem, search, outline, edit, checkpoint, and Git MCP tool implementations."""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import datetime
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
import urllib.parse
import uuid
import zipfile
from pathlib import Path
from typing import Any

import checkpoints
import log_compactor
import redaction

_SERVER_MOD: Any = None


def bind_server(mod: Any) -> None:
    """Bind the host `server` module (supports both `import server` and `__main__`)."""
    global _SERVER_MOD
    _SERVER_MOD = mod


def _srv() -> Any:
    if _SERVER_MOD is not None:
        return _SERVER_MOD
    return sys.modules.get("server") or sys.modules["__main__"]


# ---------------------------------------------------------------------------
# Directory Listing & Search
# ---------------------------------------------------------------------------
def win_list(
    path: str = ".",
    depth: int = 1,
    dirs_only: bool = False,
    pattern: str = "",
    sort_by: str = "mtime",
    limit: int = 60,
) -> str:
    """List workspace directory contents (depth 1-4, auto-collapses large leaf folders)."""
    s = _srv()
    try:
        base = s._safe_path(path)
        if not base.is_dir():
            return f"Directory not found: {path}"
        depth = max(1, min(int(depth), 4))
        limit = max(1, min(int(limit), 150))
        pat_low = pattern.strip().lower()
        base_parts = len(base.parts)
        entries: list[tuple[float, str, str]] = []

        s._audit("win_list", f"path={s._rel_display(base)} depth={depth} dirs_only={dirs_only}")

        for root, dirs, files in os.walk(base):
            cur = Path(root)
            rel_depth = len(cur.parts) - base_parts

            dirs[:] = sorted([
                d for d in dirs
                if d not in s.IGNORE_DIRS and d.lower() not in s.SENSITIVE_DIRS
                and not d.startswith("~$") and not (cur / d).is_symlink()
            ])
            if rel_depth >= depth:
                dirs[:] = []

            kept_dirs: list[str] = []
            for d in dirs:
                dp = cur / d
                rel = s._rel_display(dp)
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
                                if entry.name not in s.IGNORE_DIRS:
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
                        entries.append((mt, rel, f"D {rel}/ ({child_files} files, {s._human_size(child_bytes)}, collapsed)"))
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
                    if fp.resolve() == s.CONFIG_PATH.resolve() or s._is_sensitive_filename(fn):
                        continue
                    if pat_low and pat_low not in fn.lower():
                        continue
                    rel = s._rel_display(fp)
                    try:
                        st = fp.stat()
                        ts = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M")
                        entries.append((st.st_mtime, rel, f"F {rel} ({s._human_size(st.st_size)}, {ts})"))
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
                f"[Project Rules Detected] {', '.join(rule_files)} in {s._rel_display(base)} — read and follow before editing.",
            )
        return "\n".join(lines) if lines else "(empty directory)"
    except Exception as exc:
        return f"Error: {exc}"


_GIT_RO_SUBCOMMANDS = {"status", "diff", "log", "show", "branch", "rev-parse"}


def _run_git_readonly(base: Path, pattern: str, max_results: int) -> str:
    s = _srv()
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
        creationflags=s.CREATE_NO_WINDOW,
    )
    out = s._scrub_secrets((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
    lines = out.splitlines()
    cap = max(max_results * 3, 60)
    if len(lines) > cap:
        lines = lines[:cap] + [f"... ({len(lines) - cap} more lines)"]
    return s._truncate_output("\n".join(lines), 4500) if lines else "(empty git output)"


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
    s = _srv()
    if not query:
        return "Error: query cannot be empty"
    base = s._safe_path(path)
    max_results = max(1, min(int(max_results), 50))
    qt = (qtype or ("regex" if regex else "text")).strip().lower()
    qm = (mode or "content").strip().lower()
    qs = (sort_by or "path").strip().lower()

    if qt == "git":
        return _run_git_readonly(base, query, max_results)

    if qt == "glob":
        matched: list[tuple[float, str]] = []
        if s.RG_PATH:
            cmd = [s.RG_PATH, "--files", "--glob", query]
            for ig in s.IGNORE_DIRS:
                cmd.extend(["--glob", f"!{ig}/**"])
            for sg in s.SENSITIVE_FILE_GLOBS:
                cmd.extend(["--glob", f"!{sg}"])
            cmd.extend(["--glob", "!~$*", str(base)])
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, creationflags=s.CREATE_NO_WINDOW)
            for ln in res.stdout.splitlines():
                fp = Path(ln.strip())
                if s._is_sensitive_filename(fp.name):
                    continue
                try:
                    mt = fp.stat().st_mtime if qs == "mtime" else 0.0
                except OSError:
                    mt = 0.0
                matched.append((mt, s._rel_display(fp)))
        else:
            for root, dirs, files in os.walk(base):
                cur_r = Path(root)
                dirs[:] = [d for d in dirs if d not in s.IGNORE_DIRS and d.lower() not in s.SENSITIVE_DIRS and not d.startswith("~$") and not (cur_r / d).is_symlink()]
                for fn in files:
                    if fn.startswith("~$") or s._is_sensitive_filename(fn):
                        continue
                    if fnmatch.fnmatch(fn, query):
                        fp = cur_r / fn
                        try:
                            mt = fp.stat().st_mtime if qs == "mtime" else 0.0
                        except OSError:
                            mt = 0.0
                        matched.append((mt, s._rel_display(fp)))
        if qs == "mtime":
            matched.sort(key=lambda x: -x[0])
        else:
            matched.sort(key=lambda x: x[1])
        out_rows = [x[1] for x in matched[:max_results]]
        return s._truncate_output("\n".join(out_rows), 5000) if out_rows else "No files matched."

    is_regex = qt == "regex" or regex
    if s.RG_PATH:
        cmd = [s.RG_PATH, "--max-filesize", "5M"]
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
        for ig in s.IGNORE_DIRS:
            cmd.extend(["--glob", f"!{ig}/**"])
        for sg in s.SENSITIVE_FILE_GLOBS:
            cmd.extend(["--glob", f"!{sg}"])
        cmd.extend(["--glob", "!~$*", query, str(base)])
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=s.CREATE_NO_WINDOW,
        )
        out_lines = res.stdout.splitlines()
        cleaned: list[tuple[float, str]] = []
        prefix = str(s.DEFAULT_ROOT)
        for ln in out_lines:
            if qm in ("files", "count"):
                raw_fp = ln.rsplit(":", 1)[0] if qm == "count" else ln
                fp_obj = Path(raw_fp.strip())
                if s._is_sensitive_filename(fp_obj.name):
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
                cleaned.append((mt, s._scrub_secrets(disp)))
            else:
                m_fp = _RG_LINE_FILE_RE.match(ln)
                if m_fp and s._is_sensitive_filename(Path(m_fp.group(1)).name):
                    continue
                if ln.lower().startswith(prefix.lower()):
                    ln = ln[len(prefix):].lstrip("\\/").replace("\\", "/")
                ln = s._scrub_secrets(ln)
                cleaned.append((0.0, ln[:220] + ("..." if len(ln) > 220 else "")))
                if qs != "mtime" and len(cleaned) >= max_results:
                    break
        if qs == "mtime" and qm in ("files", "count"):
            cleaned.sort(key=lambda x: -x[0])
        rows = [x[1] for x in cleaned[:max_results]]
        return s._truncate_output("\n".join(rows), 6000) if rows else "No matches found."

    flags = 0 if case_sensitive else re.IGNORECASE
    pat = re.compile(query if is_regex else re.escape(query), flags)
    hits: list[str] = []
    glob_pat = glob.strip()
    for root, dirs, files in os.walk(base):
        cur_r = Path(root)
        dirs[:] = [d for d in dirs if d not in s.IGNORE_DIRS and d.lower() not in s.SENSITIVE_DIRS and not d.startswith("~$") and not (cur_r / d).is_symlink()]
        for fn in files:
            if fn.startswith("~$") or (glob_pat and not fnmatch.fnmatch(fn, glob_pat)):
                continue
            fp = cur_r / fn
            if fp.suffix.lower() in s.BINARY_EXTS or fp.resolve() == s.CONFIG_PATH.resolve() or s._is_sensitive_filename(fn):
                continue
            try:
                if fp.stat().st_size > 5 * 1024 * 1024:
                    continue
                rel = s._rel_display(fp)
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
                                snippet = s._scrub_secrets(line.rstrip("\r\n"))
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
    return s._truncate_output("\n".join(hits), 6000) if hits else "No matches found."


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
    s = _srv()
    try:
        if queries:
            q_list = list(queries)[:12]
            s._audit("win_search_batch", f"count={len(q_list)} mode={mode}")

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
            return s._truncate_output("\n\n".join(blocks), 9000)

        s._audit("win_search", f"path={path!r} query={query!r} mode={mode} engine={'rg' if s.RG_PATH else 'py'}")
        return _run_single_search(query, path, glob, case_sensitive, regex, max_results, mode=mode, sort_by=sort_by)
    except Exception as exc:
        return f"Error: {exc}"


# ---------------------------------------------------------------------------
# Outline, Read & Transfer URL
# ---------------------------------------------------------------------------
def _outline_single(path: str) -> str:
    s = _srv()
    fp = s._safe_path(path)
    if not fp.is_file():
        return f"File not found: {path}"
    sz = s._human_size(fp.stat().st_size)
    ext = fp.suffix.lower()

    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(fp))
        total_pages = len(reader.pages)
        out = [f"File: {s._rel_display(fp)} | Size: {sz} | Pages: {total_pages}"]
        for i in range(min(total_pages, 40)):
            first = (reader.pages[i].extract_text() or "").strip().splitlines()
            preview = first[0][:100] if first else "(blank/scanned)"
            out.append(f"  Page {i + 1}: {preview}")
        if total_pages > 40:
            out.append(f"  ... ({total_pages - 40} more pages)")
        return s._truncate_output("\n".join(out), 5000)

    if ext == ".docx":
        from docx import Document
        doc = Document(str(fp))
        out = [f"File: {s._rel_display(fp)} | Size: {sz} | Paragraphs: {len(doc.paragraphs)} | Tables: {len(doc.tables)}"]
        for idx, p in enumerate(doc.paragraphs, 1):
            txt = p.text.strip()
            if txt and (p.style and "Heading" in (p.style.name or "") or len(out) < 12):
                out.append(f"  P{idx} [{p.style.name if p.style else ''}]: {txt[:110]}")
            if len(out) >= 80:
                break
        return s._truncate_output("\n".join(out), 5000)

    if ext == ".xlsx":
        from openpyxl import load_workbook
        wb = load_workbook(str(fp), read_only=True, data_only=True)
        out = [f"File: {s._rel_display(fp)} | Size: {sz} | Sheets: {len(wb.sheetnames)}"]
        for name in wb.sheetnames[:30]:
            ws = wb[name]
            out.append(f"  Sheet '{name}': {ws.max_row} rows x {ws.max_column} cols")
        wb.close()
        return s._truncate_output("\n".join(out), 5000)

    text = fp.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    header = f"File: {s._rel_display(fp)} | Size: {sz} | Lines: {len(lines)}"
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

    return s._truncate_output("\n".join(out), 5000)


def win_outline(path: str = "", paths: list[str] | None = None) -> str:
    """Get file size, line/page count, and structural outline for one `path` or batch `paths` (up to 20 files)."""
    s = _srv()
    try:
        if paths:
            targets = [str(p) for p in list(paths)[:20] if str(p).strip()]
            if not targets:
                return "Error: paths list cannot be empty"
            s._audit("win_outline_batch", f"count={len(targets)}")
            blocks: list[str] = []
            for p_str in targets:
                try:
                    blocks.append(_outline_single(p_str))
                except Exception as exc:
                    blocks.append(f"File: {p_str}\n  Error: {exc}")
            return s._truncate_output("\n\n".join(blocks), 8500)
        if not path:
            return "Error: provide path or paths"
        s._audit("win_outline", f"path={path!r}")
        return _outline_single(path)
    except Exception as exc:
        return f"Error: {exc}"


def win_read(
    path: str,
    start_line: int = 1,
    end_line: int = 100,
    page_start: int = 1,
    page_end: int = 3,
    archive_entry: str = "",
) -> str:
    """Read text lines [start_line..end_line], .pdf/.docx/.xlsx, or .zip archive listing/entry (cap 8000 chars)."""
    s = _srv()
    try:
        fp = s._safe_path(path)
        if not fp.is_file():
            return f"File not found: {path}"
        ext = fp.suffix.lower()
        s._audit("win_read", f"path={s._rel_display(fp)} {start_line}-{end_line}")

        if ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(str(fp))
            total_pages = len(reader.pages)
            ps = max(1, int(page_start))
            pe = max(ps, min(int(page_end), total_pages, ps + 9))
            parts = [f"--- {s._rel_display(fp)} (pages {ps}-{pe} of {total_pages}) ---"]
            for idx in range(ps - 1, pe):
                txt = (reader.pages[idx].extract_text() or "").strip()
                parts.append(f"[Page {idx + 1}]\n{txt}")
            return s._truncate_output("\n\n".join(parts), s.MAX_OUTPUT_CHARS)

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
            header = f"--- {s._rel_display(fp)} (paragraphs {sl}-{el} of {len(lines_doc)}) ---"
            return s._truncate_output(header + "\n" + "\n".join(slice_lines), s.MAX_OUTPUT_CHARS)

        if ext == ".xlsx":
            from openpyxl import load_workbook
            wb = load_workbook(str(fp), read_only=True, data_only=True)
            parts = [f"--- {s._rel_display(fp)} (sheets: {', '.join(wb.sheetnames[:10])}) ---"]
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
            return s._truncate_output("\n".join(parts), s.MAX_OUTPUT_CHARS)

        if ext == ".zip":
            entry_q = (archive_entry or "").strip().lstrip("/\\").replace("\\", "/")
            with zipfile.ZipFile(fp, "r") as zf:
                infos = zf.infolist()
                if not entry_q:
                    lines_zip = [f"--- {s._rel_display(fp)} (zip entries: {len(infos)}) ---"]
                    for zi in infos[:200]:
                        if not zi.is_dir():
                            lines_zip.append(f"  {zi.filename} ({s._human_size(zi.file_size)})")
                    if len(infos) > 200:
                        lines_zip.append(f"... ({len(infos) - 200} more entries)")
                    lines_zip.append("Tip: Pass archive_entry='<path_inside_zip>' to read a text/log file inside.")
                    return s._truncate_output("\n".join(lines_zip), s.MAX_OUTPUT_CHARS)
                target_info = next(
                    (zi for zi in infos if zi.filename.replace("\\", "/").lstrip("/") == entry_q and not zi.is_dir()),
                    None,
                )
                if target_info is None:
                    return f"Archive entry not found in {s._rel_display(fp)}: {archive_entry}"
                max_zip_bytes = 10 * 1024 * 1024
                if target_info.file_size > max_zip_bytes:
                    return f"Error: archive entry '{entry_q}' exceeds 10 MB safety limit ({s._human_size(target_info.file_size)})."
                with zf.open(target_info, "r") as zstream:
                    raw_bytes = zstream.read(max_zip_bytes + 1)
                if len(raw_bytes) > max_zip_bytes:
                    return f"Error: archive entry '{entry_q}' stream exceeds 10 MB safety limit."
            text_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
            sl = max(1, int(start_line))
            el = max(sl, min(int(end_line), sl + 249, len(text_lines)))
            selected_z = [f"{i}: {text_lines[i - 1][:500]}" for i in range(sl, el + 1)]
            header_z = f"--- {s._rel_display(fp)}::{entry_q} (lines {sl}-{el} of {len(text_lines)}) ---"
            return s._truncate_output(header_z + "\n" + ("\n".join(selected_z) if selected_z else "(empty)"), s.MAX_OUTPUT_CHARS)

        start_line = max(1, int(start_line))
        end_line = max(start_line, min(int(end_line), start_line + 249))

        raw_bytes = fp.read_bytes()
        sha16 = hashlib.sha256(raw_bytes).hexdigest()[:16]
        decoded = raw_bytes.decode("utf-8", errors="replace")
        redacted_full, red_count = s.REDACTOR.redact_text(decoded)
        all_lines = redacted_full.splitlines()
        total_lines = len(all_lines)
        selected: list[str] = []
        for idx in range(start_line, min(end_line, total_lines) + 1):
            ln = all_lines[idx - 1]
            if len(ln) > 500:
                ln = ln[:500] + "... [line truncated]"
            selected.append(f"{idx}: {ln}")

        red_tag = f" [redacted {red_count} secret(s)]" if red_count > 0 else ""
        header = f"--- {s._rel_display(fp)} (lines {start_line}-{min(end_line, total_lines)} of {total_lines}, sha256:{sha16}){red_tag} ---"
        body = header + "\n" + ("\n".join(selected) if selected else "(no lines in range)")
        return s._truncate_output(body, s.MAX_OUTPUT_CHARS)
    except Exception as exc:
        return f"Error: {exc}"


def win_create_transfer_url(path: str, ttl_sec: int = 300) -> str:
    """Create a time-limited HMAC-signed download URL for a workspace file (PDF/image/archive/etc.)."""
    s = _srv()
    try:
        fp = s._safe_path(path)
        if not fp.is_file():
            return f"File not found: {path}"
        ttl = max(30, min(int(ttl_sec), 3600))
        exp = int(time.time()) + ttl
        rel = s._rel_display(fp)
        token = s._sign_transfer_token(rel, exp)
        pub = str(s._load_config().get("public_url", "")).strip().rstrip("/")
        base_url = pub if pub else f"http://{s.BIND_HOST}:{s.BIND_PORT}"
        url = f"{base_url}/transfer?token={urllib.parse.quote(token, safe='')}"
        s._audit("win_create_transfer_url", f"path={rel} ttl={ttl}s size={fp.stat().st_size}")
        return f"url={url}\nexpires_in={ttl}s\nsize={s._human_size(fp.stat().st_size)}"
    except Exception as exc:
        return f"Error: {exc}"


def win_read_batch(items: list[dict[str, Any]]) -> str:
    """Batch read up to 8 file ranges: [{'path': ..., 'start_line': 1, 'end_line': 60}]."""
    s = _srv()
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
            part = s.win_read(p, sl, el)
            if used + len(part) > budget:
                remain = max(200, budget - used)
                chunks.append(part[:remain] + "\n... [batch budget reached]")
                break
            chunks.append(part)
            used += len(part)
        return "\n\n".join(chunks)
    except Exception as exc:
        return f"Error: {exc}"


# ---------------------------------------------------------------------------
# Atomic File Edit, Write & Checkpoints
# ---------------------------------------------------------------------------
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
    s = _srv()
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
        return False, f"target text not found in {s._rel_display(fp)}{hint}", text, has_bom, text, ""
    if count > 1 and not replace_all:
        return False, f"target matched {count} times; provide more context or set replace_all=True", text, has_bom, text, ""
    new_text = text.replace(t_eff, r_eff) if replace_all else text.replace(t_eff, r_eff, 1)
    if redaction.has_new_redacted_placeholder(text, new_text):
        return False, "REDACTED_PLACEHOLDER_WRITEBACK: refused to write `[REDACTED` placeholder into file", text, has_bom, text, ""
    return True, "", text, has_bom, new_text, f"{count if replace_all else 1} replacement(s)"


def _plan_edit_batch(
    files: list[dict[str, Any]],
) -> tuple[list[tuple[Path, str, str, bool, str, str]] | None, str]:
    s = _srv()
    batch_items = list(files)[:15]
    if not batch_items:
        return None, "Error: files list cannot be empty"
    planned: list[tuple[Path, str, str, bool, str, str]] = []
    batch_errors: list[str] = []
    seen_paths: set[Path] = set()
    for idx, item in enumerate(batch_items, 1):
        p_str = str(item.get("path", "") or "").strip()
        if not p_str:
            batch_errors.append(f"file #{idx}: empty path")
            continue
        fp_i = s._safe_path(p_str)
        if not fp_i.is_file():
            batch_errors.append(f"file #{idx} ({p_str}): file not found")
            continue
        ro_blk_i = s._check_readonly_loop_guard("win_edit", fp_i)
        if ro_blk_i:
            batch_errors.append(f"{s._rel_display(fp_i)}: {ro_blk_i}")
            continue
        if fp_i.resolve() in seen_paths:
            batch_errors.append(f"file #{idx} ({p_str}): duplicate path in batch")
            continue
        seen_paths.add(fp_i.resolve())
        ok_fence, fence_msg = s._check_task_write_fences(fp_i)
        if not ok_fence:
            batch_errors.append(f"{s._rel_display(fp_i)}: {fence_msg}")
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
            batch_errors.append(f"{s._rel_display(fp_i)}: {err_p}")
        else:
            planned.append((fp_i, s._rel_display(fp_i), old_t, bom_p, new_t, ops_p))
    if batch_errors:
        return None, f"Multi-file atomic edit aborted (0 files modified): {'; '.join(batch_errors)}"
    return planned, ""


def _plan_edit_single(
    path: str,
    target: str,
    replacement: str,
    replace_all: bool,
    edits: list[dict[str, Any]] | None,
    expected_sha256: str,
) -> tuple[list[tuple[Path, str, str, bool, str, str]] | None, str]:
    s = _srv()
    if not path:
        return None, "Error: provide either `path` or `files`"
    fp = s._safe_path(path)
    if not fp.is_file():
        return None, f"File not found: {path}"
    ro_blk = s._check_readonly_loop_guard("win_edit", fp)
    if ro_blk:
        return None, ro_blk
    ok_fence, fence_msg = s._check_task_write_fences(fp)
    if not ok_fence:
        return None, f"Blocked: {fence_msg}"
    ok_p, err_p, old_t, bom_p, new_t, ops_p = _prepare_file_edit(
        fp,
        target=target,
        replacement=replacement,
        replace_all=replace_all,
        hunks=edits,
        expected_sha256=expected_sha256,
    )
    if not ok_p:
        return None, f"Atomic edit aborted (0 changes applied): {err_p}"
    return [(fp, s._rel_display(fp), old_t, bom_p, new_t, ops_p)], ""


def _format_edit_result(
    planned: list[tuple[Path, str, str, bool, str, str]],
    cp_ids: list[tuple[Path, str, str]],
    batch_cp_id: str,
    diff: bool,
) -> list[str]:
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
    return res_lines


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
    s = _srv()
    try:
        if not dry_run:
            blk = s._check_mutation_blocked("win_edit", f"path={path or '[batch]'}")
            if blk:
                return blk

        if files:
            planned, err = _plan_edit_batch(files)
        else:
            planned, err = _plan_edit_single(path, target, replacement, replace_all, edits, expected_sha256)
        if planned is None:
            return err

        if dry_run:
            s._audit("win_edit_dry_run", f"files={len(planned)}")
            preview_blocks = [f"DRY RUN OK ({len(planned)} file(s), 0 bytes written):"]
            for _, rel_d, old_t, _, new_t, ops_p in planned:
                d_txt = _make_compact_diff(rel_d, old_t, new_t) if diff else ""
                preview_blocks.append(f"- {rel_d}: {ops_p}" + (f"\n```diff\n{d_txt}\n```" if d_txt else ""))
            return s._truncate_output("\n".join(preview_blocks), 8500)

        # 2. Pre-flight verify validation + single combined approval BEFORE mutating disk
        verify_cmd = (verify or "").strip()
        verify_plan: dict[str, Any] | None = None
        verify_dir: Path = s.DEFAULT_ROOT
        prof, _ = s._get_security_state()
        target_desc = planned[0][1] if len(planned) == 1 else f"{len(planned)} files ({planned[0][1]}, ...)"

        if verify_cmd:
            v_cwd_str = (verify_cwd or "").strip()
            verify_dir = s._safe_path(v_cwd_str) if v_cwd_str else (planned[0][0].parent if len(planned) == 1 else s.DEFAULT_ROOT)
            if not verify_dir.is_dir():
                return f"Edit aborted (0 changes applied): verify_cwd not found: {verify_cwd}"
            ok_plan, plan_or_msg = s._prepare_exec_plan(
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
            ok, msg = s._request_desktop_approval("win_edit", f"Edit file(s): {target_desc}")
            if not ok:
                s._audit("win_edit_BLOCKED", f"profile=L0 target={target_desc} ({msg})")
                return f"Blocked (profile L0): {msg}"

        # 3. Pre-mutation checkpoints for every file (fail-closed if rollback_on_fail=True)
        batch_cp_id = f"batch_{int(time.time())}_{uuid.uuid4().hex[:6]}" if len(planned) > 1 else ""
        cp_ids: list[tuple[Path, str, str]] = []
        for fp_i, rel_d, _, _, _, _ in planned:
            cp_id, cp_note = "", ""
            try:
                cp_id, cp_note = s.CHECKPOINT_STORE.create_checkpoint(
                    fp_i,
                    display_path=rel_d,
                    action="win_edit",
                    client=s._current_client_label(),
                    batch_id=batch_cp_id,
                )
            except Exception as cp_exc:
                cp_note = f"checkpoint_error: {cp_exc}"
                s.logger.warning("Checkpoint creation failed for %s: %s", rel_d, cp_exc)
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
                        s.CHECKPOINT_STORE.finalize_checkpoint(cp_id, fp_i)
                    except Exception as exc:
                        s.logger.warning("Checkpoint finalize failed for %s: %s", cp_id, exc)
        except Exception as w_exc:
            # Roll back already-written files in this batch on partial write failure
            rb_failed: list[str] = []
            for _, rb_cp in written_cps:
                try:
                    s.CHECKPOINT_STORE.restore_checkpoint(rb_cp, s._safe_path, force=True)
                except Exception as rb_exc:
                    rb_failed.append(rb_cp)
                    s.logger.warning("Rollback restore failed for checkpoint %s: %s", rb_cp, rb_exc)
            if rb_failed:
                return f"Error during batch write (partial rollback failed for {', '.join(rb_failed)}): {w_exc}"
            return f"Error during batch write (rolled back partial writes): {w_exc}"

        s._audit("win_edit", f"files={len(planned)} target={target_desc}")
        res_lines = _format_edit_result(planned, cp_ids, batch_cp_id, diff)

        if not verify_cmd or verify_plan is None:
            return s._truncate_output("\n".join(res_lines), 8500)

        # 5. Inline verify + optional atomic rollback of ALL batch files
        v_ok, v_rc, v_out = s._run_verify_sync(verify_plan, verify_dir, verify_cmd, verify_timeout_sec, compact)
        s._audit("win_edit_verify", f"target={target_desc} rc={v_rc} rollback_on_fail={rollback_on_fail}")
        if v_ok:
            res_lines.append(f"verify=PASSED (exit_code=0)\n{v_out}")
            return s._truncate_output("\n".join(res_lines), 8500)

        rb_msgs: list[str] = []
        if rollback_on_fail:
            for rel_d, cp_id in written_cps:
                rb_res = s.CHECKPOINT_STORE.restore_checkpoint(cp_id, s._safe_path, force=False)
                if rb_res.get("ok"):
                    rb_msgs.append(f"{rel_d}:restored")
                else:
                    rb_msgs.append(f"{rel_d}:FAILED({rb_res.get('error', '?')})")
        rb_line = f"rolled_back=True ({', '.join(rb_msgs)})" if rb_msgs else "rolled_back=False"
        return s._truncate_output(
            f"Error: Edited {target_desc} but verify FAILED (exit_code={v_rc}).\n{rb_line}\n{v_out}",
            8500,
        )
    except Exception as exc:
        return f"Error: {exc}"


def win_write(
    path: str,
    content: str,
    overwrite: bool = False,
    append: bool = False,
    expected_sha256: str = "",
) -> str:
    """Create, overwrite (overwrite=True), or append (append=True) a UTF-8 file (auto checkpoint, CAS expected_sha256, redaction guard & EOL/BOM preservation)."""
    s = _srv()
    try:
        blk = s._check_mutation_blocked("win_write", f"path={path}")
        if blk:
            return blk

        if redaction.contains_redacted_placeholder(content):
            return "Blocked (REDACTED_PLACEHOLDER_WRITEBACK): refused to write `[REDACTED` placeholder into file."

        prof, _ = s._get_security_state()
        if prof == "L0":
            ok, msg = s._request_desktop_approval("win_write", f"Write file: {path}")
            if not ok:
                s._audit("win_write_BLOCKED", f"profile=L0 path={path} ({msg})")
                return f"Blocked (profile L0): {msg}"
        fp = s._safe_path(path)
        ro_blk = s._check_readonly_loop_guard("win_write", fp)
        if ro_blk:
            return ro_blk
        ok_fence, fence_msg = s._check_task_write_fences(fp)
        if not ok_fence:
            return f"Blocked: {fence_msg}"
        existed = fp.exists()
        if existed and not overwrite and not append:
            return f"Refused: {s._rel_display(fp)} already exists. Pass overwrite=True or append=True."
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
            cp_id, cp_note = s.CHECKPOINT_STORE.create_checkpoint(
                fp,
                display_path=s._rel_display(fp),
                action="win_write",
                client=s._current_client_label(),
            )
        except Exception as cp_exc:
            cp_note = f"checkpoint_error: {cp_exc}"
            s.logger.warning("Checkpoint creation failed for %s: %s", s._rel_display(fp), cp_exc)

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
                s.CHECKPOINT_STORE.finalize_checkpoint(cp_id, fp)
            except Exception as exc:
                s.logger.warning("Checkpoint finalize failed for %s: %s", cp_id, exc)

        s._audit("win_write", f"path={s._rel_display(fp)} mode={mode} bytes={len(content.encode('utf-8'))} cp={cp_id or '-'}")
        cp_tag = f" checkpoint_id={cp_id}" if cp_id else (f" ({cp_note})" if cp_note else "")
        return f"File {mode}: {s._rel_display(fp)} ({len(content)} chars).{cp_tag}"
    except Exception as exc:
        return f"Error: {exc}"


def win_checkpoints(
    action: str = "list",
    checkpoint_id: str = "",
    path: str = "",
    limit: int = 20,
    force: bool = False,
) -> str:
    """Inspect or restore automatic pre-mutation file checkpoints: action='list'|'diff'|'restore'."""
    s = _srv()
    try:
        act = (action or "list").strip().lower()
        if act == "list":
            rows = s.CHECKPOINT_STORE.list_checkpoints(path_filter=path, limit=limit)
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
            res = s.CHECKPOINT_STORE.diff_checkpoint(checkpoint_id.strip(), s._safe_path)
            if not res.get("ok"):
                return f"Error: {res.get('error', 'diff failed')}"
            return str(res["diff"])

        if act in ("restore", "restore_batch"):
            blk = s._check_mutation_blocked("win_checkpoints", f"cp={checkpoint_id}")
            if blk:
                return blk
            if not checkpoint_id.strip():
                return f"Error: checkpoint_id (or batch_checkpoint_id) is required for action='{act}'"
            prof, _ = s._get_security_state()
            if prof == "L0":
                ok, msg = s._request_desktop_approval("win_checkpoints", f"Restore checkpoint {checkpoint_id.strip()}")
                if not ok:
                    s._audit("win_checkpoints_BLOCKED", f"profile=L0 cp={checkpoint_id} ({msg})")
                    return f"Blocked (profile L0): {msg}"
            cid = checkpoint_id.strip()
            if act == "restore_batch" or cid.startswith("batch_"):
                res = s.CHECKPOINT_STORE.restore_batch(cid, s._safe_path, force=force)
            else:
                res = s.CHECKPOINT_STORE.restore_checkpoint(cid, s._safe_path, force=force)
            if not res.get("ok"):
                return f"Error: {res.get('error', 'restore failed')}"
            s._audit("win_checkpoints_restore", f"cp={cid} path={res.get('display_path', res.get('batch_id', ''))} force={force}")
            return str(res["message"])

        return f"Error: unknown action '{action}'. Use 'list', 'diff', 'restore', or 'restore_batch'."
    except Exception as exc:
        return f"Error: {exc}"


# ---------------------------------------------------------------------------
# Managed Filesystem Operations (`win_fs`)
# ---------------------------------------------------------------------------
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


def win_fs(
    action: str,
    path: str,
    dest: str = "",
    overwrite: bool = False,
    trash: bool = True,
) -> str:
    """Managed workspace filesystem operations: `mkdir`, `move`, `copy`, `delete` (trash=True moves to Recycle Bin). Respects _safe_path, writes_paused & L0."""
    s = _srv()
    try:
        act = (action or "").strip().lower()
        if act not in {"mkdir", "move", "copy", "delete"}:
            return "Error: action must be 'mkdir', 'move', 'copy', or 'delete'"
        blk = s._check_mutation_blocked("win_fs", f"action={act} path={path}")
        if blk:
            return blk

        fp = s._safe_path(path)
        ro_blk = s._check_readonly_loop_guard(f"win_fs({act})", fp)
        if ro_blk:
            return ro_blk
        prof, _ = s._get_security_state()
        if prof == "L0":
            ok, msg = s._request_desktop_approval("win_fs", f"{act} {path}" + (f" -> {dest}" if dest else ""))
            if not ok:
                s._audit("win_fs_BLOCKED", f"profile=L0 action={act} path={path} ({msg})")
                return f"Blocked (profile L0): {msg}"

        if act == "mkdir":
            fp.mkdir(parents=True, exist_ok=True)
            s._audit("win_fs", f"action=mkdir path={s._rel_display(fp)}")
            return f"Directory ready: {s._rel_display(fp)}"

        if act in {"move", "copy"}:
            if not fp.exists():
                return f"Source not found: {path}"
            if not (dest or "").strip():
                return f"Error: dest is required for '{act}'"
            dp = s._safe_path(dest)
            if dp.exists() and not overwrite:
                return f"Destination already exists (set overwrite=True to replace): {s._rel_display(dp)}"
            dp.parent.mkdir(parents=True, exist_ok=True)
            if act == "copy":
                if fp.is_dir():
                    shutil.copytree(fp, dp, dirs_exist_ok=overwrite)
                else:
                    shutil.copy2(fp, dp)
                s._audit("win_fs", f"action=copy src={s._rel_display(fp)} dest={s._rel_display(dp)}")
                return f"Copied {s._rel_display(fp)} -> {s._rel_display(dp)}"
            if overwrite and dp.exists():
                if dp.is_dir() and not fp.is_dir():
                    return "Error: cannot overwrite directory with file"
                if dp.is_file():
                    dp.unlink()
                elif dp.is_dir():
                    shutil.rmtree(dp)
            shutil.move(str(fp), str(dp))
            s._audit("win_fs", f"action=move src={s._rel_display(fp)} dest={s._rel_display(dp)}")
            return f"Moved {s._rel_display(fp)} -> {s._rel_display(dp)}"

        if not fp.exists():
            return f"Path not found: {path}"
        resolved_fp = fp.resolve()
        if any(resolved_fp == r.resolve() for r in s.ALLOWED_ROOTS):
            return "Blocked: refusing to delete workspace root directory."
        if trash:
            ok_t, msg_t = _recycle_path_win32(fp)
            if not ok_t:
                return f"Delete failed: {msg_t}"
            s._audit("win_fs", f"action=delete(trash) path={s._rel_display(fp)}")
            return f"Deleted {s._rel_display(fp)} ({msg_t})."

        cp_tag = ""
        if fp.is_file():
            try:
                cp_id, _ = s.CHECKPOINT_STORE.create_checkpoint(
                    fp, display_path=s._rel_display(fp), action="win_fs_delete", client=s._current_client_label()
                )
                if cp_id:
                    cp_tag = f" checkpoint_id={cp_id}"
            except Exception as exc:
                s.logger.warning("Failed to create delete checkpoint for %s: %s", s._rel_display(fp), exc)
            fp.unlink()
        else:
            def _rm_ro(func: Any, p_err: str, exc_info: Any) -> None:
                try:
                    os.chmod(p_err, stat.S_IWRITE)
                    func(p_err)
                except Exception:
                    pass

            shutil.rmtree(fp, onerror=_rm_ro)
        s._audit("win_fs", f"action=delete(perm) path={s._rel_display(fp)}{cp_tag}")
        return f"Permanently deleted {s._rel_display(fp)}.{cp_tag}"
    except Exception as exc:
        return f"Error: {exc}"


# ---------------------------------------------------------------------------
# Git Workflow (`win_git`)
# ---------------------------------------------------------------------------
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
    s = _srv()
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
        creationflags=s.CREATE_NO_WINDOW,
    )
    out = s._scrub_secrets(((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip())
    return res.returncode, out


def _win_git_readonly(
    act: str,
    repo_dir: Path,
    target_rels: list[str],
    *,
    staged: bool,
    commit: str,
    limit: int,
    oneline: bool,
) -> str:
    s = _srv()
    if act == "status":
        _, out = _run_git_cmd(repo_dir, ["status", "-sb"])
        return out or "(clean working tree)"
    if act == "diff":
        args = ["diff"]
        if staged:
            args.append("--staged")
        if commit:
            args.append(_safe_git_ref(commit, "commit"))
        if target_rels:
            args.extend(["--", *target_rels])
        _, out = _run_git_cmd(repo_dir, args)
        return s._truncate_output(out, 7500) if out else "(no diff)"
    if act == "log":
        n = max(1, min(int(limit), 50))
        args = ["log", f"-n{n}"]
        if oneline:
            args.append("--oneline")
        if target_rels:
            args.extend(["--", *target_rels])
        _, out = _run_git_cmd(repo_dir, args)
        return s._truncate_output(out, 7000) if out else "(no commits)"
    if act == "show":
        ref = _safe_git_ref(commit or "HEAD", "commit")
        args = ["show", "--stat", "-p", ref]
        if target_rels:
            args.extend(["--", *target_rels])
        _, out = _run_git_cmd(repo_dir, args)
        return s._truncate_output(out, 7500)
    if act == "branch_list":
        _, out = _run_git_cmd(repo_dir, ["branch", "-vv", "-a"])
        return s._truncate_output(out, 4500) or "(no branches)"
    if act == "tag_list":
        _, out = _run_git_cmd(repo_dir, ["tag", "--sort=-v:refname"])
        return s._truncate_output(out, 4000) or "(no tags)"
    if act == "stash_list":
        _, out = _run_git_cmd(repo_dir, ["stash", "list"])
        return s._truncate_output(out, 4000) or "(no stashes)"
    if act == "remote_list":
        _, out = _run_git_cmd(repo_dir, ["remote", "-v"])
        return s._truncate_output(out, 3000) or "(no remotes)"
    if act == "blame":
        if not target_rels:
            return "Error: path is required for git blame"
        _, out = _run_git_cmd(repo_dir, ["blame", "-L", "1,100", "--", target_rels[0]])
        return s._truncate_output(out, 7000)
    return "Error: unhandled action"


def _win_git_local(
    act: str,
    repo_dir: Path,
    top_resolved: Path,
    target_rels: list[str],
    *,
    message: str,
    branch: str,
    remote: str,
    commit: str,
    staged: bool,
    all_flag: bool,
    create: bool,
    mode: str,
) -> str:
    s = _srv()
    if act == "stage":
        skipped: list[str] = []
        if target_rels:
            safe_rels = []
            for rp in target_rels:
                if s._is_sensitive_filename(Path(rp).name):
                    skipped.append(rp)
                else:
                    safe_rels.append(rp)
            if not safe_rels:
                return f"Blocked: skipped sensitive file(s): {', '.join(skipped)}"
            rc, out = _run_git_cmd(repo_dir, ["add", "--", *safe_rels])
        elif all_flag:
            _, st_out = _run_git_cmd(repo_dir, ["status", "--porcelain=v1", "-uall"])
            safe_rels = []
            for ln in st_out.splitlines():
                if len(ln) < 4:
                    continue
                rel_item = ln[3:].strip().split(" -> ")[-1].strip('"')
                if s._is_sensitive_filename(Path(rel_item).name) or Path(rel_item).name == s.CONFIG_PATH.name:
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
        elif all_flag:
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
        return s._truncate_output(out, 4500) if rc == 0 else f"Commit failed (rc={rc}): {out}"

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
        _, out = _run_git_cmd(repo_dir, args)
        return s._truncate_output(out, 4000)

    if act == "restore":
        if not target_rels:
            return "Error: provide `paths`/`path` to restore"
        cp_notes: list[str] = []
        if not staged:
            for rp in target_rels:
                fp_t = top_resolved / rp
                if fp_t.is_file():
                    try:
                        cp_id, _ = s.CHECKPOINT_STORE.create_checkpoint(
                            fp_t, display_path=s._rel_display(fp_t), action="win_git_restore", client=s._current_client_label()
                        )
                        if cp_id:
                            cp_notes.append(f"{rp}:{cp_id}")
                    except Exception as exc:
                        s.logger.warning("Failed to create git restore checkpoint for %s: %s", rp, exc)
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
        _, out = _run_git_cmd(repo_dir, ["fetch", rem], timeout=45)
        return s._truncate_output(out or f"Fetched {rem}", 4000)

    return "Error: unhandled action"


def _win_git_gated(
    act: str,
    repo_dir: Path,
    *,
    branch: str,
    remote: str,
    commit: str,
    rebase: bool,
    force: bool,
    tags: bool,
    set_upstream: bool,
    mode: str,
) -> str:
    s = _srv()
    if act == "pull":
        rem = _safe_git_ref(remote or "origin", "remote")
        args = ["pull"] + (["--rebase"] if rebase else []) + [rem]
        if branch.strip():
            args.append(_safe_git_ref(branch, "branch"))
        rc, out = _run_git_cmd(repo_dir, args, timeout=60)
        return s._truncate_output(out, 5000) if rc == 0 else f"Pull failed (rc={rc}): {out}"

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
        return s._truncate_output(out or "Pushed.", 5000) if rc == 0 else f"Push failed (rc={rc}): {out}"

    if act == "merge":
        br = _safe_git_ref(branch, "branch")
        if not br:
            return "Error: branch is required for merge"
        rc, out = _run_git_cmd(repo_dir, ["merge", br], timeout=45)
        return s._truncate_output(out, 5000) if rc == 0 else f"Merge failed (rc={rc}): {out}"

    if act == "reset":
        rmode = (mode or "mixed").strip().lower()
        if rmode not in {"soft", "mixed", "hard"}:
            return "Error: reset mode must be 'soft', 'mixed', or 'hard'"
        ref = _safe_git_ref(commit or "HEAD", "commit")
        rc, out = _run_git_cmd(repo_dir, ["reset", f"--{rmode}", ref])
        return s._truncate_output(out or f"Reset --{rmode} to {ref}", 4000)

    return "Error: unhandled action"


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
    s = _srv()
    try:
        act = (action or "status").strip().lower()
        all_acts = _GIT_RO_ACTIONS | _GIT_LOCAL_ACTIONS | _GIT_GATED_ACTIONS
        if act not in all_acts:
            return f"Error: unknown action '{act}'. Allowed: {sorted(all_acts)}"

        repo_dir = s._safe_path(repo_path)
        if not repo_dir.is_dir():
            return f"Repository directory not found: {repo_path}"

        rc_top, top_out = _run_git_cmd(repo_dir, ["rev-parse", "--show-toplevel"], timeout=8)
        if rc_top != 0 or not top_out:
            return f"Error: not a git repository: {s._rel_display(repo_dir)}"
        top_resolved = Path(top_out.splitlines()[0].strip()).resolve()
        if not any(s._is_under_root(top_resolved, r) for r in s._effective_allowed_roots()):
            return f"Blocked: git repository root ({top_resolved}) is outside allowed workspace roots."

        # Normalize path targets inside workspace
        target_rels: list[str] = []
        raw_paths = list(paths or [])
        if (path or "").strip():
            raw_paths.append(path.strip())
        for p_item in raw_paths:
            fp_p = s._safe_path(str(p_item))
            try:
                rel_p = fp_p.resolve().relative_to(top_resolved).as_posix()
            except ValueError:
                return f"Blocked: path '{p_item}' is outside repository root"
            target_rels.append(rel_p or ".")

        is_ro = act in _GIT_RO_ACTIONS or (act == "stash" and (mode or "push").strip().lower() == "list")
        if not is_ro:
            ro_blk = s._check_readonly_loop_guard(f"win_git({act})", top_resolved)
            if ro_blk:
                return ro_blk
            blk = s._check_mutation_blocked("win_git", f"action={act}")
            if blk:
                return blk
            prof, _ = s._get_security_state()
            if prof == "L0":
                if act in _GIT_GATED_ACTIONS:
                    return f"Blocked (profile L0): remote/destructive git '{act}' is forbidden in read-only mode."
                ok_a, msg_a = s._request_desktop_approval("win_git", f"git {act} in {s._rel_display(repo_dir)}")
                if not ok_a:
                    return f"Blocked (profile L0): {msg_a}"
            elif act in _GIT_GATED_ACTIONS and (prof in ("L1", "L2") or force or (act == "reset" and (mode or "").strip().lower() == "hard")):
                detail = f"git {act} remote={remote} branch={branch or 'current'} force={force} mode={mode or '-'}"
                ok_a, msg_a = s._request_desktop_approval("win_git", detail)
                if not ok_a:
                    s._audit("win_git_BLOCKED", f"profile={prof} {detail} ({msg_a})")
                    return f"Blocked (requires approval): {msg_a}"

        s._audit("win_git", f"action={act} repo={s._rel_display(repo_dir)} branch={branch or '-'}")

        if act in _GIT_RO_ACTIONS:
            return _win_git_readonly(act, repo_dir, target_rels, staged=staged, commit=commit, limit=limit, oneline=oneline)
        if act in _GIT_LOCAL_ACTIONS:
            return _win_git_local(
                act, repo_dir, top_resolved, target_rels,
                message=message, branch=branch, remote=remote, commit=commit,
                staged=staged, all_flag=all, create=create, mode=mode,
            )
        if act in _GIT_GATED_ACTIONS:
            return _win_git_gated(
                act, repo_dir, branch=branch, remote=remote, commit=commit,
                rebase=rebase, force=force, tags=tags, set_upstream=set_upstream, mode=mode,
            )
        return "Error: unhandled action"
    except Exception as exc:
        return f"Error: {exc}"
