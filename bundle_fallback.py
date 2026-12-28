"""WinControl_MCP v0.3.0 — Explicit Bundle Fallback Runner (Mode 2B).

When Mode 2A (MCP Duplex) cannot run (e.g. Cloudflare tunnel offline, account has no
Developer Mode, or no @AppName configured), this module bundles sanitized local context
files at 0 host tokens, sends them to Gemini Web via CDP, parses structured file blocks
if any, enforces write fences + `[REDACTED` writeback guard + automatic checkpoints +
optional verify-and-rollback, and ALWAYS surfaces explicit downgrade metadata.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import checkpoints
import fs_atomic
import redaction
import task_bus

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
LONG_PROMPT_TXT_CHARS_DEFAULT = 6000
LONG_PROMPT_TXT_LINES_DEFAULT = 120


def should_offload_prompt_to_txt(
    prompt: str,
    *,
    exec_mode: str,
    max_chars: int = LONG_PROMPT_TXT_CHARS_DEFAULT,
    max_lines: int = LONG_PROMPT_TXT_LINES_DEFAULT,
) -> bool:
    """Return True when an overly long text prompt should be offloaded to a `.txt` attachment."""
    mode = str(exec_mode or "").strip().lower()
    if mode in ("image_gen", "video_gen"):
        return False
    if mode != "bundle_fallback":
        return False
    try:
        char_limit = int(max_chars)
    except (TypeError, ValueError):
        char_limit = LONG_PROMPT_TXT_CHARS_DEFAULT
    if char_limit <= 0:
        return False
    try:
        line_limit = max(1, int(max_lines))
    except (TypeError, ValueError):
        line_limit = LONG_PROMPT_TXT_LINES_DEFAULT
    text = str(prompt or "")
    if not text.strip():
        return False
    return len(text) >= char_limit or text.count("\n") >= line_limit


def write_sanitized_prompt_attachment(
    *,
    task_id: str,
    prompt: str,
    redactor: redaction.SecretRedactor,
    out_dir: Path,
) -> tuple[Path, int]:
    """Redact and atomically write an oversized prompt into `.runtime/bundles/prompt_<task_id>.txt`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_tid = re.sub(r"[^A-Za-z0-9._-]+", "_", str(task_id or "task")).strip("_") or "task"
    prompt_path = out_dir / f"prompt_{safe_tid}.txt"
    red_text, count = redactor.redact_text(str(prompt or ""))
    fs_atomic.atomic_write_text(prompt_path, red_text, retries=3, dot_prefix=False)
    return prompt_path, int(count)

_FILE_BLOCK_RE = re.compile(
    r"<<<WINCONTROL_FILE\s+path=[\"']([^\"']+)[\"']\s*>>>\r?\n(.*?)\r?\n<<<END_WINCONTROL_FILE>>>",
    re.DOTALL,
)


