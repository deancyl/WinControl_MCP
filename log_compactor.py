"""WinControl_MCP v0.2.15: High-recall log compactor, fuzzy patch hint, and pure-sleep detector.

Design invariants:
- Strictly Python stdlib (`difflib`, `json`, `re`, `shlex`).
- Conservative high-recall compaction: short outputs (<1200 chars) and valid JSON are preserved intact;
  failed runs with fewer than 3 extracted high-signal lines fall back to the raw tail (40 lines) so
  unusual error formats are never dropped.
- Pure-sleep detection rejects single no-op sleep calls while allowing compound commands that perform
  real work before or after a brief wait.
"""

from __future__ import annotations

import difflib
import json
import re
import shlex

MIN_COMPACT_TRIGGER_CHARS = 1200
DEFAULT_COMPACT_MAX_CHARS = 4000

_PYTEST_SECTION_RE = re.compile(r"^_{3,}\s+.+\s+_{3,}$")
_PYTEST_LOC_RE = re.compile(r"\.py:\d+:")
_PYTEST_SUMMARY_RE = re.compile(r"^=+ .*(failed|error|passed).* =+$", re.I)
_UNITTEST_OK_RE = re.compile(r"^(Ran \d+ tests?|OK\b)")
_UNITTEST_ERR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*Error:")


def _detect_framework(hint_cmd: str, text: str) -> str:
    h = (hint_cmd or "").lower()
    if (
        "pytest" in h
        or "=== test session starts ===" in text
        or re.search(r"(?m)^=+ .*passed.* in [0-9.]+s =+$", text)
        or re.search(r"(?m)^\d+\s+(?:passed|failed|error|errors|skipped)\b.*\bin\s+[0-9.]+s\b", text)
    ):
        return "pytest"
    if "unittest" in h or re.search(r"(?m)^Ran \d+ tests? in [0-9.]+s$", text):
        return "unittest"
    if re.search(r"(?m)error TS\d+:", text):
        return "tsc"
    if "cargo" in h or re.search(r"(?m)^\s*(Compiling|Checking|Finished)\s+\S+", text) or re.search(r"(?m)^error(\[E\d+\])?:", text):
        return "cargo"
    if "go test" in h or re.search(r"(?m)^(ok|\?|FAIL)\s+\S+\s+([0-9.]+s|\(cached\))", text) or "--- FAIL:" in text:
        return "go_test"
    if any(k in h for k in ("npm ", "pnpm ", "yarn ", "vitest", "jest", "bun test")) or re.search(r"(?m)^\s*(FAIL|PASS)\s+\S+", text):
        return "npm"
    return "generic"


def _join_bounded(lines: list[str], max_chars: int) -> str:
    out: list[str] = []
    total = 0
    for ln in lines:
        add = len(ln) + (1 if out else 0)
        if total + add > max_chars:
            rem = max_chars - total - (1 if out else 0)
            if rem > 40:
                out.append(ln[: rem - 16] + "... [compacted]")
            break
        out.append(ln)
        total += add
    return "\n".join(out).strip()


def _is_valid_json(text: str) -> bool:
    s = text.strip()
    if not s or s[0] not in "{[":
        return False
    try:
        json.loads(s)
        return True
    except Exception:
        return False


def _compact_pytest(lines: list[str], exit_code: int, max_chars: int) -> list[str]:
    if exit_code == 0:
        kept = [
            ln for ln in lines
            if re.search(r"\b(passed|skipped|xfailed|xpassed|warnings? summary|no tests ran)\b", ln, re.I)
            and not ln.lstrip().startswith("collecting ")
        ]
        return kept[-8:] if kept else lines[-6:]

    kept: list[str] = []
    in_summary = False
    for ln in lines:
        s = ln.strip()
        if "short test summary info" in s.lower():
            in_summary = True
            kept.append(ln)
            continue
        if in_summary:
            kept.append(ln)
            continue
        if (
            s.startswith(("FAILED ", "ERROR ", "E   ", "AssertionError", ">       "))
            or _PYTEST_SECTION_RE.match(s)
            or (_PYTEST_LOC_RE.search(s) and "site-packages" not in s and "_pytest" not in s)
            or _PYTEST_SUMMARY_RE.match(s)
        ):
            kept.append(ln)
    return kept


