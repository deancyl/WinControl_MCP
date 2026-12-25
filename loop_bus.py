"""WinControl_MCP v0.5.0 [Beta] — Persistent Host-Driven Dual-Brain Loop State Machine.

Persists closed-loop collaboration sessions between a local host agent (Antigravity / Codex /
Claude Code / TRAE / WorkBuddy) and Gemini Web (same locked `conversation_url`, strict
`web_readonly` single-writer mode) under `<app_dir>/.runtime/loops.json`.

Design guarantees:
- Pure Python stdlib + `fs_atomic` + `redaction` (zero GUI/network dependencies).
- Atomic persistence at every transition so `/compact`, new chat windows, timeouts (`harvest` +
  `sync`), and human interventions (`halted_needs_human` -> `resume`) never lose progress.
- Hard-coded budgets (`max_rounds` + `max_evidence_rounds`), objective Exit Gate (`verify_exit_code == 0`
  when `verify_cmd` is set), and dual-factor stagnation / `k-2` oscillation circuit breakers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import fs_atomic
from redaction import SecretRedactor

LOOP_ACTIVE_STATES: frozenset[str] = frozenset({
    "active",
    "waiting_web",
    "waiting_local",
})

LOOP_TERMINAL_STATES: frozenset[str] = frozenset({
    "converged",
    "halted_stagnant",
    "halted_max_rounds",
    "halted_session_lost",
    "halted_needs_human",
    "stopped",
})

LOOP_STATUS_ZH: dict[str, str] = {
    "active": "已就绪",
    "waiting_web": "等待 Web",
    "waiting_local": "等待本地",
    "converged": "已提前收敛",
    "halted_stagnant": "同错熔断",
    "halted_max_rounds": "达轮数上限",
    "halted_session_lost": "会话丢失停机",
    "halted_needs_human": "待人工处理",
    "stopped": "已中止",
}

VALID_ROLE_MODES: frozenset[str] = frozenset({
    "web_readonly",
    "web_lead",
})

_VALID_WEB_VERDICTS: frozenset[str] = frozenset({
    "continue",
    "converged",
    "need_evidence",
    "blocked",
})

_LOOP_ENVELOPE_RE = re.compile(
    r"```(?:wincontrol-loop|loop-json)\s*\r?\n(.*?)\r?\n```",
    re.DOTALL | re.IGNORECASE,
)
_CONV_ID_RE = re.compile(r"/app/([A-Za-z0-9_-]{6,})")
_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b|\b\d{2}:\d{2}:\d{2}\b")
_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{4,}")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_PID_RE = re.compile(r"\b(?:pid|port|task)[=:\s]+\d+\b", re.IGNORECASE)
_LINE_COL_RE = re.compile(r"(:\d+)(?::\d+)?\b")
_WS_RE = re.compile(r"\s+")
_MAX_TERMINAL_LOOPS = 50
_MAX_COMPACT_BYTES = 3900
MAX_ROUNDS_LIMIT = 20
MAX_EVIDENCE_ROUNDS_LIMIT = 10


def _extract_conv_id(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    m = _CONV_ID_RE.search(raw)
    if m:
        return m.group(1)
    return raw.split("?", 1)[0].rstrip("/").lower()


def normalize_error_signature(error_tail: str) -> str:
    """Compute a stable short hash for an error tail after stripping volatile noise."""
    raw = str(error_tail or "").strip()
    if not raw:
        return ""
    norm = raw.lower()
    norm = _TS_RE.sub("<ts>", norm)
    norm = _UUID_RE.sub("<uuid>", norm)
    norm = _HEX_ADDR_RE.sub("<hex>", norm)
    norm = _PID_RE.sub("<id>", norm)
    norm = _LINE_COL_RE.sub(":<n>", norm)
    norm = _WS_RE.sub(" ", norm).strip()
    if not norm:
        return ""
    return hashlib.sha1(norm.encode("utf-8", errors="replace")).hexdigest()[:12]


def compute_diff_signature(files_changed: list[str] | tuple[str, ...] | None, extra: str = "") -> str:
    """Compute a short signature describing which files/surface changed in a round."""
    norm_files = sorted({
        str(p).replace("\\", "/").strip().lower()
        for p in (files_changed or ())
        if str(p).strip()
    })
    payload = "|".join(norm_files) + (f"::{str(extra or '').strip()[:240].lower()}" if extra else "")
    if not payload:
        return ""
    return hashlib.sha1(payload.encode("utf-8", errors="replace")).hexdigest()[:12]


def parse_web_loop_envelope(text: str) -> dict[str, Any]:
    """Extract the trailing ```wincontrol-loop JSON block from a Gemini Web reply.

    On missing or malformed JSON, fails safe to `web_verdict='continue'` with
    `parse_fallback=True` so a formatting glitch never falsely triggers early exit.
    """
    raw = str(text or "").strip()
    matches = list(_LOOP_ENVELOPE_RE.finditer(raw))
    if not matches:
        return {
            "web_verdict": "continue",
            "has_p0": False,
            "summary": _clip_text(raw, 420),
            "next_actions": [],
            "need_files": [],
            "parse_fallback": True,
        }
    body = matches[-1].group(1).strip()
    try:
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("envelope is not a JSON object")
    except Exception:
        return {
            "web_verdict": "continue",
            "has_p0": False,
            "summary": _clip_text(raw, 420),
            "next_actions": [],
            "need_files": [],
            "parse_fallback": True,
        }

    verdict = str(data.get("verdict") or "continue").strip().lower()
    if verdict not in _VALID_WEB_VERDICTS:
        verdict = "continue"
    raw_actions = data.get("next_actions") if isinstance(data.get("next_actions"), list) else []
    raw_needs = data.get("need_files") if isinstance(data.get("need_files"), list) else []
    summary = str(data.get("summary") or "").strip() or _clip_text(raw, 420)
    return {
        "web_verdict": verdict,
        "has_p0": bool(data.get("has_p0", False)),
        "summary": _clip_text(summary, 500),
        "next_actions": [_clip_text(str(x), 200) for x in raw_actions[:8] if str(x).strip()],
        "need_files": [_clip_text(str(x), 200) for x in raw_needs[:10] if str(x).strip()],
        "parse_fallback": False,
    }


def _clip_text(val: str, limit: int) -> str:
    s = str(val or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 3)].rstrip() + "..."


def _round_label(loop: dict[str, Any]) -> str:
    return f"{int(loop.get('round_index', 0) or 0)}/{int(loop.get('max_rounds', 3) or 3)}"


def build_compact_loop_view(loop: dict[str, Any]) -> dict[str, Any]:
    """Return a <=4KB JSON-safe summary suitable for CLI stdout and agent context."""
    st = str(loop.get("status", "active") or "active")
    r_idx = int(loop.get("round_index", 0) or 0)
    r_max = int(loop.get("max_rounds", 3) or 3)
    e_idx = int(loop.get("evidence_index", 0) or 0)
    e_max = int(loop.get("max_evidence_rounds", 2) or 2)
    rounds = list(loop.get("rounds") or [])
    recent_rounds: list[dict[str, Any]] = []
    for r in rounds[-6:]:
        if not isinstance(r, dict):
            continue
        recent_rounds.append({
            "seq": int(r.get("seq", 0) or 0),
            "kind": str(r.get("kind", "round") or "round"),
            "task_id": str(r.get("task_id", "") or ""),
            "web_verdict": str(r.get("web_verdict", "") or ""),
            "has_p0": bool(r.get("has_p0", False)),
            "web_summary": _clip_text(str(r.get("web_summary", "") or ""), 220),
            "local_summary": _clip_text(str(r.get("local_summary", "") or ""), 220),
            "verify_exit_code": r.get("verify_exit_code"),
            "failed_checks": r.get("failed_checks"),
            "files_changed": list(r.get("files_changed") or [])[:10],
        })

    if st == "converged":
        next_action = "done"
    elif st == "waiting_local":
        last_v = str(loop.get("last_web_verdict", "") or "")
        if last_v == "need_evidence":
            next_action = "gather_evidence"
        elif last_v == "blocked":
            next_action = "resolve_blocked"
        elif last_v == "converged" and bool(loop.get("last_has_p0", False)):
            next_action = "confirm_p0_and_close"
        else:
            next_action = "implement_and_record"
    elif st == "waiting_web":
        next_action = "harvest_or_wait"
    elif st == "active":
        next_action = "step"
    elif st == "halted_needs_human":
        next_action = "resolve_human_then_resume"
    else:
        next_action = "report_to_user"

    out: dict[str, Any] = {
        "ok": True,
        "beta": True,
        "loop_id": str(loop.get("loop_id", "")),
        "status": st,
        "status_zh": LOOP_STATUS_ZH.get(st, st),
        "role_mode": str(loop.get("role_mode", "web_readonly") or "web_readonly"),
        "host_agent": str(loop.get("host_agent", "cli") or "cli"),
        "cwd": str(loop.get("cwd", "") or ""),
        "goal": _clip_text(str(loop.get("goal", "") or ""), 300),
        "verify_cmd": _clip_text(str(loop.get("verify_cmd", "") or ""), 160),
        "round_label": f"{r_idx}/{r_max}",
        "round_index": r_idx,
        "max_rounds": r_max,
        "web_round_count": len(rounds),
        "evidence_index": e_idx,
        "max_evidence_rounds": e_max,
        "remaining_rounds": max(0, r_max - r_idx),
        "remaining_evidence_rounds": max(0, e_max - e_idx),
        "account_id": str(loop.get("account_id", "") or ""),
        "conversation_url": str(loop.get("conversation_url", "") or ""),
        "last_task_id": str(loop.get("last_task_id", "") or ""),
        "last_web_verdict": str(loop.get("last_web_verdict", "") or ""),
        "last_has_p0": bool(loop.get("last_has_p0", False)),
        "last_next_actions": [_clip_text(str(x), 140) for x in (loop.get("last_next_actions") or [])[:6]],
        "last_need_files": [_clip_text(str(x), 140) for x in (loop.get("last_need_files") or [])[:6]],
        "final_evidence_turn": bool(loop.get("pending_final_evidence_turn", False)),
        "worktree_path": str(loop.get("worktree_path", "") or ""),
        "isolation_branch": str(loop.get("isolation_branch", "") or ""),
        "patch_path": str(loop.get("patch_path", "") or ""),
        "last_diff_stat": _clip_text(str(loop.get("last_diff_stat", "") or ""), 300),
        "scope_violation": _clip_text(str(loop.get("scope_violation", "") or ""), 240),
        "allow_write": list(loop.get("allow_write") or [])[:10],
        "forbid_write": list(loop.get("forbid_write") or [])[:10],
        "verification_mode": str(loop.get("verification_mode", "") or ""),
        "stop_reason": _clip_text(str(loop.get("stop_reason", "") or ""), 240),
        "next_action": next_action,
        "baseline_git": loop.get("baseline_git") if isinstance(loop.get("baseline_git"), dict) else {},
        "rounds": recent_rounds,
    }
    raw_bytes = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    while raw_bytes > _MAX_COMPACT_BYTES and len(out["rounds"]) > 1:
        out["rounds"].pop(0)
        raw_bytes = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    if raw_bytes > _MAX_COMPACT_BYTES and out["last_next_actions"]:
        out["last_next_actions"] = out["last_next_actions"][:2]
    return out


class LoopBus:
    """Thread-safe persistent state machine for Beta dual-brain closed-loop tasks."""

    def __init__(self, runtime_dir: Path, redactor: SecretRedactor | None = None) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.loops_file = self.runtime_dir / "loops.json"
        self.redactor = redactor or SecretRedactor(enabled=True)
        self._lock = threading.RLock()
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self._loops: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not self.loops_file.exists():
                self._loops = {}
                return
            try:
                data = json.loads(self.loops_file.read_text(encoding="utf-8"))
                self._loops = data if isinstance(data, dict) else {}
            except Exception as exc:
                sys.stderr.write(f"[loop_bus] WARN: failed loading loops.json: {exc}\n")
                self._loops = {}

    def _save_locked(self) -> None:
        if len(self._loops) > _MAX_TERMINAL_LOOPS:
            items = sorted(self._loops.items(), key=lambda kv: float(kv[1].get("created_at", 0) or 0))
            kept: dict[str, dict[str, Any]] = {}
            drop_budget = len(self._loops) - _MAX_TERMINAL_LOOPS
            for lid, lp in items:
                if drop_budget > 0 and lp.get("status") in LOOP_TERMINAL_STATES:
                    drop_budget -= 1
                    continue
                kept[lid] = lp
            self._loops = kept
        fs_atomic.atomic_write_json(self.loops_file, self._loops, indent=2, retries=3, dot_prefix=False)

    def create_loop(
        self,
        *,
        goal: str,
        cwd: str,
        host_agent: str = "cli",
        verify_cmd: str = "",
        require_verify_exit_0: bool = True,
        auto_accept_on_pass: bool = False,
        max_rounds: int = 3,
        max_evidence_rounds: int = 2,
        role_mode: str = "web_readonly",
        allow_write: list[str] | None = None,
        forbid_write: list[str] | None = None,
        account_id: str = "auto",
        model_candidates: list[str] | None = None,
        baseline_git: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        lid = f"lp_{time.strftime('%Y%m%d_%H%M%S', time.localtime(now))}_{uuid.uuid4().hex[:6]}"
        r_max = max(1, min(int(max_rounds or 3), MAX_ROUNDS_LIMIT))
        e_max = max(0, min(int(max_evidence_rounds if max_evidence_rounds is not None else 2), MAX_EVIDENCE_ROUNDS_LIMIT))
        req_role = str(role_mode or "web_readonly").strip().lower()
        eff_role = req_role if req_role in VALID_ROLE_MODES else "web_readonly"
        loop: dict[str, Any] = {
            "loop_id": lid,
            "status": "active",
            "beta": True,
            "host_agent": str(host_agent or "cli").strip().lower(),
            "cwd": str(cwd),
            "goal": _clip_text(str(goal or "").strip(), 4000),
            "role_mode": eff_role,
            "allow_write": [str(x).strip() for x in (allow_write or []) if str(x).strip()][:20],
            "forbid_write": [str(x).strip() for x in (forbid_write or []) if str(x).strip()][:20],
            "worktree_path": "",
            "isolation_branch": "",
            "patch_path": "",
            "last_diff_stat": "",
            "scope_violation": "",
            "verify_cmd": str(verify_cmd or "").strip()[:1000],
            "require_verify_exit_0": bool(require_verify_exit_0),
            "auto_accept_on_pass": bool(auto_accept_on_pass),
            "max_rounds": r_max,
            "max_evidence_rounds": e_max,
            "round_index": 0,
            "evidence_index": 0,
            "account_id": "" if (account_id or "auto").strip().lower() == "auto" else str(account_id).strip(),
            "requested_account": str(account_id or "auto").strip(),
            "model_candidates": list(model_candidates or []),
            "conversation_url": "",
            "last_task_id": "",
            "last_web_verdict": "",
            "last_has_p0": False,
            "last_next_actions": [],
            "last_need_files": [],
            "pending_web_seq": 0,
            "pending_final_evidence_turn": False,
            "baseline_git": baseline_git if isinstance(baseline_git, dict) else {},
            "rounds": [],
            "verification_mode": "",
            "stop_reason": "",
            "created_at": now,
            "updated_at": now,
            "finished_at": 0.0,
        }
        red_loop, _ = self.redactor.redact_json(loop)
        with self._lock:
            self._loops[lid] = red_loop
            self._save_locked()
            return dict(red_loop)

    def get_loop(self, loop_id: str) -> dict[str, Any] | None:
        key = str(loop_id or "").strip()
        if not key:
            return None
        with self._lock:
            lp = self._loops.get(key)
            return json.loads(json.dumps(lp)) if lp else None

    def list_loops(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted(self._loops.values(), key=lambda x: float(x.get("updated_at", 0) or 0), reverse=True)[:limit]
            return [json.loads(json.dumps(x)) for x in items]

    def find_latest_loop(self, *, cwd: str = "", prefer_active: bool = True) -> dict[str, Any] | None:
        norm_cwd = ""
        if cwd:
            try:
                norm_cwd = str(Path(cwd).resolve()).lower()
            except Exception:
                norm_cwd = str(cwd).strip().lower()
        with self._lock:
            items = sorted(self._loops.values(), key=lambda x: float(x.get("updated_at", 0) or 0), reverse=True)
            if norm_cwd:
                matched = []
                for lp in items:
                    lp_cwd = str(lp.get("cwd", "") or "")
                    try:
                        lp_cwd_norm = str(Path(lp_cwd).resolve()).lower()
                    except Exception:
                        lp_cwd_norm = lp_cwd.strip().lower()
                    if lp_cwd_norm == norm_cwd:
                        matched.append(lp)
                if matched:
                    items = matched
            if prefer_active:
                for lp in items:
                    if lp.get("status") in LOOP_ACTIVE_STATES or lp.get("status") == "halted_needs_human":
                        return json.loads(json.dumps(lp))
            return json.loads(json.dumps(items[0])) if items else None

    def mark_waiting_web(self, loop_id: str, *, task_id: str = "") -> dict[str, Any] | None:
        with self._lock:
            lp = self._loops.get(loop_id)
            if not lp:
                return None
            if lp.get("status") in LOOP_TERMINAL_STATES:
                return json.loads(json.dumps(lp))
            now = time.time()
            lp["status"] = "waiting_web"
            if task_id:
                lp["last_task_id"] = str(task_id).strip()
            lp["pending_web_seq"] = len(lp.get("rounds") or []) + 1
            lp["updated_at"] = now
            self._save_locked()
            return json.loads(json.dumps(lp))

    def set_workspace_artifacts(
        self,
        loop_id: str,
        *,
        worktree_path: str = "",
        isolation_branch: str = "",
        patch_path: str = "",
        last_diff_stat: str = "",
    ) -> dict[str, Any] | None:
        with self._lock:
            lp = self._loops.get(loop_id)
            if not lp:
                return None
            if worktree_path:
                lp["worktree_path"] = str(worktree_path).strip()
            if isolation_branch:
                lp["isolation_branch"] = str(isolation_branch).strip()
            if patch_path:
                lp["patch_path"] = str(patch_path).strip()
            if last_diff_stat:
                lp["last_diff_stat"] = self.redactor.redact_text(_clip_text(last_diff_stat, 800))[0]
            lp["updated_at"] = time.time()
            self._save_locked()
            return json.loads(json.dumps(lp))

    def mark_halted_needs_human(self, loop_id: str, *, task_id: str = "", reason: str = "") -> dict[str, Any] | None:
        with self._lock:
            lp = self._loops.get(loop_id)
            if not lp:
                return None
            now = time.time()
            lp["status"] = "halted_needs_human"
            if task_id:
                lp["last_task_id"] = str(task_id).strip()
            lp["stop_reason"] = _clip_text(reason or "需人工完成浏览器验证或等待限流冷却后继续。", 300)
            lp["updated_at"] = now
            self._save_locked()
            return json.loads(json.dumps(lp))

    def resume_loop(self, loop_id: str) -> tuple[bool, str, dict[str, Any] | None]:
        """Resume a loop paused in `halted_needs_human` without resetting round counts or session URL."""
        with self._lock:
            lp = self._loops.get(loop_id)
            if not lp:
                return False, "未找到该闭环记录", None
            st = str(lp.get("status", "") or "")
            if st != "halted_needs_human":
                return False, f"当前状态 ({LOOP_STATUS_ZH.get(st, st)}) 不支持 resume，仅限 halted_needs_human。", json.loads(json.dumps(lp))
            lp["status"] = "active"
            lp["stop_reason"] = ""
            lp["updated_at"] = time.time()
            self._save_locked()
            return True, "", json.loads(json.dumps(lp))

    def attach_web_step(
        self,
        loop_id: str,
        *,
        task_id: str,
        conversation_url: str = "",
        account_id: str = "",
        web_verdict: str = "continue",
        web_summary: str = "",
        has_p0: bool = False,
        next_actions: list[str] | None = None,
        need_files: list[str] | None = None,
        parse_fallback: bool = False,
    ) -> dict[str, Any] | None:
        """Record a completed Web turn, enforce locked conversation_url identity, and move to `waiting_local`."""
        with self._lock:
            lp = self._loops.get(loop_id)
            if not lp:
                return None
            if lp.get("status") == "stopped":
                return json.loads(json.dumps(lp))
            now = time.time()
            locked_url = str(lp.get("conversation_url", "") or "").strip()
            new_url = str(conversation_url or "").strip()
            if locked_url and new_url:
                if _extract_conv_id(locked_url) != _extract_conv_id(new_url):
                    lp["status"] = "halted_session_lost"
                    lp["last_task_id"] = str(task_id or lp.get("last_task_id", "")).strip()
                    lp["stop_reason"] = "检测到 Gemini 会话 ID 与首轮锁定值不一致，已中止以防静默新开对话消耗新额度。"
                    lp["verification_mode"] = "unverified_halted"
                    lp["updated_at"] = now
                    lp["finished_at"] = now
                    self._save_locked()
                    return json.loads(json.dumps(lp))
            elif new_url and not locked_url:
                lp["conversation_url"] = new_url

            if account_id and not lp.get("account_id"):
                lp["account_id"] = str(account_id).strip()
            lp["last_task_id"] = str(task_id or lp.get("last_task_id", "")).strip()

            norm_v = str(web_verdict or "continue").strip().lower()
            if norm_v not in _VALID_WEB_VERDICTS:
                norm_v = "continue"
            red_sum = self.redactor.redact_text(_clip_text(web_summary, 600))[0]
            red_acts = [self.redactor.redact_text(_clip_text(str(x), 200))[0] for x in (next_actions or [])[:8]]
            red_needs = [self.redactor.redact_text(_clip_text(str(x), 200))[0] for x in (need_files or [])[:10]]

            rounds: list[dict[str, Any]] = list(lp.get("rounds") or [])
            # Avoid duplicate round entry if sync is called twice for the same task_id
            existing = next((r for r in rounds if r.get("task_id") == lp["last_task_id"] and lp["last_task_id"]), None)
            if existing is None:
                rounds.append({
                    "seq": len(rounds) + 1,
                    "kind": "pending",
                    "task_id": lp["last_task_id"],
                    "web_verdict": norm_v,
                    "has_p0": bool(has_p0),
                    "parse_fallback": bool(parse_fallback),
                    "web_summary": red_sum,
                    "local_summary": "",
                    "files_changed": [],
                    "verify_exit_code": None,
                    "failed_checks": None,
                    "error_sig": "",
                    "diff_sig": "",
                    "ts": now,
                })
            else:
                existing["web_verdict"] = norm_v
                existing["has_p0"] = bool(has_p0)
                existing["parse_fallback"] = bool(parse_fallback)
                existing["web_summary"] = red_sum

            was_final_ev = bool(lp.get("pending_final_evidence_turn", False))
            lp["pending_final_evidence_turn"] = False
            lp["rounds"] = rounds
            lp["last_web_verdict"] = norm_v
            lp["last_has_p0"] = bool(has_p0)
            lp["last_next_actions"] = red_acts
            lp["last_need_files"] = red_needs
            lp["pending_web_seq"] = 0
            lp["updated_at"] = now
            has_verify = bool(str(lp.get("verify_cmd", "") or "").strip())
            role_mode = str(lp.get("role_mode", "web_readonly") or "web_readonly").strip().lower()
            can_auto_converge_readonly = (
                norm_v == "converged"
                and not bool(has_p0)
                and not bool(parse_fallback)
                and not has_verify
                and role_mode == "web_readonly"
            )
            if can_auto_converge_readonly:
                target_round = existing if existing is not None else rounds[-1]
                if target_round.get("kind") == "pending":
                    target_round["kind"] = "round"
                    target_round["local_summary"] = target_round.get("local_summary") or "只读排查/审查已达成共识，自动收口。"
                    lp["round_index"] = int(lp.get("round_index", 0) or 0) + 1
                r_idx = int(lp.get("round_index", 0) or 0)
                r_max = int(lp.get("max_rounds", 3) or 3)
                lp["status"] = "converged"
                lp["verification_mode"] = "consensus_only"
                lp["stop_reason"] = f"第 {r_idx}/{r_max} 轮只读协作确认收敛（consensus_only，未配置 verify_cmd），已自动收口。"
                lp["finished_at"] = now
            elif was_final_ev and norm_v == "need_evidence":
                e_idx = int(lp.get("evidence_index", 0) or 0)
                e_max = int(lp.get("max_evidence_rounds", 2) or 2)
                lp["status"] = "halted_max_rounds"
                lp["verification_mode"] = "unverified_halted"
                lp["stop_reason"] = f"补证据轮已达上限 ({e_idx}/{e_max}) 且收口轮仍缺证据，已停机交回人工判断。"
                lp["finished_at"] = now
            else:
                lp["status"] = "waiting_local"
            self._save_locked()
            return json.loads(json.dumps(lp))

    def record_local_outcome(
        self,
        loop_id: str,
        *,
        kind: str = "round",
        summary: str = "",
        files_changed: list[str] | None = None,
        verify_exit_code: int | None = None,
        failed_checks: int | None = None,
        error_tail: str = "",
        local_passed: bool = False,
        scope_violation: str = "",
        patch_path: str = "",
        last_diff_stat: str = "",
    ) -> dict[str, Any] | None:
        """Record local implementation/verification outcome and run Exit Gate / Circuit Breakers."""
        norm_kind = "evidence" if str(kind or "").strip().lower() == "evidence" else "round"
        red_sum = self.redactor.redact_text(_clip_text(summary, 600))[0]
        red_err = self.redactor.redact_text(_clip_text(error_tail, 2000))[0]
        red_files = [self.redactor.redact_text(str(x))[0] for x in (files_changed or [])[:40]]
        err_sig = normalize_error_signature(red_err) if (verify_exit_code not in (None, 0) or failed_checks) else ""
        diff_sig = compute_diff_signature(red_files, red_sum if not red_files else "")

        with self._lock:
            lp = self._loops.get(loop_id)
            if not lp:
                return None
            if lp.get("status") in LOOP_TERMINAL_STATES:
                return json.loads(json.dumps(lp))
            now = time.time()
            rounds: list[dict[str, Any]] = list(lp.get("rounds") or [])
            if rounds and rounds[-1].get("kind") == "pending":
                entry = rounds[-1]
            else:
                entry = {
                    "seq": len(rounds) + 1,
                    "kind": norm_kind,
                    "task_id": str(lp.get("last_task_id", "") or ""),
                    "web_verdict": str(lp.get("last_web_verdict", "") or "continue"),
                    "has_p0": bool(lp.get("last_has_p0", False)),
                    "parse_fallback": False,
                    "web_summary": "",
                }
                rounds.append(entry)

            entry["kind"] = norm_kind
            entry["local_summary"] = red_sum
            entry["files_changed"] = red_files
            entry["verify_exit_code"] = int(verify_exit_code) if verify_exit_code is not None else None
            entry["failed_checks"] = int(failed_checks) if failed_checks is not None else None
            entry["error_sig"] = err_sig
            entry["error_tail"] = _clip_text(red_err, 600)
            entry["diff_sig"] = diff_sig
            entry["ts"] = now
            lp["rounds"] = rounds

            r_idx = int(lp.get("round_index", 0) or 0)
            e_idx = int(lp.get("evidence_index", 0) or 0)
            r_max = int(lp.get("max_rounds", 3) or 3)
            e_max = int(lp.get("max_evidence_rounds", 2) or 2)
            if norm_kind == "evidence":
                e_idx += 1
            else:
                r_idx += 1
            lp["round_index"] = r_idx
            lp["evidence_index"] = e_idx
            lp["updated_at"] = now
            if patch_path:
                lp["patch_path"] = str(patch_path).strip()
            if last_diff_stat:
                lp["last_diff_stat"] = self.redactor.redact_text(_clip_text(last_diff_stat, 800))[0]

            sv = self.redactor.redact_text(_clip_text(str(scope_violation or "").strip(), 300))[0]
            if sv:
                lp["scope_violation"] = sv
                lp["status"] = "halted_needs_human"
                lp["verification_mode"] = "unverified_halted"
                lp["stop_reason"] = f"检测到写越界/范围漂移（{sv}），已停机交回人工审查。"
                self._save_locked()
                return json.loads(json.dumps(lp))
            lp["scope_violation"] = ""

            has_verify = bool(str(lp.get("verify_cmd", "") or "").strip())
            req_exit_0 = bool(lp.get("require_verify_exit_0", True))
            auto_acc = bool(lp.get("auto_accept_on_pass", False))
            last_verdict = str(lp.get("last_web_verdict", "") or "").strip().lower()
            has_p0 = bool(lp.get("last_has_p0", False))

            # 1. Objective Exit Gate (only on development rounds, never bypass on pure evidence gathering)
            if norm_kind == "round":
                if has_verify and req_exit_0:
                    exit_ok = verify_exit_code == 0
                    if exit_ok and (auto_acc or (last_verdict == "converged" and not has_p0)):
                        lp["status"] = "converged"
                        lp["verification_mode"] = "verified_exit_0"
                        lp["stop_reason"] = (
                            f"第 {r_idx}/{r_max} 轮已通过验收命令 (exit_code=0)"
                            + (" 且 Web 确认收敛" if last_verdict == "converged" else "（auto_accept_on_pass 提前收敛）")
                        )
                        lp["finished_at"] = now
                        self._save_locked()
                        return json.loads(json.dumps(lp))
                else:
                    if local_passed and last_verdict == "converged" and not has_p0:
                        lp["status"] = "converged"
                        lp["verification_mode"] = "consensus_only"
                        lp["stop_reason"] = f"第 {r_idx}/{r_max} 轮双方达成共识（consensus_only，未配置 verify_cmd）。"
                        lp["finished_at"] = now
                        self._save_locked()
                        return json.loads(json.dumps(lp))

            # 2. Dual-factor stagnation & k-2 oscillation circuit breaker (development rounds only)
            if norm_kind == "round":
                dev_rounds = [r for r in rounds if r.get("kind") == "round"]
                if len(dev_rounds) >= 2 and err_sig:
                    prev = dev_rounds[-2]
                    cur = dev_rounds[-1]
                    prev_fail = prev.get("failed_checks")
                    cur_fail = cur.get("failed_checks")
                    no_improve = (
                        prev_fail is None
                        or cur_fail is None
                        or int(cur_fail) >= int(prev_fail)
                    )
                    if prev.get("error_sig") == err_sig and no_improve:
                        lp["status"] = "halted_stagnant"
                        lp["verification_mode"] = "unverified_halted"
                        lp["stop_reason"] = f"连续 2 轮命中相同错误签名 ({err_sig}) 且失败数未下降，已触发防打转熔断。"
                        lp["finished_at"] = now
                        self._save_locked()
                        return json.loads(json.dumps(lp))
                if len(dev_rounds) >= 3 and err_sig:
                    prev2 = dev_rounds[-3]
                    cur = dev_rounds[-1]
                    if prev2.get("error_sig") == err_sig and prev2.get("diff_sig") and prev2.get("diff_sig") == cur.get("diff_sig"):
                        lp["status"] = "halted_stagnant"
                        lp["verification_mode"] = "unverified_halted"
                        lp["stop_reason"] = f"检测到 k-2 轮来回震荡（错误签名 {err_sig} 与改动指纹重复），已触发熔断。"
                        lp["finished_at"] = now
                        self._save_locked()
                        return json.loads(json.dumps(lp))

            # 3. Hard round & total turn budgets
            if norm_kind == "evidence" and e_idx >= e_max and last_verdict == "need_evidence":
                if e_idx == e_max and not lp.get("pending_final_evidence_turn", False):
                    # Allow one final Web synthesis turn so the last gathered evidence actually reaches Web.
                    lp["pending_final_evidence_turn"] = True
                    lp["status"] = "active"
                    self._save_locked()
                    return json.loads(json.dumps(lp))
                lp["pending_final_evidence_turn"] = False
                lp["status"] = "halted_max_rounds"
                lp["verification_mode"] = "unverified_halted"
                lp["stop_reason"] = f"补证据轮已达上限 ({e_idx}/{e_max})，已停机交回人工判断。"
                lp["finished_at"] = now
                self._save_locked()
                return json.loads(json.dumps(lp))

            if r_idx >= r_max or (r_idx + e_idx) >= (r_max + e_max):
                lp["status"] = "halted_max_rounds"
                lp["verification_mode"] = "unverified_halted"
                lp["stop_reason"] = f"已达最大闭环轮数上限（开发 {r_idx}/{r_max}，补证据 {e_idx}/{e_max}），停止继续消耗额度。"
                lp["finished_at"] = now
                self._save_locked()
                return json.loads(json.dumps(lp))

            lp["status"] = "active"
            self._save_locked()
            return json.loads(json.dumps(lp))

    def stop_loop(self, loop_id: str, *, reason: str = "user_stopped") -> dict[str, Any] | None:
        with self._lock:
            lp = self._loops.get(loop_id)
            if not lp:
                return None
            if lp.get("status") not in ("converged", "stopped"):
                now = time.time()
                lp["status"] = "stopped"
                lp["verification_mode"] = lp.get("verification_mode") or "unverified_halted"
                lp["stop_reason"] = _clip_text(reason or "用户手动中止闭环。", 240)
                lp["updated_at"] = now
                lp["finished_at"] = now
                self._save_locked()
            return json.loads(json.dumps(lp))