def build_sanitized_context_bundle(
    *,
    cwd: Path,
    task_id: str,
    context_files: list[str] | None,
    redactor: redaction.SecretRedactor,
    out_dir: Path,
    max_total_chars: int = 120_000,
) -> tuple[Path, int, int]:
    """Bundle local context files into a single sanitized Markdown file (0 host tokens).

    Returns (bundle_path, included_file_count, redacted_secret_count).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = out_dir / f"bundle_{task_id}.md"

    parts: list[str] = [f"# WinControl Context Bundle ({task_id})\n", f"- Workspace: `{cwd}`\n"]
    total_chars = sum(len(x) for x in parts)
    included = 0
    total_redacted = 0

    candidates: list[Path] = []
    if context_files:
        for raw in context_files:
            p = Path(raw)
            if not p.is_absolute():
                p = cwd / p
            if p.is_file():
                candidates.append(p.resolve())
    else:
        # Auto-sample git status + diff if cwd is a git repo
        try:
            proc = subprocess.run(
                ["git", "status", "-sb"],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                red_st, c_st = redactor.redact_text(proc.stdout.strip())
                total_redacted += c_st
                parts.append(f"\n## Git Status\n```text\n{red_st}\n```\n")
        except Exception:
            pass

    for fp in candidates:
        ok_acc, reason = redactor.check_file_access(fp)
        if not ok_acc:
            parts.append(f"\n## Skipped Sensitive File: `{fp.name}`\n> {reason}\n")
            continue
        try:
            raw_text = fp.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            parts.append(f"\n## Unreadable File: `{fp}`\n> {exc}\n")
            continue
        red_text, c_red = redactor.redact_text(raw_text)
        total_redacted += c_red
        try:
            rel_disp = fp.relative_to(cwd.resolve()).as_posix()
        except Exception:
            rel_disp = str(fp)
        block = f"\n## File: `{rel_disp}`\n```\n{red_text}\n```\n"
        if total_chars + len(block) > max_total_chars:
            remain = max(0, max_total_chars - total_chars - 120)
            if remain > 200:
                parts.append(block[:remain] + "\n... [bundle truncated]\n```\n")
                included += 1
            break
        parts.append(block)
        total_chars += len(block)
        included += 1

    bundle_path.write_text("".join(parts), encoding="utf-8")
    return bundle_path, included, total_redacted


def parse_file_blocks(reply_text: str) -> list[tuple[str, str]]:
    """Extract `<<<WINCONTROL_FILE path="...">>> ... <<<END_WINCONTROL_FILE>>>` blocks."""
    results: list[tuple[str, str]] = []
    for m in _FILE_BLOCK_RE.finditer(reply_text or ""):
        rel_path = m.group(1).strip()
        content = m.group(2)
        if rel_path:
            results.append((rel_path, content))
    return results


def apply_bundle_changes_safely(
    *,
    file_blocks: list[tuple[str, str]],
    cwd: Path,
    checkpoint_store: checkpoints.CheckpointStore,
    allow_write: list[str] | tuple[str, ...] = (),
    forbid_write: list[str] | tuple[str, ...] = (),
    verify_cmd: str = "",
    writes_paused: bool = False,
    security_profile: str = "L1",
) -> dict[str, Any]:
    """Audit, checkpoint, atomically apply, and verify-or-rollback parsed file blocks."""
    if not file_blocks:
        return {"ok": True, "files_changed": [], "rolled_back": False, "verify_output": ""}

    if writes_paused:
        return {
            "ok": False,
            "error": "Blocked (Emergency Write Pause): 控制台已开启「暂停写入」，打包模式同样禁止落盘修改文件。",
            "files_changed": [],
            "rolled_back": False,
        }
    if str(security_profile or "L1").upper() == "L0":
        return {
            "ok": False,
            "error": "Blocked (profile L0): 当前处于 L0 纯只读档位，打包模式禁止自动写入文件（仅保留分析报告）。",
            "files_changed": [],
            "rolled_back": False,
        }

    cwd_resolved = cwd.resolve()
    planned: list[tuple[Path, str, str]] = []
    for rel_path, content in file_blocks:
        if redaction.contains_redacted_placeholder(content):
            return {
                "ok": False,
                "error": f"REDACTED_PLACEHOLDER_WRITEBACK: {rel_path} 包含 `[REDACTED` 占位符，已阻断落盘。",
                "files_changed": [],
                "rolled_back": False,
            }
        fp = (cwd_resolved / rel_path).resolve()
        try:
            fp.relative_to(cwd_resolved)
        except ValueError:
            return {
                "ok": False,
                "error": f"路径越界拒绝落盘: {rel_path}",
                "files_changed": [],
                "rolled_back": False,
            }
        ok_fence, fence_msg = task_bus.check_write_fence(fp, cwd_resolved, allow_write, forbid_write)
        if not ok_fence:
            return {"ok": False, "error": fence_msg, "files_changed": [], "rolled_back": False}
        planned.append((fp, rel_path, content))

    written_cps: list[tuple[Path, str, str, str]] = []  # (fp, rel_path, cp_id, post_sha)
    try:
        for fp, rel_path, content in planned:
            fp.parent.mkdir(parents=True, exist_ok=True)
            cp_id, _ = checkpoint_store.create_checkpoint(
                fp, display_path=rel_path, action="bundle_fallback", client="delegate"
            )
            data = content.encode("utf-8")
            checkpoints._atomic_write_bytes(fp, data, retries=3)
            if cp_id:
                checkpoint_store.finalize_checkpoint(cp_id, fp)
            post_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
            written_cps.append((fp, rel_path, cp_id, post_sha))
    except Exception as exc:
        rb_failed: list[str] = []
        for fp_r, _, cp_id, _ in written_cps:
            if cp_id:
                try:
                    checkpoint_store.restore_checkpoint(cp_id, lambda p: Path(p).resolve(), force=True)
                except Exception as rb_exc:
                    rb_failed.append(f"{cp_id}({rb_exc})")
        if rb_failed:
            return {
                "ok": False,
                "error": f"写盘中途异常（部分回滚失败: {', '.join(rb_failed)}）: {exc}",
                "files_changed": [],
                "rolled_back": False,
            }
        return {"ok": False, "error": f"写盘中途异常（已自动回滚）: {exc}", "files_changed": [], "rolled_back": True}

    files_changed = [rel for _, rel, _, _ in written_cps]

    if not (verify_cmd or "").strip():
        return {"ok": True, "files_changed": files_changed, "rolled_back": False, "verify_output": ""}

    # Run verify command and rollback on failure (checking post_sha to avoid clobbering manual edits)
    proc = subprocess.run(
        verify_cmd,
        cwd=str(cwd_resolved),
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=CREATE_NO_WINDOW,
    )
    v_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode == 0:
        return {"ok": True, "files_changed": files_changed, "rolled_back": False, "verify_output": v_out[:2000]}

    conflicts: list[str] = []
    for fp_r, rel_r, cp_id, post_sha in written_cps:
        if not cp_id:
            continue
        cur_sha = hashlib.sha256(fp_r.read_bytes()).hexdigest() if fp_r.is_file() else ""
        if cur_sha != post_sha:
            conflicts.append(rel_r)
            continue
        try:
            checkpoint_store.restore_checkpoint(cp_id, lambda p: Path(p).resolve(), force=True)
        except Exception:
            conflicts.append(rel_r)

    return {
        "ok": False,
        "error": f"验证命令失败 (exit_code={proc.returncode})，已自动回滚变更"
        + (f"（跳过并发修改冲突: {', '.join(conflicts)}）" if conflicts else ""),
        "files_changed": files_changed,
        "rolled_back": True,
        "rollback_conflicts": conflicts,
        "verify_output": v_out[:2000],
    }
