"""WinControl_MCP v0.3.4 Mode, Thinking Level, Task Duplex & Self-Healing Test Suite."""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import cdp_driver
import delegate_cli
import redaction
import task_bus
import ui_state

passed = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  [PASS] {name}")
    else:
        failed += 1
        print(f"  [FAIL] {name}" + (f" -> {detail}" if detail else ""))


class RichFakeCdp:
    """In-memory CDP simulator covering Chat|Task toggle, gem-menu-item radios, Thinking level hover/click,
    two-beat @WinControl mention, Task transitional states, and 90s pending-response stall."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.mode = str(cfg.get("initial_mode", "chat"))
        self.model = str(cfg.get("initial_model", "Deeper analysis 4 Neon"))
        self.thinking = str(cfg.get("initial_thinking", "low"))
        self.menu_open = False
        self.thinking_sub_open = False
        self.submitted = False
        self.editor_text = ""
        self.mention_open = False
        self.mention_selected = False
        self.hover_points: list[tuple[float, float]] = []
        self.clicks: list[tuple[float, float]] = []
        self.inserted: list[str] = []
        self.stop_clicked = False
        self.probe_calls = 0

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        if method == "Input.dispatchMouseEvent" and (params or {}).get("type") == "mouseMoved":
            self.mouse_move(float(params["x"]), float(params["y"]))
        return {}

    def mouse_move(self, x: float, y: float) -> None:
        self.hover_points.append((x, y))
        if (x, y) == (830.0, 636.0) and self.menu_open and self.cfg.get("hover_opens_thinking", True):
            self.thinking_sub_open = True

    def mouse_click(self, x: float, y: float) -> None:
        self.clicks.append((x, y))
        # Chat / Task toggle
        if (x, y) == (691.0, 464.0) and not self.cfg.get("task_disabled", False):
            self.mode = "task"
        elif (x, y) == (634.0, 464.0):
            self.mode = "chat"
        # Model picker button
        elif (x, y) == (890.0, 400.0):
            self.menu_open = True
            self.thinking_sub_open = False
        # Model items
        elif (x, y) == (830.0, 572.0):
            self.model = "Deeper analysis 4 Neon"
            self.menu_open = False
        elif (x, y) == (830.0, 516.0):
            self.model = "Everyday help 4 Hydrogen"
            self.menu_open = False
        elif (x, y) == (830.0, 460.0):
            self.model = "Auto Adapts to your needs"
            self.menu_open = False
        # Thinking level trigger click fallback
        elif (x, y) == (830.0, 636.0):
            self.thinking_sub_open = True
        # Thinking level radio items
        elif (x, y) == (630.0, 508.0):
            self.thinking = "low"
            self.menu_open = False
            self.thinking_sub_open = False
        elif (x, y) == (630.0, 564.0):
            self.thinking = "medium"
            self.menu_open = False
            self.thinking_sub_open = False
        elif (x, y) == (630.0, 620.0):
            self.thinking = "high"
            self.menu_open = False
            self.thinking_sub_open = False
        # Mention option
        elif (x, y) == (663.0, 494.0):
            self.mention_open = False
            self.mention_selected = True
            self.editor_text = "WinControl\ufeff"
        # Send button
        elif (x, y) == (500.0, 600.0):
            self.submitted = True
            self.editor_text = ""
        # Stop button
        elif (x, y) == (510.0, 600.0):
            self.stop_clicked = True

    def press_key(self, key: str, code: str, vk: int) -> None:
        if key == "Escape":
            if self.thinking_sub_open:
                self.thinking_sub_open = False
            else:
                self.menu_open = False

    def insert_text(self, text: str) -> None:
        self.inserted.append(text)
        self.editor_text += text
        if self.cfg.get("require_two_beat_mention", False):
            # Only open mention popup if '@' was sent separately before 'WinControl'
            if text == "WinControl" and len(self.inserted) >= 2 and self.inserted[-2] == "@":
                self.mention_open = True
        else:
            if text.startswith("@"):
                self.mention_open = True

    def pop_event(self, method: str) -> dict[str, Any] | None:
        return None

    def close(self) -> None:
        pass

    def eval_js(self, expr: str, *, await_promise: bool = False, timeout: float = 10.0) -> Any:
        # 1. Probe JS
        if "activeApprovalCard" in expr:
            self.probe_calls += 1
            if not self.submitted:
                return {
                    "readyState": "complete",
                    "url": "https://gemini.google.com/u/0/app",
                    "conversationId": "",
                    "needsLogin": False,
                    "hasCaptcha": False,
                    "hasInput": True,
                    "hasModePicker": True,
                    "hasUiModeToggle": not self.cfg.get("task_missing", False),
                    "hasCopyBtn": False,
                    "editorTextLen": len(self.editor_text),
                    "hasSendBtn": True,
                    "sendEnabled": True,
                    "isGenerating": False,
                    "stopBtnPoint": None,
                    "activeApprovalCard": False,
                    "rateLimited": False,
                    "responseCount": 0,
                    "userCount": 0,
                    "thinkingTextLen": 0,
                    "taskStepCount": 0,
                    "lastReply": "",
                }
            seq = self.cfg.get("post_submit_probes") or []
            if seq:
                idx = min(max(0, self.probe_calls - 3), len(seq) - 1)
                base = {
                    "readyState": "complete",
                    "url": self.cfg.get("conv_url", "https://gemini.google.com/u/0/app/conv_v034_ok"),
                    "conversationId": cdp_driver.extract_conversation_id(
                        self.cfg.get("conv_url", "https://gemini.google.com/u/0/app/conv_v034_ok")
                    ),
                    "needsLogin": False,
                    "hasCaptcha": False,
                    "hasInput": True,
                    "hasModePicker": True,
                    "hasUiModeToggle": False,
                    "hasCopyBtn": False,
                    "editorTextLen": 0,
                    "hasSendBtn": True,
                    "sendEnabled": False,
                    "isGenerating": False,
                    "stopBtnPoint": {"x": 510.0, "y": 600.0},
                    "activeApprovalCard": False,
                    "rateLimited": False,
                    "responseCount": 1,
                    "userCount": 1,
                    "thinkingTextLen": 0,
                    "taskStepCount": 0,
                    "lastReply": "",
                }
                base.update(seq[idx])
                return base
            return {
                "readyState": "complete",
                "url": "https://gemini.google.com/u/0/app/conv_v034_ok",
                "conversationId": "conv_v034_ok",
                "needsLogin": False,
                "hasCaptcha": False,
                "hasInput": True,
                "hasModePicker": True,
                "hasUiModeToggle": False,
                "hasCopyBtn": True,
                "editorTextLen": 0,
                "hasSendBtn": True,
                "sendEnabled": False,
                "isGenerating": False,
                "stopBtnPoint": None,
                "activeApprovalCard": False,
                "rateLimited": False,
                "responseCount": 1,
                "userCount": 1,
                "thinkingTextLen": 0,
                "taskStepCount": 0,
                "lastReply": self.cfg.get("reply_text", "# 报告\n一切正常"),
            }

        # 2. UI Mode buttons
        if "aria-pressed" in expr and "aria-selected" in expr:
            if self.cfg.get("task_missing", False):
                return []
            return [
                {"text": "Chat", "pressed": self.mode == "chat", "disabled": False, "x": 634.0, "y": 464.0},
                {
                    "text": "Task",
                    "pressed": self.mode == "task",
                    "disabled": bool(self.cfg.get("task_disabled", False)),
                    "x": 691.0,
                    "y": 464.0,
                },
            ]

        # 3. Model picker lookup
        if "pickerPoint:" in expr:
            return {"ok": True, "pickerPoint": {"x": 890.0, "y": 400.0}, "pickerText": self.model}

        # 4. Menu items listing (models, Thinking level trigger, Thinking level submenu items)
        if "aria-checked" in expr and "const checked =" in expr:
            if not self.menu_open:
                return []
            items: list[dict[str, Any]] = []
            if self.mode == "chat":
                items.append({
                    "text": "Auto Adapts to your needs",
                    "role": "menuitemradio",
                    "checked": "auto" in self.model.lower(),
                    "disabled": False,
                    "x": 830.0,
                    "y": 460.0,
                })
            items.append({
                "text": "Everyday help 4 Hydrogen",
                "role": "menuitemradio",
                "checked": "hydrogen" in self.model.lower(),
                "disabled": False,
                "x": 830.0,
                "y": 516.0,
            })
            items.append({
                "text": "Deeper analysis 4 Neon",
                "role": "menuitemradio",
                "checked": "neon" in self.model.lower(),
                "disabled": bool(self.cfg.get("neon_disabled", False)),
                "x": 830.0,
                "y": 572.0,
            })
            if self.mode == "chat" and "neon" in self.model.lower():
                items.append({
                    "text": "Thinking level",
                    "role": "menuitem",
                    "checked": False,
                    "disabled": False,
                    "x": 830.0,
                    "y": 636.0,
                })
                if self.thinking_sub_open:
                    items.extend([
                        {"text": "Low Fast and efficient", "role": "menuitemradio", "checked": self.thinking == "low", "disabled": False, "x": 630.0, "y": 508.0},
                        {"text": "Medium Balanced depth", "role": "menuitemradio", "checked": self.thinking == "medium", "disabled": False, "x": 630.0, "y": 564.0},
                        {"text": "High Extra thorough", "role": "menuitemradio", "checked": self.thinking == "high", "disabled": False, "x": 630.0, "y": 620.0},
                    ])
            return items

        # 5. Focus & clear editor
        if "deleteContentBackward" in expr:
            self.editor_text = ""
            return {"x": 100.0, "y": 200.0}

        # 6. Mention option
        if "const needle =" in expr:
            return {"x": 663.0, "y": 494.0, "text": "wincontrol"} if self.mention_open else None

        # 7. Send button
        if "const disabled = Boolean" in expr and "aria-disabled" in expr:
            return {"x": 500.0, "y": 600.0, "disabled": False}

        # 8. Diagnostics
        if "visible_buttons" in expr:
            return {"url": "https://gemini.google.com/u/0/app", "readyState": "complete", "editor_preview": "", "editor_len": 0, "visible_buttons": [], "dialogs_or_cards": []}

        return None


def main() -> int:
    print("=== WinControl_MCP v0.3.4 Modes, Thinking Level & Self-Healing Tests ===")

    # 1. Pure-CSS & TrustedHTML compliance
    bad_sels = [
        f"{k}:{s}"
        for k, vals in cdp_driver.DEFAULT_SELECTORS.items()
        for s in vals
        if ":has-text(" in s or "text=/" in s
    ]
    check("selectors_pure_css_only", len(bad_sels) == 0, str(bad_sels))
    cdp_src = (BASE_DIR / "cdp_driver.py").read_text(encoding="utf-8")
    check("trusted_types_no_innerhtml_assign", ".innerHTML =" not in cdp_src and ".innerHTML=" not in cdp_src)

    # 2. 3-tier strategy resolution & inherit non-hijacking
    cfg_bal = {"delegate": {"default_session_preset": "balanced"}}
    acc_default = {"id": "acc_1", "label": "deancyla"}
    s_pure = delegate_cli.resolve_web_session_strategy(cfg_bal, acc_default, {"session_preset": "inherit", "ui_mode": "inherit", "thinking_level": "inherit"}, "mcp_duplex")
    check(
        "strategy_balanced_pure_mcp_is_chat_high",
        s_pure["preset"] == "balanced" and s_pure["ui_mode"] == "chat" and s_pure["thinking_level"] == "high" and s_pure["max_wait_sec"] == 240.0,
        str(s_pure),
    )

    s_attach = delegate_cli.resolve_web_session_strategy(cfg_bal, acc_default, {"attach_files": ["a.png"]}, "mcp_duplex")
    s_iso = delegate_cli.resolve_web_session_strategy(cfg_bal, acc_default, {"isolate": True}, "mcp_duplex")
    s_bundle = delegate_cli.resolve_web_session_strategy(cfg_bal, acc_default, {}, "bundle_fallback")
    check(
        "strategy_balanced_escalates_attach_isolate_bundle_to_task",
        s_attach["ui_mode"] == "task" and s_iso["ui_mode"] == "task" and s_bundle["ui_mode"] == "task" and s_attach["max_wait_sec"] == 480.0 and s_attach["idle_timeout_sec"] == 150.0,
        f"attach={s_attach['ui_mode']} iso={s_iso['ui_mode']} bundle={s_bundle['ui_mode']}",
    )

    # Console global change takes immediate effect when CLI leaves inherit
    cfg_task = {"delegate": {"default_session_preset": "task_neon"}}
    s_glb_task = delegate_cli.resolve_web_session_strategy(cfg_task, acc_default, {"session_preset": "inherit", "ui_mode": "inherit", "thinking_level": "inherit"}, "mcp_duplex")
    check("console_global_preset_honored_by_inherit", s_glb_task["preset"] == "task_neon" and s_glb_task["ui_mode"] == "task", str(s_glb_task))

    # Account override beats global; CLI override beats account
    acc_fast = {"id": "acc_2", "label": "alt", "session_preset": "chat_fast"}
    s_acc = delegate_cli.resolve_web_session_strategy(cfg_task, acc_fast, {"session_preset": "inherit", "ui_mode": "inherit", "thinking_level": "inherit"}, "mcp_duplex")
    s_cli = delegate_cli.resolve_web_session_strategy(cfg_task, acc_fast, {"session_preset": "inherit", "ui_mode": "chat", "thinking_level": "medium"}, "mcp_duplex")
    check(
        "three_tier_precedence_cli_gt_account_gt_global",
        s_acc["ui_mode"] == "chat" and s_acc["thinking_level"] == "low" and s_cli["thinking_level"] == "medium",
        f"acc={s_acc}, cli={s_cli}",
    )

    # Per-(account, mode) cooldown isolation: task cooling falls back to chat without rejecting account
    cds_task_only = {"account:acc_1:task": {"remaining_sec": 300}}
    s_cd = delegate_cli.resolve_web_session_strategy(cfg_task, acc_default, {}, "mcp_duplex", cooldowns=cds_task_only)
    check(
        "task_mode_cooldown_falls_back_to_chat_high",
        s_cd["ui_mode"] == "chat" and s_cd["thinking_level"] == "high" and s_cd["ui_mode_fallback_reason"] == "task_mode_cooling",
        str(s_cd),
    )

    # 3. Chat + 4 Neon + High hover selection + idempotent model check
    fake_chat = RichFakeCdp({"initial_mode": "chat", "initial_model": "Deeper analysis 4 Neon", "initial_thinking": "low", "hover_opens_thinking": True})
    res_chat = cdp_driver.run_gemini_web_turn(
        ws_url="ws://fake-chat",
        prompt="检查系统",
        nonce="n_high",
        mention_app="WinControl",
        model_candidates=["Neon", "Hydrogen", "Auto"],
        ui_mode="chat",
        thinking_level="high",
        cdp_factory=lambda _: fake_chat,
        sleep_fn=lambda _: None,
    )
    check(
        "chat_neon_high_hover_switch_ok",
        res_chat["status"] == "completed"
        and res_chat["resolved_ui_mode"] == "chat"
        and "Neon" in res_chat["resolved_model"]
        and res_chat["resolved_thinking_level"] == "high"
        and fake_chat.thinking == "high"
        and (830.0, 636.0) in fake_chat.hover_points,
        str(res_chat),
    )

    # 4. Thinking level click fallback when hover does not open submenu + Free account Neon disabled fallback
    fake_click_fb = RichFakeCdp({"initial_mode": "chat", "initial_model": "Deeper analysis 4 Neon", "initial_thinking": "low", "hover_opens_thinking": False})
    lvl_picked = cdp_driver._select_thinking_level_on_page(fake_click_fb, cdp_driver.DEFAULT_SELECTORS, "medium", sleep_fn=lambda _: None)
    check("thinking_level_click_fallback_ok", lvl_picked == "medium" and fake_click_fb.thinking == "medium", f"picked={lvl_picked}")

    fake_free = RichFakeCdp({"initial_mode": "chat", "initial_model": "Auto Adapts to your needs", "neon_disabled": True})
    res_model_free, _ = cdp_driver._select_model_on_page(fake_free, cdp_driver.DEFAULT_SELECTORS, ["Neon", "Hydrogen", "Auto"], sleep_fn=lambda _: None)
    check("model_skips_disabled_upsell_neon_to_hydrogen", "Hydrogen" in res_model_free and "Hydrogen" in fake_free.model, res_model_free)

    # 5. Task mode switch + two-beat '@' + 'WinControl' mention + transitional Watchdog guard
    fake_task = RichFakeCdp({
        "initial_mode": "chat",
        "require_two_beat_mention": True,
        "post_submit_probes": [
            {"isGenerating": False, "hasCopyBtn": False, "taskStepCount": 2, "lastReply": "Thinking it through"},
            {"isGenerating": False, "hasCopyBtn": False, "taskStepCount": 2, "lastReply": "Thinking it through"},
            {"isGenerating": False, "hasCopyBtn": False, "taskStepCount": 3, "lastReply": "Working on it"},
            {"isGenerating": False, "hasCopyBtn": False, "taskStepCount": 3, "lastReply": "Working on it"},
            {"isGenerating": False, "hasCopyBtn": False, "taskStepCount": 3, "lastReply": "Working on it"},
            {"isGenerating": False, "hasCopyBtn": True, "taskStepCount": 3, "lastReply": "Show thinking\nAnalyzing...\n# 最终报告\n数据正常\nComplete"},
            {"isGenerating": False, "hasCopyBtn": True, "taskStepCount": 3, "lastReply": "Show thinking\nAnalyzing...\n# 最终报告\n数据正常\nComplete"},
            {"isGenerating": False, "hasCopyBtn": True, "taskStepCount": 3, "lastReply": "Show thinking\nAnalyzing...\n# 最终报告\n数据正常\nComplete"},
        ],
    })
    res_task = cdp_driver.run_gemini_web_turn(
        ws_url="ws://fake-task",
        prompt="深度排查",
        nonce="n_task",
        mention_app="WinControl",
        model_candidates=["Neon", "Hydrogen"],
        ui_mode="task",
        thinking_level="high",
        cdp_factory=lambda _: fake_task,
        sleep_fn=lambda _: None,
    )
    check(
        "task_mode_two_beat_mention_transitional_guard_and_sanitize",
        res_task["status"] == "completed"
        and res_task["resolved_ui_mode"] == "task"
        and res_task["resolved_thinking_level"] == "task_native"
        and fake_task.mention_selected is True
        and "@" in fake_task.inserted and "WinControl" in fake_task.inserted
        and res_task["reply"] == "# 最终报告\n数据正常",
        f"res={res_task}, inserted={fake_task.inserted}",
    )

    # 6. Task button missing & disabled fallback reasons
    fake_no_task = RichFakeCdp({"task_missing": True})
    rm_miss, fr_miss = cdp_driver._select_ui_mode_on_page(fake_no_task, cdp_driver.DEFAULT_SELECTORS, "task", sleep_fn=lambda _: None)
    fake_dis_task = RichFakeCdp({"task_disabled": True})
    rm_dis, fr_dis = cdp_driver._select_ui_mode_on_page(fake_dis_task, cdp_driver.DEFAULT_SELECTORS, "task", sleep_fn=lambda _: None)
    check(
        "task_missing_and_disabled_explicit_fallbacks",
        (rm_miss, fr_miss) == ("chat", "task_button_missing") and (rm_dis, fr_dis) == ("chat", "task_quota_disabled"),
        f"miss={(rm_miss, fr_miss)}, dis={(rm_dis, fr_dis)}",
    )

    # 7. DOM sanitizer & short refusal detector
    dirty = "Show thinking\nAnalyzing workspace...\ncontext-codebase.zip\n# Summary\n```python\nComplete\n```\nreport.zip\nZIP\nComplete\n"
    clean = cdp_driver.sanitize_gemini_dom_text(dirty)
    check(
        "sanitize_strips_chrome_and_keeps_code_fences",
        clean == "# Summary\n```python\nComplete\n```",
        repr(clean),
    )
    check(
        "short_refusal_detector_accurate",
        cdp_driver.is_short_model_refusal("I'm sorry, I cannot access your local files directly.")
        and cdp_driver.is_short_model_refusal("抱歉，我无法直接访问您的本地文件。")
        and not cdp_driver.is_short_model_refusal("已完成检查，本机 CPU 12%，内存 48%。")
        and not cdp_driver.is_short_model_refusal("```txt\nI cannot access\n```"),
    )

    # 8. 90s Chat pending-response stall early abort
    fake_clock = [2000.0]
    orig_time = cdp_driver.time.time
    try:
        cdp_driver.time.time = lambda: fake_clock[0]
        def _adv(sec: float) -> None:
            fake_clock[0] += max(1.0, float(sec))

        fake_stall = RichFakeCdp({
            "conv_url": "https://gemini.google.com/u/0/app",
            "post_submit_probes": [{"url": "https://gemini.google.com/u/0/app", "conversationId": "", "responseCount": 0, "isGenerating": True, "lastReply": ""}],
        })
        res_stall = cdp_driver.run_gemini_web_turn(
            ws_url="ws://fake-stall",
            prompt="测试挂起",
            nonce="n_stall",
            ui_mode="chat",
            timeout_sec=240.0,
            idle_timeout_sec=90.0,
            chat_pending_stall_sec=90.0,
            cdp_factory=lambda _: fake_stall,
            sleep_fn=_adv,
        )
        check(
            "chat_90s_pending_stall_clicks_stop_and_fast_exits",
            res_stall["status"] == "failed" and res_stall.get("error_code") == "chat_pending_stall" and fake_stall.stop_clicked,
            str(res_stall),
        )
    finally:
        cdp_driver.time.time = orig_time

    # 9. Bounded single-shot self-healing state machine
    calls: list[dict[str, Any]] = []
    tab_opens: list[bool] = []
    cd_sets: list[tuple[str, int, str]] = []

    def _mock_open(force_new: bool) -> dict[str, Any]:
        tab_opens.append(force_new)
        return {"webSocketDebuggerUrl": f"ws://tab-{len(tab_opens)}"}

    # 9a. balanced + chat_pending_stall -> cold-reset escalate to Task once
    def _run_stall_to_task(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        if len(calls) == 1:
            return {"status": "failed", "error_code": "chat_pending_stall", "resolved_ui_mode": "chat"}
        return {"status": "completed", "resolved_ui_mode": "task", "resolved_model": "Deeper analysis 4 Neon", "reply": "Task恢复成功"}

    t_esc = delegate_cli._run_turn_with_self_heal(
        acc_id="acc_1",
        strategy=s_pure,
        model_cands=["Neon", "Hydrogen", "Auto"],
        open_tab_fn=_mock_open,
        run_turn_fn=_run_stall_to_task,
        set_cooldown_fn=lambda k, s, r: cd_sets.append((k, s, r)),
    )
    check(
        "self_heal_balanced_stall_escalates_once_cold_tab_to_task",
        t_esc["status"] == "completed"
        and t_esc["mode_escalated_reason"] == "chat_pending_stall_to_task"
        and tab_opens == [False, True]
        and len(calls) == 2
        and calls[1]["ui_mode"] == "task",
        f"t={t_esc}, opens={tab_opens}, calls={len(calls)}",
    )

    # 9b. chat_high + chat_pending_stall -> never touches Task, falls back to Chat Auto
    calls.clear(); tab_opens.clear()
    s_chat_high = delegate_cli.resolve_web_session_strategy({"delegate": {"default_session_preset": "chat_high"}}, acc_default, {}, "mcp_duplex")
    def _run_stall_to_auto(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        if len(calls) == 1:
            return {"status": "failed", "error_code": "chat_pending_stall", "resolved_ui_mode": "chat"}
        return {"status": "completed", "resolved_ui_mode": "chat", "resolved_model": "Auto", "reply": "Auto恢复"}

    t_auto = delegate_cli._run_turn_with_self_heal(
        acc_id="acc_1",
        strategy=s_chat_high,
        model_cands=["Neon", "Hydrogen", "Auto"],
        open_tab_fn=_mock_open,
        run_turn_fn=_run_stall_to_auto,
        set_cooldown_fn=lambda k, s, r: cd_sets.append((k, s, r)),
    )
    check(
        "self_heal_chat_high_stays_off_task_and_falls_back_auto",
        t_auto["mode_escalated_reason"] == "chat_pending_stall_to_chat_auto" and calls[1]["ui_mode"] == "chat" and calls[1]["model_candidates"] == ["Auto"],
        str(t_auto),
    )

    # 9c. short refusal -> escalates once to Task + task_quota_disabled cools ONLY :task
    calls.clear(); tab_opens.clear(); cd_sets.clear()
    def _run_refusal_to_task(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        if len(calls) == 1:
            return {"status": "completed", "resolved_ui_mode": "chat", "reply": "I'm sorry, I cannot access your local files.", "external_closed": False}
        return {"status": "completed", "resolved_ui_mode": "task", "reply": "已通过工具完成完整检查", "ui_mode_fallback_reason": "task_quota_disabled"}

    t_ref = delegate_cli._run_turn_with_self_heal(
        acc_id="acc_1",
        strategy=s_pure,
        model_cands=["Neon"],
        open_tab_fn=_mock_open,
        run_turn_fn=_run_refusal_to_task,
        set_cooldown_fn=lambda k, s, r: cd_sets.append((k, s, r)),
    )
    check(
        "self_heal_short_refusal_and_per_mode_task_cooldown_only",
        t_ref["mode_escalated_reason"] == "chat_refusal_to_task"
        and len(calls) == 2
        and cd_sets == [("account:acc_1:task", 600, "task_quota_disabled")],
        f"t={t_ref}, cds={cd_sets}",
    )

    # 10. TaskBus compact report (<= 3 KiB, report_read_hint) & ui_state badge/cooldown rendering
    with tempfile.TemporaryDirectory() as td:
        bus = task_bus.TaskBus(Path(td), redaction.SecretRedactor())
        t1 = bus.create_task(prompt="测试短报告", cwd=td, session_preset="balanced", ui_mode="inherit", thinking_level="inherit")
        bus.update_task(
            t1["task_id"],
            resolved_preset="balanced",
            resolved_ui_mode="chat",
            resolved_model="Deeper analysis 4 Neon",
            resolved_thinking_level="high",
            mode_escalated_reason="",
        )
        t1_done = bus.report_task_done(t1["task_id"], status="completed", summary="一切正常", full_markdown="\n".join(f"line {i}" for i in range(40)))
        rep1 = task_bus.TaskBus.build_compact_report(t1_done)
        rep1_bytes = len(json.dumps(rep1, ensure_ascii=False).encode("utf-8"))

        t2 = bus.create_task(prompt="测试长报告", cwd=td)
        t2_done = bus.report_task_done(t2["task_id"], status="completed", summary="长报告", full_markdown="\n".join(f"line {i}" for i in range(240)))
        rep2 = task_bus.TaskBus.build_compact_report(t2_done)

        check(
            "compact_report_v034_fields_hints_and_3kib_cap",
            rep1["preset"] == "balanced"
            and rep1["ui_mode"] == "chat"
            and rep1["thinking_level"] == "high"
            and rep1["report_read_hint"] == "short_report_read_full"
            and rep2["report_read_hint"] == "read_by_section"
            and rep1_bytes <= 3072,
            f"rep1={rep1}, rep2_hint={rep2.get('report_read_hint')}",
        )

        # ui_state activity feed badge + per-mode cooldown
        feed = ui_state.build_unified_activity_feed(
            {"delegate": {"accounts": [acc_default]}},
            clients_snap={},
            delegate_snap={"tasks": [t1_done]},
            filter_kind="delegate",
        )
        unified = ui_state.build_unified_accounts(
            {"delegate": {"accounts": [{**acc_default, "session_preset": "task_neon"}]}},
            clients_snap={},
            probes=[{"account_id": "acc_1", "cdp_reachable": True, "mcp_ready": True}],
            delegate_snap={"cooldowns": {"account:acc_1:task": {"remaining_sec": 420}}, "tasks": []},
        )
        check(
            "ui_state_shows_mode_badge_and_per_mode_cooldown",
            bool(feed)
            and "Chat · Neon(High)" in feed[0]["badge"]
            and unified["accounts"][0]["cooldown_task_sec"] == 420
            and unified["accounts"][0]["cooldown_chat_sec"] == 0
            and unified["accounts"][0]["session_preset_short"] == "Task·Neon",
            f"feed={feed}, acc={unified['accounts'][0]}",
        )

    # 11. Skill v0.3.4 template respects console default & interpolates cli_str cleanly
    sk = delegate_cli._render_unified_skill("antigravity", BASE_DIR / "wincontrol.bat")
    proj_r = delegate_cli._render_rule("antigravity", BASE_DIR / "wincontrol.bat", scope="project")
    check(
        "skill_v034_template_clean_and_honors_console_default",
        f'version: "{delegate_cli.SKILL_VERSION}"' in sk
        and "{cli_str}" not in sk
        and "report_read_hint" in sk
        and "NotificationTimeoutSeconds" in sk
        and "默认**不要**传 `--preset` / `--ui-mode` / `--thinking-level`" in sk
        and "300~480" in proj_r
        and "report_read_hint" in proj_r,
    )

    # 11b. Live on_mode_resolved callback fires BEFORE prompt submission & rich MCP summary fast-finishes without enrich stall
    mode_events: list[dict[str, str]] = []
    sleep_calls: list[float] = []
    fake_fast_done = RichFakeCdp({
        "initial_mode": "chat",
        "initial_model": "Deeper analysis 4 Neon",
        "initial_thinking": "low",
        "final_reply": "正在收尾回复",
        "ticks_before_done": 99,  # stays generating to prove fast-finish skips 45s enrich_grace
    })
    rich_mcp_summary = "# Full Windows Health Check\n" + ("- Detail line with real metrics.\n" * 50)
    res_fast_done = cdp_driver.run_gemini_web_turn(
        ws_url="ws://fake-fast-done",
        prompt="深度体检",
        nonce="n_fast",
        mention_app="WinControl",
        model_candidates=["Neon", "Hydrogen", "Auto"],
        ui_mode="task",
        thinking_level="inherit",
        poll_external_done=lambda: {"status": "completed", "summary": rich_mcp_summary, "exit_code": 0},
        on_mode_resolved=lambda info: mode_events.append(dict(info)),
        cdp_factory=lambda _: fake_fast_done,
        sleep_fn=lambda s: sleep_calls.append(s),
    )
    check(
        "on_mode_resolved_live_and_rich_mcp_summary_fast_finish",
        len(mode_events) == 1
        and mode_events[0].get("resolved_ui_mode") == "task"
        and "Neon" in mode_events[0].get("resolved_model", "")
        and mode_events[0].get("resolved_thinking_level") == "task_native"
        and res_fast_done["status"] == "completed"
        and res_fast_done.get("external_closed") is True
        and sum(1 for s in sleep_calls if s >= 1.0) == 0,
        f"mode_events={mode_events}, long_sleeps={sum(1 for s in sleep_calls if s >= 1.0)}",
    )

    # 12. Static AST guard: zero undefined names in core Python modules (prevents silent Tk callback crashes under pythonw)
    import ast
    import builtins

    _builtins = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__"}

    def _audit_undefined(py_path: Path) -> list[str]:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=py_path.name)
        mod_defs: set[str] = set()
        for st in tree.body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                mod_defs.add(st.name)
            elif isinstance(st, ast.Import):
                for al in st.names:
                    mod_defs.add(al.asname or al.name.split(".")[0])
            elif isinstance(st, ast.ImportFrom):
                for al in st.names:
                    mod_defs.add(al.asname or al.name)
            else:
                for nd in ast.walk(st):
                    if isinstance(nd, ast.Name) and isinstance(nd.ctx, ast.Store):
                        mod_defs.add(nd.id)
        errs: list[str] = []

        def _check_fn(fn: ast.AST, outer: set[str]) -> None:
            loc = set(outer)
            for arg in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs:
                loc.add(arg.arg)
            if fn.args.vararg:
                loc.add(fn.args.vararg.arg)
            if fn.args.kwarg:
                loc.add(fn.args.kwarg.arg)

            def _stores(nd: ast.AST) -> None:
                if isinstance(nd, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    if hasattr(nd, "name"):
                        loc.add(nd.name)
                    return
                if isinstance(nd, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                    return
                if isinstance(nd, ast.Name) and isinstance(nd.ctx, ast.Store):
                    loc.add(nd.id)
                elif isinstance(nd, ast.Import):
                    for al in nd.names:
                        loc.add(al.asname or al.name.split(".")[0])
                elif isinstance(nd, ast.ImportFrom):
                    for al in nd.names:
                        loc.add(al.asname or al.name)
                elif isinstance(nd, ast.ExceptHandler) and nd.name:
                    loc.add(nd.name)
                for ch in ast.iter_child_nodes(nd):
                    _stores(ch)

            def _walk(nd: ast.AST, bnd: set[str]) -> None:
                if isinstance(nd, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    bnd.add(nd.name)
                    _check_fn(nd, set(bnd))
                    return
                if isinstance(nd, ast.Lambda):
                    lb = set(bnd)
                    for arg in nd.args.posonlyargs + nd.args.args + nd.args.kwonlyargs:
                        lb.add(arg.arg)
                    if nd.args.vararg:
                        lb.add(nd.args.vararg.arg)
                    if nd.args.kwarg:
                        lb.add(nd.args.kwarg.arg)
                    for dv in nd.args.defaults + [x for x in nd.args.kw_defaults if x is not None]:
                        _walk(dv, bnd)
                    _walk(nd.body, lb)
                    return
                if isinstance(nd, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                    cb = set(bnd)
                    for g in nd.generators:
                        _walk(g.iter, cb)
                        for t in ast.walk(g.target):
                            if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store):
                                cb.add(t.id)
                        for cnd in g.ifs:
                            _walk(cnd, cb)
                    if isinstance(nd, ast.DictComp):
                        _walk(nd.key, cb)
                        _walk(nd.value, cb)
                    else:
                        _walk(nd.elt, cb)
                    return
                if isinstance(nd, ast.ExceptHandler):
                    if nd.type:
                        _walk(nd.type, bnd)
                    eb = set(bnd)
                    if nd.name:
                        eb.add(nd.name)
                    for st in nd.body:
                        _walk(st, eb)
                    return
                if isinstance(nd, ast.Name) and isinstance(nd.ctx, ast.Load):
                    if nd.id not in bnd and nd.id not in mod_defs and nd.id not in _builtins:
                        errs.append(f"{py_path.name}:L{nd.lineno}:{fn.name}:{nd.id}")
                    return
                for ch in ast.iter_child_nodes(nd):
                    _walk(ch, bnd)

            for st in fn.body:
                _stores(st)
            for st in fn.body:
                _walk(st, loc)

        for st in tree.body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _check_fn(st, set())
            elif isinstance(st, ast.ClassDef):
                for item in st.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _check_fn(item, set())
        return errs

    undef_all: list[str] = []
    for mod_name in ("tray_app.py", "ui_state.py", "delegate_cli.py", "cdp_driver.py", "task_bus.py", "server.py"):
        undef_all.extend(_audit_undefined(BASE_DIR / mod_name))
    check("core_modules_zero_undefined_names", len(undef_all) == 0, str(undef_all))

    print(f"\nResult: {passed}/{passed + failed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
