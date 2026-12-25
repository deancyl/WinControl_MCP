"""WinControl_MCP v0.4.4 — Universal Host-Agent Delegate CLI & Unified Skill Installer.

Gives Antigravity, Codex, Claude Code, TRAE, WorkBuddy, Cursor, and any terminal/scripted agent a
0-token-wait delegation workflow powered by Gemini Web (Mode 2A: Live MCP Duplex,
Mode 2B: Explicit Bundle Fallback with mandatory downgrade disclosure).
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import difflib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

APP_VERSION = "0.5.3"
SKILL_NAME = "wincontrol"
RESUME_SKILL_NAME = "wincontrol-resume"
SKILL_VERSION = "0.4.10"
BETA_LOOP_SKILL_NAME = "wincontrol-loop"
BETA_LOOP_SKILL_VERSION = "0.5.3"
SKILL_MANAGED_BY = "wincontrol-mcp"
DEFAULT_MODEL_CANDIDATES: list[str] = ["Neon", "Helium", "Carbon", "Hydrogen", "Auto"]


def _strong_model_candidates(model_cands: list[str] | None) -> list[str]:
    """Return non-Auto strong model candidates preserving configured priority for self-heal escalation."""
    strong = [str(c or "").strip() for c in (model_cands or []) if str(c or "").strip() and str(c or "").strip().lower() != "auto"]
    return strong or ["Neon", "Helium", "Carbon", "Hydrogen"]

SESSION_PRESETS: dict[str, dict[str, Any]] = {
    "balanced": {
        "label": "智能平衡（推荐：日常 Chat High · 附件/改码 Task）",
        "short_label": "智能平衡",
        "desc": "日常 MCP 走 Chat · 4 Neon (High) 兼顾深度/速度/Cache；附件、打包降级或 --isolate 改码走 Task · 4 Neon；遇 90s 假死或短拒单次自愈升级。",
        "default_ui_mode": "auto",
        "default_thinking_level": "high",
        "allow_task_escalation": True,
        "allow_chat_fallback": True,
    },
    "chat_high": {
        "label": "深度对话锁定（始终 Chat · 4 Neon High）",
        "short_label": "Chat·High",
        "desc": "始终走 Chat · 4 Neon (High)，不主动消耗稀缺 Task 配额；仅 90s 假死时冷重置兜底 Chat · Auto。",
        "default_ui_mode": "chat",
        "default_thinking_level": "high",
        "allow_task_escalation": False,
        "allow_chat_fallback": True,
    },
    "task_neon": {
        "label": "全量多步任务（始终 Task · 4 Neon）",
        "short_label": "Task·Neon",
        "desc": "始终优先使用 Gemini Task 多步自主规划；若 Task 不可用或满额，仅冷却 Task 通道并透明回退 Chat · 4 Neon (High)。",
        "default_ui_mode": "task",
        "default_thinking_level": "high",
        "allow_task_escalation": True,
        "allow_chat_fallback": True,
    },
    "chat_fast": {
        "label": "极速省额（始终 Chat · 4 Neon Low）",
        "short_label": "Chat·Low",
        "desc": "高频轻量任务追求快响，默认 Chat · 4 Neon (Low)；单次 CLI 仍可传 --thinking-level medium/high 覆写。",
        "default_ui_mode": "chat",
        "default_thinking_level": "low",
        "allow_task_escalation": False,
        "allow_chat_fallback": True,
    },
}


def normalize_session_preset(value: Any, *, allow_inherit: bool = False) -> str:
    v = str(value or "").strip().lower()
    if allow_inherit and v in ("", "inherit", "default"):
        return "inherit"
    if v in SESSION_PRESETS:
        return v
    return "inherit" if allow_inherit else "balanced"


def get_account_mode_cooldowns(cooldowns: dict[str, Any] | None, acc_id: str) -> tuple[int, int, int]:
    """Return (global_rem_sec, chat_rem_sec, task_rem_sec) for per-(account, mode) cooldown isolation."""
    cd = cooldowns if isinstance(cooldowns, dict) else {}
    g_rem = int((cd.get(f"account:{acc_id}") or {}).get("remaining_sec", 0) or 0)
    c_rem = max(g_rem, int((cd.get(f"account:{acc_id}:chat") or {}).get("remaining_sec", 0) or 0))
    t_rem = max(g_rem, int((cd.get(f"account:{acc_id}:task") or {}).get("remaining_sec", 0) or 0))
    return g_rem, c_rem, t_rem


def get_account_image_cooldown(cooldowns: dict[str, Any] | None, acc_id: str) -> int:
    """Return remaining cooldown seconds for the isolated `image` channel (never pollutes chat/task)."""
    cd = cooldowns if isinstance(cooldowns, dict) else {}
    g_rem = int((cd.get(f"account:{acc_id}") or {}).get("remaining_sec", 0) or 0)
    i_rem = int((cd.get(f"account:{acc_id}:image") or {}).get("remaining_sec", 0) or 0)
    return max(g_rem, i_rem)


def resolve_web_session_strategy(
    cfg: dict[str, Any],
    acc: dict[str, Any] | None,
    task: dict[str, Any],
    exec_mode: str,
    *,
    cooldowns: dict[str, Any] | None = None,
    explicit_max_wait: float | None = None,
    explicit_idle_timeout: float | None = None,
) -> dict[str, Any]:
    """Deterministically merge 3-tier session policy: CLI override > Account override > Console Global preset.

    CLI defaults are 'inherit' so Antigravity/Codex/Claude automatically honor the desktop console preset
    unless the user explicitly asks for a per-call override.
    """
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    acc_dict = acc if isinstance(acc, dict) else {}
    acc_id = str(acc_dict.get("id", "default") or "default")

    cli_preset = normalize_session_preset(task.get("session_preset"), allow_inherit=True)
    acc_preset = normalize_session_preset(acc_dict.get("session_preset"), allow_inherit=True)
    glb_preset = normalize_session_preset(dcfg.get("default_session_preset"), allow_inherit=False)
    resolved_preset = cli_preset if cli_preset != "inherit" else (acc_preset if acc_preset != "inherit" else glb_preset)
    pdef = SESSION_PRESETS[resolved_preset]

    raw_ui = str(task.get("ui_mode") or "").strip().lower()
    if raw_ui in ("auto", "chat", "task"):
        eff_ui_req = raw_ui
    else:
        eff_ui_req = str(pdef["default_ui_mode"])

    raw_think = str(task.get("thinking_level") or "").strip().lower()
    if raw_think in ("low", "medium", "high"):
        eff_thinking = raw_think
    else:
        eff_thinking = str(pdef["default_thinking_level"])

    if exec_mode == "image_gen":
        img_cd = get_account_image_cooldown(cooldowns, acc_id)
        default_img_wait = float(dcfg.get("image_timeout_sec", 180) or 180)
        max_wait_sec = float(explicit_max_wait) if (explicit_max_wait is not None and float(explicit_max_wait) > 0) else default_img_wait
        idle_timeout_sec = float(explicit_idle_timeout) if (explicit_idle_timeout is not None and float(explicit_idle_timeout) > 0) else max(90.0, min(150.0, default_img_wait * 0.75))
        return {
            "preset": "image_gen",
            "ui_mode": "chat",
            "thinking_level": "",
            "fallback_chat_thinking_level": "",
            "allow_task_escalation": False,
            "allow_chat_fallback": False,
            "ui_mode_fallback_reason": "",
            "max_wait_sec": max_wait_sec,
            "idle_timeout_sec": idle_timeout_sec,
            "chat_cooldown_sec": 0,
            "task_cooldown_sec": 0,
            "image_cooldown_sec": img_cd,
        }

    if eff_ui_req == "auto":
        has_attach = bool(task.get("attach_files"))
        is_isolate = bool(task.get("isolate"))
        eff_ui = "task" if (has_attach or exec_mode == "bundle_fallback" or is_isolate) else "chat"
    else:
        eff_ui = eff_ui_req

    _, chat_rem, task_rem = get_account_mode_cooldowns(cooldowns, acc_id)
    allow_chat_fallback = bool(pdef["allow_chat_fallback"])
    allow_task_escalation = bool(pdef["allow_task_escalation"])
    fallback_reason = ""

    if eff_ui == "task" and task_rem > 0 and chat_rem == 0 and allow_chat_fallback:
        eff_ui = "chat"
        fallback_reason = "task_mode_cooling"

    default_max_wait = 480.0 if eff_ui == "task" else 240.0
    default_idle = (
        float(dcfg.get("task_idle_timeout_sec", 150) or 150)
        if eff_ui == "task"
        else float(dcfg.get("idle_timeout_sec", 90) or 90)
    )
    max_wait_sec = float(explicit_max_wait) if (explicit_max_wait is not None and float(explicit_max_wait) > 0) else default_max_wait
    idle_timeout_sec = float(explicit_idle_timeout) if (explicit_idle_timeout is not None and float(explicit_idle_timeout) > 0) else default_idle

    return {
        "preset": resolved_preset,
        "ui_mode": eff_ui,
        "thinking_level": eff_thinking if eff_ui == "chat" else "",
        "fallback_chat_thinking_level": eff_thinking,
        "allow_task_escalation": allow_task_escalation,
        "allow_chat_fallback": allow_chat_fallback,
        "ui_mode_fallback_reason": fallback_reason,
        "max_wait_sec": max_wait_sec,
        "idle_timeout_sec": idle_timeout_sec,
        "chat_cooldown_sec": chat_rem,
        "task_cooldown_sec": task_rem,
    }


def _run_turn_with_self_heal(
    *,
    acc_id: str,
    strategy: dict[str, Any],
    model_cands: list[str],
    open_tab_fn: Callable[[bool], dict[str, Any]],
    run_turn_fn: Callable[..., dict[str, Any]],
    set_cooldown_fn: Callable[[str, int, str], None],
    notice_fn: Callable[[str], None] | None = None,
    is_resume: bool = False,
    cooldown_channel: str = "",
    can_retry_send_not_submitted_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute one Gemini Web turn with bounded (max 1) Strategy-A self-healing escalation & per-mode cooldowns."""
    def _emit(msg: str) -> None:
        if notice_fn:
            notice_fn(msg)

    ui_mode = str(strategy["ui_mode"])
    thinking_level = str(strategy["thinking_level"])
    fallback_chat_thinking = str(strategy.get("fallback_chat_thinking_level") or "high")
    max_wait = float(strategy["max_wait_sec"])
    idle_sec = float(strategy["idle_timeout_sec"])
    task_cd = int(strategy.get("task_cooldown_sec", 0) or 0)
    chat_cd = int(strategy.get("chat_cooldown_sec", 0) or 0)
    allow_task_esc = bool(strategy.get("allow_task_escalation", False))
    allow_chat_fb = bool(strategy.get("allow_chat_fallback", True))
    initial_fb_reason = str(strategy.get("ui_mode_fallback_reason", "") or "")

    tab = open_tab_fn(False)
    turn = run_turn_fn(
        ws_url=str(tab["webSocketDebuggerUrl"]),
        ui_mode=ui_mode,
        thinking_level=thinking_level,
        model_candidates=list(model_cands),
        timeout_sec=max_wait,
        idle_timeout_sec=idle_sec,
    )

    page_fb = str(turn.get("ui_mode_fallback_reason", "") or "")
    combined_fb = page_fb or initial_fb_reason
    if page_fb == "task_quota_disabled":
        set_cooldown_fn(f"account:{acc_id}:task", 600, "task_quota_disabled")
        _emit("Task 模式按钮已灰显（配额受限），已冷却 Task 通道 600s 并透明回退 Chat · 4 Neon。")

    actual_mode = str(turn.get("resolved_ui_mode") or ui_mode)
    escalated_reason = ""

    # 0. send_not_submitted -> bounded (max 1) cold-new-tab retry when strictly confirmed not dispatched
    if (
        not is_resume
        and turn.get("status") == "failed"
        and turn.get("error_code") == "send_not_submitted"
        and (can_retry_send_not_submitted_fn is None or bool(can_retry_send_not_submitted_fn()))
    ):
        escalated_reason = "send_not_submitted_cold_retry"
        _emit("首轮提示词未成功提交（send_not_submitted，且已确认零网关调用），冷开新页单次自愈重试。")
        cold_tab = open_tab_fn(True)
        turn = run_turn_fn(
            ws_url=str(cold_tab["webSocketDebuggerUrl"]),
            ui_mode=ui_mode,
            thinking_level=thinking_level,
            model_candidates=list(model_cands),
            timeout_sec=max_wait,
            idle_timeout_sec=idle_sec,
        )
        page_fb2 = str(turn.get("ui_mode_fallback_reason", "") or "")
        combined_fb = page_fb2 or combined_fb
        if page_fb2 == "task_quota_disabled":
            set_cooldown_fn(f"account:{acc_id}:task", 600, "task_quota_disabled")
        actual_mode = str(turn.get("resolved_ui_mode") or ui_mode)
        if turn.get("status") not in ("rate_limited",) and turn.get("error_code") != "chat_pending_stall":
            turn["ui_mode_fallback_reason"] = combined_fb
            turn["mode_escalated_reason"] = escalated_reason
            return turn

    # 1. Rate-limit handling: per-(account, mode/channel) cooldown + optional single fallback Task -> Chat
    if turn.get("status") == "rate_limited":
        retry_after = int(turn.get("retry_after_sec", 300) or 300)
        cd_channel = (cooldown_channel or actual_mode or "chat").strip().lower()
        set_cooldown_fn(f"account:{acc_id}:{cd_channel}", retry_after, "rate_limited")
        if cd_channel != "image" and actual_mode == "task" and allow_chat_fb and chat_cd == 0:
            escalated_reason = "task_rate_limited_fallback_to_chat"
            _emit(f"Task 模式触发限流，已冷却 Task 通道 {retry_after}s，冷开新页回退 Chat · 4 Neon ({fallback_chat_thinking})。")
            cold_tab = open_tab_fn(True)
            turn = run_turn_fn(
                ws_url=str(cold_tab["webSocketDebuggerUrl"]),
                ui_mode="chat",
                thinking_level=fallback_chat_thinking,
                model_candidates=list(model_cands),
                timeout_sec=max(240.0, min(max_wait, 300.0)),
                idle_timeout_sec=min(idle_sec, 90.0),
            )
            if turn.get("status") == "rate_limited":
                set_cooldown_fn(f"account:{acc_id}:chat", int(turn.get("retry_after_sec", 300) or 300), "rate_limited")
        turn["ui_mode_fallback_reason"] = combined_fb
        turn["mode_escalated_reason"] = escalated_reason
        return turn

    # 2. Chat 90s <pending-response> stall -> cold-reset escalation (max 1; never escalate image_gen to Task)
    if cooldown_channel != "image" and actual_mode == "chat" and turn.get("error_code") == "chat_pending_stall":
        if allow_task_esc and task_cd == 0:
            escalated_reason = "chat_pending_stall_to_task"
            _emit("Chat · 4 Neon 疑似服务端挂起（90s 无首字），冷开新页单次自愈升级至 Task · 4 Neon。")
            cold_tab = open_tab_fn(True)
            turn = run_turn_fn(
                ws_url=str(cold_tab["webSocketDebuggerUrl"]),
                ui_mode="task",
                thinking_level="",
                model_candidates=_strong_model_candidates(model_cands),
                timeout_sec=max(max_wait, 480.0),
                idle_timeout_sec=max(idle_sec, 150.0),
            )
            if turn.get("ui_mode_fallback_reason") == "task_quota_disabled":
                set_cooldown_fn(f"account:{acc_id}:task", 600, "task_quota_disabled")
        else:
            escalated_reason = "chat_pending_stall_to_chat_auto"
            _emit("Chat · 4 Neon 疑似服务端挂起（90s 无首字），冷开新页单次兜底至 Chat · Auto。")
            cold_tab = open_tab_fn(True)
            turn = run_turn_fn(
                ws_url=str(cold_tab["webSocketDebuggerUrl"]),
                ui_mode="chat",
                thinking_level="",
                model_candidates=["Auto"],
                timeout_sec=max_wait,
                idle_timeout_sec=idle_sec,
            )
        turn["ui_mode_fallback_reason"] = str(turn.get("ui_mode_fallback_reason") or combined_fb)
        turn["mode_escalated_reason"] = escalated_reason
        return turn

    # 3. Sporadic Chat short refusal (<600 chars, non-external-closed) -> single Task escalation (disabled for image_gen)
    if (
        cooldown_channel != "image"
        and actual_mode == "chat"
        and turn.get("status") == "completed"
        and not turn.get("external_closed")
        and allow_task_esc
        and task_cd == 0
        and cdp_driver.is_short_model_refusal(str(turn.get("raw_reply") or turn.get("reply") or ""))
    ):
        escalated_reason = "chat_refusal_to_task"
        _emit("Chat 返回简短拒答，冷开新页单次透明升级至 Task · 4 Neon 重试。")
        cold_tab = open_tab_fn(True)
        esc_turn = run_turn_fn(
            ws_url=str(cold_tab["webSocketDebuggerUrl"]),
            ui_mode="task",
            thinking_level="",
            model_candidates=_strong_model_candidates(model_cands),
            timeout_sec=max(max_wait, 480.0),
            idle_timeout_sec=max(idle_sec, 150.0),
        )
        if esc_turn.get("ui_mode_fallback_reason") == "task_quota_disabled":
            set_cooldown_fn(f"account:{acc_id}:task", 600, "task_quota_disabled")
        if esc_turn.get("status") == "completed" and not cdp_driver.is_short_model_refusal(
            str(esc_turn.get("raw_reply") or esc_turn.get("reply") or "")
        ):
            turn = esc_turn
            turn["mode_escalated_reason"] = escalated_reason
        else:
            # Keep original reply if escalation also failed or refused
            turn["mode_escalated_reason"] = ""

    turn["ui_mode_fallback_reason"] = str(turn.get("ui_mode_fallback_reason") or combined_fb)
    turn.setdefault("mode_escalated_reason", escalated_reason)
    return turn

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("WINCONTROL_CONFIG", str(BASE_DIR / "config.json")))
CHECKPOINT_DIR = BASE_DIR / ".checkpoints"
RUNTIME_DIR = BASE_DIR / ".runtime"
HOST_VERIFY_PATH = RUNTIME_DIR / "host_verify.json"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

import bundle_fallback
import cdp_driver
import fs_atomic
import checkpoints
import media_store
import redaction
import task_bus
import worktree_iso


_CFG_CACHE = fs_atomic.CachedJsonFile(lambda: CONFIG_PATH, missing_raises=False)


def load_config() -> dict[str, Any]:
    return _CFG_CACHE.read()


