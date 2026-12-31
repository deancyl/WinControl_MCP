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

from runtime_common import APP_VERSION, CREATE_NO_WINDOW, NO_PROXY_OPENER as _NO_PROXY_OPENER

from host_skills_installer import (
    BETA_LOOP_SKILL_NAME,
    BETA_LOOP_SKILL_VERSION,
    RESUME_SKILL_NAME,
    SKILL_MANAGED_BY,
    SKILL_NAME,
    SKILL_VERSION,
)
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

    if exec_mode in ("image_gen", "video_gen"):
        img_cd = get_account_image_cooldown(cooldowns, acc_id)
        default_img_wait = float(dcfg.get("video_timeout_sec" if exec_mode == "video_gen" else "image_timeout_sec", 360 if exec_mode == "video_gen" else 180) or (360 if exec_mode == "video_gen" else 180))
        max_wait_sec = float(explicit_max_wait) if (explicit_max_wait is not None and float(explicit_max_wait) > 0) else default_img_wait
        idle_timeout_sec = float(explicit_idle_timeout) if (explicit_idle_timeout is not None and float(explicit_idle_timeout) > 0) else max(90.0, min(180.0, default_img_wait * 0.75))
        return {
            "preset": exec_mode,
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
    close_tab_fn: Callable[[dict[str, Any]], None] | None = None,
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

    # 0. send_not_submitted / cdp_renderer_timeout / warm_tab_reset_failed -> bounded retry when strictly confirmed not dispatched
    cur_tab = tab
    for _retry_idx in range(2):
        err_code = str(turn.get("error_code") or "")
        if not (
            not is_resume
            and turn.get("status") == "failed"
            and err_code in ("send_not_submitted", "cdp_renderer_timeout", "warm_tab_reset_failed")
            and (can_retry_send_not_submitted_fn is None or bool(can_retry_send_not_submitted_fn()))
        ):
            break
        escalated_reason = f"{err_code}_cold_retry"
        if err_code == "warm_tab_reset_failed":
            _emit("复用标签页切换新对话失败，正在回退冷开独立新标签页重试。")
        else:
            _emit(f"首轮遭遇 {err_code}（已确认零网关调用），关闭异常标签页并冷开新页自愈重试（第 {_retry_idx + 1}/2 次）。")
            if close_tab_fn is not None and isinstance(cur_tab, dict) and cur_tab:
                try:
                    close_tab_fn(cur_tab)
                except Exception:
                    pass
        cur_tab = open_tab_fn(True)
        turn = run_turn_fn(
            ws_url=str(cur_tab["webSocketDebuggerUrl"]),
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
    if escalated_reason and turn.get("status") not in ("rate_limited",) and turn.get("error_code") != "chat_pending_stall":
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



def _save_config_atomic(cfg: dict[str, Any], *, retries: int = 3) -> None:
    _CFG_CACHE.write(cfg, trailing_newline=True, retries=retries, require_parent=True)

def get_accounts(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    accs = dcfg.get("accounts")
    if isinstance(accs, list) and accs:
        valid = [a for a in accs if isinstance(a, dict)]
        if valid:
            def_id = str(dcfg.get("default_account") or "").strip().lower()
            if def_id:
                primary = [a for a in valid if str(a.get("id") or "").strip().lower() == def_id]
                if primary:
                    rest = [a for a in valid if str(a.get("id") or "").strip().lower() != def_id]
                    return primary + rest
            return valid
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

    def clear_cooldown(self, *, key: str = "", account_id: str = "") -> tuple[bool, Any]:
        return self._req(
            "POST",
            "/_internal/delegate/cooldown",
            {"action": "clear", "key": key, "account_id": account_id},
            timeout=5.0,
        )

    def list_cooldowns(self) -> dict[str, Any]:
        ok, res = self._req("POST", "/_internal/delegate/cooldown", {}, timeout=5.0)
        return res.get("cooldowns", {}) if ok and isinstance(res, dict) else {}

    def media_guard(self, action: str = "state", **kwargs: Any) -> tuple[bool, dict[str, Any]]:
        payload = {"action": action, **kwargs}
        ok, res = self._req("POST", "/_internal/delegate/media_guard", payload, timeout=5.0)
        return ok, res if isinstance(res, dict) else {}

    def acquire_slot(
        self,
        task_id: str,
        account_id: str,
        *,
        max_concurrent: int | None = None,
        wait_timeout_sec: float | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        payload: dict[str, Any] = {
            "action": "acquire",
            "task_id": task_id,
            "account_id": account_id,
        }
        if max_concurrent is not None:
            payload["max_concurrent"] = int(max_concurrent)
        if wait_timeout_sec is not None:
            payload["wait_timeout_sec"] = float(wait_timeout_sec)
        t_out = max(6.0, float(wait_timeout_sec or 0.0) + 5.0)
        ok, res = self._req("POST", "/_internal/delegate/slot", payload, timeout=t_out)
        return ok, res if isinstance(res, dict) else {}

    def release_slot(self, task_id: str) -> tuple[bool, dict[str, Any]]:
        ok, res = self._req(
            "POST",
            "/_internal/delegate/slot",
            {"action": "release", "task_id": task_id},
            timeout=5.0,
        )
        return ok, res if isinstance(res, dict) else {}

    def claim_tab_lease(
        self,
        task_id: str,
        tab_id: str,
        *,
        cdp_port: int = 0,
        account_id: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        ok, res = self._req(
            "POST",
            "/_internal/delegate/tab_lease",
            {
                "action": "claim",
                "task_id": task_id,
                "tab_id": tab_id,
                "cdp_port": int(cdp_port or 0),
                "account_id": str(account_id or ""),
            },
            timeout=5.0,
        )
        return ok, res if isinstance(res, dict) else {}

    def release_tab_lease(self, task_id: str) -> tuple[bool, dict[str, Any]]:
        ok, res = self._req(
            "POST",
            "/_internal/delegate/tab_lease",
            {"action": "release", "task_id": task_id},
            timeout=5.0,
        )
        return ok, res if isinstance(res, dict) else {}

    def list_leased_tabs(self, cdp_port: int = 0, exclude_task_id: str = "") -> list[str]:
        ok, res = self._req(
            "POST",
            "/_internal/delegate/tab_lease",
            {"action": "list", "cdp_port": int(cdp_port or 0), "exclude_task_id": exclude_task_id},
            timeout=5.0,
        )
        if ok and isinstance(res, dict) and isinstance(res.get("leased_tab_ids"), list):
            return [str(x) for x in res["leased_tab_ids"] if x]
        return []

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
    import tunnel_manager

    res = tunnel_manager.check_public_health(pub, timeout=5.0)
    if res.get("ok"):
        return True, pub
    code = int(res.get("status_code", 0) or 0)
    if code:
        return False, f"公网 /health 返回 HTTP {code}"
    detail = str(res.get("detail") or res.get("message_cn") or "unknown")
    return False, f"公网隧道不可达 ({detail})"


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

    # 0. Image/Video generation mode: independent of Cloudflare tunnel & DevMode; uses isolated `image` cooldown
    if requested_mode in ("image", "video"):
        img_eval = []
        for a in pool:
            acc_id = str(a.get("id", "default"))
            img_cd = get_account_image_cooldown(cooldowns, acc_id)
            img_eval.append((a, img_cd))
        avail = [x for x in img_eval if x[1] == 0]
        if avail:
            return avail[0][0], ("video_gen" if requested_mode == "video" else "image_gen"), "", ""
        min_cd = min(x[1] for x in img_eval)
        ch_lbl = "生视频" if requested_mode == "video" else "生图"
        return None, "rate_limited", "rate_limited", f"所有可用账号的{ch_lbl}通道均在冷却中，请约 {min_cd} 秒后重试。"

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


def can_failover_after_turn_failure(
    *,
    requested_account: str,
    is_resume: bool,
    already_failed_over: bool,
    turn: dict[str, Any],
    gateway_tool_calls: int = 0,
    task_started: bool = False,
) -> bool:
    """Allow cross-account failover on zero-side-effect rate_limited, captcha/needs_login, or MCP extension unavailable."""
    if str(requested_account or "auto").strip().lower() not in ("", "auto"):
        return False
    if is_resume or already_failed_over:
        return False
    if bool(turn.get("external_closed")) or bool(turn.get("images")):
        return False
    if int(gateway_tool_calls or 0) > 0 or bool(task_started):
        return False
    status = str(turn.get("status") or "").strip().lower()
    err_cd = str(turn.get("error_code") or "").strip().lower()
    if status == "rate_limited":
        return True
    if status == "needs_human" and err_cd in ("", "captcha", "needs_login"):
        return True
    if status == "failed" and err_cd in ("mcp_tool_unavailable", "mcp_extension_not_mounted"):
        return True
    return False


def select_failover_account(
    cfg: dict[str, Any],
    *,
    failed_account_id: str,
    exec_mode: str,
    cooldowns: dict[str, Any],
    tunnel_online: bool,
    exclude_account_ids: set[str] | None = None,
    skip_reasons: list[dict[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Pick one healthy backup account (excluding failed/excluded IDs) matching exec_mode readiness."""
    accounts = get_accounts(cfg)
    public_url = str(cfg.get("public_url", "") or "").strip()
    excluded_low = {str(failed_account_id or "").strip().lower()}
    if exclude_account_ids:
        excluded_low.update(str(x or "").strip().lower() for x in exclude_account_ids if str(x or "").strip())

    for a in accounts:
        aid = str(a.get("id", "default") or "default")
        if aid.strip().lower() in excluded_low:
            continue
        if exec_mode == "image_gen":
            img_cd = get_account_image_cooldown(cooldowns, aid)
            if img_cd == 0:
                return a
            if skip_reasons is not None:
                skip_reasons.append({"account_id": aid, "reason": f"cooldown:{img_cd}s"})
            continue
        g_rem, c_rem, t_rem = get_account_mode_cooldowns(cooldowns, aid)
        eff_cd = min(c_rem, t_rem) if g_rem == 0 else g_rem
        if eff_cd > 0:
            if skip_reasons is not None:
                skip_reasons.append({"account_id": aid, "reason": f"cooldown:{eff_cd}s"})
            continue
        if exec_mode == "mcp_duplex":
            rd = cdp_driver.probe_account_readiness(a, tunnel_online=tunnel_online, public_url=public_url)
            if rd.get("mcp_ready"):
                return a
            if skip_reasons is not None:
                skip_reasons.append({"account_id": aid, "reason": str(rd.get("downgrade_reason") or "mcp_not_ready")})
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



# ---------------------------------------------------------------------------
# Worker Executor (delegated to worker_executor.py; re-exported for compat)
# ---------------------------------------------------------------------------
import worker_executor
from worker_executor import (
    _WorkerRuntime,
    _build_worker_prompt_and_attaches,
    _finalize_image_gen_turn,
    _finalize_non_image_turn,
    _handle_rate_limited_turn,
    _make_worker_callbacks,
    _maybe_failover_worker_account,
    _prepare_worker_worktree,
)


def _execute_worker_task(*args: Any, **kwargs: Any) -> int:
    return worker_executor._execute_worker_task(*args, **kwargs)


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


def _build_image_generation_prompt(
    raw_prompt: str,
    *,
    aspect: str = "",
    style: str = "",
    no_text: bool = False,
    include_aspect_hint: bool = True,
) -> str:
    """Build a clean, pure image-generation prompt (NEVER injects task_id, nonce, or @WinControl)."""
    parts = [(raw_prompt or "").strip()]
    hints: list[str] = []
    if aspect and include_aspect_hint:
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
    eff_tool = str(getattr(args, "tool", "none") or "none").strip().lower()
    if eff_tool in ("canvas", "deep_research") and eff_mode == "auto":
        # Pure generation / research tools bypass @WinControl chip mcp_duplex routing.
        eff_mode = "bundle"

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
        "isolate": bool(args.isolate) if eff_mode not in ("image", "video") else False,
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
        err_code = str(c_res.get("error_code") or c_res.get("error") or "") if isinstance(c_res, dict) else ""
        err_msg = (c_res.get("message") or err_code or str(c_res)) if isinstance(c_res, dict) else str(c_res)
        if err_code == "delegate_disabled":
            exit_c = 2
        elif err_code == "account_concurrency_limit":
            exit_c = 16
        else:
            exit_c = 1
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
        if getattr(args, "tool", "none") and getattr(args, "tool", "none") != "none":
            worker_cmd.extend(["--tool", str(args.tool)])
        if getattr(args, "allow_tool_fallback", False):
            worker_cmd.append("--allow-tool-fallback")
        if getattr(args, "artifact_name", ""):
            worker_cmd.extend(["--artifact-name", str(args.artifact_name)])
        if getattr(args, "output_dir", ""):
            worker_cmd.extend(["--output-dir", str(args.output_dir)])
        eng_val = str(getattr(args, "engine", "") or "").strip()
        if eng_val and eng_val != "auto":
            worker_cmd.extend(["--engine", eng_val])
        model_val = str(getattr(args, "model", "") or "").strip()
        if model_val:
            worker_cmd.extend(["--model", model_val])
        cnt_val = int(getattr(args, "count", 1) or 1)
        if cnt_val != 1:
            worker_cmd.extend(["--count", str(max(1, min(4, cnt_val)))])
        res_val = str(getattr(args, "resolution", "") or "").strip().lower()
        if res_val:
            worker_cmd.extend(["--resolution", res_val])
        if getattr(args, "show_browser", False):
            worker_cmd.append("--show-browser")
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
    report = _normalize_cli_report(report, g_res.get("task") if ok_g and isinstance(g_res, dict) else None)
    _print_result(report, args.format)
    return int(report.get("exit_code", rc))


def _normalize_cli_report(report: dict[str, Any], task: dict[str, Any] | None) -> dict[str, Any]:
    """Backfill Flow/billing metadata from task record and strip stale harvest_cmd even if server.py is older."""
    out = dict(report or {})
    if isinstance(task, dict):
        if not out.get("error_code") and task.get("error_code"):
            out["error_code"] = str(task["error_code"])
        task_bus.merge_media_meta(out, task, overwrite=False, include_baseline=False)
        if not out.get("videos") and isinstance(task.get("videos"), list) and task.get("videos"):
            out["videos"] = list(task["videos"])[:12]
        for tk in ("tool_requested", "tool_used", "tool_fallback_reason"):
            if not out.get(tk) and task.get(tk):
                out[tk] = str(task[tk])
        if not out.get("artifacts") and isinstance(task.get("artifacts"), list) and task.get("artifacts"):
            out["artifacts"] = list(task["artifacts"])[:12]
        if not out.get("sources") and isinstance(task.get("sources"), list) and task.get("sources"):
            out["sources"] = list(task["sources"])[:20]
    if out.get("status") != "completed":
        ok_hv, _ = task_bus.is_task_harvestable(out)
        if not ok_hv:
            out.pop("harvest_cmd", None)
    return out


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
            last_report = _normalize_cli_report(w_res["report"], w_res.get("task"))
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

    force_harvest = bool(getattr(args, "force", False))
    if str(task.get("status") or "") == "completed" and not force_harvest:
        has_intact_output = False
        existing_media = list(task.get("videos") or []) + list(task.get("images") or [])
        if existing_media:
            for m in existing_media:
                mp = str(m.get("path") or "") if isinstance(m, dict) else ""
                if mp and Path(mp).is_file():
                    has_intact_output = True
                    break
        elif str(task.get("report_path") or "") and Path(str(task.get("report_path"))).is_file():
            has_intact_output = True
        elif str(task.get("summary") or "").strip():
            has_intact_output = True
        if has_intact_output:
            base_rep = (t_res.get("report") if req_tid and isinstance(t_res, dict) and isinstance(t_res.get("report"), dict) else None) or {
                "ok": True,
                "task_id": req_tid,
                "status": "completed",
                "exit_code": 0,
                "summary": str(task.get("summary") or ""),
                "images": list(task.get("images") or []),
                "videos": list(task.get("videos") or []),
                "files_changed": list(task.get("files_changed") or []),
                "report_path": str(task.get("report_path") or ""),
            }
            rep_out = _normalize_cli_report(base_rep, task)
            rep_out["ok"] = True
            rep_out["already_completed"] = True
            rep_out["exit_code"] = 0
            _print_result(rep_out, args.format)
            return 0

    ok_hv, hv_reason = task_bus.is_task_harvestable(task)
    if str(task.get("status") or "") != "completed" and not ok_hv:
        _print_result(
            {
                "ok": False,
                "task_id": req_tid,
                "status": "failed",
                "exit_code": 2,
                "error_code": "harvest_not_submitted",
                "submit_state": str(task.get("submit_state") or "NotSent"),
                "reason": hv_reason,
                "error": "该任务从未成功提交生成（未发送/已拦截/状态不可拾取），禁止拾取以防误抓历史旧图，请直接重新发起生成。",
            },
            args.format,
        )
        return 2

    import cdp_flow

    is_flow_harvest = (
        cdp_flow._is_flow_url(conv_url)
        or str(task.get("engine_used") or "").strip().lower() == "flow"
    )
    flow_rec: dict[str, Any] | None = None
    flow_baseline_urls: list[str] = []
    if is_flow_harvest:
        flow_rec = receipt_store.get_receipt(req_tid)
        task_has_baseline_key = "baseline_media_urls" in task
        rec_has_baseline_key = isinstance(flow_rec, dict) and "baseline_media_urls" in flow_rec
        baseline_missing = (
            task.get("baseline_captured") is False
            or (isinstance(flow_rec, dict) and flow_rec.get("baseline_captured") is False)
            or (
                bool(str(task.get("submit_state") or "").strip())
                and not task_has_baseline_key
                and not rec_has_baseline_key
            )
        )
        if baseline_missing and not force_harvest:
            _print_result(
                {
                    "ok": False,
                    "task_id": req_tid,
                    "status": "failed",
                    "exit_code": 2,
                    "error_code": "harvest_baseline_missing",
                    "error": "该 Flow 任务缺少提交前的历史产物 baseline 快照，盲抓可能把旧图/其他任务产物串入当前任务（如需强制拾取请显式传 --force）。",
                },
                args.format,
            )
            return 2
        flow_baseline_urls = list(task.get("baseline_media_urls") or [])
        if not flow_baseline_urls and isinstance(flow_rec, dict) and isinstance(flow_rec.get("baseline_media_urls"), list):
            flow_baseline_urls = list(flow_rec["baseline_media_urls"])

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
    exec_mode_l = str(task.get("execution_mode") or "").strip().lower()
    req_mode_l = str(task.get("requested_mode") or "").strip().lower()
    is_video_task = exec_mode_l == "video_gen" or req_mode_l == "video"
    is_image_task = exec_mode_l == "image_gen" or req_mode_l == "image"
    is_media_task = is_image_task or is_video_task
    hv_cwd = Path(str(task.get("cwd") or getattr(args, "cwd", "") or os.getcwd())).resolve()
    hv_out_dir: Path | None = None
    if is_media_task:
        default_sub = "wincontrol_videos" if is_video_task else "wincontrol_images"
        cfg_out_key = "video_output_dir" if is_video_task else "image_output_dir"
        raw_out = str(task.get("output_dir") or dcfg.get(cfg_out_key) or "").strip()
        cand = Path(raw_out) if raw_out else (hv_cwd / "outputs" / default_sub)
        if not cand.is_absolute():
            cand = hv_cwd / cand
        hv_out_dir = cand.resolve(strict=False)
        if not is_safe_output_dir(hv_out_dir, app_dir=BASE_DIR):
            hv_out_dir = (hv_cwd / "outputs" / default_sub).resolve(strict=False)
    elif str(getattr(args, "output_dir", "") or "").strip():
        cand = Path(str(getattr(args, "output_dir", "")).strip())
        if not cand.is_absolute():
            cand = hv_cwd / cand
        hv_out_dir = cand.resolve(strict=False)
        if not is_safe_output_dir(hv_out_dir, app_dir=BASE_DIR):
            hv_out_dir = None

    if is_flow_harvest:
        claimed_other = receipt_store.get_claimed_asset_keys(conversation_url=conv_url, exclude_task_id=req_tid)
        exclude_combined = {str(u) for u in flow_baseline_urls if u} | claimed_other
        tab = cdp_flow.open_or_reuse_flow_tab(port, project_url=conv_url)
        flow_out_dir = hv_out_dir or (hv_cwd / "outputs" / ("wincontrol_videos" if is_video_task else "wincontrol_images")).resolve(strict=False)
        hv = cdp_flow.harvest_flow_media(
            ws_url=str(tab["webSocketDebuggerUrl"]),
            media_kind="video" if is_video_task else "image",
            output_dir=flow_out_dir,
            filename_stem=str(task.get("filename") or req_tid),
            cwd=hv_cwd,
            expected_aspect=str(task.get("aspect") or ""),
            wait_finish_sec=float(getattr(args, "wait_finish_sec", 30) or 30),
            exclude_urls=exclude_combined,
            expected_project_url=conv_url,
        )
    else:
        tab = cdp_driver.open_or_attach_conversation_tab(
            port,
            conv_url,
            authuser=acc.get("authuser"),
            browser_mode=str(acc.get("browser_mode", "managed_profile") or "managed_profile"),
        )
        hv = cdp_driver.harvest_gemini_conversation(
            ws_url=str(tab["webSocketDebuggerUrl"]),
            nonce=str(task.get("nonce", "") or ""),
            wait_finish_sec=float(getattr(args, "wait_finish_sec", 60) or 60),
            media_mode=is_image_task,
            tool=str(getattr(args, "tool", "none") or "none"),
            artifact_name=str(getattr(args, "artifact_name", "") or "").strip(),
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
    hv_imgs = list(hv.get("images") or []) if (is_image_task or (is_flow_harvest and not is_video_task)) else None
    hv_vids = list(hv.get("videos") or []) if is_video_task else None
    hv_engine = str(hv.get("engine_used") or ("flow" if is_flow_harvest else "gemini_web"))
    hv_conv_final = str(hv.get("conversation_url") or conv_url)
    manifest_path_str = ""
    if is_video_task and hv_vids:
        if not bool(task.get("no_manifest", False)) and not bool(getattr(args, "no_manifest", False)) and hv_out_dir is not None:
            try:
                m_path, _ = media_store.update_storyboard_manifest(
                    hv_out_dir,
                    cwd=hv_cwd,
                    task_id=req_tid,
                    videos=hv_vids,
                    media_type="video",
                    engine=hv_engine,
                    prompt_summary=str(task.get("prompt", "") or ""),
                    aspect=str(task.get("aspect") or ""),
                    conversation_url=hv_conv_final,
                )
                manifest_path_str = str(m_path)
            except Exception:
                manifest_path_str = ""
        try:
            receipt_store.mark_harvested(
                req_tid,
                videos=hv_vids,
                claimed_asset_keys=hv.get("claimed_media_urls"),
                conversation_url=hv_conv_final,
                media_kind="video",
            )
        except Exception as exc:
            _stderr_warn("harvest_mark_harvested", exc)
    elif hv_imgs:
        if not bool(task.get("no_manifest", False)) and not bool(getattr(args, "no_manifest", False)) and hv_out_dir is not None:
            try:
                m_path, _ = media_store.update_storyboard_manifest(
                    hv_out_dir,
                    cwd=hv_cwd,
                    task_id=req_tid,
                    images=hv_imgs,
                    media_type="image",
                    engine=hv_engine,
                    prompt_summary=str(task.get("prompt", "") or ""),
                    aspect=str(task.get("aspect") or ""),
                    conversation_url=hv_conv_final,
                )
                manifest_path_str = str(m_path)
            except Exception:
                manifest_path_str = ""
        try:
            receipt_store.mark_harvested(
                req_tid,
                images=hv_imgs,
                claimed_asset_keys=hv.get("claimed_media_urls"),
                conversation_url=hv_conv_final,
                media_kind="image",
            )
        except Exception as exc:
            _stderr_warn("harvest_mark_harvested", exc)

    hv_summary = existing_summary or str(hv.get("reply", ""))
    hv_files_changed: list[str] = list(task.get("files_changed") or [])
    if is_video_task and hv_vids:
        vid_paths = [str(v.get("path", "")) for v in hv_vids if v.get("path")]
        hv_files_changed = vid_paths or hv_files_changed
        hv_summary = f"已拾取 {len(hv_vids)} 个视频（引擎：{hv_engine}），保存至：{', '.join(vid_paths)}"
    elif hv_imgs:
        hv_paths = [str(im.get("path", "")) for im in hv_imgs if im.get("path")]
        hv_files_changed = hv_paths or hv_files_changed
        first_dim = f"{hv_imgs[0].get('width', 0)}x{hv_imgs[0].get('height', 0)}"
        hv_summary = f"已生成 {len(hv_imgs)} 张图片 ({first_dim})，保存至：{', '.join(hv_paths)}"

    report_payload: dict[str, Any] = {
        "task_id": req_tid,
        "status": "completed",
        "summary": hv_summary,
        "full_markdown": full_md,
        "files_changed": hv_files_changed,
        "commands_run": list(task.get("commands_run") or []),
        "next_steps": str(task.get("next_steps") or ""),
        "images": hv_imgs,
        "manifest_path": manifest_path_str,
        "engine_used": hv_engine,
        "exit_code": 0,
    }
    if hv_vids is not None:
        report_payload["videos"] = hv_vids
    gw.report_done(report_payload)
    ok_f, f_res = gw.get_task(req_tid)
    report = (f_res.get("report") if ok_f and isinstance(f_res, dict) else None) or hv
    report = _normalize_cli_report(report, f_res.get("task") if ok_f and isinstance(f_res, dict) else None)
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
    """Shortcut command for image generation mode (`wincontrol image ...` or `--batch-file`)."""
    batch_file = str(getattr(args, "batch_file", "") or "").strip()
    if batch_file:
        import studio_runner

        raw_resume = getattr(args, "resume", "")
        no_resume = bool(getattr(args, "no_resume", False))
        resume_opt: bool | None = None
        if no_resume:
            resume_opt = False
        elif raw_resume is True or str(raw_resume or "").strip().lower() in ("true", "1", "yes"):
            resume_opt = True
        elif str(raw_resume or "").strip().lower() in ("false", "0", "no"):
            resume_opt = False

        rc, summary = studio_runner.run_image_batch_file(
            batch_file,
            cwd=str(getattr(args, "cwd", "") or "").strip(),
            output_dir=str(getattr(args, "output_dir", "") or "").strip(),
            account=str(getattr(args, "account", "") or "").strip(),
            engine=str(getattr(args, "engine", "") or "").strip(),
            aspect=str(getattr(args, "aspect", "") or "").strip(),
            resolution=str(getattr(args, "resolution", "") or "").strip(),
            style=str(getattr(args, "style", "") or "").strip(),
            no_text=bool(getattr(args, "no_text", False)),
            resume=resume_opt,
            dry_run=bool(getattr(args, "dry_run", False)),
            show_browser=bool(getattr(args, "show_browser", False)),
            min_px=getattr(args, "min_px", None),
            degraded_retry=getattr(args, "degraded_retry", None),
        )
        _print_result(summary, getattr(args, "format", "json") or "json")
        return int(rc)

    if getattr(args, "resume", "") is True:
        setattr(args, "resume", "last")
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


def cmd_studio(args: argparse.Namespace) -> int:
    """Run an omni-media studio manifest (`wincontrol studio --manifest <jobs.json>`)."""
    import studio_runner

    rc, summary = studio_runner.run_studio_manifest(
        str(getattr(args, "manifest", "") or "").strip(),
        cwd=str(getattr(args, "cwd", "") or "").strip(),
        output_dir=str(getattr(args, "output_dir", "") or "").strip(),
        account=str(getattr(args, "account", "") or "").strip(),
        resume=getattr(args, "resume", None),
        dry_run=bool(getattr(args, "dry_run", False)),
        show_browser=bool(getattr(args, "show_browser", False)),
        min_px=getattr(args, "min_px", None),
        degraded_retry=getattr(args, "degraded_retry", None),
    )
    _print_result(summary, getattr(args, "format", "json") or "json")
    return int(rc)


def cmd_video(args: argparse.Namespace) -> int:
    """Shortcut command for video generation mode (`wincontrol video ...`)."""
    setattr(args, "mode", "video")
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
    setattr(args, "resume", "")
    setattr(args, "resume_url", "")
    setattr(args, "style", "")
    setattr(args, "no_text", False)
    if not hasattr(args, "no_manifest"):
        setattr(args, "no_manifest", False)
    if not hasattr(args, "attach"):
        setattr(args, "attach", [])
    if not hasattr(args, "attach_any"):
        setattr(args, "attach_any", False)
    if not hasattr(args, "detach"):
        setattr(args, "detach", False)
    if not hasattr(args, "idle_timeout_sec"):
        setattr(args, "idle_timeout_sec", None)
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
# Host-Agent Skill Installer & Beta Loop Runner (re-exported for compat)
# ---------------------------------------------------------------------------
from host_skills_installer import (
    _HOST_INSTALL_CACHE,
    _HOST_INSTALL_CACHE_LOCK,
    _HOST_INSTALL_CACHE_TTL_SEC,
    _HOST_VERIFY_CACHE,
    _HOST_VERIFY_CACHE_LOCK,
    _cleanup_legacy_global_rules,
    _codex_home,
    _companion_beta_loop_skill_path,
    _companion_resume_skill_path,
    _detect_host_installed_uncached,
    _extract_rule_metadata,
    _has_legacy_global_rule,
    _inspect_rule_file,
    _is_rule_file_valid,
    _legacy_global_targets,
    _record_connected_host,
    _remove_managed_skill_dir,
    _render_beta_loop_skill,
    _render_codex_beta_loop_openai_yaml,
    _render_codex_openai_yaml,
    _render_codex_resume_openai_yaml,
    _render_resume_skill,
    _render_rule,
    _render_unified_skill,
    _rule_file_for_agent,
    _rule_kind,
    _strip_marker_block,
    _trae_home,
    _workbuddy_home,
    _write_text_atomic_lf,
    cmd_install_rule,
    cmd_ping,
    cmd_uninstall_rule,
    detect_host_installed,
    global_rule_target,
    install_beta_loop_skill,
    install_single_host_rule,
    invalidate_host_install_cache,
    is_global_skill_installed,
    load_host_verifications,
    loop_trigger_syntax_for_agent,
    record_host_verification,
    remove_host_rule,
    resume_trigger_syntax_for_agent,
    scan_connected_hosts,
    trae_data_folder_name,
    trigger_syntax_for_agent,
    uninstall_beta_loop_skill,
    upgrade_all_connected_hosts,
)
from loop_runner import (
    _NOISE_ARTIFACT_PARTS,
    _PYTEST_FAIL_RE,
    _TEST_FILE_RE,
    _UNITTEST_FAIL_RE,
    _UNITTEST_MOD_RE,
    _build_loop_web_prompt,
    _format_live_model_label,
    _infer_test_forbid_patterns,
    _is_ignorable_verify_artifact,
    _parse_failed_checks_count,
    _probe_baseline_git,
    _run_local_verify_and_diff,
    cmd_loop,
)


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
    pd.add_argument("--output-dir", default="", help="Output directory for image/canvas mode (relative to --cwd or absolute)")
    pd.add_argument("--tool", choices=["none", "canvas", "deep_research"], default="none", help="Optional Gemini Web tool switch (default: none)")
    pd.add_argument("--allow-tool-fallback", action="store_true", help="Fallback to plain chat mode if --tool switch is unconfirmed")
    pd.add_argument("--artifact-name", default="", help="Optional Canvas artifact filename stem")
    pd.add_argument("--show-browser", action="store_true", help="Bring Chrome window to foreground to watch progress (default: silent background)")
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
    pwk.add_argument("--tool", choices=["none", "canvas", "deep_research"], default="none")
    pwk.add_argument("--allow-tool-fallback", action="store_true")
    pwk.add_argument("--artifact-name", default="")
    pwk.add_argument("--engine", default="auto")
    pwk.add_argument("--model", default="")
    pwk.add_argument("--count", type=int, choices=[1, 2, 3, 4], default=1)
    pwk.add_argument("--resolution", type=lambda s: str(s or "").strip().lower(), choices=["", "1k", "2k"], default="")
    pwk.add_argument("--show-browser", action="store_true")
    pwk.add_argument("--output-dir", default="")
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
    phv.add_argument("--tool", choices=["none", "canvas", "deep_research"], default="none", help="Optional tool mode for harvesting Canvas artifacts or DR sources")
    phv.add_argument("--output-dir", default="", help="Output directory for harvested Canvas artifacts")
    phv.add_argument("--artifact-name", default="", help="Optional harvested Canvas artifact filename stem")
    phv.add_argument("--wait-finish-sec", type=int, default=60, help="Max seconds to wait if Gemini is still finishing")
    phv.add_argument("--list-pending", action="store_true", help="List 7-day pending media receipts awaiting zero-quota harvest")
    phv.add_argument("--clear-receipt", default="", help="Clear a local pending media receipt by task_id or 'all'")
    phv.add_argument("--no-manifest", action="store_true", help="Skip updating storyboard_manifest.json when harvesting images")
    phv.add_argument("--force", action="store_true", help="Force re-harvest even if task is already completed or baseline snapshot is missing")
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
    prs.add_argument("--output-dir", default="", help="Optional output directory override when resuming image/canvas task")
    prs.add_argument("--tool", choices=["none", "canvas", "deep_research"], default="none", help="Optional Gemini Web tool switch")
    prs.add_argument("--allow-tool-fallback", action="store_true")
    prs.add_argument("--artifact-name", default="", help="Optional Canvas artifact filename stem")
    prs.add_argument("--show-browser", action="store_true", help="Bring Chrome window to foreground to watch progress (default: silent background)")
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
    pimg = sub.add_parser("image", help="Generate images via Google Flow (0-credit default) or Gemini Web and save directly into workspace")
    pimg.add_argument("--task", default="", help="Inline image prompt")
    pimg.add_argument("--task-file", default="", help="Read image prompt from UTF-8 file")
    pimg.add_argument("--cwd", default="", help="Target workspace directory")
    pimg.add_argument("--host-agent", default="cli", help="Caller agent name (antigravity/codex/claude/trae/workbuddy/cursor/cli)")
    pimg.add_argument("--account", default="auto", help="Account ID/label or 'auto'")
    pimg.add_argument("--engine", choices=["auto", "flow", "gemini"], default="auto", help="Image engine: auto (follows config image_engine, default flow_first), flow, or gemini")
    pimg.add_argument("--model", default="", help="Optional comma-separated model candidates")
    pimg.add_argument("--output-dir", default="", help="Output directory (relative to --cwd or absolute; default <cwd>/outputs/wincontrol_images)")
    pimg.add_argument("--filename", default="", help="Output filename stem (auto-numbered if exists)")
    pimg.add_argument("--aspect", default="", help="Aspect ratio hint (e.g. 16:9, 9:16, 1:1, 4:3)")
    pimg.add_argument("--count", type=int, choices=[1, 2, 3, 4], default=1, help="Number of images per Flow request (1-4, default 1)")
    pimg.add_argument("--resolution", type=lambda s: str(s or "").strip().lower(), choices=["", "1k", "2k"], default="", help="Optional Flow image resolution (1k or 2k)")
    pimg.add_argument("--style", default="", help="Style hint")
    pimg.add_argument("--no-text", action="store_true", help="Avoid text/watermarks inside generated image")
    pimg.add_argument("--no-manifest", action="store_true", help="Skip updating storyboard_manifest.json")
    pimg.add_argument("--show-browser", action="store_true", help="Bring Chrome window to foreground to watch progress (default: silent background)")
    pimg.add_argument("--attach", action="append", default=[], help="Reference image path (repeatable)")
    pimg.add_argument("--attach-any", action="store_true", help="Allow attaching reference images outside workspace roots")
    pimg.add_argument("--batch-file", default="", help="Batch image jobs JSON file (uses studio_runner single-tab Flow reuse & quality gates)")
    pimg.add_argument("--resume", nargs="?", const="true", default="", help="Resume an existing image conversation by task_id/'last', or enable resume skip in --batch-file mode")
    pimg.add_argument("--no-resume", action="store_true", help="Disable resume skip when using --batch-file")
    pimg.add_argument("--dry-run", action="store_true", help="Validate --batch-file plan without launching browser")
    pimg.add_argument("--min-px", type=int, default=None, help="Minimum width/height threshold in --batch-file mode (default from config or 1024)")
    pimg.add_argument("--degraded-retry", type=int, default=None, help="Retry count when output is degraded_thumbnail or below --min-px in --batch-file mode")
    pimg.add_argument("--detach", action="store_true", help="Run in background worker and return task_id immediately")
    pimg.add_argument("--max-wait-sec", type=int, default=None)
    pimg.add_argument("--idle-timeout-sec", type=int, default=None)
    pimg.add_argument("--format", choices=["json", "text"], default="json")
    pimg.set_defaults(func=cmd_image)

    # studio (omni-media declarative pipeline: canvas + deep_research + batch flow images)
    pstudio = sub.add_parser("studio", help="Run an omni-media studio manifest (Canvas + Deep Research + batch Flow images)")
    pstudio.add_argument("--manifest", required=True, help="Path to studio manifest JSON file")
    pstudio.add_argument("--cwd", default="", help="Optional target workspace directory override")
    pstudio.add_argument("--output-dir", default="", help="Optional output directory override")
    pstudio.add_argument("--account", default="", help="Optional account ID/label override")
    pstudio_res = pstudio.add_mutually_exclusive_group()
    pstudio_res.add_argument("--resume", dest="resume", action="store_true", default=None, help="Skip already-completed jobs whose outputs meet quality gates")
    pstudio_res.add_argument("--no-resume", dest="resume", action="store_false", help="Force re-running all jobs in manifest")
    pstudio.add_argument("--dry-run", action="store_true", help="Validate manifest, dependencies, and credit guardrails without launching browser")
    pstudio.add_argument("--show-browser", action="store_true", help="Bring Chrome window to foreground to watch progress (default: silent background)")
    pstudio.add_argument("--min-px", type=int, default=None, help="Minimum width/height threshold for image quality gate (default from config or 1024)")
    pstudio.add_argument("--degraded-retry", type=int, default=None, help="Retry count when image output is degraded_thumbnail or below --min-px")
    pstudio.add_argument("--format", choices=["json", "text"], default="json")
    pstudio.set_defaults(func=cmd_studio)

    # video (dual-engine video generation with credit guardrails)
    pvid = sub.add_parser("video", help="Generate videos via Gemini Web (0-credit default) or Google Flow (explicit credit guard)")
    pvid.add_argument("--task", default="", help="Inline video prompt")
    pvid.add_argument("--task-file", default="", help="Read video prompt from UTF-8 file")
    pvid.add_argument("--cwd", default="", help="Target workspace directory")
    pvid.add_argument("--host-agent", default="cli", help="Caller agent name (antigravity/codex/claude/trae/workbuddy/cursor/cli)")
    pvid.add_argument("--account", default="auto", help="Account ID/label or 'auto'")
    pvid.add_argument("--engine", choices=["auto", "gemini", "flow"], default="auto", help="Video engine: auto (follows config video_engine), gemini (0 credits), or flow (credit-billed)")
    pvid.add_argument("--model", default="", help="Flow video model (veo_3_1_lite / omni_1_2_flash_720p / omni_1_2_flash_360p)")
    pvid.add_argument("--aspect", default="16:9", help="Video aspect ratio (16:9 or 9:16)")
    pvid.add_argument("--image-start", default="", help="Optional start-frame image path")
    pvid.add_argument("--image-end", default="", help="Optional end-frame image path")
    pvid.add_argument("--attach", action="append", default=[], help="Optional ingredient/reference image path (repeatable)")
    pvid.add_argument("--attach-any", action="store_true", help="Allow attaching reference images outside workspace roots")
    pvid.add_argument("--output-dir", default="", help="Output directory (relative to --cwd or absolute; default <cwd>/outputs/wincontrol_videos)")
    pvid.add_argument("--filename", default="", help="Output filename stem")
    pvid.add_argument("--max-credits", type=int, default=None, help="Hard per-call Flow credit ceiling (default from config: 30)")
    pvid.add_argument("--confirm-credits", type=int, default=None, help="Explicit user-confirmed credit allowance for Flow video generation")
    pvid.add_argument("--no-spend", action="store_true", help="Dry-run: read live Flow credit quote & balance without clicking Start generation")
    pvid.add_argument("--no-manifest", action="store_true", help="Skip updating storyboard_manifest.json")
    pvid.add_argument("--max-wait-sec", type=int, default=None)
    pvid.add_argument("--format", choices=["json", "text"], default="json")
    pvid.set_defaults(func=cmd_video)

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
    pir.add_argument("--agent", choices=["all", "antigravity", "codex", "claude", "trae", "workbuddy", "cursor", "generic"], default="")
    pir.add_argument("--all-connected", action="store_true", help="Upgrade all currently connected host agents (global Skills + project rules + installed Beta loop skills)")
    pir.add_argument("--force", action="store_true", help="Rewrite all connected host Skills even if already at latest version")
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