def _compact_unittest(lines: list[str], exit_code: int, max_chars: int) -> list[str]:
    if exit_code == 0:
        kept = [ln for ln in lines if _UNITTEST_OK_RE.match(ln.strip())]
        return kept[-6:] if kept else lines[-6:]

    kept = [
        ln for ln in lines
        if ln.strip().startswith(("FAIL:", "ERROR:", "FAILED ", "AssertionError", "ValueError", "TypeError", "RuntimeError", "Ran "))
        or (ln.strip().startswith('File "') and "unittest" not in ln and "site-packages" not in ln)
        or _UNITTEST_ERR_RE.match(ln.strip())
    ]
    return kept


def _compact_tsc(lines: list[str], exit_code: int, max_chars: int) -> list[str]:
    if exit_code == 0:
        return lines[-6:]
    return [ln for ln in lines if re.search(r"error TS\d+:|Found \d+ errors?", ln)]


def _compact_cargo(lines: list[str], exit_code: int, max_chars: int) -> list[str]:
    if exit_code == 0:
        kept = [ln for ln in lines if re.match(r"^\s*(Finished|test result:)", ln)]
        return kept[-8:] if kept else lines[-6:]
    kept = [
        ln for ln in lines
        if re.match(r"^\s*(error(\[E\d+\])?:|warning:|-->|test .+ FAILED|test result:|failures:)", ln)
        or "panicked at" in ln
    ]
    return kept


def _compact_go(lines: list[str], exit_code: int, max_chars: int) -> list[str]:
    if exit_code == 0:
        kept = [ln for ln in lines if ln.startswith(("ok", "PASS", "?"))]
        return kept[-10:] if kept else lines[-6:]
    return [
        ln for ln in lines
        if ln.lstrip().startswith(("--- FAIL:", "FAIL", "panic:", "Error:"))
        or re.search(r"\.go:\d+:", ln)
    ]


def _compact_npm(lines: list[str], exit_code: int, max_chars: int) -> list[str]:
    if exit_code == 0:
        kept = [ln for ln in lines if re.search(r"\b(Test Files|Tests|Suites|PASS|passed|Duration)\b", ln)]
        return kept[-10:] if kept else lines[-8:]
    kept = [
        ln for ln in lines
        if re.search(r"\b(FAIL|ERROR|AssertionError|Expected|Received|TypeError|ReferenceError|Test Files|Tests)\b", ln)
        or re.search(r"\.(ts|tsx|js|jsx|mjs):\d+:\d+", ln)
    ]
    return kept


def compact_command_output(
    raw_text: str,
    exit_code: int,
    *,
    hint_cmd: str = "",
    max_chars: int = DEFAULT_COMPACT_MAX_CHARS,
) -> str:
    """High-recall framework-aware log compactor.

    Preserves short outputs (<1200 chars) and valid JSON untouched.
    """
    text = (raw_text or "").strip()
    if not text:
        return ""
    cap = max(600, min(int(max_chars), 12000))
    if len(text) < MIN_COMPACT_TRIGGER_CHARS or _is_valid_json(text):
        return text if len(text) <= cap else text[: cap - 24] + "\n... [truncated]"

    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").split("\n") if ln.strip()]
    if not lines:
        return ""

    fw = _detect_framework(hint_cmd, text)
    if fw == "pytest":
        extracted = _compact_pytest(lines, exit_code, cap)
    elif fw == "unittest":
        extracted = _compact_unittest(lines, exit_code, cap)
    elif fw == "tsc":
        extracted = _compact_tsc(lines, exit_code, cap)
    elif fw == "cargo":
        extracted = _compact_cargo(lines, exit_code, cap)
    elif fw == "go_test":
        extracted = _compact_go(lines, exit_code, cap)
    elif fw == "npm":
        extracted = _compact_npm(lines, exit_code, cap)
    else:
        if exit_code == 0:
            extracted = lines[-12:]
        else:
            extracted = [
                ln for ln in lines
                if re.search(r"\b(error|failed|fail|exception|traceback|assert|fatal|denied)\b", ln, re.I)
            ]

    # High-recall fallback: never drop obscure failure messages
    if exit_code != 0 and len(extracted) < 3:
        extracted = lines[-40:]
    elif not extracted:
        extracted = lines[-12:]

    body = _join_bounded(extracted, cap - 80)
    header = f"[compacted:{fw} from {len(lines)} lines, {len(text)} chars -> {len(body)} chars]"
    return f"{header}\n{body}"