def get_accounts(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    accs = dcfg.get("accounts")
    if isinstance(accs, list) and accs:
        return [a for a in accs if isinstance(a, dict)]
    # Sensible default single-slot fallback so doctor/UI always have a starter entry
    return [{
        "id": "default",
        "label": "默认 Gemini 账号",
        "browser_mode": "managed_profile",
        "cdp_port": 9222,
        "authuser": 0,
        "devmode_enabled": False,
        "app_mention": "WinControl",
        "user_data_dir": str(cdp_driver.default_profiles_dir() / "default"),
    }]


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class GatewayClient:
    """Loopback HTTP client talking to WinControl server.py `/_internal/delegate/*` (bypasses system proxy)."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        host = str(cfg.get("bind_host", "127.0.0.1") or "127.0.0.1")
        port = int(cfg.get("bind_port", 8767) or 8767)
        self.base_url = f"http://{host}:{port}"
        self.token = str(cfg.get("bearer_token", "") or "")

    def _req(self, method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 10.0) -> tuple[bool, Any]:
        url = self.base_url + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return True, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as he:
            try:
                err_raw = he.read().decode("utf-8", errors="replace")
                return False, json.loads(err_raw)
            except Exception:
                return False, {"error": f"HTTP {he.code}: {he.reason}"}
        except Exception as exc:
            return False, {"error": str(exc)}

    def health(self) -> tuple[bool, dict[str, Any]]:
        ok, res = self._req("GET", "/health", timeout=2.5)
        return ok, res if isinstance(res, dict) else {}

    def create_task(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/create", payload, timeout=8.0)

    def update_task(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/update", payload, timeout=8.0)

    def report_done(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/report", payload, timeout=8.0)

    def get_task(self, task_id: str) -> tuple[bool, Any]:
        q = urllib.parse.quote(task_id)
        return self._req("GET", f"/_internal/delegate/task?id={q}", timeout=6.0)

    def list_tasks(self) -> tuple[bool, Any]:
        return self._req("GET", "/_internal/delegate/tasks", timeout=6.0)

    def list_clients(self) -> tuple[bool, Any]:
        return self._req("GET", "/_internal/clients", timeout=3.0)

    def wait_once(self, task_id: str, timeout_sec: float = 20.0) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/wait", {"task_id": task_id, "timeout_sec": timeout_sec}, timeout=timeout_sec + 5.0)

    def set_cooldown(self, key: str, retry_after_sec: float, reason: str = "rate_limited") -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/cooldown", {"key": key, "retry_after_sec": retry_after_sec, "reason": reason}, timeout=5.0)

    def list_cooldowns(self) -> dict[str, Any]:
        ok, res = self._req("POST", "/_internal/delegate/cooldown", {}, timeout=5.0)
        return res.get("cooldowns", {}) if ok and isinstance(res, dict) else {}

    def media_guard(self, action: str = "state", **kwargs: Any) -> tuple[bool, dict[str, Any]]:
        payload = {"action": action, **kwargs}
        ok, res = self._req("POST", "/_internal/delegate/media_guard", payload, timeout=5.0)
        return ok, res if isinstance(res, dict) else {}

    def ensure_chrome(self, account_id: str, *, visible: bool = False, open_url: str = "") -> tuple[bool, Any]:
        return self._req(
            "POST",
            "/_internal/delegate/ensure_chrome",
            {"account_id": account_id, "visible": bool(visible), "open_url": str(open_url or "")},
            timeout=20.0,
        )

    def loop_list(self, *, limit: int = 20) -> tuple[bool, Any]:
        return self._req("GET", f"/_internal/loop/list?limit={int(limit)}", timeout=6.0)

    def loop_get(self, loop_id: str, *, cwd: str = "") -> tuple[bool, Any]:
        q_id = urllib.parse.quote(str(loop_id or ""))
        q_cwd = urllib.parse.quote(str(cwd or ""))
        return self._req("GET", f"/_internal/loop/get?id={q_id}&cwd={q_cwd}", timeout=6.0)

    def loop_create(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/loop/create", payload, timeout=8.0)

    def loop_update(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/loop/update", payload, timeout=8.0)

    def loop_sync(self, loop_id: str, *, task_id: str = "") -> tuple[bool, Any]:
        return self._req("POST", "/_internal/loop/sync", {"loop_id": loop_id, "task_id": task_id}, timeout=8.0)

    def loop_record(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/loop/record", payload, timeout=8.0)

    def loop_resume(self, loop_id: str) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/loop/resume", {"loop_id": loop_id}, timeout=8.0)

    def loop_stop(self, loop_id: str, *, reason: str = "user_stopped") -> tuple[bool, Any]:
        return self._req("POST", "/_internal/loop/stop", {"loop_id": loop_id, "reason": reason}, timeout=8.0)


def _ensure_account_chrome(
    gw: GatewayClient | None,
    acc: dict[str, Any],
    *,
    chrome_path: str = "",
    visible: bool = False,
) -> tuple[bool, str]:
    """Ensure account Chrome CDP is reachable.

    Prefers delegating the launch to the desktop-context WinControl gateway (`server.py`) so that
    sandboxed host IDEs (e.g. TRAE CN / WorkBuddy) do not fail when spawning Chrome directly.
    Falls back to local `cdp_driver.launch_account_chrome` if the gateway is offline or predates v0.3.10.
    """
    port = int(acc.get("cdp_port", 9222) or 9222)
    ok_now, _ = cdp_driver.is_cdp_reachable(port, timeout=1.0)
    if ok_now:
        return True, f"托管 Chrome (CDP:{port}) 已运行"

    if gw is not None and hasattr(gw, "ensure_chrome"):
        acc_id = str(acc.get("id", "") or acc.get("label", "") or "")
        ok_req, res = gw.ensure_chrome(acc_id, visible=visible)
        if ok_req and isinstance(res, dict):
            if res.get("ok"):
                return True, f"[via gateway] {res.get('message') or f'托管 Chrome (CDP:{port}) 启动就绪'}"
            # Gateway responded authoritatively with a launch failure; report directly if it's a real launch error.
            msg = str(res.get("message") or res.get("error") or "").strip()
            if msg and res.get("via") == "gateway":
                return False, f"[via gateway] {msg}"
        # If HTTP 404 (older server) or connection error, fall through to direct local launch.

    return cdp_driver.launch_account_chrome(acc, chrome_path=chrome_path, visible=visible)


def check_tunnel_online(cfg: dict[str, Any]) -> tuple[bool, str]:
    pub = str(cfg.get("public_url", "") or "").strip().rstrip("/")
    if not pub:
        return False, "config.json 未配置 public_url"
    try:
        req = urllib.request.Request(
            f"{pub}/health",
            method="GET",
            headers={"User-Agent": f"WinControl-Doctor/{APP_VERSION}", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            if resp.status == 200:
                return True, pub
            return False, f"公网 /health 返回 HTTP {resp.status}"
    except Exception as exc:
        return False, f"公网隧道不可达 ({exc})"


def select_account_and_mode(
    cfg: dict[str, Any],
    *,
    requested_mode: str,
    requested_account: str,
    cooldowns: dict[str, Any],
    tunnel_online: bool,
) -> tuple[dict[str, Any] | None, str, str, str]:
    """Choose best account and execution_mode (`mcp_duplex` or `bundle_fallback`).

    Returns: (account_dict, execution_mode, downgrade_reason, fix_hint)
    """
    accounts = get_accounts(cfg)
    public_url = str(cfg.get("public_url", "") or "").strip()

    # Filter by explicit account if specified
    pool = accounts
    if requested_account and requested_account != "auto":
        pool = [
            a for a in accounts
            if str(a.get("id", "")).lower() == requested_account.lower()
            or str(a.get("label", "")).lower() == requested_account.lower()
        ]
        if not pool:
            return None, "failed", "account_not_found", f"未找到账号 '{requested_account}'，请运行 `wincontrol doctor` 查看已配置账号。"

    evaluated = []
    for a in pool:
        acc_id = str(a.get("id", "default"))
        g_rem, c_rem, t_rem = get_account_mode_cooldowns(cooldowns, acc_id)
        # An account is only fully unavailable if global cooldown or BOTH chat & task are cooling
        eff_cd_rem = min(c_rem, t_rem) if g_rem == 0 else g_rem
        readiness = cdp_driver.probe_account_readiness(a, tunnel_online=tunnel_online, public_url=public_url)
        evaluated.append((a, readiness, eff_cd_rem))

    # 0. Image generation mode: independent of Cloudflare tunnel & DevMode; uses isolated `image` cooldown
    if requested_mode == "image":
        img_eval = []
        for a in pool:
            acc_id = str(a.get("id", "default"))
            img_cd = get_account_image_cooldown(cooldowns, acc_id)
            img_eval.append((a, img_cd))
        avail = [x for x in img_eval if x[1] == 0]
        if avail:
            return avail[0][0], "image_gen", "", ""
        min_cd = min(x[1] for x in img_eval)
        return None, "rate_limited", "rate_limited", f"所有可用账号的生图通道均在冷却中，请约 {min_cd} 秒后重试。"

    # 1. If user explicitly requested bundle mode
    if requested_mode == "bundle":
        avail = [x for x in evaluated if x[2] == 0] or evaluated
        return avail[0][0], "bundle_fallback", "", ""

    # 2. Try to pick a non-cooled MCP-ready account
    mcp_ready_avail = [x for x in evaluated if x[1]["mcp_ready"] and x[2] == 0]
    if mcp_ready_avail:
        return mcp_ready_avail[0][0], "mcp_duplex", "", ""

    # 3. Determine exact downgrade reason (No Silent Fallback)
    mcp_ready_cooled = [x for x in evaluated if x[1]["mcp_ready"] and x[2] > 0]
    non_cooled = [x for x in evaluated if x[2] == 0]

    if mcp_ready_cooled and non_cooled:
        reason = "account_rate_limited_fallback"
        chosen = non_cooled[0][0]
    elif mcp_ready_cooled and not non_cooled:
        # All accounts are rate-limited
        min_cd = min(x[2] for x in mcp_ready_cooled)
        return None, "rate_limited", "rate_limited", f"所有可用账号均在限流冷却中，请约 {min_cd} 秒后重试。"
    else:
        chosen, rd, _ = (non_cooled[0] if non_cooled else evaluated[0])
        reason = rd["downgrade_reason"] or "devmode_unavailable"

    _, fix_hint = task_bus.DOWNGRADE_REASONS.get(reason, ("", "请运行 `wincontrol doctor` 检查配置。"))
    if requested_mode == "mcp":
        return chosen, "blocked_mcp", reason, fix_hint
    return chosen, "bundle_fallback", reason, fix_hint


def can_failover_after_rate_limit(
    *,
    requested_account: str,
    is_resume: bool,
    already_failed_over: bool,
    turn: dict[str, Any],
    gateway_tool_calls: int = 0,
) -> bool:
    """Strict 5-gate guard: allow at most 1 cross-account failover ONLY when zero side effects occurred."""
    if str(requested_account or "auto").strip().lower() not in ("", "auto"):
        return False
    if is_resume or already_failed_over:
        return False
    if str(turn.get("status") or "") != "rate_limited":
        return False
    if bool(turn.get("external_closed")) or bool(turn.get("images")):
        return False
    if int(gateway_tool_calls or 0) > 0:
        return False
    return True


def select_failover_account(
    cfg: dict[str, Any],
    *,
    failed_account_id: str,
    exec_mode: str,
    cooldowns: dict[str, Any],
    tunnel_online: bool,
) -> dict[str, Any] | None:
    """Pick one healthy backup account (excluding failed_account_id) matching exec_mode readiness."""
    accounts = get_accounts(cfg)
    public_url = str(cfg.get("public_url", "") or "").strip()
    failed_low = str(failed_account_id or "").strip().lower()

    for a in accounts:
        aid = str(a.get("id", "default") or "default")
        if aid.strip().lower() == failed_low:
            continue
        if exec_mode == "image_gen":
            if get_account_image_cooldown(cooldowns, aid) == 0:
                return a
            continue
        g_rem, c_rem, t_rem = get_account_mode_cooldowns(cooldowns, aid)
        eff_cd = min(c_rem, t_rem) if g_rem == 0 else g_rem
        if eff_cd > 0:
            continue
        if exec_mode == "mcp_duplex":
            rd = cdp_driver.probe_account_readiness(a, tunnel_online=tunnel_online, public_url=public_url)
            if rd.get("mcp_ready"):
                return a
        else:
            return a
    return None


def _print_result(data: dict[str, Any], fmt: str = "json") -> None:
    if fmt == "json":
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        status = data.get("status", "unknown")
        mode = data.get("execution_mode", "-")
        print(f"[{status}] task={data.get('task_id', '-')} mode={mode} exit={data.get('exit_code', 0)}")
        if data.get("downgraded"):
            print(f"NOTICE (已降级): {data.get('downgrade_message', '')}")
            print(f"修复建议: {data.get('fix_hint', '')}")
        if data.get("summary"):
            print(data["summary"])
        if data.get("error"):
            print(f"Error: {data['error']}")
        if data.get("report_path"):
            print(f"Report: {data['report_path']}")


def _stderr_warn(tag: str, exc: BaseException | str) -> None:
    """Emit a single-line diagnostic warning to stderr without raising."""
    try:
        msg = f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else str(exc)
        sys.stderr.write(f"[wincontrol] WARN({tag}): {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


@dataclass
class _WorkerRuntime:
    """Mutable per-task execution state shared across worker callbacks and failover."""

    task_id: str
    acc: dict[str, Any]
    acc_id: str
    exec_mode: str
    port: int
    authuser: Any
    bmode: str
    effective_cwd: Path
    strategy: dict[str, Any]
    live_prog: dict[str, Any]
    exec_started_mono: float
    nonce: str
    start_tag: str
    end_tag: str
    web_prompt: str = ""
    mention_app: str = ""
    all_attaches: list[Path] = field(default_factory=list)
    wt_info: worktree_iso.WorktreeInfo | None = None
    image_out_dir: Path | None = None
    image_filename_stem: str = ""
    image_aspect: str = ""
    image_style: str = ""
    image_no_text: bool = False
    image_prefer_full: bool = True
    is_resume_turn: bool = False
    resume_conv_url: str = ""
    resume_exp_cid: str = ""


def _prepare_worker_worktree(
    task: dict[str, Any], task_id: str, effective_cwd: Path, gw: GatewayClient
) -> tuple[worktree_iso.WorktreeInfo | None, Path]:
    if not task.get("isolate"):
        return None, effective_cwd
    wt_info = worktree_iso.create_isolated_worktree(
        effective_cwd, task_id, base_ref=task.get("base_ref", "HEAD")
    )
    new_cwd = wt_info.worktree_path
    gw.update_task({
        "task_id": task_id,
        "effective_cwd": str(new_cwd),
        "worktree_path": str(new_cwd),
        "isolation_branch": wt_info.branch_name,
    })
    return wt_info, new_cwd


def _build_worker_prompt_and_attaches(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    args: argparse.Namespace,
    dcfg: dict[str, Any],
    redactor: redaction.SecretRedactor,
    validated_attaches: list[Path],
    gw: GatewayClient,
    stderr_fn: Callable[[str], None],
) -> int | None:
    """Populate ctx.web_prompt, ctx.all_attaches, ctx.mention_app. Returns exit_code if aborted early."""
    if ctx.exec_mode == "image_gen":
        raw_out = str(task.get("output_dir") or dcfg.get("image_output_dir") or "").strip()
        if raw_out:
            cand_out = Path(raw_out)
            if not cand_out.is_absolute():
                cand_out = ctx.effective_cwd / cand_out
        else:
            cand_out = ctx.effective_cwd / "outputs" / "wincontrol_images"
        ctx.image_out_dir = cand_out.resolve(strict=False)
        if not is_safe_output_dir(ctx.image_out_dir, app_dir=BASE_DIR):
            raise RuntimeError(f"非法的出图保存目录（安全拦截）：{ctx.image_out_dir}；请指定工程内的合法子目录。")
        ctx.image_filename_stem = str(task.get("filename") or "").strip() or ctx.task_id
        ok_mg, mg_state = gw.media_guard("state", account_id=ctx.acc_id)
        if ok_mg and isinstance(mg_state, dict):
            if mg_state.get("circuit_open"):
                rem_cb = int(mg_state.get("circuit_remaining_sec", 60) or 60)
                cb_reason = str(mg_state.get("circuit_reason", "consecutive_soft_refusal") or "")
                gw.report_done({
                    "task_id": ctx.task_id,
                    "status": "rate_limited",
                    "error_code": "media_circuit_open",
                    "error": f"生图保护熔断器已开启（剩余 {rem_cb}s，原因：{cb_reason}）。请稍候或执行 `wincontrol guard-reset` 手动复位。",
                    "next_steps": "可先运行 `wincontrol guard-reset` 或切换备用账号重试。",
                    "exit_code": 15,
                })
                return 15
            wait_s = float(mg_state.get("wait_sec", 0) or 0)
            if wait_s > 0.2:
                stderr_fn(f"media_pacing task={ctx.task_id} waiting={round(wait_s, 1)}s account={ctx.acc_id}")
                time.sleep(wait_s)
        gw.media_guard("start", account_id=ctx.acc_id)
        ctx.web_prompt = _build_image_generation_prompt(
            str(task.get("prompt", "") or ""),
            aspect=ctx.image_aspect,
            style=ctx.image_style,
            no_text=ctx.image_no_text,
        )
        ctx.all_attaches = validated_attaches
        return None

    if ctx.exec_mode == "mcp_duplex":
        ctx.mention_app = str(ctx.acc.get("app_mention", "WinControl") or "WinControl").lstrip("@")
        ctx.web_prompt = (
            f"请调用 `win_get_pending_task(task_id=\"{ctx.task_id}\")` 获取完整委派任务指令与工作区约束，"
            f"在工作区 `{ctx.effective_cwd}` 内自主使用 WinControl 工具完成任务后，调用 "
            f"`win_report_task_done(task_id=\"{ctx.task_id}\", status=\"completed\", summary=\"简短结论摘要\", full_markdown=\"完整结构化 Markdown 报告\", files_changed=[...])` 提交结果。"
            f"务必将完整详尽报告填入 `full_markdown`，同时在最终回复末尾用纯文本标记 {ctx.start_tag} 与 {ctx.end_tag} 包裹精简总结作为兜底。"
        )
        ctx.all_attaches = validated_attaches
        return None

    ctx_files = list(getattr(args, "context_file", None) or [])
    bundle_path, n_files, _ = bundle_fallback.build_sanitized_context_bundle(
        cwd=ctx.effective_cwd,
        task_id=ctx.task_id,
        context_files=ctx_files,
        redactor=redactor,
        out_dir=RUNTIME_DIR / "bundles",
    )
    ctx.all_attaches = [bundle_path, *validated_attaches]
    ctx.web_prompt = (
        f"你正在以 WinControl 本地打包降级模式执行委派任务（task_id={ctx.task_id}，已附带脱敏上下文包，含 {n_files} 个文件）。\n"
        f"任务要求：\n{task.get('prompt', '')}\n\n"
        f"输出规范：\n"
        f"1. 请在回复末尾用纯文本标记 {ctx.start_tag} 与 {ctx.end_tag} 包裹你的最终结论摘要。\n"
        f"2. 如果需要修改或新建本地文件，请在回复中使用如下格式包裹完整文件内容：\n"
        f"<<<WINCONTROL_FILE path=\"相对路径\">>>\n文件内容\n<<<END_WINCONTROL_FILE>>>\n"
        f"3. 严禁在待写入文件中输出 `[REDACTED` 占位符。"
    )
    return None


def _make_worker_callbacks(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    gw: GatewayClient,
    human_grace_sec: int,
    stderr_fn: Callable[[str], None],
) -> dict[str, Callable[..., Any]]:
    """Build turn callbacks that read mutable fields dynamically from `ctx` (failover-safe)."""

    def _poll_external_done() -> dict[str, Any] | None:
        if ctx.exec_mode != "mcp_duplex":
            return None
        ok_g, res_g = gw.get_task(ctx.task_id)
        if ok_g and isinstance(res_g, dict):
            t_now = res_g.get("task") or {}
            if t_now.get("status") in task_bus.TERMINAL_STATES:
                return t_now
        return None

    def _on_human(kind: str, message: str, page_url: str) -> None:
        gw.update_task({
            "task_id": ctx.task_id,
            "awaiting_human": {
                "kind": kind,
                "message": message,
                "window_hint": "Gemini",
                "page_url": page_url,
                "account_id": ctx.acc_id,
                "grace_sec": human_grace_sec,
            },
        })

    def _on_human_resolved() -> None:
        gw.update_task({"task_id": ctx.task_id, "clear_awaiting_human": True})

    def _on_heartbeat() -> None:
        gw.update_task({"task_id": ctx.task_id, "heartbeat": True})
        now_m = time.monotonic()
        if (now_m - float(ctx.live_prog["last_stderr_mono"])) >= 30.0:
            ctx.live_prog["last_stderr_mono"] = now_m
            elapsed = int(now_m - ctx.exec_started_mono)
            stderr_fn(
                f"running task={ctx.task_id} elapsed={elapsed}s ui_mode={ctx.live_prog['ui_mode']} "
                f"model={_format_live_model_label(ctx.live_prog['model'], ctx.is_resume_turn)} mcp_calls={ctx.live_prog['mcp_calls']}"
            )

    def _on_mode_resolved(info: dict[str, str]) -> None:
        upd: dict[str, Any] = {"task_id": ctx.task_id}
        for k in ("resolved_ui_mode", "resolved_model", "resolved_thinking_level", "ui_mode_fallback_reason"):
            val = str(info.get(k, "") or "").strip()
            if val:
                upd[k] = val
        if info.get("resolved_ui_mode"):
            ctx.live_prog["ui_mode"] = str(info["resolved_ui_mode"])
        if info.get("resolved_model"):
            ctx.live_prog["model"] = str(info["resolved_model"])
        if info.get("resolved_thinking_level"):
            ctx.live_prog["thinking_level"] = str(info["resolved_thinking_level"])
        if len(upd) > 1:
            gw.update_task(upd)
        stderr_fn(
            f"active task={ctx.task_id} ui_mode={ctx.live_prog['ui_mode']} "
            f"model={_format_live_model_label(ctx.live_prog['model'], ctx.is_resume_turn)} thinking={ctx.live_prog['thinking_level'] or 'auto'}"
        )

    def _on_conversation_url(conv_url: str) -> None:
        if not conv_url:
            return
        gw.update_task({"task_id": ctx.task_id, "conversation_url": conv_url})
        if ctx.exec_mode == "image_gen":
            try:
                media_store.MediaReceiptStore(RUNTIME_DIR).record_pending(
                    task_id=ctx.task_id,
                    account_id=ctx.acc_id,
                    conversation_url=conv_url,
                    cwd=str(ctx.effective_cwd),
                    output_dir=str(ctx.image_out_dir or ""),
                    filename=ctx.image_filename_stem,
                    aspect=ctx.image_aspect,
                    prompt=str(task.get("prompt", "") or ""),
                )
            except Exception as exc:
                _stderr_warn("media_record_pending", exc)

    def _poll_gateway_progress() -> tuple[float, int, bool]:
        started = False
        last_act = 0.0
        total_calls = 0
        ok_g, res_g = gw.get_task(ctx.task_id)
        if ok_g and isinstance(res_g, dict):
            t_now = res_g.get("task") or {}
            s_ts = float(t_now.get("started_at", 0.0) or 0.0)
            if s_ts > 0:
                started = True
                last_act = max(last_act, s_ts)
        ok_c, csnap = gw.list_clients()
        if ok_c and isinstance(csnap, dict):
            acc_lbl = str(ctx.acc.get("label", "") or "").strip().lower()
            cur_id = ctx.acc_id.lower()
            for b in (csnap.get("accounts") or []):
                if not isinstance(b, dict) or b.get("is_local"):
                    continue
                b_raw = str(b.get("raw_account", "") or "").strip().lower()
                b_name = str(b.get("account_name", "") or "").strip().lower()
                if b_raw in (cur_id, acc_lbl) or b_name in (cur_id, acc_lbl):
                    total_calls += int(b.get("tool_calls", 0) or 0)
                    if b.get("current_calls"):
                        last_act = max(last_act, time.time())
        ctx.live_prog["mcp_calls"] = total_calls
        return (round(last_act, 1), total_calls, started)

    def _open_tab(force_new: bool) -> dict[str, Any]:
        if ctx.is_resume_turn:
            return cdp_driver.open_or_attach_conversation_tab(ctx.port, ctx.resume_conv_url)
        return cdp_driver.open_or_reuse_gemini_tab(
            ctx.port,
            ctx.authuser,
            new_chat=True,
            browser_mode=ctx.bmode,
            force_new_tab=force_new,
        )

    def _can_retry_send_not_submitted() -> bool:
        if ctx.is_resume_turn:
            return False
        try:
            if _poll_external_done() is not None:
                return False
            if ctx.exec_mode == "mcp_duplex":
                _, t_calls, started_flag = _poll_gateway_progress()
                if started_flag or t_calls > 0:
                    return False
        except Exception:
            return False
        return True

    def _run_one_turn(
        *,
        ws_url: str,
        ui_mode: str,
        thinking_level: str,
        model_candidates: list[str],
        timeout_sec: float,
        idle_timeout_sec: float,
    ) -> dict[str, Any]:
        return cdp_driver.run_gemini_web_turn(
            ws_url=ws_url,
            prompt=ctx.web_prompt,
            nonce=ctx.nonce,
            mention_app=ctx.mention_app,
            model_candidates=model_candidates,
            ui_mode=ui_mode,
            thinking_level=thinking_level,
            attach_files=ctx.all_attaches,
            timeout_sec=timeout_sec,
            idle_timeout_sec=idle_timeout_sec,
            human_grace_sec=float(human_grace_sec),
            poll_external_done=_poll_external_done,
            poll_gateway_progress=_poll_gateway_progress if ctx.exec_mode == "mcp_duplex" else None,
            on_conversation_url=_on_conversation_url,
            on_mode_resolved=_on_mode_resolved,
            on_awaiting_human=_on_human,
            on_human_resolved=_on_human_resolved,
            on_heartbeat=_on_heartbeat,
            diag_dir=RUNTIME_DIR / "diag",
            task_id=ctx.task_id,
            resume_existing=ctx.is_resume_turn,
            expected_conversation_id=ctx.resume_exp_cid,
            media_mode=(ctx.exec_mode == "image_gen"),
            output_dir=ctx.image_out_dir,
            filename_stem=ctx.image_filename_stem,
            cwd=ctx.effective_cwd,
            expected_aspect=ctx.image_aspect,
            prefer_full_size=ctx.image_prefer_full,
            cdp_port=ctx.port,
        )

    return {
        "poll_gateway_progress": _poll_gateway_progress,
        "open_tab": _open_tab,
        "can_retry_send": _can_retry_send_not_submitted,
        "run_one_turn": _run_one_turn,
    }


def _maybe_failover_worker_account(
    ctx: _WorkerRuntime,
    cfg: dict[str, Any],
    task: dict[str, Any],
    args: argparse.Namespace,
    gw: GatewayClient,
    turn: dict[str, Any],
    *,
    tunnel_ok: bool,
    chrome_path: str,
    model_cands: list[str],
    cbs: dict[str, Callable[..., Any]],
    emit_notice: Callable[[str], None],
    stderr_fn: Callable[[str], None],
) -> dict[str, Any]:
    """Bounded single-hop cross-account failover when rate-limited with zero side effects."""
    req_acc_name = str(task.get("account_id", "auto") or "auto")
    gw_calls_for_failover = int(ctx.live_prog.get("mcp_calls", 0) or 0)
    if ctx.exec_mode == "mcp_duplex" and turn.get("status") == "rate_limited" and gw_calls_for_failover == 0:
        try:
            _, polled_calls, started_flag = cbs["poll_gateway_progress"]()
            gw_calls_for_failover = max(gw_calls_for_failover, int(polled_calls or 0))
            if started_flag:
                gw_calls_for_failover = max(gw_calls_for_failover, 1)
        except Exception:
            gw_calls_for_failover = 1

    if not can_failover_after_rate_limit(
        requested_account=req_acc_name,
        is_resume=ctx.is_resume_turn,
        already_failed_over=False,
        turn=turn,
        gateway_tool_calls=gw_calls_for_failover,
    ):
        return turn

    alt_acc = select_failover_account(
        cfg,
        failed_account_id=ctx.acc_id,
        exec_mode=ctx.exec_mode,
        cooldowns=gw.list_cooldowns(),
        tunnel_online=tunnel_ok,
    )
    if alt_acc is None:
        return turn

    prev_acc_id = ctx.acc_id
    ok_alt_ch, alt_ch_msg = _ensure_account_chrome(gw, alt_acc, chrome_path=chrome_path, visible=False)
    if not ok_alt_ch:
        emit_notice(f"备用账号 {alt_acc.get('id', '')} 浏览器未就绪，跳过切换：{alt_ch_msg}")
        return turn

    ctx.acc = alt_acc
    ctx.acc_id = str(alt_acc.get("id", "default"))
    ctx.port = int(alt_acc.get("cdp_port", 9222) or 9222)
    ctx.authuser = alt_acc.get("authuser")
    ctx.bmode = str(alt_acc.get("browser_mode", "managed_profile") or "managed_profile")
    if ctx.exec_mode == "mcp_duplex":
        ctx.mention_app = str(alt_acc.get("app_mention", "WinControl") or "WinControl").lstrip("@")
    ctx.strategy = resolve_web_session_strategy(
        cfg,
        ctx.acc,
        task,
        ctx.exec_mode,
        cooldowns=gw.list_cooldowns(),
        explicit_max_wait=getattr(args, "max_wait_sec", None),
        explicit_idle_timeout=getattr(args, "idle_timeout_sec", None),
    )
    if ctx.exec_mode == "image_gen":
        gw.media_guard("start", account_id=ctx.acc_id)
    gw.update_task({"task_id": ctx.task_id, "resolved_account": ctx.acc_id})
    emit_notice(f"账号 {prev_acc_id} 触发限流（已确认零副作用），自动切换备用账号 {ctx.acc_id} 接力执行。")
    stderr_fn(f"account_failover task={ctx.task_id} from={prev_acc_id} to={ctx.acc_id} mode={ctx.exec_mode}")
    turn = _run_turn_with_self_heal(
        acc_id=ctx.acc_id,
        strategy=ctx.strategy,
        model_cands=model_cands,
        open_tab_fn=cbs["open_tab"],
        run_turn_fn=cbs["run_one_turn"],
        set_cooldown_fn=lambda k, sec, r: gw.set_cooldown(k, sec, r),
        notice_fn=emit_notice,
        is_resume=ctx.is_resume_turn,
        cooldown_channel="image" if ctx.exec_mode == "image_gen" else "",
        can_retry_send_not_submitted_fn=cbs["can_retry_send"],
    )
    turn["account_failover_from"] = prev_acc_id
    return turn


def _handle_rate_limited_turn(
    ctx: _WorkerRuntime, cfg: dict[str, Any], turn: dict[str, Any], gw: GatewayClient
) -> int:
    if ctx.wt_info is not None:
        try:
            if worktree_iso.is_worktree_clean(ctx.wt_info):
                worktree_iso._remove_worktree(
                    ctx.wt_info.repo_root, ctx.wt_info.worktree_path, ctx.wt_info.branch_name, delete_branch=True
                )
            else:
                patch_rl = worktree_iso.abort_and_preserve_patch(ctx.wt_info, ctx.task_id, RUNTIME_DIR / "reports")
                if patch_rl:
                    gw.update_task({"task_id": ctx.task_id, "patch_path": patch_rl})
            ctx.wt_info = None
        except Exception as exc:
            _stderr_warn("rate_limit_worktree_cleanup", exc)
    relay_hint = ""
    if ctx.exec_mode == "image_gen":
        other_accs = [str(a.get("id", "")) for a in get_accounts(cfg) if str(a.get("id", "")) and str(a.get("id", "")) != ctx.acc_id]
        if other_accs:
            att_hint = f' --attach "{ctx.all_attaches[0]}"' if ctx.all_attaches else ""
            relay_hint = f'可切换备用账号接力：`wincontrol image --account {other_accs[0]} --cwd "{ctx.effective_cwd}"{att_hint} --task "..."`'
    gw.report_done({
        "task_id": ctx.task_id,
        "status": "rate_limited",
        "error": turn.get("error", ""),
        "next_steps": relay_hint,
        "exit_code": 15,
    })
    return 15


def _finalize_image_gen_turn(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    turn: dict[str, Any],
    gw: GatewayClient,
    stderr_fn: Callable[[str], None],
) -> int:
    saved_imgs = list(turn.get("images") or [])
    if not saved_imgs:
        gw.report_done({
            "task_id": ctx.task_id,
            "status": "failed",
            "error_code": "no_image_generated",
            "error": "未提取到有效生成图片（Fail-Closed）。",
            "images": [],
            "image_tool_activated": turn.get("image_tool_activated"),
            "exit_code": 1,
        })
        return 1
    gw.media_guard("success", account_id=ctx.acc_id)
    manifest_path_str = ""
    if not bool(task.get("no_manifest", False)) and ctx.image_out_dir is not None:
        try:
            m_path, _ = media_store.update_storyboard_manifest(
                ctx.image_out_dir,
                cwd=ctx.effective_cwd,
                task_id=ctx.task_id,
                images=saved_imgs,
                prompt_summary=str(task.get("prompt", "") or ""),
                aspect=ctx.image_aspect,
                conversation_url=str(turn.get("conversation_url") or ""),
            )
            manifest_path_str = str(m_path)
        except Exception as exc:
            _stderr_warn("storyboard_manifest", exc)
            manifest_path_str = ""
    try:
        media_store.MediaReceiptStore(RUNTIME_DIR).mark_harvested(ctx.task_id, images=saved_imgs)
    except Exception as exc:
        _stderr_warn("media_mark_harvested", exc)
    img_paths = [str(im.get("path", "")) for im in saved_imgs if im.get("path")]
    first_dim = f"{saved_imgs[0].get('width', 0)}x{saved_imgs[0].get('height', 0)}"
    img_summary = f"已生成 {len(saved_imgs)} 张图片 ({first_dim})，保存至：{', '.join(img_paths)}"
    gw.report_done({
        "task_id": ctx.task_id,
        "status": "completed",
        "summary": img_summary,
        "full_markdown": f"# WinControl 出图结果 ({ctx.task_id})\n\n" + "\n".join(f"- `{p}`" for p in img_paths) + (f"\n\n## Gemini 附言\n\n{turn.get('reply', '')}" if turn.get("reply") else ""),
        "files_changed": img_paths,
        "images": saved_imgs,
        "manifest_path": manifest_path_str,
        "image_tool_activated": turn.get("image_tool_activated"),
        "exit_code": 0,
    })
    stderr_fn(f"completed task={ctx.task_id} mode=image_gen images={len(saved_imgs)} elapsed={int(time.monotonic() - ctx.exec_started_mono)}s")
    return 0


def _finalize_non_image_turn(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    turn: dict[str, Any],
    gw: GatewayClient,
    stderr_fn: Callable[[str], None],
) -> int:
    files_changed: list[str] = []
    if ctx.exec_mode == "bundle_fallback":
        raw_reply = str(turn.get("raw_reply") or turn.get("reply") or "")
        blocks = bundle_fallback.parse_file_blocks(raw_reply)
        if blocks:
            cp_store = checkpoints.CheckpointStore(CHECKPOINT_DIR)
            live_cfg = load_config()
            apply_res = bundle_fallback.apply_bundle_changes_safely(
                file_blocks=blocks,
                cwd=ctx.effective_cwd,
                checkpoint_store=cp_store,
                allow_write=task.get("allow_write", []),
                forbid_write=task.get("forbid_write", []),
                verify_cmd=task.get("verify_cmd", ""),
                writes_paused=bool(live_cfg.get("writes_paused", False)),
                security_profile=str(live_cfg.get("security_profile", "L1") or "L1"),
            )
            if not apply_res.get("ok"):
                raise RuntimeError(str(apply_res.get("error", "打包模式落盘失败")))
            files_changed = list(apply_res.get("files_changed") or [])

    if ctx.wt_info is not None:
        wt_res = worktree_iso.finalize_worktree(
            ctx.wt_info,
            task_id=ctx.task_id,
            export_patch_only=bool(task.get("export_patch_only", False)),
            reports_dir=RUNTIME_DIR / "reports",
        )
        gw.update_task({
            "task_id": ctx.task_id,
            "isolation_branch": wt_res.get("isolation_branch", ""),
            "commit_sha": wt_res.get("commit_sha", ""),
            "cherry_pick_cmd": wt_res.get("cherry_pick_cmd", ""),
            "patch_path": wt_res.get("patch_path", ""),
        })
        ctx.wt_info = None

    if not turn.get("external_closed"):
        gw.report_done({
            "task_id": ctx.task_id,
            "status": "completed",
            "summary": str(turn.get("reply", "")),
            "full_markdown": str(turn.get("raw_reply") or turn.get("reply") or ""),
            "files_changed": files_changed,
            "exit_code": 0,
        })
    else:
        web_raw = str(turn.get("raw_reply") or "").strip()
        ext_t = turn.get("external_task") if isinstance(turn.get("external_task"), dict) else {}
        cur_sum = str(ext_t.get("summary") or turn.get("reply") or "").strip()
        rp_str = str(ext_t.get("report_path") or "").strip()
        cur_rep_len = len(cur_sum)
        if rp_str and Path(rp_str).is_file():
            try:
                cur_rep_len = len(Path(rp_str).read_text(encoding="utf-8", errors="replace").strip())
            except Exception:
                pass
        if web_raw and len(web_raw) > cur_rep_len + 120:
            existing_fc = list(ext_t.get("files_changed") or [])
            gw.report_done({
                "task_id": ctx.task_id,
                "status": str(ext_t.get("status") or "completed"),
                "summary": cur_sum or web_raw[:400],
                "full_markdown": web_raw,
                "files_changed": existing_fc if existing_fc else files_changed,
                "commands_run": list(ext_t.get("commands_run") or []),
                "next_steps": str(ext_t.get("next_steps") or ""),
                "exit_code": int(ext_t.get("exit_code", 0)),
            })
    stderr_fn(
        f"completed task={ctx.task_id} elapsed={int(time.monotonic() - ctx.exec_started_mono)}s "
        f"ui_mode={turn.get('resolved_ui_mode') or ctx.live_prog['ui_mode']} "
        f"model={_format_live_model_label(turn.get('resolved_model') or ctx.live_prog['model'], ctx.is_resume_turn)}"
    )
    return 0


def _execute_worker_task(args: argparse.Namespace, task_id: str, cfg: dict[str, Any], gw: GatewayClient) -> int:
    """Run the actual delegation workflow (either inline or inside a detached worker)."""
    redactor = redaction.SecretRedactor.from_config(cfg)
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    human_grace_sec = int(dcfg.get("human_grace_sec", 120) or 120)
    chrome_path = str(dcfg.get("chrome_path", "") or "")
    allowed_roots = [Path(p).resolve() for p in cfg.get("allowed_roots", [str(BASE_DIR)])]

    ok_t, t_res = gw.get_task(task_id)
    if not ok_t or not isinstance(t_res, dict) or not t_res.get("task"):
        return 1
    task = t_res["task"]

    tunnel_ok, _ = check_tunnel_online(cfg)
    cooldowns = gw.list_cooldowns()
    acc, exec_mode, dg_reason, dg_fix = select_account_and_mode(
        cfg,
        requested_mode=task.get("requested_mode", "auto"),
        requested_account=task.get("account_id", "auto"),
        cooldowns=cooldowns,
        tunnel_online=tunnel_ok,
    )
    if exec_mode == "rate_limited":
        gw.report_done({"task_id": task_id, "status": "rate_limited", "error": dg_fix, "exit_code": 15})
        return 15
    if exec_mode in ("failed", "blocked_mcp") or acc is None:
        msg = f"强制 --mode mcp 前提未满足 ({dg_reason})：{dg_fix}" if exec_mode == "blocked_mcp" else dg_fix
        gw.report_done({"task_id": task_id, "status": "failed", "error": msg, "exit_code": 2})
        return 2

    acc_id = str(acc.get("id", "default"))
    gw.update_task({"task_id": task_id, "resolved_account": acc_id, "execution_mode": exec_mode, "status": "dispatched"})
    if exec_mode == "bundle_fallback" and dg_reason:
        gw.update_task({"task_id": task_id, "downgrade_reason": dg_reason, "fix_hint": dg_fix})
        default_msg, _ = task_bus.DOWNGRADE_REASONS.get(dg_reason, (f"已降级为打包模式 ({dg_reason})", ""))
        sys.stderr.write(f"[wincontrol] NOTICE: downgraded to bundle_fallback (reason={dg_reason}) — {default_msg}\n")
        sys.stderr.flush()

    try:
        wt_info, effective_cwd = _prepare_worker_worktree(task, task_id, Path(task.get("cwd", str(BASE_DIR))).resolve(), gw)
    except Exception as exc:
        gw.report_done({"task_id": task_id, "status": "failed", "error": str(exc), "exit_code": 1})
        return 1

    def _stderr_progress(msg: str) -> None:
        try:
            sys.stderr.write(f"[wincontrol] {msg}\n")
            sys.stderr.flush()
        except Exception:
            pass

    def _emit_notice(msg: str) -> None:
        sys.stderr.write(f"[wincontrol] NOTICE: {msg}\n")
        sys.stderr.flush()

    nonce = uuid.uuid4().hex[:10]
    start_tag, end_tag = cdp_driver.result_delimiters(nonce)
    strategy = resolve_web_session_strategy(
        cfg,
        acc,
        task,
        exec_mode,
        cooldowns=cooldowns,
        explicit_max_wait=getattr(args, "max_wait_sec", None),
        explicit_idle_timeout=getattr(args, "idle_timeout_sec", None),
    )
    exec_started_mono = time.monotonic()
    resume_conv_url = str(getattr(args, "resume_url", "") or "").strip()
    resume_exp_cid = cdp_driver.extract_conversation_id(resume_conv_url) if resume_conv_url else ""
    ctx = _WorkerRuntime(
        task_id=task_id,
        acc=acc,
        acc_id=acc_id,
        exec_mode=exec_mode,
        port=int(acc.get("cdp_port", 9222) or 9222),
        authuser=acc.get("authuser"),
        bmode=str(acc.get("browser_mode", "managed_profile") or "managed_profile"),
        effective_cwd=effective_cwd,
        strategy=strategy,
        live_prog={
            "ui_mode": strategy["ui_mode"],
            "thinking_level": strategy["thinking_level"] or ("task_native" if strategy["ui_mode"] == "task" else ""),
            "model": "",
            "mcp_calls": 0,
            "last_stderr_mono": exec_started_mono,
        },
        exec_started_mono=exec_started_mono,
        nonce=nonce,
        start_tag=start_tag,
        end_tag=end_tag,
        wt_info=wt_info,
        image_aspect=str(task.get("aspect", "") or "").strip(),
        image_style=str(task.get("style", "") or "").strip(),
        image_no_text=bool(task.get("no_text", False)),
        image_prefer_full=bool(dcfg.get("image_prefer_full_size", True)),
        is_resume_turn=bool(resume_conv_url and resume_exp_cid),
        resume_conv_url=resume_conv_url,
        resume_exp_cid=resume_exp_cid,
    )

    try:
        ok_ch, ch_msg = _ensure_account_chrome(gw, ctx.acc, chrome_path=chrome_path, visible=False)
        if not ok_ch:
            raise RuntimeError(ch_msg)

        auto_temp_pass = bool(dcfg.get("auto_temp_pass", True))
        host_ag_worker = str(task.get("host_agent") or "cli").strip().lower()
        eff_attach_roots = list(allowed_roots)
        if ctx.wt_info:
            eff_attach_roots.append(ctx.effective_cwd)
        elif auto_temp_pass and is_global_skill_installed(host_ag_worker) and is_safe_temp_delegate_root(ctx.effective_cwd):
            eff_attach_roots.append(ctx.effective_cwd)
        validated_attaches = cdp_driver.validate_attach_files(
            list(task.get("attach_files") or []),
            allowed_roots=eff_attach_roots,
            app_dir=BASE_DIR,
            redactor=redactor,
            attach_any=bool(getattr(args, "attach_any", False)),
        )

        gw.update_task({
            "task_id": task_id,
            "resolved_preset": strategy["preset"],
            "resolved_ui_mode": strategy["ui_mode"],
            "resolved_thinking_level": strategy["thinking_level"] or ("task_native" if strategy["ui_mode"] == "task" else ""),
            "ui_mode_fallback_reason": strategy["ui_mode_fallback_reason"],
        })
        _stderr_progress(
            f"dispatched task={task_id} mode={exec_mode} preset={strategy['preset']} "
            f"ui_mode={ctx.live_prog['ui_mode']} thinking={ctx.live_prog['thinking_level'] or 'auto'} "
            f"account={ctx.acc.get('label', ctx.acc_id)} max_wait={int(strategy['max_wait_sec'])}s"
        )
        if strategy["ui_mode_fallback_reason"]:
            _stderr_progress(
                f"NOTICE: ui_mode fallback ({strategy['ui_mode_fallback_reason']}) -> {strategy['ui_mode']} ({strategy['thinking_level']})"
            )

        early_rc = _build_worker_prompt_and_attaches(ctx, task, args, dcfg, redactor, validated_attaches, gw, _stderr_progress)
        if early_rc is not None:
            return early_rc

        model_cands = list(task.get("model_candidates") or dcfg.get("default_model_candidates") or DEFAULT_MODEL_CANDIDATES)
        cbs = _make_worker_callbacks(ctx, task, gw, human_grace_sec, _stderr_progress)
        turn = _run_turn_with_self_heal(
            acc_id=ctx.acc_id,
            strategy=ctx.strategy,
            model_cands=model_cands,
            open_tab_fn=cbs["open_tab"],
            run_turn_fn=cbs["run_one_turn"],
            set_cooldown_fn=lambda k, sec, r: gw.set_cooldown(k, sec, r),
            notice_fn=_emit_notice,
            is_resume=ctx.is_resume_turn,
            cooldown_channel="image" if exec_mode == "image_gen" else "",
            can_retry_send_not_submitted_fn=cbs["can_retry_send"],
        )
        turn = _maybe_failover_worker_account(
            ctx, cfg, task, args, gw, turn,
            tunnel_ok=tunnel_ok, chrome_path=chrome_path, model_cands=model_cands,
            cbs=cbs, emit_notice=_emit_notice, stderr_fn=_stderr_progress,
        )

        model_downgraded_reason = str(
            turn.get("model_downgraded_reason")
            or cdp_driver.detect_model_downgrade_to_auto(model_cands, str(turn.get("resolved_model") or ""))
        )
        if model_downgraded_reason:
            _emit_notice("检测到当前账号未能选中指定模型并回退为 Auto，请确认该账号的 Google Gemini 历史记录（Activity）已开启。")

        upd_meta: dict[str, Any] = {"task_id": task_id}
        for mk in (
            "resolved_model", "resolved_ui_mode", "resolved_thinking_level",
            "ui_mode_fallback_reason", "mode_escalated_reason", "conversation_url", "diag_path",
        ):
            if turn.get(mk):
                upd_meta[mk] = turn[mk]
        if model_downgraded_reason:
            upd_meta["model_downgraded_reason"] = model_downgraded_reason
        if len(upd_meta) > 1:
            gw.update_task(upd_meta)

        if turn.get("status") == "rate_limited":
            return _handle_rate_limited_turn(ctx, cfg, turn, gw)
        if turn.get("status") == "needs_human":
            gw.report_done({"task_id": task_id, "status": "needs_human", "error": turn.get("error", ""), "exit_code": 4})
            return 4
        if turn.get("status") != "completed":
            if exec_mode == "image_gen" and turn.get("soft_refusal"):
                gw.media_guard("soft_failure", reason=str(turn.get("error", "soft_refusal") or "soft_refusal"))
            if exec_mode == "image_gen" and turn.get("error_code") == "no_image_generated":
                raw_img_reply = str(turn.get("reply", "") or "").strip()
                low_img_reply = " ".join(raw_img_reply.lower().split())
                if low_img_reply in ("edit", "download", "download full size", "share", "copy", "more") or (
                    low_img_reply.startswith("you can also:") and "reusable style" in low_img_reply
                ):
                    raw_img_reply = ""
                gw.report_done({
                    "task_id": task_id,
                    "status": "failed",
                    "error_code": "no_image_generated",
                    "error": str(turn.get("error", "未生成有效图片")),
                    "summary": raw_img_reply,
                    "images": [],
                    "image_tool_activated": turn.get("image_tool_activated"),
                    "exit_code": 1,
                })
                return 1
            raise RuntimeError(turn.get("error", "委派执行失败"))

        if exec_mode == "image_gen":
            return _finalize_image_gen_turn(ctx, task, turn, gw, _stderr_progress)
        return _finalize_non_image_turn(ctx, task, turn, gw, _stderr_progress)
    except Exception as exc:
        patch_saved = ""
        if ctx.wt_info is not None:
            try:
                patch_saved = worktree_iso.abort_and_preserve_patch(ctx.wt_info, task_id, RUNTIME_DIR / "reports")
            except Exception as wt_exc:
                _stderr_warn("abort_preserve_patch", wt_exc)
        if patch_saved:
            gw.update_task({"task_id": task_id, "patch_path": patch_saved})
        gw.report_done({"task_id": task_id, "status": "failed", "error": str(exc), "exit_code": 1})
        return 1


def _is_path_within_roots(target: Path, roots: list[str]) -> bool:
    """Return True if target path is inside (or equal to) any allowed_roots entry."""
    try:
        t_res = target.resolve()
    except Exception:
        t_res = target
    for r in roots or []:
        rs = str(r or "").strip()
        if not rs:
            continue
        try:
            rp = Path(rs).resolve()
            if t_res == rp or rp in t_res.parents:
                return True
        except Exception:
            continue
    return False


def is_safe_temp_delegate_root(target: Path) -> bool:
    """Delegate to shared redaction.is_safe_temp_delegate_root: concrete project dir eligible for task-scoped temp pass."""
    return redaction.is_safe_temp_delegate_root(target)


def is_safe_output_dir(target: Path, *, app_dir: Path | None = None) -> bool:
    """Delegate to shared redaction.is_safe_output_dir (blocks system/home/sensitive/.git/app_dir)."""
    return redaction.is_safe_output_dir(target, app_dir=app_dir)


def _build_image_generation_prompt(raw_prompt: str, *, aspect: str = "", style: str = "", no_text: bool = False) -> str:
    """Build a clean, pure image-generation prompt (NEVER injects task_id, nonce, or @WinControl)."""
    parts = [(raw_prompt or "").strip()]
    hints: list[str] = []
    if aspect:
        hints.append(f"画面比例：{aspect}")
    if style:
        hints.append(f"画面风格：{style}")
    if no_text:
        hints.append("画面中不要出现任何文字、水印或字母")
    if hints:
        parts.append("；".join(hints) + "。")
    return "\n".join(p for p in parts if p)


def _resolve_resume_source(
    gw: GatewayClient,
    resume_ref: str,
    cwd_path: Path | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Resolve a task_id or 'last' (scoped by cwd if provided) into a resumable source task dict."""
    ref = (resume_ref or "").strip()
    if not ref:
        return None, "必须指定要续聊的 task_id 或 last。"
    if ref.lower() != "last":
        ok_t, t_res = gw.get_task(ref)
        if not ok_t or not isinstance(t_res, dict) or not t_res.get("task"):
            return None, f"未找到任务记录: {ref}"
        task = t_res["task"]
        conv_url = str(task.get("conversation_url", "") or "").strip()
        if not conv_url or not cdp_driver.extract_conversation_id(conv_url):
            return None, f"任务 {ref} 未记录有效的 conversation_url，无法续聊。"
        return task, ""

    ok_l, l_res = gw.list_tasks()
    if not ok_l or not isinstance(l_res, dict):
        return None, f"查询历史任务列表失败: {l_res}"
    tasks = l_res.get("tasks") if isinstance(l_res.get("tasks"), list) else []
    cwd_norm = str(cwd_path.resolve()).lower() if cwd_path is not None else ""

    def _has_valid_conv(t: dict[str, Any]) -> bool:
        cu = str(t.get("conversation_url", "") or "").strip()
        return bool(cu and cdp_driver.extract_conversation_id(cu))

    def _sort_key(t: dict[str, Any]) -> float:
        return float(t.get("updated_at") or t.get("completed_at") or t.get("created_at") or 0.0)

    candidates = [t for t in tasks if isinstance(t, dict) and _has_valid_conv(t)]
    candidates.sort(key=_sort_key, reverse=True)
    if cwd_norm:
        scoped = [
            t for t in candidates
            if str(t.get("cwd", "") or "").strip().lower() == cwd_norm
            or str(t.get("effective_cwd", "") or "").strip().lower() == cwd_norm
        ]
        if scoped:
            return scoped[0], ""
    if candidates:
        return candidates[0], ""
    return None, "未找到任何带有有效 conversation_url 的历史任务，无法执行 last 续聊。"


def cmd_delegate(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    ok_h, _ = gw.health()
    if not ok_h:
        res = {
            "ok": False,
            "status": "failed",
            "exit_code": 1,
            "error": "WinControl MCP 本地网关未运行，请先启动 WinControl 服务。",
        }
        _print_result(res, args.format)
        return 1

    prompt = (args.task or "").strip()
    if args.task_file:
        prompt = Path(args.task_file).read_text(encoding="utf-8").strip()
    if not prompt:
        res = {"ok": False, "status": "failed", "exit_code": 2, "error": "必须提供 --task 或 --task-file"}
        _print_result(res, args.format)
        return 2

    target_cwd = Path(args.cwd or os.getcwd()).resolve()
    resume_ref = str(getattr(args, "resume", "") or "").strip()
    resume_url = str(getattr(args, "resume_url", "") or "").strip()
    eff_account = args.account or "auto"
    eff_ui_mode = getattr(args, "ui_mode", "inherit") or "inherit"
    eff_thinking = getattr(args, "thinking_level", "inherit") or "inherit"
    eff_preset = getattr(args, "preset", "inherit") or "inherit"
    eff_mode = getattr(args, "mode", "auto") or "auto"
    eff_output_dir = str(getattr(args, "output_dir", "") or "").strip()

    if resume_ref:
        src_task, src_err = _resolve_resume_source(gw, resume_ref, target_cwd if args.cwd else None)
        if src_task is None:
            _print_result({"ok": False, "status": "failed", "exit_code": 2, "error": src_err}, args.format)
            return 2
        resume_url = str(src_task.get("conversation_url", "") or "").strip()
        # Lock source account, image_gen mode, output_dir, and UI mode unless user explicitly forced otherwise
        src_exec = str(src_task.get("execution_mode") or "").strip().lower()
        if src_exec == "image_gen" and eff_mode == "auto":
            eff_mode = "image"
        if not eff_output_dir and src_task.get("output_dir"):
            eff_output_dir = str(src_task.get("output_dir") or "").strip()
        src_acc = str(src_task.get("resolved_account") or src_task.get("account_id") or "").strip()
        if src_acc and eff_account == "auto":
            eff_account = src_acc
        src_ui = str(src_task.get("resolved_ui_mode") or "").strip().lower()
        if src_ui in ("chat", "task") and eff_ui_mode == "inherit":
            eff_ui_mode = src_ui
        src_th = str(src_task.get("resolved_thinking_level") or "").strip().lower()
        if src_th in ("low", "medium", "high") and eff_thinking == "inherit":
            eff_thinking = src_th
        if not args.cwd and src_task.get("cwd"):
            try:
                target_cwd = Path(str(src_task["cwd"])).resolve()
            except Exception:
                pass
        setattr(args, "resume_url", resume_url)

    # Task-scoped temp-pass notice vs disabled/not-global/blocked warning for non-isolated MCP duplex tasks
    allowed_roots = [str(r) for r in (cfg.get("allowed_roots") or []) if str(r).strip()]
    dcfg_pre = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    auto_temp_pass_on = bool(dcfg_pre.get("auto_temp_pass", True))
    caller_agent = str(args.host_agent or "cli").strip().lower()
    caller_global_on = is_global_skill_installed(caller_agent)
    if eff_mode in ("auto", "mcp") and not bool(args.isolate) and allowed_roots:
        if not _is_path_within_roots(target_cwd, allowed_roots):
            try:
                if not auto_temp_pass_on:
                    sys.stderr.write(
                        f"[wincontrol] WARNING: 当前已关闭「自动临时放行当前项目目录」，且 --cwd '{target_cwd}' 不在 allowed_roots 白名单内；"
                        "请在控制台「系统设置」开启该开关，或将该目录加入白名单目录。\n"
                    )
                elif not caller_global_on:
                    sys.stderr.write(
                        f"[wincontrol] WARNING: 当前客户端 ({caller_agent}) 未开启「全局」开关，不会自动临时放行 '{target_cwd}'；"
                        "请在控制台「账号与接入」开启全局开关，或将该目录加入白名单目录。\n"
                    )
                elif is_safe_temp_delegate_root(target_cwd):
                    sys.stderr.write(
                        f"[wincontrol] temp_pass: 已检测到全局开关已开启，本次委派运行期间已临时放行工作区 '{target_cwd}'（任务结束自动收回，不改动全局白名单）。\n"
                    )
                else:
                    sys.stderr.write(
                        f"[wincontrol] WARNING: --cwd '{target_cwd}' 属于系统敏感根目录，不会发放临时通行证且不在 allowed_roots 白名单内；"
                        "请传入具体的工程子目录。\n"
                    )
                sys.stderr.flush()
            except Exception:
                pass

    req_skills = [str(s).strip().lstrip("/") for s in (getattr(args, "skill", None) or []) if str(s).strip()]
    if req_skills:
        skill_prefix = " ".join(f"/{s}" for s in req_skills)
        prompt = f"{skill_prefix}\n请按已安装的 {', '.join(req_skills)} skill 规范执行以下任务：\n{prompt}"

    model_cands = [x.strip() for x in (args.model or "").split(",") if x.strip()]
    ok_c, c_res = gw.create_task({
        "prompt": prompt,
        "cwd": str(target_cwd),
        "host_agent": args.host_agent or "cli",
        "requested_mode": eff_mode,
        "account_id": eff_account,
        "model_candidates": model_cands,
        "session_preset": eff_preset,
        "ui_mode": eff_ui_mode,
        "thinking_level": eff_thinking,
        "allow_write": list(args.allow_write or []),
        "forbid_write": list(args.forbid_write or []),
        "isolate": bool(args.isolate) if eff_mode != "image" else False,
        "base_ref": args.base_ref or "HEAD",
        "export_patch_only": bool(args.export_patch_only),
        "attach_files": list(args.attach or []),
        "verify_cmd": args.verify or "",
        "output_dir": eff_output_dir,
        "filename": str(getattr(args, "filename", "") or "").strip(),
        "aspect": str(getattr(args, "aspect", "") or "").strip(),
        "style": str(getattr(args, "style", "") or "").strip(),
        "no_text": bool(getattr(args, "no_text", False)),
        "no_manifest": bool(getattr(args, "no_manifest", False)),
        "loop_id": str(getattr(args, "loop_id", "") or "").strip(),
        "loop_readonly": bool(getattr(args, "loop_readonly", False)),
        "worker_pid": os.getpid(),
    })
    if not ok_c or not isinstance(c_res, dict) or not c_res.get("task"):
        err_code = str(c_res.get("error", "") or "") if isinstance(c_res, dict) else ""
        err_msg = (c_res.get("message") or err_code or str(c_res)) if isinstance(c_res, dict) else str(c_res)
        exit_c = 2 if err_code == "delegate_disabled" else 1
        _print_result(
            {"ok": False, "status": "failed", "exit_code": exit_c, "error_code": err_code, "error": err_msg},
            args.format,
        )
        return exit_c

    task_id = c_res["task"]["task_id"]
    record_host_verification(
        args.host_agent or "cli",
        source="delegate",
        gateway_online=True,
        delegate_enabled=True,
        task_id=task_id,
    )

    if args.detach:
        worker_cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "_worker",
            "--task-id",
            task_id,
        ]
        if getattr(args, "max_wait_sec", None) is not None:
            worker_cmd.extend(["--max-wait-sec", str(args.max_wait_sec)])
        if getattr(args, "idle_timeout_sec", None) is not None:
            worker_cmd.extend(["--idle-timeout-sec", str(args.idle_timeout_sec)])
        if args.attach_any:
            worker_cmd.append("--attach-any")
        if resume_url:
            worker_cmd.extend(["--resume-url", resume_url])
        for cf in (args.context_file or []):
            worker_cmd.extend(["--context-file", cf])
        proc = subprocess.Popen(
            worker_cmd,
            cwd=str(BASE_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
            close_fds=True,
        )
        gw.update_task({"task_id": task_id, "worker_pid": proc.pid})
        out = {
            "ok": True,
            "detached": True,
            "task_id": task_id,
            "worker_pid": proc.pid,
            "next": f"wincontrol wait {task_id} --format json",
        }
        _print_result(out, args.format)
        return 0

    rc = _execute_worker_task(args, task_id, cfg, gw)
    ok_g, g_res = gw.get_task(task_id)
    report = (g_res.get("report") if ok_g and isinstance(g_res, dict) else None) or {
        "ok": rc == 0,
        "task_id": task_id,
        "exit_code": rc,
    }
    _print_result(report, args.format)
    return int(report.get("exit_code", rc))


def cmd_worker(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    return _execute_worker_task(args, args.task_id, cfg, gw)


def cmd_wait(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    start_m = time.monotonic()
    last_stderr_m = start_m
    deadline = time.time() + max(5.0, float(args.max_wait_sec or 300))
    last_report: dict[str, Any] = {"ok": False, "task_id": args.task_id, "status": "timeout", "exit_code": 1}
    while time.time() < deadline:
        rem = min(20.0, max(1.0, deadline - time.time()))
        ok_w, w_res = gw.wait_once(args.task_id, timeout_sec=rem)
        if not ok_w:
            last_report = {"ok": False, "task_id": args.task_id, "status": "failed", "exit_code": 1, "error": str(w_res)}
            break
        if isinstance(w_res, dict) and w_res.get("report"):
            last_report = w_res["report"]
            if w_res.get("terminal"):
                break
        now_m = time.monotonic()
        if (now_m - last_stderr_m) >= 30.0:
            last_stderr_m = now_m
            try:
                sys.stderr.write(
                    f"[wincontrol] waiting task={args.task_id} elapsed={int(now_m - start_m)}s "
                    f"status={last_report.get('status', 'running')}\n"
                )
                sys.stderr.flush()
            except Exception:
                pass
    if last_report.get("downgraded"):
        sys.stderr.write(
            f"[wincontrol] NOTICE: downgraded to bundle_fallback "
            f"(reason={last_report.get('downgrade_reason', '')}) — {last_report.get('downgrade_message', '')}\n"
        )
    _print_result(last_report, args.format)
    return int(last_report.get("exit_code", 0 if last_report.get("ok") else 1))


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    ok, res = gw.list_tasks()
    if not ok:
        _print_result({"ok": False, "error": str(res)}, args.format)
        return 1
    _print_result(res, args.format)
    return 0


def cmd_harvest(args: argparse.Namespace) -> int:
    """Zero-quota harvest: read latest reply/images from an existing Gemini conversation, or manage 7-day pending media receipts."""
    receipt_store = media_store.MediaReceiptStore(RUNTIME_DIR)
    if bool(getattr(args, "list_pending", False)):
        pending = receipt_store.list_pending(cwd=str(getattr(args, "cwd", "") or ""))
        _print_result({"ok": True, "count": len(pending), "pending_receipts": pending}, args.format)
        return 0
    clear_target = str(getattr(args, "clear_receipt", "") or "").strip()
    if clear_target:
        removed = receipt_store.clear_receipt(clear_target)
        _print_result({"ok": True, "cleared": removed, "target": clear_target}, args.format)
        return 0

    cfg = load_config()
    gw = GatewayClient(cfg)
    req_tid = str(getattr(args, "task_id", "") or "").strip()
    if not req_tid:
        _print_result({"ok": False, "error": "请提供 task_id（或传 --list-pending 查看 7 天待取回收据）"}, args.format)
        return 2
    if req_tid.lower() == "last":
        cwd_hint = Path(args.cwd).resolve() if getattr(args, "cwd", "") else None
        task, err_m = _resolve_resume_source(gw, "last", cwd_hint)
        if task is None:
            _print_result({"ok": False, "task_id": req_tid, "error": err_m}, args.format)
            return 2
        req_tid = str(task.get("task_id", "") or req_tid)
    else:
        ok_t, t_res = gw.get_task(req_tid)
        if not ok_t or not isinstance(t_res, dict) or not t_res.get("task"):
            _print_result({"ok": False, "task_id": req_tid, "error": "未找到该任务记录"}, args.format)
            return 1
        task = t_res["task"]

    conv_url = str(getattr(args, "url", "") or task.get("conversation_url", "") or "").strip()
    if not conv_url:
        _print_result({"ok": False, "task_id": req_tid, "error": "该任务未记录 conversation_url，无法执行零额度拾取"}, args.format)
        return 2

    acc_id = str(task.get("resolved_account") or task.get("account_id") or "")
    accounts = get_accounts(cfg)
    acc = next((a for a in accounts if str(a.get("id", "")) == acc_id or str(a.get("label", "")) == acc_id), accounts[0] if accounts else None)
    if not acc:
        _print_result({"ok": False, "task_id": req_tid, "error": "未找到可用账号配置"}, args.format)
        return 1

    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    ok_ch, ch_msg = _ensure_account_chrome(gw, acc, chrome_path=str(dcfg.get("chrome_path", "") or ""), visible=False)
    if not ok_ch:
        _print_result({"ok": False, "task_id": req_tid, "error": ch_msg}, args.format)
        return 1

    port = int(acc.get("cdp_port", 9222) or 9222)
    tab = cdp_driver.open_or_attach_conversation_tab(port, conv_url)
    is_media_task = str(task.get("execution_mode") or "").strip().lower() == "image_gen" or str(task.get("requested_mode") or "").strip().lower() == "image"
    hv_cwd = Path(str(task.get("cwd") or getattr(args, "cwd", "") or os.getcwd())).resolve()
    hv_out_dir: Path | None = None
    if is_media_task:
        raw_out = str(task.get("output_dir") or dcfg.get("image_output_dir") or "").strip()
        cand = Path(raw_out) if raw_out else (hv_cwd / "outputs" / "wincontrol_images")
        if not cand.is_absolute():
            cand = hv_cwd / cand
        hv_out_dir = cand.resolve(strict=False)
        if not is_safe_output_dir(hv_out_dir, app_dir=BASE_DIR):
            hv_out_dir = (hv_cwd / "outputs" / "wincontrol_images").resolve(strict=False)
    hv = cdp_driver.harvest_gemini_conversation(
        ws_url=str(tab["webSocketDebuggerUrl"]),
        nonce=str(task.get("nonce", "") or ""),
        wait_finish_sec=float(getattr(args, "wait_finish_sec", 60) or 60),
        media_mode=is_media_task,
        output_dir=hv_out_dir,
        filename_stem=str(task.get("filename") or req_tid),
        cwd=hv_cwd,
        expected_aspect=str(task.get("aspect") or ""),
        prefer_full_size=bool(dcfg.get("image_prefer_full_size", True)),
    )
    if not hv.get("ok"):
        _print_result(hv, args.format)
        return int(hv.get("exit_code", 1))

    existing_summary = str(task.get("summary", "") or "").strip()
    full_md = str(hv.get("raw_reply") or hv.get("reply") or "")
    hv_imgs = list(hv.get("images") or []) if is_media_task else None
    manifest_path_str = ""
    if is_media_task and hv_imgs:
        if not bool(task.get("no_manifest", False)) and not bool(getattr(args, "no_manifest", False)) and hv_out_dir is not None:
            try:
                m_path, _ = media_store.update_storyboard_manifest(
                    hv_out_dir,
                    cwd=hv_cwd,
                    task_id=req_tid,
                    images=hv_imgs,
                    prompt_summary=str(task.get("prompt", "") or ""),
                    aspect=str(task.get("aspect") or ""),
                    conversation_url=conv_url,
                )
                manifest_path_str = str(m_path)
            except Exception:
                manifest_path_str = ""
        try:
            receipt_store.mark_harvested(req_tid, images=hv_imgs)
        except Exception as exc:
            _stderr_warn("harvest_mark_harvested", exc)
    hv_summary = existing_summary or str(hv.get("reply", ""))
    if is_media_task and hv_imgs:
        hv_paths = [str(im.get("path", "")) for im in hv_imgs if im.get("path")]
        first_dim = f"{hv_imgs[0].get('width', 0)}x{hv_imgs[0].get('height', 0)}"
        hv_summary = f"已生成 {len(hv_imgs)} 张图片 ({first_dim})，保存至：{', '.join(hv_paths)}"
    gw.report_done({
        "task_id": req_tid,
        "status": "completed",
        "summary": hv_summary,
        "full_markdown": full_md,
        "files_changed": [str(im.get("path", "")) for im in (hv_imgs or []) if im.get("path")] or list(task.get("files_changed") or []),
        "commands_run": list(task.get("commands_run") or []),
        "next_steps": str(task.get("next_steps") or ""),
        "images": hv_imgs,
        "manifest_path": manifest_path_str,
        "exit_code": 0,
    })
    ok_f, f_res = gw.get_task(req_tid)
    report = (f_res.get("report") if ok_f and isinstance(f_res, dict) else None) or hv
    _print_result(report, args.format)
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    """Resume an existing Gemini conversation (follow-up prompt) or zero-quota harvest when no prompt is provided."""
    has_prompt = bool((getattr(args, "task", "") or "").strip() or (getattr(args, "task_file", "") or "").strip())
    if not has_prompt:
        hv_args = argparse.Namespace(
            task_id=args.task_id,
            cwd=getattr(args, "cwd", "") or "",
            url=getattr(args, "url", "") or "",
            wait_finish_sec=getattr(args, "wait_finish_sec", 60) or 60,
            format=getattr(args, "format", "json") or "json",
        )
        return cmd_harvest(hv_args)

    dl_args = argparse.Namespace(
        task=getattr(args, "task", "") or "",
        task_file=getattr(args, "task_file", "") or "",
        cwd=getattr(args, "cwd", "") or "",
        host_agent=getattr(args, "host_agent", "cli") or "cli",
        mode=getattr(args, "mode", "auto") or "auto",
        account=getattr(args, "account", "auto") or "auto",
        model=getattr(args, "model", "") or "",
        preset=getattr(args, "preset", "inherit") or "inherit",
        ui_mode=getattr(args, "ui_mode", "inherit") or "inherit",
        thinking_level=getattr(args, "thinking_level", "inherit") or "inherit",
        skill=list(getattr(args, "skill", None) or []),
        attach=list(getattr(args, "attach", None) or []),
        attach_any=bool(getattr(args, "attach_any", False)),
        context_file=list(getattr(args, "context_file", None) or []),
        isolate=bool(getattr(args, "isolate", False)),
        base_ref=getattr(args, "base_ref", "HEAD") or "HEAD",
        export_patch_only=bool(getattr(args, "export_patch_only", False)),
        allow_write=list(getattr(args, "allow_write", None) or []),
        forbid_write=list(getattr(args, "forbid_write", None) or []),
        verify=getattr(args, "verify", "") or "",
        output_dir=getattr(args, "output_dir", "") or "",
        filename=getattr(args, "filename", "") or "",
        aspect=getattr(args, "aspect", "") or "",
        style=getattr(args, "style", "") or "",
        no_text=bool(getattr(args, "no_text", False)),
        detach=bool(getattr(args, "detach", False)),
        max_wait_sec=getattr(args, "max_wait_sec", None),
        idle_timeout_sec=getattr(args, "idle_timeout_sec", None),
        resume=args.task_id,
        resume_url="",
        format=getattr(args, "format", "json") or "json",
    )
    return cmd_delegate(dl_args)


def cmd_image(args: argparse.Namespace) -> int:
    """Shortcut command for image generation mode (`wincontrol image ...`)."""
    setattr(args, "mode", "image")
    setattr(args, "isolate", False)
    setattr(args, "base_ref", "HEAD")
    setattr(args, "export_patch_only", False)
    setattr(args, "allow_write", [])
    setattr(args, "forbid_write", [])
    setattr(args, "verify", "")
    setattr(args, "context_file", [])
    setattr(args, "skill", [])
    setattr(args, "preset", "inherit")
    setattr(args, "ui_mode", "chat")
    setattr(args, "thinking_level", "inherit")
    return cmd_delegate(args)


def cmd_guard_reset(args: argparse.Namespace) -> int:
    """Reset MediaPacingGuard soft-failure circuit breaker."""
    cfg = load_config()
    gw = GatewayClient(cfg)
    ok, res = gw.media_guard("reset")
    out = res if ok else {"ok": False, "error": res.get("error", "gateway_unreachable") if isinstance(res, dict) else str(res)}
    _print_result(out, getattr(args, "format", "json") or "json")
    return 0 if ok else 1


_CONFIG_SECRET_KEYS = frozenset({
    "bearer_token",
    "cloudflare_tunnel_token",
    "vision_api_key",
    "api_key",
    "client_aliases",
})
_CONFIG_SECRET_PAT = re.compile(r"(token|secret|password|passwd|api_?key|private_?key|credential|cookie)", re.IGNORECASE)
_CONFIG_ALIASES: dict[str, str] = {
    "preset": "delegate.default_session_preset",
    "default_preset": "delegate.default_session_preset",
    "accounts": "delegate.accounts",
    "roots": "allowed_roots",
    "port": "mcp_port",
    "profile": "security_profile",
}


def _sanitize_config_for_cli(obj: Any, *, key_name: str = "") -> Any:
    """Recursively redact all secrets/tokens/credentials from config.json for strictly read-only CLI inspection."""
    if key_name:
        low_k = key_name.strip().lower()
        if low_k in _CONFIG_SECRET_KEYS or _CONFIG_SECRET_PAT.search(low_k):
            if isinstance(obj, dict):
                return {k: "***REDACTED***" for k in obj.keys()}
            return "***REDACTED***"
    if isinstance(obj, dict):
        return {k: _sanitize_config_for_cli(v, key_name=str(k)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_config_for_cli(v) for v in obj]
    return obj


def _flatten_config(obj: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)) and v:
                out.update(_flatten_config(v, p))
            else:
                out[p] = v
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            p = f"{prefix}.{i}" if prefix else str(i)
            if isinstance(v, (dict, list)) and v:
                out.update(_flatten_config(v, p))
            else:
                out[p] = v
    else:
        if prefix:
            out[prefix] = obj
    return out


def _resolve_config_key(cfg: dict[str, Any], key_path: str) -> tuple[bool, Any, str]:
    raw_k = (key_path or "").strip()
    norm_k = _CONFIG_ALIASES.get(raw_k.lower(), raw_k)
    if not norm_k:
        return True, cfg, ""
    parts = [p for p in norm_k.split(".") if p]
    cur: Any = cfg
    for part in parts:
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
                continue
            return False, None, norm_k
        if isinstance(cur, list):
            if part.isdigit():
                idx = int(part)
                if 0 <= idx < len(cur):
                    cur = cur[idx]
                    continue
            matched = next(
                (
                    item for item in cur
                    if isinstance(item, dict)
                    and (str(item.get("id", "")).lower() == part.lower() or str(item.get("label", "")).lower() == part.lower())
                ),
                None,
            )
            if matched is not None:
                cur = matched
                continue
            return False, None, norm_k
        return False, None, norm_k
    return True, cur, norm_k


def cmd_config(args: argparse.Namespace) -> int:
    """Strictly read-only, secret-redacted configuration inspection (`config list` / `config get`)."""
    sub_cmd = str(getattr(args, "config_cmd", "") or "").strip().lower()
    fmt = getattr(args, "format", "json") or "json"
    raw_cfg = load_config()
    safe_cfg = _sanitize_config_for_cli(raw_cfg)

    if getattr(args, "effective", False) and not getattr(args, "raw", False):
        dcfg = safe_cfg.setdefault("delegate", {})
        if isinstance(dcfg, dict):
            dcfg.setdefault("enabled", True)
            dcfg.setdefault("default_session_preset", "balanced")
            dcfg.setdefault("redaction_enabled", True)
            dcfg.setdefault("human_grace_sec", 120)
            dcfg.setdefault("max_output_bytes", 131072)
        safe_cfg.setdefault("security_profile", "L1")
        safe_cfg.setdefault("mcp_port", 8767)
        safe_cfg.setdefault("allowed_roots", [])

    if sub_cmd == "list":
        prefix = str(getattr(args, "prefix", "") or "").strip()
        target_val: Any = safe_cfg
        if prefix:
            ok_p, target_val, resolved_p = _resolve_config_key(safe_cfg, prefix)
            if not ok_p:
                all_keys = sorted(set(list(_flatten_config(safe_cfg).keys()) + list(safe_cfg.keys())))
                sugg = difflib.get_close_matches(prefix, all_keys, n=5, cutoff=0.35)
                _print_result(
                    {"ok": False, "error": f"未找到配置前缀: {prefix}", "did_you_mean": sugg, "exit_code": 2},
                    fmt,
                )
                return 2
            prefix = resolved_p
        if getattr(args, "flat", False):
            flat_map = _flatten_config(target_val, prefix) if isinstance(target_val, (dict, list)) else {prefix: target_val}
            if fmt == "text":
                for k in sorted(flat_map.keys()):
                    print(f"{k} = {json.dumps(flat_map[k], ensure_ascii=False)}")
                return 0
            _print_result({"ok": True, "read_only": True, "redacted": True, "entries": flat_map}, fmt)
            return 0
        _print_result({"ok": True, "read_only": True, "redacted": True, "prefix": prefix, "config": target_val}, fmt)
        return 0

    if sub_cmd == "get":
        key = str(getattr(args, "key", "") or "").strip()
        ok_k, val, resolved_k = _resolve_config_key(safe_cfg, key)
        if not ok_k:
            all_keys = sorted(set(list(_flatten_config(safe_cfg).keys()) + list(safe_cfg.keys()) + list(_CONFIG_ALIASES.keys())))
            sugg = difflib.get_close_matches(key, all_keys, n=5, cutoff=0.35)
            _print_result(
                {"ok": False, "key": key, "error": f"未找到配置项: {key}", "did_you_mean": sugg, "exit_code": 2},
                fmt,
            )
            return 2
        if fmt == "text":
            if isinstance(val, (dict, list)):
                print(json.dumps(val, ensure_ascii=False, indent=2))
            else:
                print(str(val))
            return 0
        _print_result({"ok": True, "read_only": True, "redacted": True, "key": resolved_k, "value": val}, fmt)
        return 0

    _print_result({"ok": False, "error": f"不支持的 config 子命令（仅支持只读 list / get）: {sub_cmd}", "exit_code": 2}, fmt)
    return 2


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    gw_ok, gw_info = gw.health()
    tunnel_ok, tunnel_detail = check_tunnel_online(cfg)
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    chrome_exe = cdp_driver.find_chrome_executable(str(dcfg.get("chrome_path", "") or ""))
    cooldowns = gw.list_cooldowns() if gw_ok else {}

    accounts_report = []
    for acc in get_accounts(cfg):
        rd = cdp_driver.probe_account_readiness(
            acc, tunnel_online=tunnel_ok, public_url=str(cfg.get("public_url", "") or "")
        )
        acc_id = rd["account_id"]
        rd["cooldown_remaining_sec"] = int((cooldowns.get(f"account:{acc_id}") or {}).get("remaining_sec", 0) or 0)
        if rd["downgrade_reason"]:
            _, rd["fix_hint"] = task_bus.DOWNGRADE_REASONS.get(rd["downgrade_reason"], ("", ""))
        accounts_report.append(rd)

    craft_flow_info = media_store.detect_craft_flow_plugin()
    report = {
        "ok": gw_ok and bool(chrome_exe),
        "version": APP_VERSION,
        "gateway": {"online": gw_ok, "url": gw.base_url, "info": gw_info},
        "tunnel": {"online": tunnel_ok, "detail": tunnel_detail},
        "chrome": {"found": bool(chrome_exe), "path": chrome_exe},
        "craft_flow": craft_flow_info,
        "accounts": accounts_report,
    }
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"=== WinControl_MCP v{APP_VERSION} Doctor ===")
        print(f"[{'PASS' if gw_ok else 'FAIL'}] 本地网关: {gw.base_url}")
        print(f"[{'PASS' if tunnel_ok else 'WARN'}] 公网隧道: {tunnel_detail}")
        print(f"[{'PASS' if chrome_exe else 'FAIL'}] 本机浏览器: {chrome_exe or '未找到 Chrome/Edge'}")
        cf_badge = f"已安装 v{craft_flow_info.get('version') or '?'}" if craft_flow_info.get("installed") else "未安装（可选）"
        print(f"[INFO] Craft Flow 本地协同: {cf_badge}")
        for a in accounts_report:
            badge = "MCP 双工就绪" if a["mcp_ready"] else f"仅打包降级 ({a['downgrade_reason']})"
            cdp_tag = "CDP在线" if a["cdp_reachable"] else "CDP未启动"
            print(f"  - 账号 [{a['account_id']}] ({a['label']}): {badge} | {cdp_tag} (:{a['cdp_port']}) | DevMode: {a['devmode_url']}")
            if a.get("fix_hint"):
                print(f"      修复建议: {a['fix_hint']}")
    return 0 if report["ok"] else 1


# ---------------------------------------------------------------------------
# Host-Agent Unified Skill & Rule Installer (v0.3.2 SSOT + Real-Machine Verification)
# ---------------------------------------------------------------------------
def _codex_home() -> Path:
    env_home = os.environ.get("CODEX_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".codex"


def _trae_home() -> Path:
    """Resolve TRAE user data directory (prefers TRAE_HOME, then domestic ~/.trae-cn, then ~/.trae)."""
    env_home = os.environ.get("TRAE_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    home = Path.home()
    cn_dir = home / ".trae-cn"
    intl_dir = home / ".trae"
    if cn_dir.is_dir():
        return cn_dir
    if intl_dir.is_dir():
        return intl_dir
    return cn_dir


def trae_data_folder_name() -> str:
    """Return display folder name for resolved TRAE home (e.g. '.trae-cn' or '.trae')."""
    name = _trae_home().name
    return name if name else ".trae-cn"


def _workbuddy_home() -> Path:
    """Resolve WorkBuddy user data directory (prefers WORKBUDDY_HOME, default ~/.workbuddy)."""
    env_home = os.environ.get("WORKBUDDY_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".workbuddy"


def _write_text_atomic_lf(path: Path, content: str) -> None:
    """Atomically write UTF-8 text with LF newlines (required for cross-client SKILL.md compliance)."""
    fs_atomic.atomic_write_text(path, content, newline="\n", retries=3)


def trigger_syntax_for_agent(agent: str) -> str:
    ag = (agent or "").strip().lower()
    if ag == "codex":
        return f"${SKILL_NAME}"
    return f"/{SKILL_NAME}"


def resume_trigger_syntax_for_agent(agent: str) -> str:
    ag = (agent or "").strip().lower()
    if ag == "codex":
        return f"${RESUME_SKILL_NAME}"
    return f"/{RESUME_SKILL_NAME}"


def loop_trigger_syntax_for_agent(agent: str) -> str:
    ag = (agent or "").strip().lower()
    if ag == "codex":
        return f"${BETA_LOOP_SKILL_NAME}"
    return f"/{BETA_LOOP_SKILL_NAME}"


def detect_host_installed(agent: str) -> bool:
    ag = (agent or "").strip().lower()
    home = Path.home()
    if ag == "antigravity":
        return (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
    if ag == "codex":
        return _codex_home().is_dir() or shutil.which("codex") is not None
    if ag == "claude":
        return (home / ".claude").is_dir() or shutil.which("claude") is not None
    if ag == "cursor":
        return (home / ".cursor").is_dir() or shutil.which("cursor") is not None
    if ag == "trae":
        local_app = Path(os.environ.get("LOCALAPPDATA", "") or (home / "AppData" / "Local"))
        return (
            _trae_home().is_dir()
            or (home / ".trae-cn").is_dir()
            or (home / ".trae").is_dir()
            or (local_app / "Programs" / "Trae CN").is_dir()
            or (local_app / "Programs" / "Trae").is_dir()
            or shutil.which("trae-cn") is not None
            or shutil.which("trae") is not None
        )
    if ag == "workbuddy":
        local_app = Path(os.environ.get("LOCALAPPDATA", "") or (home / "AppData" / "Local"))
        return (
            _workbuddy_home().is_dir()
            or (home / ".workbuddy").is_dir()
            or (local_app / "WorkBuddy").is_dir()
            or (local_app / "Programs" / "WorkBuddy").is_dir()
            or shutil.which("workbuddy") is not None
        )
    return False


def load_host_verifications() -> dict[str, dict[str, Any]]:
    if not HOST_VERIFY_PATH.is_file():
        return {}
    try:
        raw = json.loads(HOST_VERIFY_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k).lower(): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception as exc:
        _stderr_warn("load_host_verifications", exc)
    return {}


def record_host_verification(
    agent: str,
    *,
    source: str = "ping",
    gateway_online: bool = True,
    delegate_enabled: bool = True,
    ready_accounts: int | None = None,
    task_id: str = "",
) -> dict[str, Any]:
    ag = (agent or "cli").strip().lower()
    entry: dict[str, Any] = {
        "agent": ag,
        "last_verified_at": time.time(),
        "source": source,
        "gateway_online": bool(gateway_online),
        "delegate_enabled": bool(delegate_enabled),
        "cli_version": APP_VERSION,
        "skill_version": SKILL_VERSION,
    }
    if ready_accounts is not None:
        entry["ready_accounts"] = int(ready_accounts)
    if task_id:
        entry["last_task_id"] = task_id
    try:
        data = load_host_verifications()
        data[ag] = entry
        _write_text_atomic_lf(HOST_VERIFY_PATH, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except Exception as exc:
        _stderr_warn("record_host_verification", exc)
    return entry


def cmd_ping(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    gw_ok, gw_info = gw.health()
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    delegate_enabled = bool(dcfg.get("enabled", True))
    ready_accounts = 0
    accounts_summary: list[dict[str, Any]] = []
    for acc in get_accounts(cfg):
        port = int(acc.get("cdp_port", 9222) or 9222)
        cdp_ok, _ = cdp_driver.is_cdp_reachable(port)
        if cdp_ok:
            ready_accounts += 1
        accounts_summary.append({
            "id": str(acc.get("id", "")),
            "label": str(acc.get("label", "")),
            "cdp_port": port,
            "cdp_reachable": bool(cdp_ok),
        })

    host_agent = (getattr(args, "host_agent", "") or "cli").strip().lower()
    verify_rec = None
    if gw_ok:
        verify_rec = record_host_verification(
            host_agent,
            source="ping",
            gateway_online=True,
            delegate_enabled=delegate_enabled,
            ready_accounts=ready_accounts,
        )

    try:
        import media_store as _ms_ping  # type: ignore

        cf_info = _ms_ping.detect_craft_flow_plugin()
    except Exception:
        cf_info = {"installed": False, "path": "", "version": ""}

    res = {
        "ok": bool(gw_ok),
        "version": APP_VERSION,
        "skill_version": SKILL_VERSION,
        "host_agent": host_agent,
        "gateway_online": bool(gw_ok),
        "gateway_url": gw.base_url,
        "delegate_enabled": delegate_enabled,
        "ready_accounts": ready_accounts,
        "accounts": accounts_summary,
        "capabilities": {
            "image_gen": True,
            "image_command": "wincontrol image",
            "auto_storyboard_manifest": True,
            "manifest_filename": "storyboard_manifest.json",
            "craft_flow_installed": bool(cf_info.get("installed")),
            "craft_flow_version": str(cf_info.get("version") or ""),
            "craft_flow_mode": "local_only_zero_cost",
            "craft_flow_local_tools": [
                "open_studio",
                "add_layer(autoCutout=false)",
                "update_layers",
                "inspect_svg",
                "edit_svg",
                "build_scene_timeline",
                "caption_video(action=\"burn\")",
                "export_project",
            ],
            "beta_loop_enabled": bool(dcfg.get("beta_loop_enabled", False)),
            "beta_loop_max_rounds": max(1, min(int(dcfg.get("beta_loop_max_rounds", 3) or 3), 20)),
            "beta_loop_max_rounds_limit": 20,
            "beta_loop_max_evidence_rounds_limit": 10,
            "beta_loop_role_mode": (
                str(dcfg.get("beta_loop_role_mode") or "web_readonly").strip().lower()
                if str(dcfg.get("beta_loop_role_mode") or "").strip().lower() in ("web_readonly", "web_lead")
                else "web_readonly"
            ),
            "beta_loop_command": "wincontrol loop",
        },
        "verified_at": verify_rec["last_verified_at"] if verify_rec else 0.0,
        "note": (
            "WinControl 网关连通正常，已在控制台点亮该客户端的「已验证」状态。"
            if gw_ok and delegate_enabled
            else ("WinControl 网关在线，但「省额委派模式」总开关当前为关闭状态。" if gw_ok else "WinControl 本地网关未运行，请先启动 WinControl 服务。")
        ),
    }
    _print_result(res, args.format)
    return 0 if gw_ok else 1


def _render_codex_openai_yaml() -> str:
    return (
        "interface:\n"
        '  display_name: "WinControl 省额委派与生图"\n'
        '  short_description: "通过 WinControl 网关委派 Gemini 任务、生图分镜与 Craft Flow 清单（禁 CUA）"\n'
        f'  default_prompt: "使用 ${SKILL_NAME} 检查本机 WinControl 网关连通性与生图/Craft Flow 协同能力并汇报状态。"\n'
        "policy:\n"
        "  allow_implicit_invocation: true\n"
    )


def _render_codex_resume_openai_yaml() -> str:
    return (
        "interface:\n"
        '  display_name: "WinControl 原会话续聊 / 拾取"\n'
        '  short_description: "复用历史 Gemini Web 会话继续追问，或零额度拾取上次结果"\n'
        f'  default_prompt: "使用 ${RESUME_SKILL_NAME} 零额度拾取最近一次 WinControl 委派结果。"\n'
        "policy:\n"
        "  allow_implicit_invocation: true\n"
    )


def _render_codex_beta_loop_openai_yaml() -> str:
    return (
        "interface:\n"
        '  display_name: "WinControl [Beta] 双脑闭环"\n'
        '  short_description: "本地唯一写者 + Gemini Web 只读参谋多轮闭环（达标提前退出/熔断）"\n'
        f'  default_prompt: "使用 ${BETA_LOOP_SKILL_NAME} 检查 Beta 闭环开关状态并汇报当前可续跑进度。"\n'
        "policy:\n"
        "  allow_implicit_invocation: true\n"
    )


def _render_beta_loop_skill(agent: str, cli_bat: Path) -> str:
    ag = (agent or "antigravity").strip().lower()
    cli_str = str(cli_bat)
    ltrig = loop_trigger_syntax_for_agent(ag)
    wb_frontmatter = (
        'display_name: "WinControl [Beta] 双脑闭环协作"\n'
        'display_name_en: "WinControl Beta Dual-Brain Loop"\n'
        'description_zh: "本地 Agent 与 Gemini Web（只读参谋）围绕同一目标多轮闭环协作，支持断点续跑、提前收敛与防打转熔断。"\n'
        'description_en: "Host-driven multi-round closed-loop collaboration with Gemini Web (read-only advisor), with persistence, early exit, and stagnation breakers."\n'
        if ag == "workbuddy"
        else ""
    )
    trae_cmd_tip = (
        "\n- **TRAE 终端提示**：cmd/bash 终端去掉前导 `& ` 直接执行 `\"<cli_path>\" ...`，不要拼接 `;` / `&&`。\n"
        if ag == "trae"
        else ""
    )
    return (
        "---\n"
        f"name: {BETA_LOOP_SKILL_NAME}\n"
        f"{wb_frontmatter}"
        "description: >-\n"
        f"  {ltrig} / [Beta] WinControl 双脑闭环协作：当用户输入 {ltrig}、要求“开个双脑闭环 / 和 Gemini 网页端多轮闭环开发或审查 / 跑通测试就停 / 续跑上次闭环”时激活。\n"
        "  默认 Web 只读参谋 + 本地唯一写者，支持最大轮数硬控、达标提前收敛与可存续断点续跑。\n"
        "metadata:\n"
        f'  version: "{BETA_LOOP_SKILL_VERSION}"\n'
        f'  managed-by: "{SKILL_MANAGED_BY}"\n'
        f'  host-agent: "{ag}"\n'
        '  channel: "beta"\n'
        "---\n"
        f"# WinControl v{BETA_LOOP_SKILL_VERSION} [Beta] 双脑闭环协作技能 ({ag})\n\n"
        "## 1. 先检查总开关与默认分工（免重启秒停）\n"
        "执行只读自检，确认 `capabilities.beta_loop_enabled` 为 `true`，并读取当前控制台默认分工 `capabilities.beta_loop_role_mode`：\n"
        "```powershell\n"
        f'& "{cli_str}" ping --host-agent {ag} --format json\n'
        "```\n"
        "- 若返回 `beta_loop_enabled: false` 或 HTTP `403 beta_loop_disabled`，**立刻停止**并提示用户在 WinControl 控制台「系统设置 → 自动多轮配合」开启开关，严禁重试或绕过。\n"
        "- **单入口双模式（默认沿用控制台选项，临时可口头切换）**：\n"
        "  - `web_readonly`（**稳妥审查**）：网页端只读出主意、本地 AI 改代码；适合高风险安全审计、架构对抗审查、疑难排障。\n"
        "  - `web_lead`（**省额主力**）：网页端在隔离 `git worktree` 副本中主导读/改/自测，网关锁定测试文件防作弊并本地独立重跑 `--verify` 导出 `.patch`；**必须提供 `--verify`**。适合多文件开发/重构/常规 Bug 修复（**严禁本地先通读源码造成双倍 Token！**）。\n"
        "  - 若默认选了 `web_lead` 但本次任务无验收命令（如纯排查/审查），**自动传 `--role-mode web_readonly`** 退回稳妥审查，勿报错卡住。\n\n"
        "## 2. 发起 / 续跑 / 中止（轮数上限：开发 `1–20` 轮、补证据 `0–10` 轮）\n"
        "1. **省轮一键发起（推荐）**：`--cwd` 请指向实际工程目录；`--step` 合并建档与第 1 轮下发；`--auto-verify` 由 CLI 独立跑测（0 LLM Token）：\n"
        "```powershell\n"
        "# 省额主力（web_lead，务必不要先自己读 src/ 或 tests/）：\n"
        f'& "{cli_str}" loop start --host-agent {ag} --role-mode web_lead --cwd "<真实工程目录>" --goal-file "<goal.md>" --verify "<无转义引号的测试命令>" --auto-accept-on-pass --max-rounds 3 --step --auto-verify --format json\n'
        "# 稳妥审查（web_readonly，省略 --role-mode 则自动沿用控制台默认）：\n"
        f'& "{cli_str}" loop start --host-agent {ag} --cwd "<真实工程目录>" --goal-file "<goal.md>" --max-rounds 3 --step --format json\n'
        "```\n"
        "2. **继续下一轮**（强制锁定原会话；`web_lead` 自动复用同一隔离 worktree；大段日志或跨白名单证据用 `--evidence-file`，**会自动计入补证据轮上限**）：\n"
        "```powershell\n"
        f'& "{cli_str}" loop step <loop_id|last> --summary "<本轮思考或改动摘要>" --auto-verify --format json\n'
        "# 回传大段命令输出或跨白名单证据时（勿写“请定案”，要求逐项核对缺口与反证）：\n"
        f'& "{cli_str}" loop step <loop_id|last> --summary "已回传本轮证据/复测结果，请逐项核对上一轮缺口、未证伪假说与副作用；仍有未闭合项请继续 need_evidence 或 continue" --evidence-file "<evidence.md>" --format json\n'
        "```\n"
        "3. **本地执行后记录客观结果**（`--run-verify` 自动运行 `--verify` 并填退出码、`diff --stat`、越界检查与 `.patch`）：\n"
        "```powershell\n"
        "# 若 Web 返回 need_evidence（不耗开发轮；满额时会保留最后 1 次收口定案轮）：\n"
        f'& "{cli_str}" loop record <loop_id|last> --kind evidence --summary "<补齐的证据摘要>" --format json\n'
        "# 若完成本地修改后自动验收记录：\n"
        f'& "{cli_str}" loop record <loop_id|last> --kind round --run-verify --summary "<本地改动摘要>" --format json\n'
        "```\n"
        "4. **可存续续跑（`/compact` / 新窗口 / 超时 / 人工验证后）**：\n"
        "```powershell\n"
        f'& "{cli_str}" loop status last --format json\n'
        "# 若上次超时且网页已答完：\n"
        f'& "{cli_str}" harvest <last_task_id> --format json\n'
        f'& "{cli_str}" loop sync last --format json\n'
        "# 若上次因人工验证/限流停在 halted_needs_human：\n"
        f'& "{cli_str}" loop resume last --format json\n'
        "```\n"
        "5. **随时中止**：\n"
        "```powershell\n"
        f'& "{cli_str}" loop stop last --reason "user_requested" --format json\n'
        "```\n\n"
        "## 3. 适用边界与铁律\n"
        "- **何时不开闭环**：几十行内单文件明确小改直接本地做更快更省。\n"
        "- **防降质防作弊**：`web_lead` 必须凭本地独立 `verify_exit_code == 0` 且无 `scope_violation` 才算收敛，交付前汇报 `patch_path` 与 `last_diff_stat` 供确认合入。\n"
        "- **严禁硬撑超轮**：只要状态机返回 `converged` / `halted_stagnant` / `halted_max_rounds` / `halted_session_lost` / `halted_needs_human` / `stopped`，立刻停止并汇报每轮证据链与结论。\n"
        "- **零污染既有入口**：普通 `/wincontrol` 保持单次委派，不默认触发闭环。\n"
        "- **自动收口与防绕过**：`web_readonly` 且无 `--verify` 时，只要 Web 明确输出 `converged`（无 P0 且 JSON 合法），状态机会自动收口为 `converged (consensus_only)`；配置了 `--verify` 或处于 `web_lead` 模式时，若未显式开启 `--auto-accept-on-pass`，即使本地测试通过，只要 Web 上一轮不是 `converged`（或仍有 `has_p0`）就**必须交回 Web 二次复核**才算收敛。\n"
        "- **反草率收口与批判复核**：不要在补证据时催 Web“请定案”。收到 Web 结论（哪怕是 `converged`）前，本地应先核对：①上一轮清单是否全采齐；②有没有把推测写成已确认；③有无可低风险实测/复测的动作尚未验证。如有任何缺口，带着反证或复测数据继续发起下一轮。"
        f"{trae_cmd_tip}"
    )


def _render_unified_skill(agent: str, cli_bat: Path) -> str:
    ag = (agent or "antigravity").strip().lower()
    cli_str = str(cli_bat)
    trig = trigger_syntax_for_agent(ag)
    rtrig = resume_trigger_syntax_for_agent(ag)
    wb_frontmatter = (
        'display_name: "WinControl 省额委派"\n'
        'display_name_en: "WinControl Delegate"\n'
        'description_zh: "通过本机 WinControl_MCP 网关委派重度任务或零积分生图/出分镜，自动维护 Craft Flow 分镜清单 storyboard_manifest.json（等待期间 0 宿主 Token）。"\n'
        'description_en: "Delegate heavy tasks or generate lossless images/storyboards with auto storyboard_manifest.json for Craft Flow via local WinControl_MCP gateway."\n'
        if ag == "workbuddy"
        else ""
    )
    if ag == "codex":
        host_note = (
            "\n- **严禁误触 Codex Computer Use（重要红线）**：本技能是通过本机命令行网关 `wincontrol.bat` 驱动 Gemini Web，**绝对禁止**调用 Codex 内置的 `computer-use` / `@oai/sky` 去截图、查看、点击 WinControl 控制台窗口或操作浏览器下载图片！无论用户输入 `$wincontrol` 还是 `/wincontrol`（含出图需求），都必须且仅允许直接执行下方的 `wincontrol.bat` 命令。\n"
            "- **Codex 出图与沙箱落盘规范**：在 Codex 中执行出图时，**必须**通过 `--output-dir \"<当前工程内相对路径>\"`（如 `assets/storyboard`）让图片直落盘到当前工作区内，这样你无需跨沙箱审批即可直接 `view_image` 或引用；长出图提示词请先写入 UTF-8 文件再传 `--task-file`。\n"
            "- **Codex 生效范围**：Codex 仅在**新聊天（新线程）**中扫描加载新安装的技能（旧会话无法识别刚开启的技能，请开新聊天输入 `$wincontrol 自检` 验证）。\n"
        )
    elif ag == "trae":
        host_note = (
            "\n- **TRAE 合规与审批提示**：本技能同时适用于 TRAE Agent 窗口与 IDE 窗口（可在对话中直接输入 `/wincontrol` 或口头说明“用 wincontrol 技能”触发；续聊或零额度拾取请使用 `/wincontrol-resume`）。若 TRAE 处于「手动审批」模式，首次运行 `wincontrol.bat` 时按弹窗放行即可，严禁绕过审批或直接访问 TRAE/WinControl 内部文件。\n"
            "- **TRAE 沙箱、出图直落盘与隔离分支协作规范**：出图任务请务必传 `--output-dir \"<当前工程内相对路径>\"` 让图片直落盘至工程目录，直接消费 stdout JSON 中的 `images[]`，且**出图严禁传 `--isolate`**。代码改造使用 `--isolate` 时，工作树位于 `%LOCALAPPDATA%\\WinControl_MCP\\worktrees`，完成后直接在原工程执行 `git cherry-pick <commit_sha>` 或 `git apply <patch_path>`。\n"
            "- **TRAE 终端命令写法**：PowerShell 终端使用 `& \"<cli_path>\" ...`；若当前终端为 cmd 或 Git Bash，去掉前导 `& ` 直接执行 `\"<cli_path>\" ...`，且**不要**与 `;` / `&&` / 重定向链拼接，避免触发高危命令审批。\n"
        )
    elif ag == "workbuddy":
        host_note = (
            "\n- **WorkBuddy 工作区与出图防呆铁律**：WorkBuddy 默认会话目录（`~/WorkBuddy/<timestamp>/`）**不是 Git 仓库**。代码改造委派时 `--cwd` **必须**传实际工程目录，严禁把默认会话目录传给 `--isolate`；灵感单图/出图任务可直落盘至工程 `--output-dir` 或 `~/WorkBuddy/<timestamp>/outputs/`，且**严禁传 `--isolate`**。\n"
            "- **WorkBuddy 合规边界**：仅通过本技能调用 `wincontrol.bat`，绝不触碰 `~/.workbuddy/` 下的 `buddy-skill-store`、sqlite、凭据或迁移标记文件。\n"
        )
    elif ag == "antigravity":
        host_note = (
            "\n- **Antigravity 出图与 TTFT 保护规范**：当用户明确要求用 `/wincontrol` 出图时，优先走 `wincontrol image` 直落盘至当前工程 `--output-dir`（默认自动维护 `storyboard_manifest.json`）；批量分镜出图后优先消费 stdout JSON 的 `images[]`（路径、分辨率、`aspect_match`）与 `manifest_path` 并输出可点击 `file://` 链接，**切勿**在 >150k token 主会话中把全量分镜图逐张 `read_file` 塞入上下文（批量视觉抽检请委派只读子代理）。\n"
            "- **Craft Flow 纯本地后期协同（零积分 / 零付费 API / 零未签名 UIA）**：若本机已安装 `craft-flow` 插件（`craft-flow_studio` MCP），在用户要求做分镜画布排版、SVG 改字或时间线粗剪 MP4 时，直接读取 `storyboard_manifest.json`，**仅允许调用纯本地零费工具**：`open_studio`、`add_layer(autoCutout=false)`、`update_layers`、`inspect_svg`、`edit_svg`、`build_scene_timeline`、`caption_video(action=\"burn\")`、`export_project`。\n"
            "  - **3 条协同硬红线**：① **严禁静默调用付费 API 工具**（`add_layer(autoCutout=true)` / `extract_layers` / `generate_layered_svg` / `polish_project` / `generate_audio` / `generate_video` / `caption_video(action=\"transcribe\")`），除非用户明确确认付费；② **严禁调用 `studio_*` 内部专用工具或绕过 Flow 查价确认**；③ 出图超时或中断后**严禁重复出图补下载**，先执行 `& \"" + cli_str + "\" harvest --list-pending --format json` 零额度拾取 7 天内待取回作品。\n"
        )
    elif ag == "claude":
        host_note = (
            "\n- **Claude Code 出图直落盘规范**：出图任务务必通过 `--output-dir \"<项目内相对路径>\"` 直落盘到项目目录（避免跨目录读取 `.runtime/` 触发权限确认）；批量分镜先核验 JSON 尺寸与 `aspect_match`，仅对关键帧或异常帧按需 `Read`。\n"
        )
    else:
        host_note = ""

    desc_extra = "、/wincontrol（CLI 网关，严禁使用 Computer Use 抓窗口）" if ag == "codex" else ""
    if ag == "antigravity":
        skill_desc = (
            f"  {trig} / WinControl 省额委派与生图/Craft Flow 协同：当用户提到 {trig}、WinControl、winmcp、winworkmcp、省额委派、委派给 Gemini、交给 Gemini 做，\n"
            "  或需要连续参考图分镜、原会话局部改图、2K+ 无损原图直落盘、省 Antigravity 额度批量出图、以及为 Craft Flow 纯本地画布/SVG/时间线准备带 storyboard_manifest.json 的分镜素材时立即激活。\n"
        )
        image_routing_matrix = (
            "## 1.5 🎨 生图与 Craft Flow 纯本地协同决策矩阵（何时调用 / 何时不调用）\n"
            "- **核心原则**：生图统一走 `wincontrol image`（合规 Gemini Web 通道、零 Flow 积分、自动写入 `<output_dir>/storyboard_manifest.json`），Craft Flow 仅用于**纯本地零费后期**（画布排版 / SVG 改字 / 时间线粗剪 MP4），**绝不**触发 Craft Flow 的未签名 `flow-ui.exe` RPA 或静默调用付费 API。\n"
            "| 用户诉求 | 首选方式 | 关键动作 |\n"
            "| :--- | :--- | :--- |\n"
            "| 显式 `/wincontrol` 出图、多镜连续分镜（需 `--attach` 保持人设/画风一致）、原会话局部改图（`resume`）、批量出图省额度、2K+ 无损原图直落盘、或为 Craft Flow 准备分镜素材 | **`wincontrol image`** | 传 `--output-dir` + `--filename` + `--aspect`；若后续要在 Craft Flow 加字/排版，追加 `--no-text` 出纯底图 |\n"
            "| 已有本地图片或 `storyboard_manifest.json`，需要分层画布排版、SVG 改字、时间线粗剪 MP4、烧录字幕 | **Craft Flow 纯本地零费工具**（需本机已装 `craft-flow` 插件） | 读取 `storyboard_manifest.json`，仅调用 `open_studio`、`add_layer(autoCutout=false)`、`update_layers`、`inspect_svg`、`edit_svg`、`build_scene_timeline`、`caption_video(action=\"burn\")`、`export_project` |\n"
            "| 仅需 1 张快速独立配图/UI 占位图，不涉及分镜/参考图接力/Craft Flow，且用户未要求走 WinControl | **Antigravity 原生 `image-generator`** | 零外部依赖、单步最快 |\n"
            "| 架构图 / 流程图 / 时序图 / 数据图表 / 纯代码矢量图标 | **直接写 Mermaid / SVG / 代码** | 无需调用生图模型 |\n\n"
        )
    else:
        skill_desc = (
            f"  {trig} / WinControl 省额委派与合规生图：当用户提到 {trig}{desc_extra}、WinControl、winmcp、winworkmcp、省额委派、委派给 Gemini、交给 Gemini 做，\n"
            f"  或要求画图、生图、生成图片、做海报、画封面、出分镜、配图、参考图改图、制作 Craft Flow 分镜素材时（即使未显式输入 {trig}）立即激活。\n"
            "  通过本机 WinControl_MCP CLI 网关驱动 Gemini Web 执行重度任务或零积分无损出图（自动维护 storyboard_manifest.json，等待期间 0 宿主 Token）。\n"
        )
        image_routing_matrix = (
            "## 1.5 🎨 生图与 Craft Flow 分镜协同决策矩阵（何时调用 / 何时不调用）\n"
            "- **✅ 应当主动调用 `wincontrol image`（无需等用户敲 `{trig}`）**：\n"
            "  - 当前宿主无原生高质量生图能力。只要用户要求**画图、生图、生成海报/封面/插画/产品配图、多镜分镜、参考图一致性出图、原会话局部改图、或为 Craft Flow 生成分镜素材**，**直接调用下方 `wincontrol image`**（严禁回复“无法生成图片”、严禁画简陋 ASCII 敷衍、严禁调用桌面截图/Computer Use 点击浏览器）。\n"
            "  - **与 Craft Flow 零风险接力**：`wincontrol image` 默认在 `--output-dir` 下自动原子维护 `storyboard_manifest.json`。若图片后续要放进 Craft Flow 画布加文字/改字或做时间线粗剪，主动追加 `--no-text` 生成无字纯底图，并用统一 `--output-dir` + 递增 `--filename`（如 `shot_01`、`shot_02`）+ `--attach <上镜或人设图>` 保持画风一致；完成后告知用户 `manifest_path`，提示可在 Antigravity 侧边栏打开 Craft Flow 纯本地画布/SVG/时间线直接导入排版与粗剪（绝不触发 Craft Flow 未签名 `flow-ui.exe` 或付费 API）。\n"
            "  - **零额度防重复兜底**：若出图超时或中断，**严禁重复出图**，先执行 `& \"" + cli_str + "\" harvest --list-pending --format json` 零额度取回 7 天内已生成的作品。\n"
            "- **⛔ 不应调用 `wincontrol image`**：\n"
            "  - 架构图/流程图/数据图表/简单 UI 矢量图标（直接写 Mermaid / SVG / 代码）。\n"
            "  - 网关返回 `403` / `delegate_disabled`（用户关了省额委派总开关）或无就绪账号时，直接如实提示用户开启，严禁绕过网关。\n\n"
        ).replace("{trig}", trig)
    return (
        "---\n"
        f"name: {SKILL_NAME}\n"
        f"{wb_frontmatter}"
        "description: >-\n"
        f"{skill_desc}"
        "metadata:\n"
        f'  version: "{SKILL_VERSION}"\n'
        f'  managed-by: "{SKILL_MANAGED_BY}"\n'
        f'  host-agent: "{ag}"\n'
        "---\n"
        f"# WinControl v{SKILL_VERSION} 统一省额委派与生图协同技能 ({ag})\n\n"
        "## 1. 触发原则（明确点名必委派 + 生图主动路由 + 重任务按需）\n"
        f"- **显式点名无条件走网关**：只要用户输入 `{trig}`，或口语提到 `WinControl` / `winmcp` / `winworkmcp` / `省额委派` / `交给 Gemini`，**无论任务大小一律走下方网关命令委派**，严禁以“任务简单”为由擅自本地处理。\n"
        "- **重度任务按需委派**：面对跨多文件代码审查、深度架构评估、长文档/PDF/截图分析、大规模重构（配合 `--isolate`）时可主动调用；日常 1~2 步简单本地修改保留在原生执行。\n"
        "- **免重启秒停纪律**：若执行命令返回 HTTP `403` 或 `delegate_disabled`（用户在控制台关闭了「省额委派模式」总开关），**立即停止委派并回归本地原生处理，严禁重试或要求重启客户端**。\n\n"
        f"{image_routing_matrix}"
        "## 2. 反绕过红线（严禁违规直连）\n"
        "- **绝对禁止**直接 `import server`、调用 `WinControl_MCP` 源码内部函数、直接读取 `config.json` 中的凭据，或自己写本地脚本冒充 WinControl 网关执行。\n"
        f"- 如需查看当前允许目录或策略配置，请使用只读脱敏命令：`& \"{cli_str}\" config list --format json` 或 `& \"{cli_str}\" config get allowed_roots --format json`。\n"
        f"- 所有委派与自检**必须且仅允许**通过下方官方 CLI 入口 `& \"{cli_str}\"` 完成。\n\n"
        "## 3. 自检连通性（用户要求自检 / ping / 测试连通时）\n"
        "执行以下只读命令，并原样向用户汇报 `gateway_online`、`delegate_enabled` 与 `ready_accounts`：\n"
        "```powershell\n"
        f'& "{cli_str}" ping --host-agent {ag} --format json\n'
        "```\n\n"
        "## 4. 标准委派调用范式（0-Token-Wait，严禁循环轮询）\n"
        "1. 将较长任务说明写入 UTF-8 临时文件（如 `task.md`），避免 Windows PowerShell 引号转义问题。\n"
        "2. 执行单次命令（等待期间由宿主后台自动唤醒，0 Token 消耗；建议将后台通知超时 `NotificationTimeoutSeconds` 设为 **`300`（Chat）~ `480`（Task）**，运行期间进度心跳会自动输出到 `stderr` 任务日志 `[wincontrol] ...`，期间切勿反复轮询 `ping` / `--help` / `manage_task`）：\n"
        "```powershell\n"
        f'& "{cli_str}" delegate --host-agent {ag} --cwd "<工作区路径>" --task-file "<task.md>" --mode auto --format json\n'
        "```\n"
        "3. **尊重控制台默认模式**：默认**不要**传 `--preset` / `--ui-mode` / `--thinking-level`，直接服从 WinControl 控制台当前配置的策略档位（默认智能平衡：常规走 `Chat · 4 Neon High`，附件/隔离改码走 `Task · 4 Neon`）；仅当用户口头点名“用 Task 模式”或“用 High/Medium/Low”时再按需追加对应覆写参数。\n"
        "4. **隔离与只读审查分工**：代码改造型任务推荐加 `--isolate`（外部 `git worktree` 隔离）或 `--allow-write \"src/**\"`；**纯只读代码审查/未提交 diff 分析严禁加 `--isolate`**（因为 worktree 仅含 `HEAD` 提交且在受限沙箱下可能触发只读拦截），直接在原工程目录执行只读委派即可。\n"
        f"5. **原会话续聊与零额度拾取**：若需针对刚完成的任务继续追问，请使用 `{rtrig}` 或 `& \"{cli_str}\" resume <task_id|last> --task-file \"<followup.md>\" --format json`；若仅需零额度拾取结果，直接运行 `& \"{cli_str}\" resume <task_id|last> --format json`（或 `& \"{cli_str}\" harvest <task_id> --format json`），切勿盲目重跑。\n"
        "6. **出图优化模式（文生图 / 参考图生图 / 连续分镜）**：当用户要求用 WinControl 出图、画分镜或改图时，直接调用 `image` 子命令（自动走 Chat + Create image 原生生图通道、拟人节奏防软拒答、三轨无损原图直落盘至工程目录，并返回 `images[]` 元数据）：\n"
        "```powershell\n"
        f'& "{cli_str}" image --host-agent {ag} --cwd "<工作区路径>" --output-dir "outputs/storyboard" --filename "shot_01" --aspect "16:9" --task-file "<prompt.md>" --format json\n'
        f'# 带人设/风格参考图出下一镜（可重复传 --attach）：\n'
        f'& "{cli_str}" image --host-agent {ag} --cwd "<工作区路径>" --output-dir "outputs/storyboard" --filename "shot_02" --aspect "16:9" --attach "<ref.png>" --task-file "<prompt2.md>" --format json\n'
        f'# 原会话局部改图（自动继承 image 模式与 output_dir）：\n'
        f'& "{cli_str}" resume <task_id|last> --host-agent {ag} --cwd "<工作区路径>" --filename "shot_01_v2" --task "把光线改为温暖黄昏" --format json\n'
        "```\n"
        "7. **强制透明汇报与省 Token 读报告**：每次委派完成后向用户汇报 `task_id`、`execution_mode`、`ui_mode`、`thinking_level`、`downgraded`（出图任务汇报 `images[]` 的本地路径与分辨率）；若 `\"downgraded\": true` 或存在 `mode_escalated_reason` / `ui_mode_fallback_reason`，必须如实说明。查看报告时遵循 `report_read_hint`（`short_report_read_full` 一次读完，避免重复切片）。\n"
        "8. **退出码规范**：`0`=成功（优先读 `summary` / `images[]` 或按需读 `report_path`）；`4`=`needs_human`（提示用户在 WinControl 控制台点击「一键置顶浏览器窗口」完成登录/授权）；`15`=`rate_limited`（尊重冷却或按 `next_steps` 切备用账号接力；若触发媒体熔断可运行 `guard-reset`）。"
        f"{host_note}"
    )


def _render_resume_skill(agent: str, cli_bat: Path) -> str:
    ag = (agent or "antigravity").strip().lower()
    cli_str = str(cli_bat)
    rtrig = resume_trigger_syntax_for_agent(ag)
    wb_frontmatter = (
        'display_name: "WinControl 原会话续聊 / 拾取"\n'
        'display_name_en: "WinControl Resume & Harvest"\n'
        'description_zh: "复用历史 Gemini Web 会话继续追问，或不带追问时零额度拾取上次委派结果。"\n'
        'description_en: "Continue an existing Gemini Web conversation with follow-up prompts, or zero-quota harvest the latest reply."\n'
        if ag == "workbuddy"
        else ""
    )
    trae_cmd_tip = (
        "\n- **TRAE 终端提示**：cmd/bash 终端去掉前导 `& ` 直接执行 `\"<cli_path>\" ...`，不要拼接 `;` / `&&`。\n"
        if ag == "trae"
        else ""
    )
    return (
        "---\n"
        f"name: {RESUME_SKILL_NAME}\n"
        f"{wb_frontmatter}"
        "description: >-\n"
        f"  {rtrig} / WinControl 续聊与拾取：当用户输入 {rtrig}、要求“继续刚才的 Gemini 会话 / 接着追问 / 拾取上次委派结果 / harvest / resume”时激活。\n"
        "  在原 Gemini Web 会话中继续追问（锁定原账号与会话 ID，绝不静默新开对话），或不带追问内容时零额度拾取上次结果。\n"
        "metadata:\n"
        f'  version: "{SKILL_VERSION}"\n'
        f'  managed-by: "{SKILL_MANAGED_BY}"\n'
        f'  host-agent: "{ag}"\n'
        "---\n"
        f"# WinControl v{SKILL_VERSION} 原会话续聊与零额度拾取技能 ({ag})\n\n"
        "## 1. 适用场景\n"
        "- **原会话追问**：用户想在上一次（或指定 `task_id` 的）Gemini Web 会话基础上继续追问、补充要求或深入审查。\n"
        "- **零额度拾取（Harvest）**：上次任务超时或被中断，但 Gemini 网页端已经回答完毕，希望零额度直接把结果读回本地。\n\n"
        "## 2. 标准调用命令（严禁绕过网关）\n"
        "1. 若不确定 `task_id`，先查队列状态（也可直接传 `last` 自动匹配当前工作区最近一次有效会话）：\n"
        "```powershell\n"
        f'& "{cli_str}" status --format json\n'
        "```\n"
        "2. **原会话继续追问**（先将追问内容写入 UTF-8 文件 `followup.md`）：\n"
        "```powershell\n"
        f'& "{cli_str}" resume last --host-agent {ag} --cwd "<工作区路径>" --task-file "<followup.md>" --format json\n'
        "```\n"
        "3. **零额度拾取上次结果**（不传 `--task` / `--task-file` 即自动零额度拾取）：\n"
        "```powershell\n"
        f'& "{cli_str}" resume last --cwd "<工作区路径>" --format json\n'
        "```\n\n"
        "## 3. 安全护栏\n"
        "- **绝不静默新开对话**：若原会话 ID 校验不匹配或原会话仍在生成中，CLI 会明确报错中止，绝不消耗新会话额度静默重开。\n"
        "- **出图会话自动继承**：若源任务为 `image_gen` 出图任务，续聊改图或不带提示词的零额度拾取均自动继承 `image` 模式与原 `output_dir`，并把新图无损落盘返回 `images[]`。\n"
        f"- **严禁直读 `config.json`**：如需查看配置，请使用 `& \"{cli_str}\" config list --format json` 或 `config get <key>`。\n"
        "- 完成后同样必须向用户透明汇报 `task_id`、`execution_mode`、`ui_mode`、`thinking_level` 与 `downgraded`。"
        f"{trae_cmd_tip}"
    )


def _render_rule(agent: str, cli_bat: Path, scope: str = "project") -> str:
    ag = (agent or "antigravity").strip().lower()
    cli_str = str(cli_bat)
    if (scope == "global" and ag in ("antigravity", "codex", "claude", "trae", "workbuddy")) or ag == "trae":
        return _render_unified_skill(ag, cli_bat)

    if ag == "antigravity":
        return f"""---
trigger: model_decision
description: WinControl v{SKILL_VERSION} 省额委派与生图/Craft Flow 协同规则：当用户提到 WinControl/winmcp/省额委派、遇重度多文件任务，或需要连续参考图分镜/原会话改图/Craft Flow 分镜素材时，通过 wincontrol CLI 派单至 Gemini Web。
---
<!-- wincontrol-version: {SKILL_VERSION}; managed-by: {SKILL_MANAGED_BY} -->
# WinControl v{SKILL_VERSION} 省 Token 双工委派与生图协同规则 (Antigravity 项目级)

## 触发与生图分流铁律
- **明确指令必委派**：用户提到「省额委派」「委派给 Gemini」「WinControl」「winmcp」「winworkmcp」时，无论任务大小一律走下方网关命令委派。
- **生图与 Craft Flow 协同分流**：连续分镜（`--attach`）、原会话改图（`resume`）、省额度批量出图或需生成 `storyboard_manifest.json` 给 Craft Flow 本地画布/SVG/时间线使用时，走 `wincontrol image`（需后期加字加 `--no-text`）；仅 1 张独立快图走原生 `image-generator`；Craft Flow 仅允许调用纯本地零费工具（`open_studio` / `add_layer(autoCutout=false)` / `edit_svg` / `build_scene_timeline` / `caption_video(action="burn")` / `export_project`），严禁静默调付费 API 或未签名 UIA。
- **严禁绕过网关**：绝对禁止 `import server`、读取 `config.json` 或用本地脚本冒充 WinControl 网关执行。
- **免重启秒停**：若命令返回 `403` / `delegate_disabled`（用户在控制台关掉了总开关），立即停止委派并回归本地处理，严禁重试。

## 自检与标准调用范式（严禁循环轮询）
```powershell
# 自检连通性（含 capabilities.image_gen 与 craft_flow_installed）
& "{cli_str}" ping --host-agent antigravity --format json

# 委派任务（较长提示词请先写入 UTF-8 文件 task.md；后台通知超时建议设为 300~480 秒）
& "{cli_str}" delegate --host-agent antigravity --cwd "<工作区路径>" --task-file "<task.md>" --mode auto --format json

# 合规生图与 Craft Flow 分镜清单自动维护（默认写 <output_dir>/storyboard_manifest.json）
& "{cli_str}" image --host-agent antigravity --cwd "<工作区路径>" --output-dir "outputs/storyboard" --filename "shot_01" --aspect "16:9" --task-file "<prompt.md>" --format json
```
- **尊重控制台默认模式**：默认**不要**传 `--preset` / `--ui-mode` / `--thinking-level`，直接沿用控制台热切换的策略档位（仅在用户明确指定时覆盖）。
- 改造型任务建议追加 `--isolate` 或 `--allow-write "src/**"`. 出图任务严禁加 `--isolate`。
- 必须汇报 `task_id`、`execution_mode`、`ui_mode`、`thinking_level`（出图汇报 `images[]` 与 `manifest_path`）；若 `"downgraded": true` 或存在 `mode_escalated_reason` / `ui_mode_fallback_reason`，**必须**如实说明；读报告遵循 `report_read_hint`（`short_report_read_full` 一次读完）。
- 退出码：`0`=成功；`4`=`needs_human`；`15`=`rate_limited`。
"""

    if ag == "cursor":
        return f"""---
description: WinControl v{SKILL_VERSION} Gemini Web delegation & image generation rule (trigger on WinControl/winmcp/省额委派, heavy tasks, or image/poster/storyboard/Craft Flow asset requests)
alwaysApply: false
---
<!-- wincontrol-version: {SKILL_VERSION}; managed-by: {SKILL_MANAGED_BY} -->
# WinControl v{SKILL_VERSION} Gemini Web Delegation & Image Studio (Cursor)

- When the user mentions `WinControl`, `winmcp`, `winworkmcp`, `省额委派`, or asks to delegate to Gemini Web, ALWAYS delegate via the CLI below regardless of task size.
- **Image / Storyboard / Craft Flow Assets**: Whenever the user asks to generate images, posters, covers, or storyboard frames (even without mentioning WinControl), call `wincontrol image` with `--output-dir` inside the project (never `--isolate`); it auto-maintains `storyboard_manifest.json` for zero-cost local Craft Flow canvas/SVG/timeline editing (add `--no-text` for text-free backgrounds). Skip for code diagrams (Mermaid/SVG).
- **No bypass**: Never `import server`, read `config.json` secrets, or emulate the gateway locally.
- **Instant kill-switch**: If HTTP `403` / `delegate_disabled` is returned, stop delegating immediately and handle locally.

```powershell
& "{cli_str}" ping --host-agent cursor --format json
& "{cli_str}" delegate --host-agent cursor --cwd "<workspace>" --task-file "<task.md>" --mode auto --format json
& "{cli_str}" image --host-agent cursor --cwd "<workspace>" --output-dir "assets/storyboard" --filename "shot_01" --aspect "16:9" --task-file "<prompt.md>" --format json
```

- Always report `task_id`, `execution_mode`, and any `"downgraded": true` (`downgrade_reason` + `fix_hint`), plus `images[]` and `manifest_path` for image jobs.
- Exit codes: `0` success, `4` needs human approval/login, `15` rate limited.
"""

    if ag == "codex":
        return f"""<!-- WINCONTROL-DELEGATE:START -->
<!-- wincontrol-version: {SKILL_VERSION}; managed-by: {SKILL_MANAGED_BY} -->
## WinControl v{SKILL_VERSION} Gemini Web Delegation & Image Generation (Codex CLI)

Offload heavy repo analysis, multimodal inspection (`--attach`), isolated refactoring (`--isolate`), or **image / poster / storyboard generation (auto-writing `storyboard_manifest.json` for Craft Flow local canvas/SVG/timeline)** to Gemini Web via WinControl with **0 host tokens spent waiting**:
- Trigger immediately whenever the user mentions `$wincontrol` / `/wincontrol` / `WinControl` / `winmcp` / `省额委派` / `委派给 Gemini`, **OR** asks to draw/generate images, posters, covers, storyboards, or Craft Flow assets (never reply "I cannot generate images" and **NEVER** invoke Codex `computer-use` / `@oai/sky` to screenshot or click browsers).
- Skip `wincontrol image` for pure code diagrams (Mermaid/SVG). Add `--no-text` if the image will receive text/SVG overlays in Craft Flow later; never pass `--isolate` on image jobs.

```powershell
# Self-check (returns capabilities.image_gen & craft_flow_installed)
& "{cli_str}" ping --host-agent codex --format json
# PowerShell-safe delegation (write long prompts to a UTF-8 file first)
& "{cli_str}" delegate --host-agent codex --cwd "<repo_path>" --task-file "<task.md>" --mode auto --isolate --format json
# Lossless image / storyboard generation (saves into project & updates storyboard_manifest.json)
& "{cli_str}" image --host-agent codex --cwd "<repo_path>" --output-dir "assets/storyboard" --filename "shot_01" --aspect "16:9" --task-file "<prompt.md>" --format json
```

- **No bypass**: Never `import server`, read `config.json` secrets, or run local scripts pretending to be WinControl.
- **Instant kill-switch respect**: If the gateway returns `403` / `delegate_disabled`, immediately stop delegating and handle the task locally without retrying.
- **Mandatory downgrade transparency**: Report `task_id`, `execution_mode`, and if `"downgraded": true`, clearly surface `downgrade_reason` and `fix_hint` (for image jobs, report `images[]` and `manifest_path`).
- Exit codes: `0` = completed (`<= 3 KiB` JSON report), `4` = `needs_human`, `15` = `rate_limited`.
<!-- WINCONTROL-DELEGATE:END -->
"""

    return f"""<!-- WINCONTROL-DELEGATE:START -->
<!-- wincontrol-version: {SKILL_VERSION}; managed-by: {SKILL_MANAGED_BY} -->
## WinControl v{SKILL_VERSION} Universal Gemini Web Delegation & Image Generation ({ag})

Offload heavy code review, document/image analysis (`--attach`), isolated edits (`--isolate`), or **image / poster / storyboard generation (auto-writing `storyboard_manifest.json` for Craft Flow local canvas/SVG/timeline)** to Gemini Web at 0 host wait tokens (trigger on `WinControl` / `winmcp` / `省额委派`, or whenever the user asks to generate images/posters/storyboards/Craft Flow assets; skip for Mermaid/SVG code diagrams; never pass `--isolate` for images):

```powershell
& "{cli_str}" ping --host-agent {ag} --format json
& "{cli_str}" delegate --host-agent {ag} --cwd "<workspace>" --task-file "<task.md>" --mode auto --format json
& "{cli_str}" image --host-agent {ag} --cwd "<workspace>" --output-dir "assets/storyboard" --filename "shot_01" --aspect "16:9" --task-file "<prompt.md>" --format json
```

- Never `import server` or bypass the WinControl gateway locally.
- If the gateway returns `403` / `delegate_disabled`, immediately fall back to normal local execution without retrying.
- Always surface `task_id`, `execution_mode`, and any `"downgraded": true` (`downgrade_reason` + `fix_hint`), plus `images[]` and `manifest_path` for image jobs.
- Exit codes: `0` success, `4` needs human approval/login, `15` rate limited.
<!-- WINCONTROL-DELEGATE:END -->
"""


def global_rule_target(agent: str) -> tuple[Path, Path] | None:
    """Return (target_dir, rule_path) for global machine-wide native Skill installation, or None if project-only."""
    home = Path.home()
    ag = (agent or "").strip().lower()
    if ag == "antigravity":
        tdir = home / ".gemini" / "config" / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    if ag == "codex":
        tdir = _codex_home() / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    if ag == "claude":
        tdir = home / ".claude" / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    if ag == "trae":
        tdir = _trae_home() / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    if ag == "workbuddy":
        tdir = _workbuddy_home() / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    return None


def is_global_skill_installed(agent: str) -> bool:
    """Return True if the specified agent has global WinControl skill enabled (or any host enabled for generic cli)."""
    ag = (agent or "").strip().lower()
    gt = global_rule_target(ag)
    if gt is not None:
        return gt[1].is_file()
    for known in ("antigravity", "codex", "claude", "trae", "workbuddy"):
        kgt = global_rule_target(known)
        if kgt is not None and kgt[1].is_file():
            return True
    return False


def _companion_beta_loop_skill_path(agent: str, main_rule_path: Path, scope: str = "project") -> Path | None:
    """Return sibling `wincontrol-loop/SKILL.md` path for skill_dir hosts."""
    if _rule_kind(agent, scope=scope, path=main_rule_path) != "skill_dir":
        return None
    if main_rule_path.name != "SKILL.md" or main_rule_path.parent.name != SKILL_NAME:
        return None
    return main_rule_path.parent.parent / BETA_LOOP_SKILL_NAME / "SKILL.md"


def install_beta_loop_skill(agent: str, cli_bat: Path, *, scope: str = "global") -> dict[str, Any]:
    """Install ONLY the standalone `wincontrol-loop` Beta skill (never touches `wincontrol` / `wincontrol-resume`)."""
    ag = (agent or "antigravity").strip().lower()
    sc = (scope or "global").strip().lower()
    if sc != "global":
        return {"ok": False, "agent": ag, "error": "Beta 闭环技能当前仅支持 --scope global 安装。"}
    gt = global_rule_target(ag)
    if gt is None:
        return {"ok": False, "agent": ag, "error": f"Agent '{ag}' 不支持全局技能目录。"}
    main_out = gt[1].resolve()
    loop_path = _companion_beta_loop_skill_path(ag, main_out, scope="global")
    if loop_path is None:
        return {"ok": False, "agent": ag, "error": f"Agent '{ag}' 尚不支持 skill_dir 独立 Beta 技能安装。"}
    extra_files: list[str] = []
    _write_text_atomic_lf(loop_path, _render_beta_loop_skill(ag, cli_bat))
    if ag == "codex":
        yaml_p = loop_path.parent / "agents" / "openai.yaml"
        _write_text_atomic_lf(yaml_p, _render_codex_beta_loop_openai_yaml())
        extra_files.append(str(yaml_p))
    trig = loop_trigger_syntax_for_agent(ag)
    return {
        "ok": True,
        "agent": ag,
        "scope": "global",
        "beta_loop": True,
        "skill_version": BETA_LOOP_SKILL_VERSION,
        "rule_path": str(loop_path),
        "extra_files": extra_files,
        "trigger_syntax": trig,
        "note": f"已独立安装 Beta 闭环技能，新对话输入「{trig} <目标>」即可触发（不影响原有 wincontrol 技能）。",
    }


def uninstall_beta_loop_skill(agent: str, *, scope: str = "global") -> dict[str, Any]:
    """Remove ONLY the standalone `wincontrol-loop` Beta skill directory."""
    ag = (agent or "antigravity").strip().lower()
    gt = global_rule_target(ag)
    if gt is None:
        return {"ok": True, "agent": ag, "beta_loop": True, "removed": False}
    loop_path = _companion_beta_loop_skill_path(ag, gt[1].resolve(), scope="global")
    if loop_path is None:
        return {"ok": True, "agent": ag, "beta_loop": True, "removed": False}
    removed = False
    if loop_path.parent.is_dir() and loop_path.parent.name == BETA_LOOP_SKILL_NAME:
        shutil.rmtree(loop_path.parent, ignore_errors=True)
        removed = True
    return {"ok": True, "agent": ag, "beta_loop": True, "removed": removed, "rule_path": str(loop_path)}


def _probe_baseline_git(cwd: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"is_repo": False, "head": "", "dirty_files": []}
    if not cwd.is_dir():
        return info
    try:
        r_head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=CREATE_NO_WINDOW,
        )
        if r_head.returncode != 0:
            return info
        info["is_repo"] = True
        info["head"] = r_head.stdout.strip()
        r_st = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=CREATE_NO_WINDOW,
        )
        if r_st.returncode == 0:
            dirty = [ln.strip() for ln in r_st.stdout.splitlines() if ln.strip()][:20]
            info["dirty_files"] = dirty
    except Exception:
        pass
    return info


def _format_live_model_label(model_val: Any, is_resume_turn: bool = False) -> str:
    label = str(model_val or "").strip()
    if label:
        return label
    return "session_inherited" if is_resume_turn else "default"


_TEST_FILE_RE = re.compile(r"\b([A-Za-z0-9_./\\-]*test[A-Za-z0-9_.-]*\.py)\b", re.IGNORECASE)
_UNITTEST_MOD_RE = re.compile(r"(?:unittest\s+)(?:discover\b)?([^\n;&|]*)", re.IGNORECASE)
_UNITTEST_FAIL_RE = re.compile(r"failures=(\d+)|errors=(\d+)", re.IGNORECASE)
_PYTEST_FAIL_RE = re.compile(r"\b(\d+)\s+failed\b", re.IGNORECASE)


def _infer_test_forbid_patterns(verify_cmd: str, cwd: Path) -> list[str]:
    """Derive anti-test-tampering `forbid_write` globs from `verify_cmd`."""
    raw = str(verify_cmd or "").strip()
    if not raw:
        return []
    pats: list[str] = []
    for m in _TEST_FILE_RE.finditer(raw):
        tok = m.group(1).replace("\\", "/").lstrip("./")
        if tok and tok not in pats:
            pats.append(tok)
    for m in _UNITTEST_MOD_RE.finditer(raw):
        tail = m.group(1) or ""
        for tok in tail.split():
            if tok.startswith("-") or "/" in tok or "\\" in tok:
                continue
            cand = tok.replace(".", "/")
            if not cand.endswith(".py") and (cwd / f"{cand}.py").is_file():
                g = f"{cand}.py"
                if g not in pats:
                    pats.append(g)
            elif cand.startswith("test_") or cand.endswith("_test"):
                g = f"{cand}.py" if not cand.endswith(".py") else cand
                if g not in pats:
                    pats.append(g)
    low = raw.lower()
    if ("pytest" in low or "unittest" in low) and (cwd / "tests").is_dir():
        if "tests/**" not in pats:
            pats.append("tests/**")
    return pats


def _parse_failed_checks_count(output: str, exit_code: int) -> int | None:
    if exit_code == 0:
        return 0
    total = 0
    found = False
    for m in _UNITTEST_FAIL_RE.finditer(output or ""):
        found = True
        total += int(m.group(1) or 0) + int(m.group(2) or 0)
    if found:
        return total
    m2 = _PYTEST_FAIL_RE.search(output or "")
    if m2:
        return int(m2.group(1))
    return 1


_NOISE_ARTIFACT_PARTS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def _is_ignorable_verify_artifact(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm:
        return True
    parts = [p.lower() for p in norm.split("/") if p]
    if any(p in _NOISE_ARTIFACT_PARTS for p in parts):
        return True
    return parts[-1].endswith((".pyc", ".pyo"))


def _run_local_verify_and_diff(
    run_cwd: Path,
    verify_cmd: str,
    loop_id: str,
    *,
    allow_write: list[str] | None = None,
    forbid_write: list[str] | None = None,
    base_ref: str = "HEAD",
    timeout_sec: int = 180,
) -> dict[str, Any]:
    """Independently run `verify_cmd` locally (0 LLM tokens), collect git diff/patch, and enforce write fences."""
    res: dict[str, Any] = {
        "verify_exit_code": None,
        "failed_checks": None,
        "error_tail": "",
        "files_changed": [],
        "diff_stat": "",
        "patch_path": "",
        "scope_violation": "",
    }
    if verify_cmd and str(verify_cmd).strip():
        cmd_s = str(verify_cmd).strip()
        try:
            if os.name == "nt":
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", cmd_s],
                    cwd=str(run_cwd),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                    creationflags=CREATE_NO_WINDOW,
                )
            else:
                proc = subprocess.run(
                    cmd_s,
                    shell=True,
                    cwd=str(run_cwd),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                )
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            res["verify_exit_code"] = int(proc.returncode)
            res["failed_checks"] = _parse_failed_checks_count(combined, int(proc.returncode))
            if proc.returncode != 0:
                res["error_tail"] = combined[-600:]
        except subprocess.TimeoutExpired:
            res["verify_exit_code"] = 124
            res["failed_checks"] = 1
            res["error_tail"] = f"verify_cmd timed out after {timeout_sec}s"
        except Exception as exc:
            res["verify_exit_code"] = 1
            res["failed_checks"] = 1
            res["error_tail"] = f"verify_cmd execution error: {exc}"

    # Git diff, changed files, write-fence scope check, and patch export
    try:
        rc_st, st_out, _ = worktree_iso._run_git(["status", "--porcelain"], run_cwd)
        changed: list[str] = []
        if rc_st == 0 and st_out.strip():
            for line in st_out.splitlines():
                if len(line) < 4:
                    continue
                fp_part = line[3:].strip()
                if " -> " in fp_part:
                    fp_part = fp_part.split(" -> ", 1)[1].strip()
                fp_part = fp_part.strip('"').replace("\\", "/")
                if fp_part and not _is_ignorable_verify_artifact(fp_part) and fp_part not in changed:
                    changed.append(fp_part)
        # Also include commits ahead of base_ref if Web committed
        rc_dc, dc_out, _ = worktree_iso._run_git(["diff", "--name-only", f"{base_ref}..HEAD"], run_cwd)
        if rc_dc == 0 and dc_out.strip():
            for line in dc_out.splitlines():
                fp_c = line.strip().replace("\\", "/")
                if fp_c and fp_c not in changed:
                    changed.append(fp_c)
        res["files_changed"] = changed[:40]

        if changed:
            # Enforce write fences (anti-test-tampering & allow_write boundary)
            if allow_write or forbid_write:
                violated: list[str] = []
                for rel in changed:
                    ok_f, _ = task_bus.check_write_fence(
                        run_cwd / rel, run_cwd, allow_write or [], forbid_write or []
                    )
                    if not ok_f:
                        violated.append(rel)
                if violated:
                    res["scope_violation"] = "越界修改受保护文件: " + ", ".join(violated[:8])

            rc_stat, stat_out, _ = worktree_iso._run_git(["diff", "--stat", base_ref], run_cwd)
            if rc_stat != 0 or not stat_out.strip():
                rc_stat, stat_out, _ = worktree_iso._run_git(["diff", "--stat"], run_cwd)
            if rc_stat == 0 and stat_out.strip():
                res["diff_stat"] = stat_out.strip()[:800]

            patch_dir = RUNTIME_DIR / "patches"
            patch_dir.mkdir(parents=True, exist_ok=True)
            patch_file = patch_dir / f"{loop_id}.patch"
            rc_p, p_out, _ = worktree_iso._run_git(["diff", base_ref], run_cwd)
            if rc_p != 0 or not p_out.strip():
                rc_p, p_out, _ = worktree_iso._run_git(["diff"], run_cwd)
            if rc_p == 0 and p_out.strip():
                patch_file.write_text(p_out, encoding="utf-8")
                res["patch_path"] = str(patch_file)
    except Exception:
        pass
    return res


def _build_loop_web_prompt(lp: dict[str, Any], summary: str, evidence_text: str = "") -> str:
    r_idx = int(lp.get("round_index", 0) or 0) + 1
    r_max = int(lp.get("max_rounds", 3) or 3)
    e_idx = int(lp.get("evidence_index", 0) or 0)
    e_max = int(lp.get("max_evidence_rounds", 2) or 2)
    final_ev = bool(lp.get("pending_final_evidence_turn", False))
    role_mode = str(lp.get("role_mode", "web_readonly") or "web_readonly").strip().lower()
    is_lead = role_mode == "web_lead"
    eff_dir = str(lp.get("worktree_path") or lp.get("cwd") or "")
    verify_cmd = str(lp.get("verify_cmd", "") or "").strip()
    cur_summary = str(summary or "").strip()
    cur_evidence = str(evidence_text or "").strip()

    role_tag = "主导开发 web_lead（隔离副本可读写）" if is_lead else "只读参谋 web_readonly"
    web_turn_no = len(list(lp.get("rounds") or [])) + 1
    if final_ev:
        header = f"[WinControl Beta 双脑闭环 · Web 第 {web_turn_no} 轮（最终补证据收口轮 · 证据 {e_idx}/{e_max}） | 角色：{role_tag}]"
    else:
        header = f"[WinControl Beta 双脑闭环 · Web 第 {web_turn_no} 轮 | 开发 {r_idx}/{r_max} | 补证据 {e_idx}/{e_max} | 角色：{role_tag}]"

    parts = [
        header,
        f"工作区：{eff_dir}",
        f"总目标：{lp.get('goal', '')}",
    ]
    if verify_cmd:
        parts.append(
            f"验收命令（{'完成后本地网关会自动独立重跑' if is_lead else '由本地 Agent 实际执行'}）：`{verify_cmd}`"
        )
    if is_lead:
        allow_w = list(lp.get("allow_write") or [])
        forbid_w = list(lp.get("forbid_write") or [])
        if allow_w:
            parts.append(f"允许修改范围 (`allow_write`)：{', '.join(allow_w)}")
        if forbid_w:
            parts.append(f"禁止修改围栏 (`forbid_write`，防改测试作弊)：{', '.join(forbid_w)}")

    # Auto carry-over the latest recorded local outcome/evidence so Web never loses context across turns.
    prev_recorded: dict[str, Any] | None = None
    for item in reversed(list(lp.get("rounds") or [])):
        if isinstance(item, dict) and str(item.get("kind", "") or "") in ("evidence", "round"):
            prev_recorded = item
            break
    if prev_recorded:
        prev_lines: list[str] = []
        p_kind = "补证据" if prev_recorded.get("kind") == "evidence" else "本地执行"
        p_sum = str(prev_recorded.get("local_summary", "") or "").strip()
        if p_sum and p_sum != cur_summary and p_sum != cur_evidence:
            prev_lines.append(f"- 上一轮{p_kind}摘要：{p_sum}")
        p_files = [str(x).strip() for x in (prev_recorded.get("files_changed") or []) if str(x).strip()]
        if p_files:
            prev_lines.append(f"- 改动文件：{', '.join(p_files[:15])}")
        if prev_recorded.get("verify_exit_code") is not None:
            fc = prev_recorded.get("failed_checks")
            fc_note = f"，failed_checks={fc}" if fc is not None else ""
            prev_lines.append(f"- 验收退出码：{prev_recorded.get('verify_exit_code')}{fc_note}")
        p_err = str(prev_recorded.get("error_tail", "") or "").strip()
        if p_err:
            prev_lines.append(f"- 失败输出尾部：\n```text\n{p_err[:600]}\n```")
        if prev_lines:
            parts.append("上一轮本地记录（网关自动回带）：\n" + "\n".join(prev_lines))

    if cur_summary:
        parts.append(f"本地本轮进展/思考：\n{cur_summary[:2500]}")
    if cur_evidence:
        parts.append(f"补充客观证据：\n{cur_evidence[:6000]}")

    extra_rule = (
        "\n4. **本轮为最终补证据收口轮**：请直接基于已有证据给出最严谨的根因结论、验证与修复建议（明确标注“已核实 / 高概率 / 待确认”），避免再次无结论停留在 `need_evidence`。"
        if final_ev
        else "\n4. **反草率收口规则**：请逐项核对上一轮提出的问题/缺口是否已闭合、是否存在未证伪假说或未实测验证的推测/P0 风险。只要仍有关键缺口、矛盾或需要本地复测确认，**必须保持 `need_evidence` 或 `continue`，严禁草率输出 `converged`**。"
    )
    if is_lead:
        parts.append(
            "硬约束：\n"
            "1. 你当前处于 `web_lead` 主导开发模式：请直接在上述隔离副本工作区中读代码、做最小精确修改，并尽量自测确认通过；**严禁触碰 `forbid_write` 测试/保护文件，也不要偏离总目标做无关重构**。\n"
            "2. 网关会在你汇报完成后独立重跑验收命令并校验改动围栏；请勿虚报已通过，未解决或遇阻请如实将 verdict 设为 `continue` 或 `blocked`。\n"
            "3. 回复末尾**必须**附上如下 JSON 代码块：\n"
            "```wincontrol-loop\n"
            '{"verdict":"continue|converged|need_evidence|blocked","has_p0":false,"summary":"一句话结论","next_actions":["下一步建议1"],"need_files":[]}\n'
            "```"
            f"{extra_rule}"
        )
    else:
        parts.append(
            "硬约束：\n"
            "1. 你当前处于 `web_readonly` 只读参谋模式，网关已拦截写盘/删除/执行工具；请仅使用只读工具查看代码与 Git 状态，给出精确分析与修改建议。\n"
            "2. 请勿盲目宣称已修复；如果缺少关键文件或运行输出，请把 verdict 设为 `need_evidence` 并列出 `need_files`。\n"
            "3. 回复末尾**必须**附上如下 JSON 代码块：\n"
            "```wincontrol-loop\n"
            '{"verdict":"continue|converged|need_evidence|blocked","has_p0":false,"summary":"一句话结论","next_actions":["下一步建议1"],"need_files":[]}\n'
            "```"
            f"{extra_rule}"
        )
    return "\n\n".join(parts)


def cmd_loop(args: argparse.Namespace) -> int:
    """Beta host-driven dual-brain closed-loop orchestrator (`wincontrol loop ...`)."""
    import loop_bus

    sub_cmd = str(getattr(args, "loop_cmd", "") or "").strip().lower()
    fmt = getattr(args, "format", "json") or "json"
    cfg = load_config()
    gw = GatewayClient(cfg)

    if sub_cmd == "status":
        target_id = str(getattr(args, "loop_id", "") or "").strip()
        cwd_hint = str(getattr(args, "cwd", "") or os.getcwd())
        if not target_id:
            ok, res = gw.loop_list(limit=int(getattr(args, "limit", 15) or 15))
            if not ok:
                _print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
                return 1
            _print_result(res, fmt)
            return 0
        ok, res = gw.loop_get(target_id, cwd=cwd_hint if target_id.lower() == "last" else "")
        if not ok or not isinstance(res, dict):
            _print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
            return 1
        view = res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {})
        _print_result(view, fmt)
        return 0

    if sub_cmd == "start":
        goal = str(getattr(args, "goal", "") or "").strip()
        if getattr(args, "goal_file", ""):
            goal = Path(args.goal_file).read_text(encoding="utf-8").strip()
        if not goal:
            _print_result({"ok": False, "error": "必须提供 --goal 或 --goal-file", "exit_code": 2}, fmt)
            return 2
        target_cwd = Path(getattr(args, "cwd", "") or os.getcwd()).resolve()
        dcfg_s = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        req_role = str(getattr(args, "role_mode", "") or dcfg_s.get("beta_loop_role_mode") or "web_readonly").strip().lower()
        if req_role not in loop_bus.VALID_ROLE_MODES:
            req_role = "web_readonly"
        verify_s = str(getattr(args, "verify", "") or "").strip()
        if req_role == "web_lead" and not verify_s:
            _print_result({
                "ok": False,
                "error_code": "verify_required_for_web_lead",
                "error": "web_lead 省额主力模式必须指定 --verify 验收命令（防降质/防偏移铁闸），或改用 --role-mode web_readonly。",
                "exit_code": 2,
            }, fmt)
            return 2
        allow_w = [str(x).strip() for x in (getattr(args, "allow_write", None) or []) if str(x).strip()]
        forbid_w = [str(x).strip() for x in (getattr(args, "forbid_write", None) or []) if str(x).strip()]
        if req_role == "web_lead":
            inferred_tests = _infer_test_forbid_patterns(verify_s, target_cwd)
            for pat in inferred_tests:
                if pat not in forbid_w:
                    forbid_w.append(pat)

        baseline_git = _probe_baseline_git(target_cwd)
        model_cands = [x.strip() for x in str(getattr(args, "model", "") or "").split(",") if x.strip()]
        payload: dict[str, Any] = {
            "goal": goal,
            "cwd": str(target_cwd),
            "host_agent": str(getattr(args, "host_agent", "cli") or "cli"),
            "verify_cmd": verify_s,
            "auto_accept_on_pass": bool(getattr(args, "auto_accept_on_pass", False)),
            "role_mode": req_role,
            "allow_write": allow_w,
            "forbid_write": forbid_w,
            "account_id": str(getattr(args, "account", "auto") or "auto"),
            "model_candidates": model_cands,
            "baseline_git": baseline_git,
        }
        if getattr(args, "max_rounds", None) is not None:
            payload["max_rounds"] = int(args.max_rounds)
        if getattr(args, "max_evidence_rounds", None) is not None:
            payload["max_evidence_rounds"] = int(args.max_evidence_rounds)
        ok, res = gw.loop_create(payload)
        if not ok or not isinstance(res, dict):
            err_code = str(res.get("error", "") or "") if isinstance(res, dict) else ""
            err_msg = str(res.get("message") or err_code or res) if isinstance(res, dict) else str(res)
            _print_result({"ok": False, "error_code": err_code, "error": err_msg, "exit_code": 2}, fmt)
            return 2
        if getattr(args, "step", False):
            new_lp = res.get("loop") or {}
            step_args = argparse.Namespace(
                loop_cmd="step",
                loop_id=str(new_lp.get("loop_id", "")),
                cwd=str(target_cwd),
                host_agent=str(getattr(args, "host_agent", "cli") or "cli"),
                summary=str(getattr(args, "summary", "") or ""),
                summary_file="",
                evidence_file=str(getattr(args, "evidence_file", "") or ""),
                attach=list(getattr(args, "attach", None) or []),
                auto_verify=bool(getattr(args, "auto_verify", False)) or req_role == "web_lead",
                max_wait_sec=getattr(args, "max_wait_sec", None),
                idle_timeout_sec=getattr(args, "idle_timeout_sec", None),
                format=fmt,
            )
            return cmd_loop(step_args)
        view = res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {})
        _print_result(view, fmt)
        return 0

    target_id = str(getattr(args, "loop_id", "") or "last").strip()
    cwd_hint = str(getattr(args, "cwd", "") or os.getcwd())
    ok_g, res_g = gw.loop_get(target_id, cwd=cwd_hint if target_id.lower() == "last" else "")
    if not ok_g or not isinstance(res_g, dict) or not isinstance(res_g.get("loop"), dict):
        _print_result({"ok": False, "error": "未找到对应的 Beta 闭环档案", "exit_code": 1}, fmt)
        return 1
    lp = res_g["loop"]
    lid = str(lp.get("loop_id", ""))

    if sub_cmd == "stop":
        ok, res = gw.loop_stop(lid, reason=str(getattr(args, "reason", "user_stopped") or "user_stopped"))
        if not ok or not isinstance(res, dict):
            _print_result({"ok": False, "error": str(res)}, fmt)
            return 1
        _print_result(res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {}), fmt)
        return 0

    if sub_cmd == "resume":
        ok, res = gw.loop_resume(lid)
        if not ok or not isinstance(res, dict):
            _print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
            return 1
        _print_result(res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {}), fmt)
        return 0

    if sub_cmd == "sync":
        tid = str(getattr(args, "task_id", "") or lp.get("last_task_id") or "").strip()
        ok, res = gw.loop_sync(lid, task_id=tid)
        if not ok or not isinstance(res, dict):
            _print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
            return 1
        _print_result(res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {}), fmt)
        return 0

    if sub_cmd == "record":
        summary = str(getattr(args, "summary", "") or "").strip()
        if getattr(args, "summary_file", ""):
            summary = Path(args.summary_file).read_text(encoding="utf-8").strip()
        err_tail = str(getattr(args, "error_tail", "") or "")
        if getattr(args, "error_file", ""):
            err_tail = Path(args.error_file).read_text(encoding="utf-8", errors="replace").strip()
        files_changed = list(getattr(args, "changed_file", None) or [])
        v_code = getattr(args, "verify_exit_code", None)
        f_cnt = getattr(args, "failed_checks", None)
        scope_viol = ""
        patch_p = ""
        diff_st = ""
        if getattr(args, "run_verify", False):
            run_dir = Path(str(lp.get("worktree_path") or lp.get("cwd") or os.getcwd())).resolve()
            vr = _run_local_verify_and_diff(
                run_dir,
                str(lp.get("verify_cmd", "") or ""),
                lid,
                allow_write=list(lp.get("allow_write") or []),
                forbid_write=list(lp.get("forbid_write") or []),
                base_ref=str((lp.get("baseline_git") or {}).get("head") or "HEAD"),
            )
            v_code = vr["verify_exit_code"]
            f_cnt = vr["failed_checks"]
            if vr["error_tail"] and not err_tail:
                err_tail = vr["error_tail"]
            if vr["files_changed"] and not files_changed:
                files_changed = vr["files_changed"]
            scope_viol = vr["scope_violation"]
            patch_p = vr["patch_path"]
            diff_st = vr["diff_stat"]
            if not summary:
                summary = f"自动验收完成：exit_code={v_code}" + (f"，改动 {len(files_changed)} 个文件" if files_changed else "")
        ok, res = gw.loop_record({
            "loop_id": lid,
            "kind": str(getattr(args, "kind", "round") or "round"),
            "summary": summary,
            "files_changed": files_changed,
            "verify_exit_code": v_code,
            "failed_checks": f_cnt,
            "error_tail": err_tail,
            "local_passed": bool(getattr(args, "local_passed", False)) or (v_code == 0 and not scope_viol),
            "scope_violation": scope_viol,
            "patch_path": patch_p,
            "last_diff_stat": diff_st,
        })
        if not ok or not isinstance(res, dict):
            _print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
            return 1
        _print_result(res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {}), fmt)
        return 0

    if sub_cmd == "step":
        dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        if not bool(dcfg.get("enabled", False)):
            _print_result({"ok": False, "error_code": "delegate_disabled", "error": "省额委派总开关已关闭。", "exit_code": 2}, fmt)
            return 2
        if not bool(dcfg.get("beta_loop_enabled", False)):
            _print_result({"ok": False, "error_code": "beta_loop_disabled", "error": "Beta 双脑闭环开关未开启。", "exit_code": 2}, fmt)
            return 2
        st = str(lp.get("status", "") or "")
        if st in loop_bus.LOOP_TERMINAL_STATES:
            view = loop_bus.build_compact_loop_view(lp)
            view["ok"] = False
            view["error"] = f"闭环已处于终态 ({st})，不可继续 step。"
            _print_result(view, fmt)
            return 2
        summary = str(getattr(args, "summary", "") or "").strip()
        if getattr(args, "summary_file", ""):
            summary = Path(args.summary_file).read_text(encoding="utf-8").strip()
        ev_file_raw = str(getattr(args, "evidence_file", "") or "").strip()
        ev_text = ""
        if ev_file_raw:
            ev_text = Path(ev_file_raw).read_text(encoding="utf-8", errors="replace").strip()

        # Hard budget guard before dispatching another Web turn (even after resume)
        r_idx_now = int(lp.get("round_index", 0) or 0)
        r_max_now = int(lp.get("max_rounds", 3) or 3)
        final_ev_now = bool(lp.get("pending_final_evidence_turn", False))
        if st == "active" and not final_ev_now and r_idx_now >= r_max_now:
            view = loop_bus.build_compact_loop_view(lp)
            view["ok"] = False
            view["error_code"] = "max_rounds_reached"
            view["error"] = f"已达最大开发轮数上限 ({r_idx_now}/{r_max_now})，已阻止继续下发 Web 请求。"
            _print_result(view, fmt)
            return 2

        # Auto-account the previous pending Web round when caller jumps straight to `loop step`
        # so `evidence_index` / `round_index` limits and `pending_final_evidence_turn` can never be bypassed.
        rounds_now = list(lp.get("rounds") or [])
        has_pending_round = bool(rounds_now and isinstance(rounds_now[-1], dict) and rounds_now[-1].get("kind") == "pending")
        if st == "waiting_local" or has_pending_round:
            last_v = str(lp.get("last_web_verdict", "") or "").strip().lower()
            pre_kind = "evidence" if (ev_file_raw or last_v == "need_evidence") else "round"
            pre_summary = summary
            if not pre_summary:
                if ev_file_raw:
                    pre_summary = f"回传补充证据（{Path(ev_file_raw).name}，{len(ev_text)} 字符）"
                elif pre_kind == "evidence":
                    pre_summary = "回传补充证据"
                else:
                    pre_summary = "进入下一轮协作"
            ok_pre, res_pre = gw.loop_record({
                "loop_id": lid,
                "kind": pre_kind,
                "summary": pre_summary,
                "local_passed": False,
            })
            if not ok_pre or not isinstance(res_pre, dict):
                _print_result({"ok": False, "loop_id": lid, "error": f"前置轮次记账失败：{res_pre}", "exit_code": 1}, fmt)
                return 1
            lp = res_pre.get("loop") or lp
            st_after = str(lp.get("status", "") or "")
            if st_after in loop_bus.LOOP_TERMINAL_STATES:
                view = res_pre.get("view") or loop_bus.build_compact_loop_view(lp)
                _print_result(view, fmt)
                return 0

        role_mode = str(lp.get("role_mode", "web_readonly") or "web_readonly").strip().lower()
        is_lead = role_mode == "web_lead"
        eff_cwd = Path(str(lp.get("worktree_path") or lp.get("cwd") or os.getcwd())).resolve()
        if is_lead and not lp.get("worktree_path"):
            base_ref = str((lp.get("baseline_git") or {}).get("head") or "HEAD")
            try:
                wt_info = worktree_iso.create_isolated_worktree(eff_cwd, lid, base_ref=base_ref)
                eff_cwd = wt_info.worktree_path
                lp["worktree_path"] = str(wt_info.worktree_path)
                lp["isolation_branch"] = wt_info.branch_name
                gw.loop_update({
                    "loop_id": lid,
                    "action": "set_artifacts",
                    "worktree_path": str(wt_info.worktree_path),
                    "isolation_branch": wt_info.branch_name,
                })
            except Exception as exc:
                _print_result({
                    "ok": False,
                    "loop_id": lid,
                    "error_code": "worktree_create_failed",
                    "error": f"web_lead 无法创建隔离 worktree：{exc}",
                    "exit_code": 2,
                }, fmt)
                return 2

        web_prompt = _build_loop_web_prompt(lp, summary, ev_text)
        locked_url = str(lp.get("conversation_url", "") or "").strip()
        locked_acc = str(lp.get("account_id", "") or lp.get("requested_account", "auto") or "auto").strip()
        resume_ref = str(lp.get("last_task_id", "") or "").strip() if locked_url else ""

        gw.loop_update({"loop_id": lid, "action": "waiting_web"})
        dl_args = argparse.Namespace(
            task=web_prompt,
            task_file="",
            cwd=str(eff_dir if (eff_dir := eff_cwd) else lp.get("cwd", "") or os.getcwd()),
            host_agent=str(getattr(args, "host_agent", "") or lp.get("host_agent") or "cli"),
            mode="auto",
            account=locked_acc,
            model=",".join(lp.get("model_candidates") or []) if lp.get("model_candidates") else "",
            preset="inherit",
            ui_mode="inherit",
            thinking_level="inherit",
            skill=[],
            attach=list(getattr(args, "attach", None) or []),
            attach_any=False,
            context_file=[],
            isolate=False,
            base_ref="HEAD",
            export_patch_only=False,
            allow_write=list(lp.get("allow_write") or []) if is_lead else [],
            forbid_write=list(lp.get("forbid_write") or []) if is_lead else ["**"],
            verify="",
            output_dir="",
            filename="",
            aspect="",
            style="",
            no_text=False,
            no_manifest=True,
            loop_id=lid,
            loop_readonly=(not is_lead),
            detach=False,
            max_wait_sec=getattr(args, "max_wait_sec", None),
            idle_timeout_sec=getattr(args, "idle_timeout_sec", None),
            resume=resume_ref,
            resume_url="",
            format="json",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cmd_delegate(dl_args)
        raw_out = buf.getvalue().strip()
        dl_res: dict[str, Any] = {}
        try:
            parsed = json.loads(raw_out) if raw_out else {}
            if isinstance(parsed, dict):
                dl_res = parsed
        except Exception:
            dl_res = {}
        tid = str(dl_res.get("task_id") or "").strip()
        if rc in (4, 15):
            gw.loop_update({
                "loop_id": lid,
                "action": "needs_human",
                "task_id": tid,
                "reason": str(dl_res.get("error") or f"delegate returned exit_code={rc}"),
            })
            _, g2 = gw.loop_get(lid)
            view = (g2.get("view") if isinstance(g2, dict) else None) or {"ok": False, "loop_id": lid, "status": "halted_needs_human"}
            view["exit_code"] = rc
            _print_result(view, fmt)
            return rc
        if rc != 0:
            if tid:
                try:
                    gw.loop_update({"loop_id": lid, "action": "waiting_web", "task_id": tid})
                except Exception:
                    pass
            err_m = str(dl_res.get("error") or f"delegate failed (rc={rc})")
            _print_result({
                "ok": False,
                "loop_id": lid,
                "task_id": tid,
                "exit_code": rc,
                "error": err_m,
                "hint": f"若网页已生成回答，可执行 `wincontrol harvest {tid}` 后再 `wincontrol loop sync {lid}` 零额度续接。" if tid else "",
            }, fmt)
            return rc

        ok_s, res_s = gw.loop_sync(lid, task_id=tid)
        if not ok_s or not isinstance(res_s, dict):
            _print_result({"ok": False, "loop_id": lid, "task_id": tid, "error": str(res_s)}, fmt)
            return 1
        do_auto_verify = bool(getattr(args, "auto_verify", False)) or is_lead
        if do_auto_verify and str(lp.get("verify_cmd", "") or "").strip():
            synced_lp = res_s.get("loop") or lp
            if str(synced_lp.get("status", "")) not in loop_bus.LOOP_TERMINAL_STATES:
                run_dir = Path(str(synced_lp.get("worktree_path") or eff_cwd)).resolve()
                vr = _run_local_verify_and_diff(
                    run_dir,
                    str(synced_lp.get("verify_cmd", "") or ""),
                    lid,
                    allow_write=list(synced_lp.get("allow_write") or []),
                    forbid_write=list(synced_lp.get("forbid_write") or []),
                    base_ref=str((synced_lp.get("baseline_git") or {}).get("head") or "HEAD"),
                )
                ok_rec, res_rec = gw.loop_record({
                    "loop_id": lid,
                    "kind": "round",
                    "summary": (
                        f"本地独立验收：exit_code={vr['verify_exit_code']}"
                        + (f"，改动 {len(vr['files_changed'])} 个文件" if vr["files_changed"] else "，无文件改动")
                    ),
                    "files_changed": vr["files_changed"],
                    "verify_exit_code": vr["verify_exit_code"],
                    "failed_checks": vr["failed_checks"],
                    "error_tail": vr["error_tail"],
                    "local_passed": (vr["verify_exit_code"] == 0 and not vr["scope_violation"]),
                    "scope_violation": vr["scope_violation"],
                    "patch_path": vr["patch_path"],
                    "last_diff_stat": vr["diff_stat"],
                })
                if ok_rec and isinstance(res_rec, dict):
                    view = res_rec.get("view") or loop_bus.build_compact_loop_view(res_rec.get("loop") or {})
                    _print_result(view, fmt)
                    return 0
        view = res_s.get("view") or loop_bus.build_compact_loop_view(res_s.get("loop") or {})
        _print_result(view, fmt)
        return 0

    _print_result({"ok": False, "error": f"未知 loop 子命令: {sub_cmd}", "exit_code": 2}, fmt)
    return 2
def _companion_resume_skill_path(agent: str, main_rule_path: Path, scope: str = "project") -> Path | None:
    """Return sibling wincontrol-resume/SKILL.md path for skill_dir hosts (global 5 hosts + TRAE project)."""
    if _rule_kind(agent, scope=scope, path=main_rule_path) != "skill_dir":
        return None
    if main_rule_path.name != "SKILL.md" or main_rule_path.parent.name != SKILL_NAME:
        return None
    return main_rule_path.parent.parent / RESUME_SKILL_NAME / "SKILL.md"


def _rule_kind(agent: str, scope: str = "project", path: Path | None = None) -> str:
    ag = (agent or "").strip().lower()
    sc = (scope or "project").strip().lower()
    if path is not None and path.name == "SKILL.md":
        return "skill_dir"
    if ag == "trae":
        return "skill_dir"
    if sc == "global" and ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
        return "skill_dir"
    if ag in ("antigravity", "cursor"):
        return "standalone_file"
    return "marker_block"


def _legacy_global_targets(agent: str) -> list[tuple[str, Path]]:
    """Return list of (kind, file_path) for legacy pre-v0.3.2 global rules/skills to detect and migrate cleanly."""
    home = Path.home()
    ag = (agent or "").strip().lower()
    if ag == "antigravity":
        return [("skill_dir", home / ".gemini" / "config" / "skills" / "wincontrol-delegate" / "SKILL.md")]
    if ag == "codex":
        ch = _codex_home()
        return [
            ("marker_block", ch / "AGENTS.md"),
            ("skill_dir", ch / "skills" / "wincontrol-delegate" / "SKILL.md"),
        ]
    if ag == "claude":
        return [
            ("marker_block", home / ".claude" / "CLAUDE.md"),
            ("skill_dir", home / ".claude" / "skills" / "wincontrol-delegate" / "SKILL.md"),
        ]
    return []


def _rule_file_for_agent(agent: str, target_dir: Path, scope: str = "project") -> Path:
    ag = (agent or "").strip().lower()
    if scope == "global":
        gt = global_rule_target(ag)
        if gt is not None:
            return gt[1]
    if ag == "antigravity":
        return target_dir / ".agent" / "rules" / "wincontrol-delegate.md"
    if ag == "cursor":
        return target_dir / ".cursor" / "rules" / "wincontrol-delegate.mdc"
    if ag == "codex":
        return target_dir / "AGENTS.md"
    if ag == "claude":
        return target_dir / "CLAUDE.md"
    if ag == "trae":
        return target_dir / ".trae" / "skills" / SKILL_NAME / "SKILL.md"
    return target_dir / "WINCONTROL_DELEGATE.md"


def _extract_rule_metadata(txt: str) -> tuple[str, bool, bool]:
    """Return (installed_version, managed_by_wincontrol, cli_path_valid)."""
    ver = ""
    m_ver = re.search(r'(?m)^\s*version:\s*["\']?([0-9]+\.[0-9]+\.[0-9]+)["\']?', txt)
    if m_ver:
        ver = m_ver.group(1)
    if not ver:
        m_c = re.search(r'wincontrol-version:\s*([0-9]+\.[0-9]+\.[0-9]+)', txt)
        if m_c:
            ver = m_c.group(1)
    if not ver:
        m_v = re.search(r'WinControl\s+v([0-9]+\.[0-9]+\.[0-9]+)', txt)
        if m_v:
            ver = m_v.group(1)

    low = txt.lower()
    managed = (
        f'managed-by: "{SKILL_MANAGED_BY}"' in low
        or f"managed-by: {SKILL_MANAGED_BY}" in low
        or "<!-- wincontrol-delegate:start -->" in low
        or ("name: wincontrol-delegate" in low and "wincontrol" in low)
        or ("name: wincontrol" in low and "wincontrol_mcp" in low)
    )

    m_cli = re.search(r'&\s*"([^"]+wincontrol\.bat)"', txt, flags=re.IGNORECASE)
    if m_cli:
        cli_ok = Path(m_cli.group(1)).is_file()
    else:
        cli_ok = (BASE_DIR / "wincontrol.bat").is_file()
    return ver, managed, cli_ok


def _inspect_rule_file(agent: str, path: Path, scope: str = "project") -> dict[str, Any]:
    kind = _rule_kind(agent, scope=scope, path=path)
    out = {
        "valid": False,
        "kind": kind,
        "managed": False,
        "installed_version": "",
        "latest_version": SKILL_VERSION,
        "needs_upgrade": False,
        "cli_path_valid": True,
        "codex_yaml_ok": True,
        "resume_skill_ok": True,
    }
    if not path.is_file():
        return out
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return out

    ver, managed, cli_ok = _extract_rule_metadata(txt)
    out["installed_version"] = ver
    out["managed"] = managed
    out["cli_path_valid"] = cli_ok

    if kind == "marker_block":
        start_m, end_m = "<!-- WINCONTROL-DELEGATE:START -->", "<!-- WINCONTROL-DELEGATE:END -->"
        s = txt.find(start_m)
        e = txt.find(end_m, s + len(start_m)) if s != -1 else -1
        valid = s != -1 and e != -1 and "wincontrol" in txt[s:e].lower()
    elif kind == "skill_dir":
        valid = txt.startswith("---") and "name:" in txt and "wincontrol" in txt.lower() and "delegate" in txt.lower()
        if (agent or "").strip().lower() == "codex":
            yaml_path = path.parent / "agents" / "openai.yaml"
            out["codex_yaml_ok"] = yaml_path.is_file()
        comp_path = _companion_resume_skill_path(agent, path, scope=scope)
        if comp_path is not None:
            if comp_path.is_file():
                try:
                    c_txt = comp_path.read_text(encoding="utf-8", errors="replace")
                    c_ver, c_managed, c_cli_ok = _extract_rule_metadata(c_txt)
                    c_codex_ok = True
                    if (agent or "").strip().lower() == "codex":
                        c_codex_ok = (comp_path.parent / "agents" / "openai.yaml").is_file()
                    out["resume_skill_ok"] = bool(
                        c_managed and c_cli_ok and c_ver == SKILL_VERSION and c_codex_ok and RESUME_SKILL_NAME in c_txt
                    )
                except Exception:
                    out["resume_skill_ok"] = False
            else:
                out["resume_skill_ok"] = False
    else:
        valid = "wincontrol" in txt.lower() and "delegate" in txt.lower()

    out["valid"] = bool(valid)
    out["needs_upgrade"] = bool(
        valid
        and (
            ver != SKILL_VERSION
            or not cli_ok
            or (kind == "skill_dir" and (agent or "").strip().lower() == "codex" and not out["codex_yaml_ok"])
            or (kind == "skill_dir" and not out["resume_skill_ok"])
        )
    )
    return out


def _is_rule_file_valid(agent: str, path: Path, scope: str = "project") -> bool:
    return bool(_inspect_rule_file(agent, path, scope=scope)["valid"])


def _has_legacy_global_rule(agent: str) -> list[str]:
    found: list[str] = []
    for kind, lp in _legacy_global_targets(agent):
        if not lp.is_file():
            continue
        info = _inspect_rule_file(agent, lp, scope="project" if kind == "marker_block" else "global")
        if info["valid"]:
            found.append(str(lp))
    return found


def _strip_marker_block(path: Path) -> bool:
    if not path.is_file():
        return False
    old = path.read_text(encoding="utf-8", errors="replace")
    start_m, end_m = "<!-- WINCONTROL-DELEGATE:START -->", "<!-- WINCONTROL-DELEGATE:END -->"
    s = old.find(start_m)
    e_pos = old.find(end_m, s + len(start_m)) if s != -1 else -1
    if s == -1 or e_pos == -1:
        return False
    e = e_pos + len(end_m)
    cleaned = (old[:s].rstrip() + "\n\n" + old[e:].lstrip()).strip()
    if cleaned:
        _write_text_atomic_lf(path, cleaned + "\n")
    else:
        path.unlink(missing_ok=True)
    return True


def _remove_managed_skill_dir(skill_md: Path) -> bool:
    if not skill_md.is_file():
        return False
    try:
        txt = skill_md.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return False
    _, managed, _ = _extract_rule_metadata(txt)
    if not managed:
        return False
    skill_md.unlink(missing_ok=True)
    skill_dir = skill_md.parent
    openai_yaml = skill_dir / "agents" / "openai.yaml"
    if openai_yaml.is_file():
        openai_yaml.unlink(missing_ok=True)
        try:
            if not any(openai_yaml.parent.iterdir()):
                openai_yaml.parent.rmdir()
        except Exception:
            pass
    try:
        if not any(skill_dir.iterdir()):
            skill_dir.rmdir()
    except Exception:
        pass
    return True


def _cleanup_legacy_global_rules(agent: str) -> list[str]:
    cleaned: list[str] = []
    for kind, lp in _legacy_global_targets(agent):
        if not lp.is_file():
            continue
        if kind == "marker_block":
            if _strip_marker_block(lp):
                cleaned.append(str(lp))
        elif kind == "skill_dir":
            if _remove_managed_skill_dir(lp):
                cleaned.append(str(lp))
    return cleaned


def _save_config_atomic(cfg: dict[str, Any], *, retries: int = 3) -> None:
    _CFG_CACHE.write(cfg, trailing_newline=True, retries=retries, require_parent=True)


def _record_connected_host(agent: str, target_dir: Path, rule_path: Path, scope: str = "project") -> None:
    if not CONFIG_PATH.is_file():
        return
    try:
        cfg = load_config()
        dcfg = cfg.setdefault("delegate", {})
        hosts = dcfg.setdefault("connected_hosts", [])
        ag = (agent or "").strip().lower()
        sc = (scope or "project").strip().lower()
        norm_target = str(target_dir.resolve())
        norm_rule = str(rule_path.resolve())
        filtered = []
        for h in hosts:
            if not isinstance(h, dict):
                continue
            h_ag = str(h.get("agent", "")).strip().lower()
            h_sc = str(h.get("scope", "project")).strip().lower() or "project"
            h_td = str(h.get("target_dir", "")).strip().lower()
            # Deduplicate global entries by (agent, "global") to eliminate ghost entries on migration
            if sc == "global" and h_sc == "global" and h_ag == ag:
                continue
            if h_ag == ag and h_td == norm_target.lower():
                continue
            filtered.append(h)
        filtered.append({
            "agent": ag,
            "scope": sc,
            "target_dir": norm_target,
            "rule_path": norm_rule,
            "skill_version": SKILL_VERSION,
            "installed_at": time.time(),
        })
        dcfg["connected_hosts"] = filtered
        _save_config_atomic(cfg)
    except Exception as exc:
        _stderr_warn("record_connected_host", exc)


def scan_connected_hosts(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Return real-time disk-verified list of connected host-agent integrations (global Skills + project rules)."""
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    registered = dcfg.get("connected_hosts") if isinstance(dcfg.get("connected_hosts"), list) else []
    verifications = load_host_verifications()

    seen: dict[tuple[str, str], dict[str, Any]] = {}

    def _build_entry(
        ag: str,
        scope: str,
        tdir: str,
        rp: Path,
        installed_at: float,
        discovered: bool = False,
    ) -> dict[str, Any]:
        info = _inspect_rule_file(ag, rp, scope=scope)
        legacy_list = _has_legacy_global_rule(ag) if scope == "global" else []
        vrec = verifications.get(ag) or {}
        last_ver = float(vrec.get("last_verified_at", 0.0) or 0.0)
        needs_up = bool(info["needs_upgrade"] or (scope == "global" and legacy_list))
        if not info["valid"]:
            st_txt = "规则文件丢失或已失效"
        elif not info["cli_path_valid"]:
            st_txt = "Skill 内嵌 CLI 路径已失效"
        elif legacy_list:
            st_txt = f"已安装 v{info['installed_version'] or '?'} · 检测到旧规则待迁移"
        elif info["needs_upgrade"]:
            st_txt = f"已安装 v{info['installed_version'] or '?'} · 可升级至 v{SKILL_VERSION}"
        elif discovered:
            st_txt = f"Skill v{info['installed_version'] or SKILL_VERSION} 有效 (自动发现)"
        else:
            st_txt = f"Skill v{info['installed_version'] or SKILL_VERSION} 有效" if info["kind"] == "skill_dir" else "规则有效"

        return {
            "agent": ag,
            "scope": scope,
            "kind": info["kind"],
            "target_dir": tdir,
            "rule_path": str(rp),
            "valid": info["valid"],
            "installed_version": info["installed_version"],
            "latest_version": SKILL_VERSION,
            "needs_upgrade": needs_up,
            "cli_path_valid": info["cli_path_valid"],
            "codex_yaml_ok": info["codex_yaml_ok"],
            "legacy_rule_found": bool(legacy_list),
            "legacy_paths": legacy_list,
            "host_detected": detect_host_installed(ag),
            "trigger_syntax": trigger_syntax_for_agent(ag),
            "last_verified_at": last_ver,
            "last_verified_source": str(vrec.get("source", "") or ""),
            "status_text": st_txt,
            "installed_at": installed_at,
        }

    for item in registered:
        if not isinstance(item, dict):
            continue
        ag = str(item.get("agent", "")).strip().lower()
        tdir = str(item.get("target_dir", "")).strip()
        rpath = str(item.get("rule_path", "")).strip()
        scope = str(item.get("scope", "")).strip().lower() or "project"
        if not ag or not tdir:
            continue
        if scope == "global":
            gt = global_rule_target(ag)
            if gt is not None:
                # Prefer canonical global target; if old registered path differs and canonical exists, migrate view seamlessly
                canon_tdir, canon_rp = gt[0].resolve(), gt[1].resolve()
                rp = canon_rp if canon_rp.is_file() else (Path(rpath) if rpath else canon_rp)
                tdir_use = str(canon_tdir) if canon_rp.is_file() else tdir
                seen[(ag, "__global__")] = _build_entry(
                    ag, "global", tdir_use, rp, float(item.get("installed_at", 0) or 0)
                )
                continue
        rp = Path(rpath) if rpath else _rule_file_for_agent(ag, Path(tdir), scope=scope)
        seen[(ag, tdir.lower())] = _build_entry(
            ag, scope, tdir, rp, float(item.get("installed_at", 0) or 0)
        )

    # Auto-discover live global native Skills (or legacy global rules) on disk
    for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
        gt = global_rule_target(ag)
        if gt is None:
            continue
        g_tdir, g_rp = gt[0].resolve(), gt[1].resolve()
        key = (ag, "__global__")
        if key not in seen:
            if _is_rule_file_valid(ag, g_rp, scope="global"):
                seen[key] = _build_entry(ag, "global", str(g_tdir), g_rp, g_rp.stat().st_mtime, discovered=True)
            else:
                # Check if a legacy global rule exists so UI can offer one-click migration
                legacy_list = _has_legacy_global_rule(ag)
                if legacy_list:
                    lp = Path(legacy_list[0])
                    seen[key] = _build_entry(
                        ag, "global", str(lp.parent.resolve()), lp, lp.stat().st_mtime, discovered=True
                    )

    for root_str in (cfg.get("allowed_roots") or []):
        root_p = Path(str(root_str))
        if not root_p.is_dir():
            continue
        for ag in ("antigravity", "codex", "claude", "trae", "cursor"):
            rp = _rule_file_for_agent(ag, root_p, scope="project")
            key = (ag, str(root_p.resolve()).lower())
            if key not in seen and _is_rule_file_valid(ag, rp, scope="project"):
                seen[key] = _build_entry(
                    ag, "project", str(root_p.resolve()), rp, rp.stat().st_mtime, discovered=True
                )

    return sorted(seen.values(), key=lambda x: (not x["valid"], x.get("scope") != "global", x["agent"], x["target_dir"]))


def remove_host_rule(agent: str, target_dir: str | Path, scope: str = "project") -> dict[str, Any]:
    """Safely uninstall a host-agent Skill or rule without clobbering user-owned content."""
    ag = (agent or "").strip().lower()
    sc = (scope or "project").strip().lower()
    if sc == "global":
        gt = global_rule_target(ag)
        if gt is not None:
            tdir, rp = gt[0].resolve(), gt[1].resolve()
        else:
            tdir = Path(target_dir).resolve()
            rp = _rule_file_for_agent(ag, tdir, scope=sc)
    else:
        tdir = Path(target_dir).resolve()
        rp = _rule_file_for_agent(ag, tdir, scope=sc)

    kind = _rule_kind(ag, scope=sc, path=rp)
    removed_file = False

    if kind == "skill_dir":
        removed_file = _remove_managed_skill_dir(rp)
        comp_rp = _companion_resume_skill_path(ag, rp, scope=sc)
        if comp_rp is not None and _remove_managed_skill_dir(comp_rp):
            removed_file = True
    elif kind == "standalone_file":
        if rp.is_file():
            rp.unlink(missing_ok=True)
            removed_file = True
    else:
        removed_file = _strip_marker_block(rp)

    cleaned_legacy: list[str] = []
    if sc == "global":
        cleaned_legacy = _cleanup_legacy_global_rules(ag)
        if cleaned_legacy:
            removed_file = True

    if CONFIG_PATH.is_file():
        try:
            cfg = load_config()
            dcfg = cfg.setdefault("delegate", {})
            hosts = dcfg.get("connected_hosts")
            if isinstance(hosts, list):
                new_hosts = []
                for h in hosts:
                    if not isinstance(h, dict):
                        continue
                    h_ag = str(h.get("agent", "")).strip().lower()
                    h_sc = str(h.get("scope", "project")).strip().lower() or "project"
                    h_td = str(h.get("target_dir", "")).strip().lower()
                    if sc == "global" and h_sc == "global" and h_ag == ag:
                        continue
                    if h_ag == ag and h_td == str(tdir).lower():
                        continue
                    new_hosts.append(h)
                dcfg["connected_hosts"] = new_hosts
                _save_config_atomic(cfg)
        except Exception as exc:
            _stderr_warn("remove_host_rule", exc)

    return {
        "ok": True,
        "agent": ag,
        "scope": sc,
        "target_dir": str(tdir),
        "rule_path": str(rp),
        "removed": removed_file,
        "cleaned_legacy": cleaned_legacy,
    }


def cmd_install_rule(args: argparse.Namespace) -> int:
    agent = (args.agent or "antigravity").strip().lower()
    scope = (getattr(args, "scope", "project") or "project").strip().lower()
    if bool(getattr(args, "beta_loop", False)):
        cli_bat = (BASE_DIR / "wincontrol.bat").resolve()
        res_b = install_beta_loop_skill(agent, cli_bat, scope=scope)
        _print_result(res_b, args.format)
        return 0 if res_b.get("ok") else 2
    if scope == "global":
        gt = global_rule_target(agent)
        if gt is None:
            print(f"Agent '{agent}' only supports --scope project.", file=sys.stderr)
            return 2
        target_dir, out_path = gt[0].resolve(), gt[1].resolve()
    else:
        target_dir = Path(args.target or os.getcwd()).resolve()
        out_path = _rule_file_for_agent(agent, target_dir, scope="project")

    cli_bat = (BASE_DIR / "wincontrol.bat").resolve()
    content = _render_rule(agent, cli_bat, scope=scope)
    kind = _rule_kind(agent, scope=scope, path=out_path)
    extra_files: list[str] = []

    if kind == "skill_dir":
        _write_text_atomic_lf(out_path, content)
        if agent == "codex":
            yaml_path = out_path.parent / "agents" / "openai.yaml"
            _write_text_atomic_lf(yaml_path, _render_codex_openai_yaml())
            extra_files.append(str(yaml_path))
        comp_path = _companion_resume_skill_path(agent, out_path, scope=scope)
        if comp_path is not None:
            _write_text_atomic_lf(comp_path, _render_resume_skill(agent, cli_bat))
            extra_files.append(str(comp_path))
            if agent == "codex":
                comp_yaml = comp_path.parent / "agents" / "openai.yaml"
                _write_text_atomic_lf(comp_yaml, _render_codex_resume_openai_yaml())
                extra_files.append(str(comp_yaml))
    elif kind == "standalone_file":
        _write_text_atomic_lf(out_path, content)
    elif kind == "marker_block":
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.is_file():
            old = out_path.read_text(encoding="utf-8", errors="replace")
            start_m, end_m = "<!-- WINCONTROL-DELEGATE:START -->", "<!-- WINCONTROL-DELEGATE:END -->"
            s = old.find(start_m)
            e_pos = old.find(end_m, s + len(start_m)) if s != -1 else -1
            if s != -1 and e_pos != -1:
                e = e_pos + len(end_m)
                new_txt = old[:s] + content.strip() + old[e:]
            else:
                new_txt = old.rstrip() + "\n\n" + content
            _write_text_atomic_lf(out_path, new_txt)
        else:
            _write_text_atomic_lf(out_path, content)
    else:
        print(f"Unsupported agent: {agent}", file=sys.stderr)
        return 2

    cleaned_legacy: list[str] = []
    if scope == "global":
        cleaned_legacy = _cleanup_legacy_global_rules(agent)

    _record_connected_host(agent, target_dir, out_path, scope=scope)

    trig = trigger_syntax_for_agent(agent)
    res = {
        "ok": True,
        "agent": agent,
        "scope": scope,
        "kind": kind,
        "skill_version": SKILL_VERSION,
        "rule_path": str(out_path),
        "extra_files": extra_files,
        "cleaned_legacy": cleaned_legacy,
        "cli_path": str(cli_bat),
        "trigger_syntax": trig,
        "verify_prompt": f"{trig} 自检",
        "note": f"新开一个对话输入「{trig} 自检」即可完成双向验证（无需重启客户端）；随时可关闭顶部开关秒停或点移除无痕回滚。",
    }
    _print_result(res, args.format)
    return 0


def cmd_uninstall_rule(args: argparse.Namespace) -> int:
    scope = (getattr(args, "scope", "project") or "project").strip().lower()
    if bool(getattr(args, "beta_loop", False)):
        res_b = uninstall_beta_loop_skill(args.agent, scope=scope)
        _print_result(res_b, args.format)
        return 0
    res = remove_host_rule(args.agent, args.target or os.getcwd(), scope=scope)
    _print_result(res, args.format)
    return 0


def _resolve_account_from_cfg(cfg: dict[str, Any], account_hint: str) -> dict[str, Any]:
    accs = get_accounts(cfg)
    if not accs:
        raise ValueError("config.json 中尚未配置任何 Gemini 账号。")
    hint = (account_hint or "").strip().lower()
    if not hint or hint == "auto":
        return accs[0]
    for a in accs:
        if str(a.get("id", "")).lower() == hint or str(a.get("label", "")).lower() == hint:
            return a
    raise ValueError(f"未找到匹配的 Gemini 账号: '{account_hint}'")


def cmd_skills(args: argparse.Namespace) -> int:
    import gemini_skills

    sub_cmd = str(getattr(args, "skills_cmd", "") or "").strip().lower()
    cfg = load_config()
    chrome_path = str((cfg.get("delegate") or {}).get("chrome_path", "") or "")
    fmt = getattr(args, "format", "json") or "json"

    try:
        if sub_cmd == "presets":
            items = gemini_skills.list_presets()
            _print_result({"ok": True, "count": len(items), "presets": items}, fmt)
            return 0

        if sub_cmd == "list":
            acc = _resolve_account_from_cfg(cfg, getattr(args, "account", "auto"))
            res = gemini_skills.list_account_skills(
                acc, chrome_path=chrome_path, use_cache=(not bool(getattr(args, "refresh", False)))
            )
            _print_result(res, fmt)
            return 0 if res.get("ok") else 1

        if sub_cmd == "inspect":
            acc = _resolve_account_from_cfg(cfg, getattr(args, "account", "auto"))
            res = gemini_skills.inspect_account_skill(acc, args.name, chrome_path=chrome_path)
            _print_result(res, fmt)
            return 0 if res.get("ok") else 1

        if sub_cmd == "export":
            acc = _resolve_account_from_cfg(cfg, getattr(args, "account", "auto"))
            res = gemini_skills.export_account_skill_zip(acc, args.name, args.out, chrome_path=chrome_path)
            _print_result(res, fmt)
            return 0 if res.get("ok") else 1

        if sub_cmd == "install":
            acc = _resolve_account_from_cfg(cfg, getattr(args, "account", "auto"))
            on_conflict = getattr(args, "on_conflict", "skip") or "skip"
            rename_to = getattr(args, "rename_to", "") or ""
            if getattr(args, "all_presets", False):
                results = []
                for pr in gemini_skills.list_presets():
                    if pr["scope"] != "builtin":
                        continue
                    pkg = gemini_skills.load_skill_source(Path(pr["path"]))
                    r = gemini_skills.install_skill_to_account(acc, pkg, on_conflict=on_conflict, chrome_path=chrome_path)
                    results.append(r)
                ok_all = all(r.get("ok") for r in results)
                _print_result({"ok": ok_all, "account_id": acc.get("id", ""), "results": results}, fmt)
                return 0 if ok_all else 1

            src_path = getattr(args, "file", "") or getattr(args, "dir", "") or getattr(args, "zip", "")
            preset_name = getattr(args, "preset", "") or ""
            if preset_name:
                pkg = gemini_skills.load_preset(preset_name)
            elif src_path:
                pkg = gemini_skills.load_skill_source(Path(src_path))
            else:
                raise ValueError("必须指定 --preset、--all-presets、--file、--dir 或 --zip 之一。")
            res = gemini_skills.install_skill_to_account(
                acc, pkg, on_conflict=on_conflict, rename_to=rename_to, chrome_path=chrome_path
            )
            _print_result(res, fmt)
            return 0 if res.get("ok") else 1

        if sub_cmd == "delete":
            acc = _resolve_account_from_cfg(cfg, getattr(args, "account", "auto"))
            mode = "uninstall" if getattr(args, "uninstall_only", False) else "delete"
            res = gemini_skills.remove_account_skill(acc, args.name, mode=mode, chrome_path=chrome_path)
            _print_result(res, fmt)
            return 0 if res.get("ok") else 1

        if sub_cmd == "save-preset":
            src_path = getattr(args, "file", "") or getattr(args, "dir", "") or getattr(args, "zip", "")
            from_acc = getattr(args, "from_account", "") or ""
            if from_acc:
                import tempfile
                acc = _resolve_account_from_cfg(cfg, from_acc)
                with tempfile.TemporaryDirectory(prefix="wc_cli_sp_") as td:
                    ex = gemini_skills.export_account_skill_zip(acc, args.name, td, chrome_path=chrome_path)
                    if not ex.get("ok") or not ex.get("zip_path"):
                        _print_result(ex, fmt)
                        return 1
                    pkg = gemini_skills.load_skill_source(Path(ex["zip_path"]))
            elif src_path:
                pkg = gemini_skills.load_skill_source(Path(src_path))
            else:
                raise ValueError("必须指定 --file/--dir/--zip 或 --from-account。")
            res = gemini_skills.save_user_preset(
                pkg,
                title_zh=getattr(args, "title_zh", "") or "",
                summary_zh=getattr(args, "summary_zh", "") or "",
            )
            _print_result(res, fmt)
            return 0

        if sub_cmd == "clone":
            src = _resolve_account_from_cfg(cfg, getattr(args, "from_account", ""))
            dst = _resolve_account_from_cfg(cfg, getattr(args, "to_account", ""))
            res = gemini_skills.clone_skills_between_accounts(
                src, dst, [args.name], on_conflict=getattr(args, "on_conflict", "skip") or "skip", chrome_path=chrome_path
            )
            _print_result(res, fmt)
            return 0 if res.get("ok") else 1

        _print_result({"ok": False, "error": f"Unknown skills subcommand: {sub_cmd}"}, fmt)
        return 2
    except Exception as exc:
        _print_result({"ok": False, "error": str(exc)}, fmt)
        return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wincontrol", description=f"WinControl_MCP v{APP_VERSION} Unified Duplex CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    # delegate
    pd = sub.add_parser("delegate", help="Delegate a task to Gemini Web (0-token-wait)")
    pd.add_argument("--task", default="", help="Inline task prompt")
    pd.add_argument("--task-file", default="", help="Read task prompt from UTF-8 file")
    pd.add_argument("--cwd", default="", help="Target workspace directory")
    pd.add_argument("--host-agent", default="cli", help="Caller agent name (antigravity/codex/claude/trae/workbuddy/cursor/cli)")
    pd.add_argument("--resume", default="", help="Resume an existing conversation by task_id or 'last'")
    pd.add_argument("--mode", choices=["auto", "mcp", "bundle", "image"], default="auto", help="Execution mode")
    pd.add_argument("--account", default="auto", help="Account ID/label or 'auto'")
    pd.add_argument("--model", default="", help="Comma-separated model candidates (e.g. Neon,Hydrogen,Auto)")
    pd.add_argument("--preset", choices=["inherit", "balanced", "chat_high", "task_neon", "chat_fast"], default="inherit", help="Session preset override (default: inherit console config)")
    pd.add_argument("--ui-mode", choices=["inherit", "auto", "chat", "task"], default="inherit", help="Gemini Web mode override (default: inherit console preset)")
    pd.add_argument("--thinking-level", choices=["inherit", "auto", "low", "medium", "high"], default="inherit", help="Chat 4 Neon thinking level override (default: inherit console preset)")
    pd.add_argument("--skill", action="append", default=[], help="Optional Gemini Web skill name to invoke (repeatable)")
    pd.add_argument("--attach", action="append", default=[], help="Attach local image/PDF/file (repeatable)")
    pd.add_argument("--attach-any", action="store_true", help="Allow attaching files outside workspace roots")
    pd.add_argument("--context-file", action="append", default=[], help="Context file to bundle on fallback mode")
    pd.add_argument("--isolate", action="store_true", help="Run inside external git worktree")
    pd.add_argument("--base-ref", default="HEAD", help="Base ref for --isolate")
    pd.add_argument("--export-patch-only", action="store_true", help="Export .patch instead of committing branch")
    pd.add_argument("--allow-write", action="append", default=[], help="Allowed write glob (repeatable)")
    pd.add_argument("--forbid-write", action="append", default=[], help="Forbidden write glob (repeatable)")
    pd.add_argument("--verify", default="", help="Verification command to run in bundle fallback mode")
    pd.add_argument("--output-dir", default="", help="Output directory for image mode (relative to --cwd or absolute)")
    pd.add_argument("--filename", default="", help="Output filename stem for image mode (auto-numbered on collision)")
    pd.add_argument("--aspect", default="", help="Target aspect ratio hint for image mode (e.g. 16:9, 9:16, 1:1)")
    pd.add_argument("--style", default="", help="Optional art style hint for image mode")
    pd.add_argument("--no-text", action="store_true", help="Instruct image mode to avoid text/watermarks in image")
    pd.add_argument("--no-manifest", action="store_true", help="Skip updating storyboard_manifest.json for this image task")
    pd.add_argument("--detach", action="store_true", help="Run in background worker and return task_id immediately")
    pd.add_argument("--max-wait-sec", type=int, default=None, help="Max wait seconds (default: adaptive 240s Chat / 480s Task)")
    pd.add_argument("--idle-timeout-sec", type=int, default=None, help="Idle no-progress timeout seconds (default: adaptive 90s Chat / 150s Task)")
    pd.add_argument("--format", choices=["json", "text"], default="json")
    pd.set_defaults(func=cmd_delegate)

    # internal detached worker
    pwk = sub.add_parser("_worker", help=argparse.SUPPRESS)
    pwk.add_argument("--task-id", required=True)
    pwk.add_argument("--max-wait-sec", type=int, default=None)
    pwk.add_argument("--idle-timeout-sec", type=int, default=None)
    pwk.add_argument("--attach-any", action="store_true")
    pwk.add_argument("--resume-url", default="")
    pwk.add_argument("--context-file", action="append", default=[])
    pwk.set_defaults(func=cmd_worker)

    # wait
    pw = sub.add_parser("wait", help="Wait for a detached task with 0 host tokens")
    pw.add_argument("task_id")
    pw.add_argument("--max-wait-sec", type=int, default=300)
    pw.add_argument("--format", choices=["json", "text"], default="json")
    pw.set_defaults(func=cmd_wait)

    # harvest (zero-quota recovery from recorded conversation_url + 7-day pending media receipts)
    phv = sub.add_parser("harvest", help="Zero-quota harvest reply/images from an existing Gemini conversation URL or list 7-day pending receipts")
    phv.add_argument("task_id", nargs="?", default="", help="Task ID or 'last' (omit when using --list-pending / --clear-receipt)")
    phv.add_argument("--cwd", default="", help="Optional workspace hint when task_id is 'last' or filtering --list-pending")
    phv.add_argument("--url", default="", help="Optional explicit conversation URL override")
    phv.add_argument("--wait-finish-sec", type=int, default=60, help="Max seconds to wait if Gemini is still finishing")
    phv.add_argument("--list-pending", action="store_true", help="List 7-day pending media receipts awaiting zero-quota harvest")
    phv.add_argument("--clear-receipt", default="", help="Clear a local pending media receipt by task_id or 'all'")
    phv.add_argument("--no-manifest", action="store_true", help="Skip updating storyboard_manifest.json when harvesting images")
    phv.add_argument("--format", choices=["json", "text"], default="json")
    phv.set_defaults(func=cmd_harvest)

    # resume (follow-up in existing Gemini conversation, or zero-quota harvest when no prompt given)
    prs = sub.add_parser("resume", help="Continue an existing Gemini conversation or zero-quota harvest latest reply")
    prs.add_argument("task_id", help="Source task_id or 'last'")
    prs.add_argument("--task", default="", help="Optional follow-up inline prompt (omit to zero-quota harvest)")
    prs.add_argument("--task-file", default="", help="Optional follow-up UTF-8 prompt file")
    prs.add_argument("--cwd", default="", help="Target workspace directory")
    prs.add_argument("--host-agent", default="cli", help="Caller agent name (antigravity/codex/claude/trae/workbuddy/cursor/cli)")
    prs.add_argument("--mode", choices=["auto", "mcp", "bundle", "image"], default="auto", help="Execution mode")
    prs.add_argument("--account", default="auto", help="Optional account override (default: inherit source task)")
    prs.add_argument("--model", default="", help="Optional model override")
    prs.add_argument("--preset", choices=["inherit", "balanced", "chat_high", "task_neon", "chat_fast"], default="inherit")
    prs.add_argument("--ui-mode", choices=["inherit", "auto", "chat", "task"], default="inherit")
    prs.add_argument("--thinking-level", choices=["inherit", "auto", "low", "medium", "high"], default="inherit")
    prs.add_argument("--skill", action="append", default=[])
    prs.add_argument("--attach", action="append", default=[])
    prs.add_argument("--attach-any", action="store_true")
    prs.add_argument("--context-file", action="append", default=[])
    prs.add_argument("--isolate", action="store_true")
    prs.add_argument("--base-ref", default="HEAD")
    prs.add_argument("--export-patch-only", action="store_true")
    prs.add_argument("--allow-write", action="append", default=[])
    prs.add_argument("--forbid-write", action="append", default=[])
    prs.add_argument("--verify", default="")
    prs.add_argument("--output-dir", default="", help="Optional output directory override when resuming image task")
    prs.add_argument("--filename", default="", help="Optional filename stem override when resuming image task")
    prs.add_argument("--aspect", default="", help="Optional aspect ratio hint")
    prs.add_argument("--style", default="", help="Optional style hint")
    prs.add_argument("--no-text", action="store_true")
    prs.add_argument("--detach", action="store_true")
    prs.add_argument("--max-wait-sec", type=int, default=None)
    prs.add_argument("--idle-timeout-sec", type=int, default=None)
    prs.add_argument("--url", default="", help="Optional URL override when harvesting")
    prs.add_argument("--wait-finish-sec", type=int, default=60)
    prs.add_argument("--format", choices=["json", "text"], default="json")
    prs.set_defaults(func=cmd_resume)

    # image (shortcut for --mode image)
    pimg = sub.add_parser("image", help="Generate images via Gemini Web Create image mode and save directly into workspace")
    pimg.add_argument("--task", default="", help="Inline image prompt")
    pimg.add_argument("--task-file", default="", help="Read image prompt from UTF-8 file")
    pimg.add_argument("--cwd", default="", help="Target workspace directory")
    pimg.add_argument("--host-agent", default="cli", help="Caller agent name (antigravity/codex/claude/trae/workbuddy/cursor/cli)")
    pimg.add_argument("--account", default="auto", help="Account ID/label or 'auto'")
    pimg.add_argument("--model", default="", help="Optional comma-separated model candidates")
    pimg.add_argument("--output-dir", default="", help="Output directory (relative to --cwd or absolute; default <cwd>/outputs/wincontrol_images)")
    pimg.add_argument("--filename", default="", help="Output filename stem (auto-numbered if exists)")
    pimg.add_argument("--aspect", default="", help="Aspect ratio hint (e.g. 16:9, 9:16, 1:1, 4:3)")
    pimg.add_argument("--style", default="", help="Style hint")
    pimg.add_argument("--no-text", action="store_true", help="Avoid text/watermarks inside generated image")
    pimg.add_argument("--no-manifest", action="store_true", help="Skip updating storyboard_manifest.json")
    pimg.add_argument("--attach", action="append", default=[], help="Reference image path (repeatable)")
    pimg.add_argument("--attach-any", action="store_true", help="Allow attaching reference images outside workspace roots")
    pimg.add_argument("--resume", default="", help="Resume an existing image conversation by task_id or 'last'")
    pimg.add_argument("--detach", action="store_true", help="Run in background worker and return task_id immediately")
    pimg.add_argument("--max-wait-sec", type=int, default=None)
    pimg.add_argument("--idle-timeout-sec", type=int, default=None)
    pimg.add_argument("--format", choices=["json", "text"], default="json")
    pimg.set_defaults(func=cmd_image)

    # guard-reset (reset MediaPacingGuard soft-failure circuit breaker)
    pgr = sub.add_parser("guard-reset", help="Reset MediaPacingGuard soft-failure circuit breaker")
    pgr.add_argument("--format", choices=["json", "text"], default="json")
    pgr.set_defaults(func=cmd_guard_reset)

    # config (strictly read-only, secret-redacted)
    pcfg = sub.add_parser("config", help="Read-only, secret-redacted inspection of WinControl configuration")
    cfg_sub = pcfg.add_subparsers(dest="config_cmd", required=True)
    cfg_ls = cfg_sub.add_parser("list", help="List redacted configuration keys/values")
    cfg_ls.add_argument("prefix", nargs="?", default="", help="Optional dot-path prefix (e.g. delegate)")
    cfg_ls.add_argument("--flat", action="store_true", help="Flatten nested config into dot-path keys")
    cfg_ls.add_argument("--effective", action="store_true", help="Include default effective values")
    cfg_ls.add_argument("--raw", action="store_true", help="Inspect raw file values (still secret-redacted)")
    cfg_ls.add_argument("--format", choices=["json", "text"], default="json")
    cfg_ls.set_defaults(func=cmd_config)

    cfg_get = cfg_sub.add_parser("get", help="Get a single redacted configuration value by dot-path or alias")
    cfg_get.add_argument("key", help="Dot-path key (e.g. allowed_roots, delegate.default_session_preset)")
    cfg_get.add_argument("--effective", action="store_true", help="Include default effective values")
    cfg_get.add_argument("--raw", action="store_true", help="Inspect raw file values (still secret-redacted)")
    cfg_get.add_argument("--format", choices=["json", "text"], default="json")
    cfg_get.set_defaults(func=cmd_config)

    # status
    ps = sub.add_parser("status", help="Show delegate task queue, human events, and cooldowns")
    ps.add_argument("--format", choices=["json", "text"], default="json")
    ps.set_defaults(func=cmd_status)

    # ping
    pp = sub.add_parser("ping", help="Verify gateway reachability and mark host-agent as verified")
    pp.add_argument("--host-agent", default="cli", help="Caller agent name (antigravity/codex/claude/trae/workbuddy/cursor/cli)")
    pp.add_argument("--format", choices=["json", "text"], default="json")
    pp.set_defaults(func=cmd_ping)

    # doctor
    pdoc = sub.add_parser("doctor", help="End-to-end health check for gateway, tunnel, Chrome CDP, and DevMode")
    pdoc.add_argument("--format", choices=["json", "text"], default="text")
    pdoc.set_defaults(func=cmd_doctor)

    # install-rule
    pir = sub.add_parser("install-rule", help="Install unified Skill or project rule for Antigravity, Codex, Claude, TRAE, WorkBuddy, Cursor, or generic")
    pir.add_argument("--agent", choices=["antigravity", "codex", "claude", "trae", "workbuddy", "cursor", "generic"], required=True)
    pir.add_argument("--scope", choices=["global", "project"], default="project", help="global (native Skill for all projects) or project (single folder)")
    pir.add_argument("--target", default="", help="Target project/workspace directory (for --scope project)")
    pir.add_argument("--beta-loop", action="store_true", help="Install ONLY standalone Beta `wincontrol-loop` skill")
    pir.add_argument("--format", choices=["json", "text"], default="json")
    pir.set_defaults(func=cmd_install_rule)

    # uninstall-rule
    pur = sub.add_parser("uninstall-rule", help="Safely remove installed Skill or delegation rule")
    pur.add_argument("--agent", choices=["antigravity", "codex", "claude", "trae", "workbuddy", "cursor", "generic"], required=True)
    pur.add_argument("--scope", choices=["global", "project"], default="project", help="global or project")
    pur.add_argument("--target", default="", help="Target project/workspace directory (for --scope project)")
    pur.add_argument("--beta-loop", action="store_true", help="Remove ONLY standalone Beta `wincontrol-loop` skill")
    pur.add_argument("--format", choices=["json", "text"], default="json")
    pur.set_defaults(func=cmd_uninstall_rule)

    # loop (v0.5.0 Beta host-driven dual-brain closed-loop orchestrator)
    plp = sub.add_parser("loop", help="[Beta] Persistent host-driven dual-brain closed-loop workflow")
    lp_sub = plp.add_subparsers(dest="loop_cmd", required=True)

    lp_start = lp_sub.add_parser("start", help="Start a new Beta dual-brain closed loop")
    lp_start.add_argument("--goal", default="")
    lp_start.add_argument("--goal-file", default="")
    lp_start.add_argument("--cwd", default="")
    lp_start.add_argument("--host-agent", default="cli")
    lp_start.add_argument("--verify", default="")
    lp_start.add_argument("--role-mode", choices=["web_readonly", "web_lead"], default="")
    lp_start.add_argument("--allow-write", action="append", default=[])
    lp_start.add_argument("--forbid-write", action="append", default=[])
    lp_start.add_argument("--step", action="store_true", help="Immediately dispatch round 1 after creating loop")
    lp_start.add_argument("--auto-verify", action="store_true", help="Auto-run --verify locally after Web returns")
    lp_start.add_argument("--summary", default="")
    lp_start.add_argument("--evidence-file", default="")
    lp_start.add_argument("--attach", action="append", default=[])
    lp_start.add_argument("--max-wait-sec", type=int, default=None)
    lp_start.add_argument("--idle-timeout-sec", type=int, default=None)
    lp_start.add_argument("--max-rounds", type=int, default=None)
    lp_start.add_argument("--max-evidence-rounds", type=int, default=None)
    lp_start.add_argument("--auto-accept-on-pass", action="store_true")
    lp_start.add_argument("--account", default="auto")
    lp_start.add_argument("--model", default="")
    lp_start.add_argument("--format", choices=["json", "text"], default="json")
    lp_start.set_defaults(func=cmd_loop)

    lp_step = lp_sub.add_parser("step", help="Send the next read-only thinking turn to Gemini Web (locks same conversation)")
    lp_step.add_argument("loop_id", nargs="?", default="last")
    lp_step.add_argument("--cwd", default="")
    lp_step.add_argument("--host-agent", default="")
    lp_step.add_argument("--summary", default="")
    lp_step.add_argument("--summary-file", default="")
    lp_step.add_argument("--evidence-file", default="")
    lp_step.add_argument("--attach", action="append", default=[])
    lp_step.add_argument("--auto-verify", action="store_true", help="Auto-run --verify locally after Web returns")
    lp_step.add_argument("--max-wait-sec", type=int, default=None)
    lp_step.add_argument("--idle-timeout-sec", type=int, default=None)
    lp_step.add_argument("--format", choices=["json", "text"], default="json")
    lp_step.set_defaults(func=cmd_loop)

    lp_sync = lp_sub.add_parser("sync", help="Sync a harvested/completed task reply back into the loop state machine")
    lp_sync.add_argument("loop_id", nargs="?", default="last")
    lp_sync.add_argument("--task-id", default="")
    lp_sync.add_argument("--cwd", default="")
    lp_sync.add_argument("--format", choices=["json", "text"], default="json")
    lp_sync.set_defaults(func=cmd_loop)

    lp_rec = lp_sub.add_parser("record", help="Record local execution/verification evidence and evaluate Exit Gate / breakers")
    lp_rec.add_argument("loop_id", nargs="?", default="last")
    lp_rec.add_argument("--cwd", default="")
    lp_rec.add_argument("--kind", choices=["round", "evidence"], default="round")
    lp_rec.add_argument("--summary", default="")
    lp_rec.add_argument("--summary-file", default="")
    lp_rec.add_argument("--changed-file", action="append", default=[])
    lp_rec.add_argument("--verify-exit-code", type=int, default=None)
    lp_rec.add_argument("--failed-checks", type=int, default=None)
    lp_rec.add_argument("--error-tail", default="")
    lp_rec.add_argument("--error-file", default="")
    lp_rec.add_argument("--local-passed", action="store_true")
    lp_rec.add_argument("--run-verify", action="store_true", help="Run loop verify_cmd locally and auto-populate outcome")
    lp_rec.add_argument("--format", choices=["json", "text"], default="json")
    lp_rec.set_defaults(func=cmd_loop)

    lp_st = lp_sub.add_parser("status", help="List loops or inspect a single loop view for resume/recovery")
    lp_st.add_argument("loop_id", nargs="?", default="")
    lp_st.add_argument("--cwd", default="")
    lp_st.add_argument("--limit", type=int, default=15)
    lp_st.add_argument("--format", choices=["json", "text"], default="json")
    lp_st.set_defaults(func=cmd_loop)

    lp_res = lp_sub.add_parser("resume", help="Resume a loop paused in halted_needs_human without resetting round counts")
    lp_res.add_argument("loop_id", nargs="?", default="last")
    lp_res.add_argument("--cwd", default="")
    lp_res.add_argument("--format", choices=["json", "text"], default="json")
    lp_res.set_defaults(func=cmd_loop)

    lp_stop = lp_sub.add_parser("stop", help="Safely stop a loop and preserve its history")
    lp_stop.add_argument("loop_id", nargs="?", default="last")
    lp_stop.add_argument("--cwd", default="")
    lp_stop.add_argument("--reason", default="user_stopped")
    lp_stop.add_argument("--format", choices=["json", "text"], default="json")
    lp_stop.set_defaults(func=cmd_loop)

    # skills (v0.3.5 Gemini Web native Skills management)
    psk = sub.add_parser("skills", help="Manage Gemini Web native Skills & WinControl preset library")
    sk_sub = psk.add_subparsers(dest="skills_cmd", required=True)

    sk_list = sk_sub.add_parser("list", help="List installed & gallery skills for a Gemini account")
    sk_list.add_argument("--account", default="auto")
    sk_list.add_argument("--refresh", action="store_true", help="Force live CDP fetch instead of cache")
    sk_list.add_argument("--format", choices=["json", "text"], default="json")
    sk_list.set_defaults(func=cmd_skills)

    sk_insp = sk_sub.add_parser("inspect", help="Read-only inspect a skill's full SKILL.md from an account")
    sk_insp.add_argument("--account", default="auto")
    sk_insp.add_argument("--name", required=True)
    sk_insp.add_argument("--format", choices=["json", "text"], default="json")
    sk_insp.set_defaults(func=cmd_skills)

    sk_exp = sk_sub.add_parser("export", help="Download a skill as official .zip from an account")
    sk_exp.add_argument("--account", default="auto")
    sk_exp.add_argument("--name", required=True)
    sk_exp.add_argument("--out", required=True)
    sk_exp.add_argument("--format", choices=["json", "text"], default="json")
    sk_exp.set_defaults(func=cmd_skills)

    sk_pre = sk_sub.add_parser("presets", help="List built-in and user custom Gemini Web skill presets")
    sk_pre.add_argument("--format", choices=["json", "text"], default="json")
    sk_pre.set_defaults(func=cmd_skills)

    sk_ins = sk_sub.add_parser("install", help="Install a preset or local SKILL.md/dir/.zip onto a Gemini account")
    sk_ins.add_argument("--account", default="auto")
    sk_ins.add_argument("--preset", default="")
    sk_ins.add_argument("--all-presets", action="store_true")
    sk_ins.add_argument("--file", default="")
    sk_ins.add_argument("--dir", default="")
    sk_ins.add_argument("--zip", default="")
    sk_ins.add_argument("--on-conflict", choices=["skip", "replace", "rename"], default="skip")
    sk_ins.add_argument("--rename-to", default="")
    sk_ins.add_argument("--format", choices=["json", "text"], default="json")
    sk_ins.set_defaults(func=cmd_skills)

    sk_del = sk_sub.add_parser("delete", help="Delete or uninstall a skill from a Gemini account")
    sk_del.add_argument("--account", default="auto")
    sk_del.add_argument("--name", required=True)
    sk_del.add_argument("--uninstall-only", action="store_true")
    sk_del.add_argument("--format", choices=["json", "text"], default="json")
    sk_del.set_defaults(func=cmd_skills)

    sk_sp = sk_sub.add_parser("save-preset", help="Save a local skill or account skill into user custom presets")
    sk_sp.add_argument("--name", default="")
    sk_sp.add_argument("--file", default="")
    sk_sp.add_argument("--dir", default="")
    sk_sp.add_argument("--zip", default="")
    sk_sp.add_argument("--from-account", default="")
    sk_sp.add_argument("--title-zh", default="")
    sk_sp.add_argument("--summary-zh", default="")
    sk_sp.add_argument("--format", choices=["json", "text"], default="json")
    sk_sp.set_defaults(func=cmd_skills)

    sk_cl = sk_sub.add_parser("clone", help="Clone a skill from one Gemini account to another")
    sk_cl.add_argument("--from", dest="from_account", required=True)
    sk_cl.add_argument("--to", dest="to_account", required=True)
    sk_cl.add_argument("--name", required=True)
    sk_cl.add_argument("--on-conflict", choices=["skip", "replace", "rename"], default="skip")
    sk_cl.add_argument("--format", choices=["json", "text"], default="json")
    sk_cl.set_defaults(func=cmd_skills)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
