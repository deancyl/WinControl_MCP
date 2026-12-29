"""WinControl_MCP v0.3.5 — Gemini Web Native Skills Engine & Preset Manager.

Provides:
1. Pure-Python Agent Skill parser, validator (kebab-case + Zip Slip guard),
   flat multi-file packager (`SKILL.md` + `wincontrol.md` / `.txt` / `.py` / `.csv` / `.pdf`),
   and safe cross-reference renamer.
2. Dual-tier preset library:
   - Built-in presets (`presets/gemini_skills/`)
   - Per-user custom presets (`%LOCALAPPDATA%\\WinControl_MCP\\user_skill_presets\\`)
3. Local account Skill snapshot cache (`.runtime/account_skills_cache.json`).
4. Live Chrome CDP automation for `https://gemini.google.com/u/{n}/customize/skills`
   implementing all 4 verified Gemini Web state-machine behaviors:
   - `Create -> Upload` 2-step dialog + Zipping/Saving wait + `<skill-editor-container>` Save
   - `More options -> Replace skill` direct list return (preserving `card_id`) + 5-15s propagation retry
   - `Edit manually -> Save` in-place save (wait disabled) + explicit `Back to Skills`
   - `More options -> Download` ZIP export with `.crdownload` completion & optional SHA-256 retry
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import cdp_driver
import fs_atomic

BASE_DIR = Path(__file__).resolve().parent
RUNTIME_DIR = BASE_DIR / ".runtime"
CACHE_PATH = RUNTIME_DIR / "account_skills_cache.json"
BUILTIN_PRESETS_DIR = BASE_DIR / "presets" / "gemini_skills"

KEBAB_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_YAML_KEY_RE = re.compile(r"^([A-Za-z0-9_\-]+)\s*:\s*(.*)$")
ALLOWED_SKILL_EXTS: frozenset[str] = frozenset({".md", ".txt", ".py", ".csv", ".pdf"})
MAX_SKILL_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB per companion file
MAX_SKILL_EXTRA_FILES = 16

_CACHE_LOCK = threading.Lock()
_ACCOUNT_LOCKS_GUARD = threading.Lock()
_ACCOUNT_LOCKS: dict[str, threading.Lock] = {}


def _get_account_lock(account_id: str) -> threading.Lock:
    key = (account_id or "default").strip() or "default"
    with _ACCOUNT_LOCKS_GUARD:
        lk = _ACCOUNT_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _ACCOUNT_LOCKS[key] = lk
        return lk


def default_user_presets_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
    return Path(local_app) / "WinControl_MCP" / "user_skill_presets"


def _atomic_write_json(path: Path, data: Any, *, retries: int = 3) -> None:
    fs_atomic.atomic_write_json(path, data, indent=2, trailing_newline=True, retries=retries, dot_prefix=False)


def _poll_until(
    predicate: Callable[[], Any],
    *,
    timeout: float,
    interval: float = 0.15,
    max_interval: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
    ignore_exceptions: bool = False,
) -> Any:
    """Poll `predicate()` until it returns a truthy value or `timeout` seconds elapse."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    cur_wait = max(0.02, float(interval))
    while True:
        try:
            res = predicate()
            if res:
                return res
        except Exception:
            if not ignore_exceptions:
                raise
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        sleep_fn(min(cur_wait, rem))
        cur_wait = min(cur_wait * 1.25, max(cur_wait, float(max_interval)))


# ---------------------------------------------------------------------------
# 1. Skill Package Model, YAML Frontmatter Parser & Security Validation
# ---------------------------------------------------------------------------

def validate_skill_name(name: str) -> str:
    n = (name or "").strip()
    if not n or len(n) > 64 or not KEBAB_NAME_RE.match(n):
        raise ValueError(
            f"Invalid skill name '{name}': must be 1-64 chars kebab-case (lowercase letters, digits, single hyphens, e.g. 'win-plan')."
        )
    return n