def find_closest_patch_hint(text: str, target: str, *, max_preview_lines: int = 8) -> str:
    """When win_edit target is not found, locate the closest sliding window via difflib."""
    if not text or not target:
        return ""
    src_lines = text.splitlines()
    tgt_lines = target.splitlines()
    if not src_lines or not tgt_lines:
        return ""

    win = max(1, len(tgt_lines))
    # Cap work on huge files to stay fast (<50ms)
    if len(src_lines) > 6000:
        return ""

    tgt_norm = "\n".join(ln.strip() for ln in tgt_lines)
    if not tgt_norm:
        return ""

    best_ratio = 0.0
    best_start = -1
    step = 1 if len(src_lines) <= 1500 else max(1, win // 2)
    max_start = max(0, len(src_lines) - win)

    for i in range(0, max_start + 1, step):
        cand_norm = "\n".join(ln.strip() for ln in src_lines[i : i + win])
        sm = difflib.SequenceMatcher(None, tgt_norm, cand_norm)
        if sm.quick_ratio() <= best_ratio:
            continue
        ratio = sm.ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = i

    if best_start < 0 or best_ratio < 0.55:
        return ""

    end_idx = min(len(src_lines), best_start + win)
    preview_end = min(end_idx, best_start + max_preview_lines)
    snippet = "\n".join(f"  L{n}: {src_lines[n - 1]}" for n in range(best_start + 1, preview_end + 1))
    if end_idx > preview_end:
        snippet += f"\n  ... (+{end_idx - preview_end} more lines)"
    return (
        f"\nClosest match around lines {best_start + 1}-{end_idx} "
        f"(similarity {int(best_ratio * 100)}%):\n{snippet}"
    )


_COMPOUND_OP_RE = re.compile(r"(?:&&|\|\||;|\||\r|\n)")
_PY_SLEEP_CODE_RE = re.compile(
    r"^\s*(?:import\s+time\s*;\s*)?(?:time\.)?sleep\(\s*\d+(?:\.\d+)?\s*\)\s*;?\s*$"
)


def is_pure_sleep_command(cmd_str: str) -> bool:
    """Return True ONLY when the entire command is a pure no-op wait/sleep with no real work."""
    s = (cmd_str or "").strip()
    if not s:
        return False

    # Allow compound commands unless it's specifically `python -c "import time; time.sleep(N)"`
    if _COMPOUND_OP_RE.search(s):
        try:
            toks = shlex.split(s, posix=False)
        except ValueError:
            return False
        if len(toks) >= 3:
            exe = toks[0].strip("\"'").lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
            if exe in ("python", "python.exe", "python3", "python3.exe", "py", "py.exe"):
                # Handle optional -3 flag before -c
                idx = 1
                if idx < len(toks) and toks[idx] in ("-3", "-2"):
                    idx += 1
                if idx + 1 == len(toks) - 1 and toks[idx] == "-c":
                    code = toks[idx + 1]
                    if len(code) >= 2 and code[0] == code[-1] and code[0] in ("'", '"'):
                        code = code[1:-1]
                    return bool(_PY_SLEEP_CODE_RE.match(code))
        return False

    try:
        toks = shlex.split(s, posix=False)
    except ValueError:
        return False
    if not toks:
        return False

    cmd = toks[0].strip("\"'").lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
    if cmd in ("sleep", "start-sleep", "start-sleep.exe"):
        return True
    if cmd in ("timeout", "timeout.exe"):
        # `timeout /t 5` or `timeout 5`
        return any(t.lower() in ("/t", "-t") or t.isdigit() for t in toks[1:])
    if cmd in ("ping", "ping.exe"):
        # `ping -n 5 127.0.0.1` / `ping 127.0.0.1 -n 5` used as classic Windows sleep hack
        low = [t.strip("\"'").lower() for t in toks[1:]]
        if any(h in low for h in ("127.0.0.1", "localhost", "::1")) and any(f in low for f in ("-n", "/n", "-c")):
            return True
    if cmd in ("python", "python.exe", "python3", "python3.exe", "py", "py.exe"):
        idx = 1
        if idx < len(toks) and toks[idx] in ("-3", "-2"):
            idx += 1
        if idx + 1 == len(toks) - 1 and toks[idx] == "-c":
            code = toks[idx + 1]
            if len(code) >= 2 and code[0] == code[-1] and code[0] in ("'", '"'):
                code = code[1:-1]
            return bool(_PY_SLEEP_CODE_RE.match(code))

    return False