def _yaml_scalar_quote(val: str) -> str:
    s = (val or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    s = re.sub(r"\s*\n\s*", " ", s)
    if not s:
        return '""'
    needs_quote = (
        any(ch in s for ch in (":", "#", "{", "}", "[", "]", "&", "*", "!", "|", ">", "'", '"', "%", "@", "`"))
        or s[0] in ("-", "?", " ")
        or s[-1] == " "
    )
    if not needs_quote:
        return s
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _unquote_yaml_scalar(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def render_skill_md(name: str, description: str, instructions: str) -> str:
    valid_name = validate_skill_name(name)
    desc = (description or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not desc:
        raise ValueError("Skill description cannot be empty.")
    body = (instructions or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body:
        raise ValueError("Skill instructions body cannot be empty.")
    return f"---\nname: {valid_name}\ndescription: {_yaml_scalar_quote(desc)}\n---\n{body}\n"


def _compute_package_sha256(raw_skill_md: str, extra_files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    h.update(b"SKILL.md\x00")
    h.update(raw_skill_md.encode("utf-8"))
    for k in sorted(extra_files.keys()):
        h.update(b"\x00FILE:" + k.encode("utf-8") + b"\x00")
        h.update(extra_files[k])
    return h.hexdigest()


@dataclass
class SkillPackage:
    name: str
    description: str
    instructions: str
    raw_skill_md: str
    extra_files: dict[str, bytes] = field(default_factory=dict)
    source_kind: str = "memory"
    sha256: str = ""

    def __post_init__(self) -> None:
        self.name = validate_skill_name(self.name)
        self.description = (self.description or "").strip()
        self.instructions = (self.instructions or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not self.description:
            raise ValueError("Skill description cannot be empty.")
        if not self.instructions:
            raise ValueError("Skill instructions cannot be empty.")
        if not self.raw_skill_md:
            self.raw_skill_md = render_skill_md(self.name, self.description, self.instructions)
        if not self.sha256:
            self.sha256 = _compute_package_sha256(self.raw_skill_md, self.extra_files)


def parse_skill_md(text: str, *, extra_files: dict[str, bytes] | None = None, source_kind: str = "md") -> SkillPackage:
    """Parse standard Agent Skill markdown with YAML frontmatter."""
    norm = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if norm.startswith("\ufeff"):
        norm = norm[1:]
    lines = norm.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("SKILL.md must start with YAML frontmatter delimiter '---'.")

    fm_end = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            fm_end = i
            break
    if fm_end < 0:
        raise ValueError("SKILL.md YAML frontmatter is missing closing '---'.")

    fm_lines = lines[1:fm_end]
    body = "\n".join(lines[fm_end + 1 :]).strip()

    fields: dict[str, str] = {}
    idx = 0
    while idx < len(fm_lines):
        ln = fm_lines[idx]
        if not ln.strip() or ln.lstrip().startswith("#"):
            idx += 1
            continue
        m = _YAML_KEY_RE.match(ln)
        if not m:
            idx += 1
            continue
        key = m.group(1).strip().lower()
        val = m.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            folded = val.startswith(">")
            block: list[str] = []
            idx += 1
            while idx < len(fm_lines):
                nxt = fm_lines[idx]
                if nxt.startswith(" ") or nxt.startswith("\t") or not nxt.strip():
                    block.append(nxt.strip() if folded else nxt.lstrip(" "))
                    idx += 1
                else:
                    break
            fields[key] = (" ".join(b for b in block if b) if folded else "\n".join(block)).strip()
            continue
        fields[key] = _unquote_yaml_scalar(val)
        idx += 1

    name = validate_skill_name(fields.get("name", ""))
    desc = (fields.get("description", "") or "").strip()
    if not desc:
        raise ValueError(f"SKILL.md for '{name}' is missing required frontmatter field 'description'.")
    if not body:
        raise ValueError(f"SKILL.md for '{name}' has empty instructions body.")

    clean_extras: dict[str, bytes] = {}
    for fname, raw_b in (extra_files or {}).items():
        base = _validate_extra_filename(fname)
        if len(raw_b) > MAX_SKILL_FILE_BYTES:
            raise ValueError(f"Companion file '{base}' exceeds {MAX_SKILL_FILE_BYTES} bytes limit.")
        clean_extras[base] = bytes(raw_b)

    return SkillPackage(
        name=name,
        description=desc,
        instructions=body,
        raw_skill_md=norm.rstrip("\n") + "\n",
        extra_files=clean_extras,
        source_kind=source_kind,
    )


def _validate_extra_filename(rel_name: str) -> str:
    clean = (rel_name or "").replace("\\", "/").strip()
    if not clean or clean.startswith("/") or ".." in Path(clean).parts or ":" in clean:
        raise ValueError(f"Unsafe companion file path: '{rel_name}'")
    base = Path(clean).name
    if base.lower() == "skill.md" or base.lower() == "meta.json":
        raise ValueError(f"Reserved filename cannot be companion file: '{base}'")
    ext = Path(base).suffix.lower()
    if ext not in ALLOWED_SKILL_EXTS:
        raise ValueError(f"Unsupported companion file type '{base}'. Allowed: {sorted(ALLOWED_SKILL_EXTS)}")
    return base


def load_skill_source(path: Path | str) -> SkillPackage:
    """Load a SkillPackage from a single SKILL.md, a skill directory, or a .zip archive."""
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"Skill source not found: {p}")

    if p.is_file() and p.suffix.lower() == ".md":
        return parse_skill_md(p.read_text(encoding="utf-8"), source_kind="md")

    if p.is_file() and p.suffix.lower() == ".zip":
        return _load_skill_zip(p)

    if p.is_dir():
        skill_md = p / "SKILL.md"
        if not skill_md.is_file():
            raise ValueError(f"Skill directory must contain SKILL.md at root: {p}")
        extras: dict[str, bytes] = {}
        for child in sorted(p.iterdir()):
            if not child.is_file():
                continue
            if child.name.lower() in ("skill.md", "meta.json"):
                continue
            if child.suffix.lower() not in ALLOWED_SKILL_EXTS:
                continue
            if len(extras) >= MAX_SKILL_EXTRA_FILES:
                break
            data = child.read_bytes()
            if len(data) <= MAX_SKILL_FILE_BYTES:
                extras[child.name] = data
        return parse_skill_md(skill_md.read_text(encoding="utf-8"), extra_files=extras, source_kind="dir")

    raise ValueError(f"Unsupported skill source (expected .md, .zip, or directory): {p}")


def _load_skill_zip(zip_path: Path) -> SkillPackage:
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if not infos:
            raise ValueError(f"Empty zip archive: {zip_path}")

        # Zip Slip & path safety audit BEFORE reading content
        norm_entries: list[tuple[str, zipfile.ZipInfo]] = []
        for info in infos:
            raw_name = info.filename.replace("\\", "/")
            if raw_name.startswith("/") or ":" in raw_name or ".." in Path(raw_name).parts:
                raise ValueError(f"Blocked unsafe zip entry (path traversal): '{info.filename}'")
            parts = [pt for pt in raw_name.split("/") if pt and pt != "."]
            if not parts:
                continue
            if any(pt.startswith("__MACOSX") or pt == ".DS_Store" for pt in parts):
                continue
            norm_entries.append(("/".join(parts), info))

        if not norm_entries:
            raise ValueError(f"No valid files found in zip: {zip_path}")

        # Strip single top-level wrapper folder if all files share it
        first_segs = {e[0].split("/")[0] for e in norm_entries}
        if len(first_segs) == 1 and all("/" in e[0] for e in norm_entries):
            norm_entries = [(e[0].split("/", 1)[1], e[1]) for e in norm_entries]

        skill_md_info = next((info for name, info in norm_entries if name.lower() == "skill.md"), None)
        if skill_md_info is None:
            raise ValueError(f"Zip archive must contain SKILL.md at root: {zip_path}")

        skill_md_text = zf.read(skill_md_info).decode("utf-8")
        extras: dict[str, bytes] = {}
        for name, info in norm_entries:
            if name.lower() in ("skill.md", "meta.json"):
                continue
            base = Path(name).name
            if Path(base).suffix.lower() not in ALLOWED_SKILL_EXTS:
                continue
            if len(extras) >= MAX_SKILL_EXTRA_FILES:
                break
            data = zf.read(info)
            if len(data) > MAX_SKILL_FILE_BYTES:
                raise ValueError(f"Zip entry '{name}' exceeds {MAX_SKILL_FILE_BYTES} bytes limit.")
            extras[base] = data
        return parse_skill_md(skill_md_text, extra_files=extras, source_kind="zip")


def export_skill_to_zip(pkg: SkillPackage, dest_zip: Path | str) -> Path:
    out = Path(dest_zip)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("SKILL.md", pkg.raw_skill_md.encode("utf-8"))
        for fname in sorted(pkg.extra_files.keys()):
            zf.writestr(fname, pkg.extra_files[fname])
    return out


def materialize_skill_files(pkg: SkillPackage, dest_dir: Path | str) -> list[Path]:
    """Write flat `[SKILL.md, ...extra_files]` into `dest_dir` for CDP file upload."""
    d = Path(dest_dir)
    d.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    sm = d / "SKILL.md"
    sm.write_text(pkg.raw_skill_md, encoding="utf-8", newline="\n")
    files.append(sm)
    for fname in sorted(pkg.extra_files.keys()):
        fp = d / fname
        fp.write_bytes(pkg.extra_files[fname])
        files.append(fp)
    return files


def rename_skill_package(
    pkg: SkillPackage,
    new_name: str,
    *,
    cross_ref_map: dict[str, str] | None = None,
) -> SkillPackage:
    """Safely rename a SkillPackage (frontmatter name, heading, slash triggers, and optional cross-references)."""
    target_name = validate_skill_name(new_name)
    old_name = pkg.name
    desc = pkg.description
    body = pkg.instructions

    if target_name != old_name:
        # Update trigger phrases like "/plan", "用 plan 模式" in description & body
        desc = re.sub(rf"/{re.escape(old_name)}\b", f"/{target_name}", desc)
        desc = re.sub(rf"用\s+{re.escape(old_name)}(\s*模式)?", f"用 {target_name}\\1", desc)
        body = re.sub(rf"^#\s+{re.escape(old_name)}\s*$", f"# {target_name}", body, count=1, flags=re.MULTILINE)
        body = re.sub(rf"/{re.escape(old_name)}\b", f"/{target_name}", body)

    for src, dst in (cross_ref_map or {}).items():
        if src and dst and src != dst:
            pat = re.compile(rf"(?<![a-z0-9\-]){re.escape(src)}(?![a-z0-9\-])")
            desc = pat.sub(dst, desc)
            body = pat.sub(dst, body)

    new_md = render_skill_md(target_name, desc, body)
    return SkillPackage(
        name=target_name,
        description=desc,
        instructions=body,
        raw_skill_md=new_md,
        extra_files=dict(pkg.extra_files),
        source_kind=pkg.source_kind,
    )


# ---------------------------------------------------------------------------
# 2. Dual-Tier Preset Library (Built-in + User Custom Presets)
# ---------------------------------------------------------------------------

def _scan_preset_root(root: Path, scope: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not root.is_dir():
        return items
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("_"):
            continue
        if not (child / "SKILL.md").is_file():
            continue
        try:
            pkg = load_skill_source(child)
        except Exception:
            continue
        meta: dict[str, Any] = {}
        meta_fp = child / "meta.json"
        if meta_fp.is_file():
            try:
                raw_m = json.loads(meta_fp.read_text(encoding="utf-8"))
                if isinstance(raw_m, dict):
                    meta = raw_m
            except Exception as exc:
                sys.stderr.write(f"[gemini_skills] WARN: invalid meta.json in {child.name}: {exc}\n")
        items.append(
            {
                "preset_id": f"{scope}:{pkg.name}",
                "scope": scope,
                "name": pkg.name,
                "category": str(meta.get("category", "user" if scope == "user" else "workflow")),
                "order": int(meta.get("order", 999) or 999),
                "title_zh": str(meta.get("title_zh", pkg.name) or pkg.name),
                "summary_zh": str(meta.get("summary_zh", pkg.description[:100]) or pkg.description[:100]),
                "description": pkg.description,
                "extra_files": sorted(pkg.extra_files.keys()),
                "extra_file_count": len(pkg.extra_files),
                "sha256": pkg.sha256,
                "path": str(child),
            }
        )
    return items


def list_presets(
    *,
    builtin_dir: Path | None = None,
    user_dir: Path | None = None,
) -> list[dict[str, Any]]:
    b_dir = Path(builtin_dir) if builtin_dir is not None else BUILTIN_PRESETS_DIR
    u_dir = Path(user_dir) if user_dir is not None else default_user_presets_dir()
    builtins = _scan_preset_root(b_dir, "builtin")
    users = _scan_preset_root(u_dir, "user")
    cat_rank = {"core": 0, "workflow": 1, "user": 2}
    all_items = builtins + users
    all_items.sort(key=lambda x: (0 if x["scope"] == "builtin" else 1, cat_rank.get(x["category"], 9), x["order"], x["name"]))
    return all_items


def load_preset(
    name_or_id: str,
    *,
    builtin_dir: Path | None = None,
    user_dir: Path | None = None,
) -> SkillPackage:
    key = (name_or_id or "").strip()
    if not key:
        raise ValueError("Preset name cannot be empty.")
    items = list_presets(builtin_dir=builtin_dir, user_dir=user_dir)
    # Match exact preset_id first, then user override by name, then builtin by name
    for it in items:
        if it["preset_id"].lower() == key.lower():
            return load_skill_source(Path(it["path"]))
    for scope in ("user", "builtin"):
        for it in items:
            if it["scope"] == scope and it["name"].lower() == key.lower():
                return load_skill_source(Path(it["path"]))
    raise KeyError(f"Preset not found: '{name_or_id}'")


def save_user_preset(
    pkg: SkillPackage,
    *,
    title_zh: str = "",
    summary_zh: str = "",
    category: str = "user",
    overwrite: bool = True,
    user_dir: Path | None = None,
) -> dict[str, Any]:
    u_dir = Path(user_dir) if user_dir is not None else default_user_presets_dir()
    target = u_dir / pkg.name
    if target.exists() and not overwrite:
        raise FileExistsError(f"User preset '{pkg.name}' already exists.")
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True, exist_ok=True)
    materialize_skill_files(pkg, target)
    meta = {
        "name": pkg.name,
        "category": category or "user",
        "title_zh": (title_zh or pkg.name).strip(),
        "summary_zh": (summary_zh or pkg.description[:120]).strip(),
        "saved_at": time.time(),
        "sha256": pkg.sha256,
    }
    _atomic_write_json(target / "meta.json", meta)
    return {
        "ok": True,
        "preset_id": f"user:{pkg.name}",
        "name": pkg.name,
        "path": str(target),
        "extra_files": sorted(pkg.extra_files.keys()),
        "sha256": pkg.sha256,
    }


def delete_user_preset(name: str, *, user_dir: Path | None = None) -> bool:
    u_dir = Path(user_dir) if user_dir is not None else default_user_presets_dir()
    slug = validate_skill_name(name)
    target = u_dir / slug
    if not target.is_dir():
        return False
    shutil.rmtree(target)
    return True


# ---------------------------------------------------------------------------
# 3. Account Skills Cache (Read by ui_state.py & tray_app.py with 0 CDP lag)
# ---------------------------------------------------------------------------

_SKILLS_CACHE_MEM: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


def load_skills_cache(cache_path: Path | None = None, *, readonly: bool = False) -> dict[str, Any]:
    cp = cache_path or CACHE_PATH
    cp_key = str(cp)
    with _CACHE_LOCK:
        if not cp.is_file():
            _SKILLS_CACHE_MEM.pop(cp_key, None)
            return {}
        try:
            st = cp.stat()
            sig = (st.st_mtime_ns, st.st_size)
            cached = _SKILLS_CACHE_MEM.get(cp_key)
            if cached is not None and cached[0] == sig:
                return cached[1] if readonly else copy.deepcopy(cached[1])
            data = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _SKILLS_CACHE_MEM[cp_key] = (sig, copy.deepcopy(data))
                return _SKILLS_CACHE_MEM[cp_key][1] if readonly else data
            return {}
        except Exception:
            return {}


def get_cached_account_skills(account_id: str, cache_path: Path | None = None) -> dict[str, Any] | None:
    data = load_skills_cache(cache_path)
    val = data.get(str(account_id or "").strip())
    return val if isinstance(val, dict) else None


def save_account_skills_cache(account_id: str, snapshot: dict[str, Any], cache_path: Path | None = None) -> None:
    cp = cache_path or CACHE_PATH
    aid = str(account_id or "").strip()
    if not aid:
        return
    with _CACHE_LOCK:
        data: dict[str, Any] = {}
        if cp.is_file():
            try:
                loaded = json.loads(cp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        data[aid] = copy.deepcopy(snapshot)
        _atomic_write_json(cp, data)
        try:
            st = cp.stat()
            _SKILLS_CACHE_MEM[str(cp)] = ((st.st_mtime_ns, st.st_size), copy.deepcopy(data))
        except OSError:
            _SKILLS_CACHE_MEM.pop(str(cp), None)


# ---------------------------------------------------------------------------
# 4. Chrome CDP Automation Engine (Verified 4 State Machines)
# ---------------------------------------------------------------------------

def _open_skills_tab(
    account: dict[str, Any],
    *,
    chrome_path: str = "",
    visible: bool = False,
) -> tuple[cdp_driver.CdpClient, str, bool]:
    """Attach to an existing `/customize/skills` tab or open a dedicated tab without disturbing `/app` chats.

    Returns `(cdp_client, tab_id, created_new_tab)`.
    """
    ok, msg = cdp_driver.launch_account_chrome(account, chrome_path=chrome_path, visible=visible)
    if not ok:
        raise RuntimeError(msg)

    port = int(account.get("cdp_port", 9222) or 9222)
    target_url = cdp_driver.gemini_skills_url(account.get("authuser"))

    tabs = cdp_driver._http_get_json(f"http://127.0.0.1:{port}/json/list", timeout=5.0)
    existing = next(
        (t for t in tabs if t.get("type") == "page" and "gemini.google.com" in str(t.get("url", "")) and "customize/skills" in str(t.get("url", ""))),
        None,
    )
    created_new = False
    if existing and existing.get("webSocketDebuggerUrl"):
        tab = existing
    else:
        tab = cdp_driver.cdp_protocol.create_tab_in_background(
            port,
            target_url,
            background=not visible,
            timeout=6.0,
            _http_get_json_fn=cdp_driver._http_get_json,
            _http_put_json_fn=cdp_driver._http_put_json,
        )
        if not isinstance(tab, dict) or not tab.get("webSocketDebuggerUrl"):
            raise RuntimeError(f"无法在 CDP:{port} 创建 Skills 标签页")
        created_new = True

    cdp = cdp_driver.CdpClient(tab["webSocketDebuggerUrl"], timeout=25.0)
    cdp.send("Page.enable")
    if not created_new:
        try:
            cdp.eval_js("window.__wc_reload_sentinel = 1;", timeout=5.0)
        except Exception:
            pass
        cdp.send("Page.reload", {"ignoreCache": True})
        # Wait briefly for old document to tear down so we never read stale pre-reload DOM
        _poll_until(
            lambda: not cdp.eval_js("!!window.__wc_reload_sentinel", timeout=3.0),
            timeout=4.0,
            interval=0.15,
            max_interval=0.35,
            ignore_exceptions=True,
        )

    deadline = time.time() + 25.0
    create_seen_at: float | None = None
    while time.time() < deadline:
        try:
            st = cdp.eval_js(
                "(() => ({href: location.href, ready: document.readyState, hasPage: !!document.querySelector('customize-page'), hasCard: !!document.querySelector('customize-card'), hasCreate: Array.from(document.querySelectorAll('customize-page button')).some(b => (b.innerText||'').trim().toLowerCase()==='create')}))()",
                timeout=8.0,
            )
        except Exception:
            time.sleep(0.3)
            continue
        if isinstance(st, dict):
            href = str(st.get("href", ""))
            if "accounts.google.com" in href:
                cdp.close()
                raise PermissionError("login_required: 该浏览器尚未登录 Google 账号，请先点「打开网页」完成登录后重试。")
            if st.get("ready") == "complete" and st.get("hasPage"):
                if st.get("hasCard"):
                    time.sleep(0.6)
                    return cdp, str(tab.get("id", "")), created_new
                if st.get("hasCreate"):
                    if create_seen_at is None:
                        create_seen_at = time.time()
                    elif time.time() - create_seen_at >= 6.0:
                        return cdp, str(tab.get("id", "")), created_new
        time.sleep(0.4)

    cdp.close()
    raise TimeoutError("Timed out waiting for Gemini Web /customize/skills page to load.")


def _reload_and_wait_skills_list(cdp: Any, timeout: float = 18.0) -> bool:
    """Reload `/customize/skills` and wait until the old document unloads and the new list renders."""
    try:
        cdp.eval_js("window.__wc_reload_sentinel = 1;", timeout=5.0)
    except Exception:
        pass
    cdp.send("Page.reload", {"ignoreCache": True})
    _poll_until(
        lambda: not cdp.eval_js("!!window.__wc_reload_sentinel", timeout=3.0),
        timeout=4.0,
        interval=0.15,
        max_interval=0.35,
        ignore_exceptions=True,
    )
    return _wait_for_skills_list(cdp, timeout=timeout)


def _close_tab_quietly(port: int, tab_id: str) -> None:
    if not tab_id:
        return
    try:
        cdp_driver._http_get_json(f"http://127.0.0.1:{int(port)}/json/close/{tab_id}", timeout=3.0)
    except Exception:
        pass


def _wait_for_skills_list(cdp: Any, timeout: float = 18.0) -> bool:
    deadline = time.time() + timeout
    create_seen_at: float | None = None
    while time.time() < deadline:
        try:
            st = cdp.eval_js(
                "(() => ({ready: document.readyState, hasPage: !!document.querySelector('customize-page'), hasEd: !!document.querySelector('skill-editor-container'), hasCard: !!document.querySelector('customize-card'), hasCreate: Array.from(document.querySelectorAll('customize-page button')).some(b => (b.innerText||'').trim().toLowerCase()==='create')}))()",
                timeout=8.0,
            )
        except Exception:
            time.sleep(0.3)
            continue
        if isinstance(st, dict) and st.get("ready") == "complete" and st.get("hasPage") and not st.get("hasEd"):
            if st.get("hasCard"):
                time.sleep(0.6)
                return True
            if st.get("hasCreate"):
                if create_seen_at is None:
                    create_seen_at = time.time()
                elif time.time() - create_seen_at >= 6.0:
                    return True
        time.sleep(0.4)
    return False


def _scrape_skills_list(cdp: Any) -> dict[str, Any]:
    js = r"""
    (() => {
      const page = document.querySelector('customize-page');
      if (!page) return { error: 'no customize-page' };
      const installed = [];
      const gallery = [];
      let section = 'installed';
      for (const el of page.querySelectorAll('h2.category-heading, customize-card')) {
        if (el.tagName === 'H2') {
          const h = (el.innerText || '').trim().toLowerCase();
          section = h.includes('installed') ? 'installed' : 'gallery';
          continue;
        }
        const lines = (el.innerText || '').trim().split('\n').map(s => s.trim()).filter(Boolean);
        const name = lines[0] || '';
        const desc = lines.slice(1).join(' ');
        const prim = el.querySelector('button.card-primary-action');
        const cardId = prim ? (prim.getAttribute('data-card-id') || '') : '';
        const hasMore = !!el.querySelector('button[aria-label="More options"]');
        const addBtn = el.querySelector('button[aria-label^="Add "]');
        const item = {
          name,
          description: desc,
          card_id: cardId,
          has_more_options: hasMore,
          can_add: !!addBtn,
          section,
        };
        if (section === 'installed') installed.push(item);
        else gallery.push(item);
      }
      return {
        url: location.href,
        installed,
        gallery,
      };
    })()
    """
    res = cdp.eval_js(js, timeout=12.0)
    if not isinstance(res, dict) or res.get("error"):
        raise RuntimeError(f"Failed to parse /customize/skills DOM: {res}")
    return res


def _open_card_more_menu(cdp: Any, skill_name: str) -> bool:
    pt = cdp.eval_js(
        f"""
        (() => {{
          const target = {json.dumps(skill_name.strip().lower())};
          const cards = Array.from(document.querySelectorAll('customize-card'));
          for (const c of cards) {{
            const first = (c.innerText || '').trim().split('\\n')[0].trim().toLowerCase();
            if (first === target) {{
              c.scrollIntoView({{block: 'center'}});
              const b = c.querySelector('button[aria-label="More options"]');
              if (!b) return null;
              const r = b.getBoundingClientRect();
              return {{ x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) }};
            }}
          }}
          return null;
        }})()
        """,
        timeout=10.0,
    )
    if not isinstance(pt, dict):
        return False
    time.sleep(0.25)
    cdp.mouse_click(pt["x"], pt["y"])
    time.sleep(0.6)
    return True


def _click_overlay_menuitem(cdp: Any, text_exact_lower: str) -> bool:
    pt = cdp.eval_js(
        f"""
        (() => {{
          const want = {json.dumps(text_exact_lower.strip().lower())};
          const items = Array.from(document.querySelectorAll('.cdk-overlay-container [role="menuitem"]'));
          const m = items.find(el => (el.innerText || '').trim().toLowerCase() === want)
                 || items.find(el => (el.innerText || '').trim().toLowerCase().includes(want));
          if (!m) return null;
          const r = m.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return null;
          return {{ x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) }};
        }})()
        """,
        timeout=10.0,
    )
    if not isinstance(pt, dict):
        return False
    cdp.mouse_click(pt["x"], pt["y"])
    return True


def _inject_files_into_upload_modal(cdp: Any, file_paths: list[Path]) -> tuple[bool, str]:
    """Run Gemini Web's verified 2-step `<skill-folder-upload-modal>` upload sequence."""
    # Wait for modal & hidden <input type="file" name="Filedata">
    found_input = bool(
        _poll_until(
            lambda: cdp.eval_js(
                "!!document.querySelector('input[type=\"file\"][name=\"Filedata\"], mat-dialog-container input[type=\"file\"]')",
                timeout=8.0,
            ),
            timeout=10.0,
            interval=0.15,
            max_interval=0.4,
        )
    )
    if not found_input:
        return False, "Upload modal file input not found."

    doc = cdp.send("DOM.getDocument", {"depth": -1}, timeout=12.0)
    root_id = int(((doc or {}).get("root") or {}).get("nodeId", 0))
    if not root_id:
        return False, "Failed to get DOM document root."

    q_res = cdp.send(
        "DOM.querySelector",
        {"nodeId": root_id, "selector": 'input[type="file"][name="Filedata"]'},
        timeout=8.0,
    )
    node_id = int((q_res or {}).get("nodeId", 0))
    if not node_id:
        q_res2 = cdp.send(
            "DOM.querySelector",
            {"nodeId": root_id, "selector": 'mat-dialog-container input[type="file"]'},
            timeout=8.0,
        )
        node_id = int((q_res2 or {}).get("nodeId", 0))
    if not node_id:
        return False, "Could not resolve file input nodeId."

    str_files = [str(p.resolve()) for p in file_paths]
    cdp.send("DOM.setFileInputFiles", {"nodeId": node_id, "files": str_files}, timeout=12.0)
    time.sleep(1.0)

    # Step 1/2 in dialog: click enabled "Continue" or "Upload" button (handles both 1-step and 2-step modals)
    clicked_upload = False
    step_deadline = time.time() + 25.0
    while time.time() < step_deadline:
        st = cdp.eval_js(
            r"""
            (() => {
              const dlg = document.querySelector('mat-dialog-container, [role="dialog"]');
              if (!dlg) return { closed: true, hasEditor: !!document.querySelector('skill-editor-container') };
              const txt = (dlg.innerText || '').trim();
              const errs = Array.from(dlg.querySelectorAll('[class*="error"], mat-error, [role="alert"]'))
                .map(e => (e.innerText || '').trim()).filter(Boolean);
              const btns = Array.from(dlg.querySelectorAll('button')).map(b => {
                const r = b.getBoundingClientRect();
                return {
                  text: (b.innerText || '').trim(),
                  disabled: !!b.disabled || b.getAttribute('aria-disabled') === 'true',
                  vis: r.width > 0 && r.height > 0,
                  x: Math.round(r.left + r.width / 2),
                  y: Math.round(r.top + r.height / 2),
                };
              }).filter(b => b.vis);
              return { closed: false, txt: txt.slice(0, 500), errs, btns };
            })()
            """,
            timeout=10.0,
        )
        if not isinstance(st, dict):
            time.sleep(0.4)
            continue
        if st.get("closed"):
            return True, "modal_closed"
        if st.get("errs"):
            return False, f"Upload validation error: {'; '.join(st['errs'])}"
        btns = st.get("btns") or []
        # Check for busy status (Zipping files... / Saving metadata...)
        lower_txt = str(st.get("txt", "")).lower()
        if "zipping" in lower_txt or "saving metadata" in lower_txt or "uploading" in lower_txt:
            time.sleep(0.6)
            continue
        act_btn = next(
            (b for b in btns if not b["disabled"] and b["text"].strip().lower() in ("upload", "continue", "replace")),
            None,
        )
        if act_btn:
            cdp.mouse_click(act_btn["x"], act_btn["y"])
            if act_btn["text"].strip().lower() in ("upload", "replace"):
                clicked_upload = True
            time.sleep(1.0)
            continue
        time.sleep(0.4)

    return False, f"Upload modal timed out (clicked_upload={clicked_upload})."


def _click_editor_save(cdp: Any, timeout: float = 20.0) -> tuple[bool, str]:
    """Click `<skill-editor-container>`'s Save/Create button (`aria-label="Save skill"`)."""

    def _find_enabled() -> dict[str, Any] | None:
        pt = cdp.eval_js(
            r"""
            (() => {
              const btn = document.querySelector('skill-editor-container button[aria-label="Save skill"], button[aria-label="Save skill"]');
              if (!btn) return null;
              const disabled = !!btn.disabled || btn.getAttribute('aria-disabled') === 'true';
              const r = btn.getBoundingClientRect();
              return { disabled, text: (btn.innerText || '').trim(), x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2) };
            })()
            """,
            timeout=8.0,
        )
        return pt if isinstance(pt, dict) and not pt.get("disabled") else None

    pt = _poll_until(_find_enabled, timeout=timeout, interval=0.2, max_interval=0.5)
    if isinstance(pt, dict):
        cdp.mouse_click(pt["x"], pt["y"])
        return True, str(pt.get("text", "Save"))
    return False, "Save skill button did not become enabled in time."


def _fill_manual_editor(cdp: Any, pkg: SkillPackage, *, is_create: bool) -> tuple[bool, str]:
    """Fallback manual editor fill for single-file SKILL.md (Create manually / Edit manually)."""
    _poll_until(
        lambda: cdp.eval_js("!!document.querySelector('input[aria-label=\"Skill name\"]')", timeout=8.0),
        timeout=12.0,
        interval=0.15,
        max_interval=0.4,
    )

    # Set fields via Angular-compatible native setters + input events
    payload = json.dumps(
        {"name": pkg.name, "desc": pkg.description, "body": pkg.instructions, "is_create": is_create},
        ensure_ascii=False,
    )
    ok_fill = cdp.eval_js(
        f"""
        (() => {{
          const data = {payload};
          const nameEl = document.querySelector('input[aria-label="Skill name"]');
          const descEl = document.querySelector('[aria-label="Skill description"]');
          const bodyEl = document.querySelector('[aria-label="Skill instructions"]');
          if (!nameEl || !descEl || !bodyEl) return false;
          if (data.is_create) {{
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(nameEl, data.name);
            nameEl.dispatchEvent(new Event('input', {{ bubbles: true }}));
            nameEl.dispatchEvent(new Event('change', {{ bubbles: true }}));
          }}
          function setEditable(el, val) {{
            el.focus();
            el.innerText = val;
            el.dispatchEvent(new InputEvent('input', {{ bubbles: true, inputType: 'insertText', data: val }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
          }}
          setEditable(descEl, data.desc);
          setEditable(bodyEl, data.body);
          return true;
        }})()
        """,
        timeout=12.0,
    )
    if not ok_fill:
        return False, "Manual editor fields not found."
    time.sleep(0.6)

    ok_save, save_msg = _click_editor_save(cdp, timeout=12.0)
    if not ok_save:
        return False, save_msg

    # Edit manually saves in-place without leaving editor; wait for Save to disable or list to reappear
    def _save_settled() -> bool:
        st = cdp.eval_js(
            r"""
            (() => {
              const ed = document.querySelector('skill-editor-container');
              if (!ed) return { inEditor: false };
              const btn = ed.querySelector('button[aria-label="Save skill"]');
              const dis = btn ? (!!btn.disabled || btn.getAttribute('aria-disabled') === 'true') : true;
              return { inEditor: true, saveDisabled: dis };
            })()
            """,
            timeout=8.0,
        )
        return isinstance(st, dict) and (not st.get("inEditor") or bool(st.get("saveDisabled")))

    _poll_until(_save_settled, timeout=15.0, interval=0.2, max_interval=0.5)

    # Explicitly click Back to Skills if still in editor
    back_pt = cdp.eval_js(
        r"""
        (() => {
          const b = document.querySelector('button[aria-label="Back to Skills"]');
          if (!b) return null;
          const r = b.getBoundingClientRect();
          return { x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2) };
        })()
        """,
        timeout=8.0,
    )
    if isinstance(back_pt, dict):
        cdp.mouse_click(back_pt["x"], back_pt["y"])
        _wait_for_skills_list(cdp, timeout=12.0)
    return True, "manual_saved"


def list_account_skills(
    account: dict[str, Any],
    *,
    chrome_path: str = "",
    use_cache: bool = False,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch (or return cached) Installed & Gallery skills for a Gemini account."""
    aid = str(account.get("id", "default"))
    if use_cache:
        cached = get_cached_account_skills(aid, cache_path=cache_path)
        if cached:
            return {"ok": True, "account_id": aid, "from_cache": True, **cached}

    port = int(account.get("cdp_port", 9222) or 9222)
    with _get_account_lock(aid):
        cdp, tab_id, created = _open_skills_tab(account, chrome_path=chrome_path, visible=False)
        try:
            scraped = _scrape_skills_list(cdp)
        finally:
            cdp.close()
            if created:
                _close_tab_quietly(port, tab_id)

    snapshot = {
        "fetched_at": time.time(),
        "url": scraped.get("url", ""),
        "installed": scraped.get("installed", []),
        "gallery": scraped.get("gallery", []),
    }
    save_account_skills_cache(aid, snapshot, cache_path=cache_path)
    return {"ok": True, "account_id": aid, "from_cache": False, **snapshot}


def inspect_account_skill(
    account: dict[str, Any],
    skill_name: str,
    *,
    chrome_path: str = "",
) -> dict[str, Any]:
    """Read-only inspection of a skill's name, description, instructions, and attached filenames (never clicks Save)."""
    aid = str(account.get("id", "default"))
    port = int(account.get("cdp_port", 9222) or 9222)
    with _get_account_lock(aid):
        cdp, tab_id, created = _open_skills_tab(account, chrome_path=chrome_path, visible=False)
        try:
            if not _open_card_more_menu(cdp, skill_name):
                return {"ok": False, "error": f"Skill '{skill_name}' not found in Installed list."}
            if not _click_overlay_menuitem(cdp, "edit manually"):
                cdp.press_key("Escape")
                return {"ok": False, "error": f"Skill '{skill_name}' does not support 'Edit manually' (may be a built-in gallery skill)."}

            _poll_until(
                lambda: cdp.eval_js("!!document.querySelector('[aria-label=\"Skill instructions\"]')", timeout=8.0),
                timeout=12.0,
                interval=0.15,
                max_interval=0.4,
            )
            time.sleep(0.4)  # Brief DOM settle for attached filename chips

            data = cdp.eval_js(
                r"""
                (() => {
                  const nameEl = document.querySelector('input[aria-label="Skill name"]');
                  const descEl = document.querySelector('[aria-label="Skill description"]');
                  const bodyEl = document.querySelector('[aria-label="Skill instructions"]');
                  const attached = Array.from(document.querySelectorAll('skill-editor-container button[aria-label^="Remove "]'))
                    .map(b => (b.getAttribute('aria-label') || '').replace(/^Remove\s+/i, '').trim())
                    .filter(Boolean);
                  return {
                    name: nameEl ? String(nameEl.value || '').trim() : '',
                    description: descEl ? String(descEl.innerText || '').trim() : '',
                    instructions: bodyEl ? String(bodyEl.innerText || '').trim() : '',
                    attached_files: attached,
                  };
                })()
                """,
                timeout=12.0,
            )

            # Navigate back WITHOUT saving
            back_pt = cdp.eval_js(
                r"""
                (() => {
                  const b = document.querySelector('button[aria-label="Back to Skills"]');
                  if (!b) return null;
                  const r = b.getBoundingClientRect();
                  return { x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2) };
                })()
                """,
                timeout=8.0,
            )
            if isinstance(back_pt, dict):
                cdp.mouse_click(back_pt["x"], back_pt["y"])
                _wait_for_skills_list(cdp, timeout=10.0)
        finally:
            cdp.close()
            if created:
                _close_tab_quietly(port, tab_id)

    if not isinstance(data, dict) or not data.get("name"):
        return {"ok": False, "error": f"Failed to read editor fields for '{skill_name}'."}
    skill_md = render_skill_md(data["name"], data["description"], data["instructions"])
    return {
        "ok": True,
        "account_id": aid,
        "name": data["name"],
        "description": data["description"],
        "instructions": data["instructions"],
        "attached_files": data.get("attached_files", []),
        "skill_md": skill_md,
    }


def export_account_skill_zip(
    account: dict[str, Any],
    skill_name: str,
    dest_dir: Path | str,
    *,
    chrome_path: str = "",
    expected_sha256: str = "",
    retry_sec: float = 18.0,
) -> dict[str, Any]:
    """Download a skill as an official `.zip` archive via CDP, with optional propagation retry."""
    aid = str(account.get("id", "default"))
    port = int(account.get("cdp_port", 9222) or 9222)
    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    with _get_account_lock(aid):
        cdp, tab_id, created = _open_skills_tab(account, chrome_path=chrome_path, visible=False)
        try:
            deadline = time.time() + max(5.0, float(retry_sec))
            last_zip: Path | None = None
            last_pkg: SkillPackage | None = None
            attempt = 0

            while True:
                attempt += 1
                with tempfile.TemporaryDirectory(prefix="wc_skill_dl_") as tmp_s:
                    tmp_dir = Path(tmp_s)
                    cdp.send("Page.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(tmp_dir)})
                    if not _open_card_more_menu(cdp, skill_name):
                        return {"ok": False, "error": f"Skill '{skill_name}' not found in Installed list."}
                    if not _click_overlay_menuitem(cdp, "download"):
                        cdp.press_key("Escape")
                        return {"ok": False, "error": f"Download action unavailable for '{skill_name}'."}

                    # Wait for .zip to finish (no .crdownload)
                    def _find_finished_zip() -> Path | None:
                        zips = [p for p in tmp_dir.glob("*.zip") if p.stat().st_size > 0]
                        partials = list(tmp_dir.glob("*.crdownload"))
                        return zips[0] if (zips and not partials) else None

                    found_zip = _poll_until(_find_finished_zip, timeout=15.0, interval=0.15, max_interval=0.4)

                    if not found_zip:
                        if time.time() < deadline:
                            time.sleep(1.5)
                            continue
                        return {"ok": False, "error": f"Timed out waiting for '{skill_name}.zip' download."}

                    out_zip = dest_root / f"{validate_skill_name(skill_name)}.zip"
                    shutil.copy2(found_zip, out_zip)
                    last_zip = out_zip
                    try:
                        last_pkg = load_skill_source(out_zip)
                    except Exception:
                        last_pkg = None

                if not expected_sha256 or (last_pkg and last_pkg.sha256 == expected_sha256):
                    break
                if time.time() >= deadline:
                    break
                # Wait for 5-15s blob propagation window then retry
                time.sleep(3.0)
                _reload_and_wait_skills_list(cdp, timeout=12.0)
        finally:
            cdp.close()
            if created:
                _close_tab_quietly(port, tab_id)

    entries: list[str] = []
    if last_zip and last_zip.is_file():
        with zipfile.ZipFile(last_zip, "r") as zf:
            entries = zf.namelist()
    return {
        "ok": True,
        "account_id": aid,
        "name": skill_name,
        "zip_path": str(last_zip) if last_zip else "",
        "entries": entries,
        "sha256": last_pkg.sha256 if last_pkg else "",
        "attempts": attempt,
        "sha_matched": (not expected_sha256) or bool(last_pkg and last_pkg.sha256 == expected_sha256),
    }


def install_skill_to_account(
    account: dict[str, Any],
    pkg: SkillPackage,
    *,
    on_conflict: str = "skip",
    rename_to: str = "",
    cross_ref_map: dict[str, str] | None = None,
    chrome_path: str = "",
    cache_path: Path | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Install or replace a SkillPackage on a Gemini Web account using verified CDP state machines."""
    def _emit(msg: str) -> None:
        if progress_cb:
            try:
                progress_cb(msg)
            except Exception:
                pass

    policy = (on_conflict or "skip").strip().lower()
    if policy not in ("skip", "replace", "rename"):
        raise ValueError(f"Invalid on_conflict policy: '{on_conflict}'")

    aid = str(account.get("id", "default"))
    port = int(account.get("cdp_port", 9222) or 9222)

    with _get_account_lock(aid):
        cdp, tab_id, created = _open_skills_tab(account, chrome_path=chrome_path, visible=False)
        try:
            scraped = _scrape_skills_list(cdp)
            installed_map = {str(it["name"]).lower(): it for it in scraped.get("installed", [])}
            eff_pkg = pkg
            existed = eff_pkg.name.lower() in installed_map
            action = "create"

            if existed:
                if policy == "skip":
                    return {
                        "ok": True,
                        "account_id": aid,
                        "name": eff_pkg.name,
                        "action": "skipped_existing",
                        "message": f"Skill '{eff_pkg.name}' already exists; skipped per conflict policy.",
                    }
                if policy == "rename":
                    base_new = rename_to.strip() if rename_to.strip() else f"win-{eff_pkg.name}"
                    cand = validate_skill_name(base_new)
                    n_idx = 2
                    while cand.lower() in installed_map:
                        cand = validate_skill_name(f"{base_new}-{n_idx}")
                        n_idx += 1
                    eff_pkg = rename_skill_package(eff_pkg, cand, cross_ref_map=cross_ref_map)
                    action = "create_renamed"
                else:
                    action = "replace"

            method = "upload"
            with tempfile.TemporaryDirectory(prefix="wc_skill_up_") as tmp_s:
                upload_files = materialize_skill_files(eff_pkg, Path(tmp_s))

                if action == "replace":
                    _emit(f"正在替换现有 Skill「{eff_pkg.name}」...")
                    if not _open_card_more_menu(cdp, eff_pkg.name):
                        return {"ok": False, "error": f"Could not open menu for '{eff_pkg.name}'."}
                    if not _click_overlay_menuitem(cdp, "replace skill"):
                        cdp.press_key("Escape")
                        return {"ok": False, "error": f"'Replace skill' unavailable for '{eff_pkg.name}'."}
                    ok_up, up_msg = _inject_files_into_upload_modal(cdp, upload_files)
                    if not ok_up:
                        if not eff_pkg.extra_files:
                            _emit(f"Upload 替换受阻，尝试手编兜底更新「{eff_pkg.name}」...")
                            _reload_and_wait_skills_list(cdp, timeout=12.0)
                            if _open_card_more_menu(cdp, eff_pkg.name) and _click_overlay_menuitem(cdp, "edit manually"):
                                ok_m, m_msg = _fill_manual_editor(cdp, eff_pkg, is_create=False)
                                if ok_m:
                                    method = "manual_fallback"
                                else:
                                    return {"ok": False, "error": f"Replace failed ({up_msg}); manual fallback failed ({m_msg})."}
                            else:
                                return {"ok": False, "error": f"Replace failed: {up_msg}"}
                        else:
                            return {"ok": False, "error": f"Replace failed: {up_msg}"}
                    else:
                        # Replace returns directly to list (no editor confirmation)
                        _wait_for_skills_list(cdp, timeout=18.0)
                else:
                    _emit(f"正在上传并创建 Skill「{eff_pkg.name}」...")
                    c_pt = cdp.eval_js(
                        r"""
                        (() => {
                          const b = Array.from(document.querySelectorAll('customize-page button')).find(x => (x.innerText||'').trim().toLowerCase()==='create');
                          if (!b) return null;
                          const r = b.getBoundingClientRect();
                          return { x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2) };
                        })()
                        """,
                        timeout=10.0,
                    )
                    if not isinstance(c_pt, dict):
                        return {"ok": False, "error": "Create button not found on /customize/skills."}
                    cdp.mouse_click(c_pt["x"], c_pt["y"])
                    time.sleep(0.6)
                    if not _click_overlay_menuitem(cdp, "upload"):
                        cdp.press_key("Escape")
                        return {"ok": False, "error": "'Upload' menu item not found under Create."}
                    ok_up, up_msg = _inject_files_into_upload_modal(cdp, upload_files)
                    if ok_up:
                        # Create -> Upload opens <skill-editor-container> for final Save skill click
                        def _upload_done_state() -> str | None:
                            if cdp.eval_js("!!document.querySelector('skill-editor-container')", timeout=8.0):
                                return "editor"
                            if cdp.eval_js(
                                f"Array.from(document.querySelectorAll('customize-card')).some(c => (c.innerText||'').trim().split('\\n')[0].trim().toLowerCase()==={json.dumps(eff_pkg.name.lower())})",
                                timeout=8.0,
                            ):
                                return "card"
                            return None

                        in_editor = _poll_until(_upload_done_state, timeout=18.0, interval=0.2, max_interval=0.5) == "editor"
                        if in_editor:
                            ok_sv, sv_msg = _click_editor_save(cdp, timeout=15.0)
                            if not ok_sv:
                                return {"ok": False, "error": f"Uploaded files but final Save failed: {sv_msg}"}
                            _wait_for_skills_list(cdp, timeout=18.0)
                    else:
                        if not eff_pkg.extra_files:
                            _emit(f"Upload 受阻，尝试手动创建兜底「{eff_pkg.name}」...")
                            _reload_and_wait_skills_list(cdp, timeout=12.0)
                            # Re-query Create button coordinates after reload (do not reuse stale c_pt)
                            c_pt_reload = cdp.eval_js(
                                r"""
                                (() => {
                                  const b = Array.from(document.querySelectorAll('customize-page button')).find(x => (x.innerText||'').trim().toLowerCase()==='create');
                                  if (!b) return null;
                                  const r = b.getBoundingClientRect();
                                  return { x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2) };
                                })()
                                """,
                                timeout=10.0,
                            )
                            if not isinstance(c_pt_reload, dict):
                                return {"ok": False, "error": f"Upload failed ({up_msg}); Create button missing after reload."}
                            cdp.mouse_click(c_pt_reload["x"], c_pt_reload["y"])
                            time.sleep(0.6)
                            if _click_overlay_menuitem(cdp, "create manually"):
                                ok_m, m_msg = _fill_manual_editor(cdp, eff_pkg, is_create=True)
                                if ok_m:
                                    method = "manual_fallback"
                                else:
                                    return {"ok": False, "error": f"Upload failed ({up_msg}); manual fallback failed ({m_msg})."}
                            else:
                                return {"ok": False, "error": f"Upload failed: {up_msg}"}
                        else:
                            return {"ok": False, "error": f"Upload failed: {up_msg}"}

            # Verify presence in Installed list & refresh cache
            time.sleep(1.0)
            _reload_and_wait_skills_list(cdp, timeout=15.0)
            after = _scrape_skills_list(cdp)
            save_account_skills_cache(
                aid,
                {
                    "fetched_at": time.time(),
                    "url": after.get("url", ""),
                    "installed": after.get("installed", []),
                    "gallery": after.get("gallery", []),
                },
                cache_path=cache_path,
            )
            matched = next(
                (it for it in after.get("installed", []) if str(it.get("name", "")).lower() == eff_pkg.name.lower()),
                None,
            )
            if not matched:
                return {"ok": False, "error": f"Skill '{eff_pkg.name}' did not appear in Installed list after {action}."}
            return {
                "ok": True,
                "account_id": aid,
                "name": eff_pkg.name,
                "card_id": matched.get("card_id", ""),
                "action": action,
                "method": method,
                "extra_files": sorted(eff_pkg.extra_files.keys()),
                "sha256": eff_pkg.sha256,
            }
        finally:
            cdp.close()
            if created:
                _close_tab_quietly(port, tab_id)


def install_gallery_skill(
    account: dict[str, Any],
    gallery_name: str,
    *,
    chrome_path: str = "",
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Click `Add <name>` on a built-in Gemini gallery skill card."""
    aid = str(account.get("id", "default"))
    port = int(account.get("cdp_port", 9222) or 9222)
    with _get_account_lock(aid):
        cdp, tab_id, created = _open_skills_tab(account, chrome_path=chrome_path, visible=False)
        try:
            pt = cdp.eval_js(
                f"""
                (() => {{
                  const want = {json.dumps(gallery_name.strip().lower())};
                  const btns = Array.from(document.querySelectorAll('customize-card button[aria-label^="Add "]'));
                  const b = btns.find(x => (x.getAttribute('aria-label')||'').toLowerCase() === 'add ' + want);
                  if (!b) return null;
                  b.scrollIntoView({{block: 'center'}});
                  const r = b.getBoundingClientRect();
                  return {{ x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2) }};
                }})()
                """,
                timeout=10.0,
            )
            if not isinstance(pt, dict):
                return {"ok": False, "error": f"Gallery skill '{gallery_name}' not found or already installed."}
            time.sleep(0.25)
            cdp.mouse_click(pt["x"], pt["y"])
            time.sleep(2.0)
            after = _scrape_skills_list(cdp)
            save_account_skills_cache(
                aid,
                {"fetched_at": time.time(), "url": after.get("url", ""), "installed": after.get("installed", []), "gallery": after.get("gallery", [])},
                cache_path=cache_path,
            )
            return {"ok": True, "account_id": aid, "name": gallery_name, "action": "added_gallery"}
        finally:
            cdp.close()
            if created:
                _close_tab_quietly(port, tab_id)


def remove_account_skill(
    account: dict[str, Any],
    skill_name: str,
    *,
    mode: str = "delete",
    chrome_path: str = "",
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Uninstall or permanently delete a Skill from a Gemini account."""
    act = (mode or "delete").strip().lower()
    if act not in ("delete", "uninstall"):
        raise ValueError("mode must be 'delete' or 'uninstall'")
    aid = str(account.get("id", "default"))
    port = int(account.get("cdp_port", 9222) or 9222)

    with _get_account_lock(aid):
        cdp, tab_id, created = _open_skills_tab(account, chrome_path=chrome_path, visible=False)
        try:
            if not _open_card_more_menu(cdp, skill_name):
                return {"ok": False, "error": f"Skill '{skill_name}' not found in Installed list."}
            if not _click_overlay_menuitem(cdp, act):
                cdp.press_key("Escape")
                return {"ok": False, "error": f"Menu item '{act}' not available for '{skill_name}'."}
            time.sleep(0.8)

            # Confirm modal dialog if present (Delete / Uninstall confirmation)
            conf_pt = cdp.eval_js(
                f"""
                (() => {{
                  const dlg = document.querySelector('mat-dialog-container, [role="dialog"]');
                  if (!dlg) return null;
                  const btns = Array.from(dlg.querySelectorAll('button')).map(b => {{
                    const r = b.getBoundingClientRect();
                    return {{ text: (b.innerText||'').trim().toLowerCase(), x: Math.round(r.left+r.width/2), y: Math.round(r.top+r.height/2), vis: r.width>0 && r.height>0 }};
                  }}).filter(b => b.vis);
                  return btns.find(b => b.text === {json.dumps(act)} || b.text === 'confirm' || b.text === 'remove') || null;
                }})()
                """,
                timeout=8.0,
            )
            if isinstance(conf_pt, dict):
                cdp.mouse_click(conf_pt["x"], conf_pt["y"])
                _poll_until(
                    lambda: cdp.eval_js(
                        f"!Array.from(document.querySelectorAll('customize-card')).some(c => (c.innerText||'').trim().split('\\n')[0].trim().toLowerCase()==={json.dumps(skill_name.lower())})",
                        timeout=5.0,
                    ),
                    timeout=5.0,
                    interval=0.2,
                    max_interval=0.5,
                    ignore_exceptions=True,
                )

            _reload_and_wait_skills_list(cdp, timeout=15.0)
            after = _scrape_skills_list(cdp)
            save_account_skills_cache(
                aid,
                {"fetched_at": time.time(), "url": after.get("url", ""), "installed": after.get("installed", []), "gallery": after.get("gallery", [])},
                cache_path=cache_path,
            )
            still_there = any(str(it.get("name", "")).lower() == skill_name.lower() for it in after.get("installed", []))
            if still_there:
                return {"ok": False, "error": f"Skill '{skill_name}' still present after {act}."}
            return {"ok": True, "account_id": aid, "name": skill_name, "action": act}
        finally:
            cdp.close()
            if created:
                _close_tab_quietly(port, tab_id)


def clone_skills_between_accounts(
    src_account: dict[str, Any],
    dst_account: dict[str, Any],
    skill_names: list[str],
    *,
    on_conflict: str = "skip",
    chrome_path: str = "",
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Export skills from `src_account` as official ZIPs and install them onto `dst_account`."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="wc_skill_clone_") as tmp_s:
        tmp_dir = Path(tmp_s)
        for sname in skill_names:
            ex = export_account_skill_zip(src_account, sname, tmp_dir, chrome_path=chrome_path)
            if not ex.get("ok") or not ex.get("zip_path"):
                results.append({"name": sname, "ok": False, "stage": "export", "error": ex.get("error", "export failed")})
                continue
            try:
                pkg = load_skill_source(Path(ex["zip_path"]))
                ins = install_skill_to_account(
                    dst_account,
                    pkg,
                    on_conflict=on_conflict,
                    chrome_path=chrome_path,
                    cache_path=cache_path,
                )
                results.append({"name": sname, **ins})
            except Exception as exc:
                results.append({"name": sname, "ok": False, "stage": "install", "error": str(exc)})
    ok_all = all(r.get("ok") for r in results) if results else True
    return {
        "ok": ok_all,
        "from_account": src_account.get("id", ""),
        "to_account": dst_account.get("id", ""),
        "results": results,
    }
