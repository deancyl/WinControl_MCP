"""WinControl_MCP v0.3.3 High-Resilience CDP Duplex Engine Test Suite."""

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


class FakeCdp:
    """Deterministic in-memory CDP simulator covering mention menu, retries, timeouts, and harvest."""

    def __init__(self, script: dict[str, Any]) -> None:
        self.script = script
        self.inserted: list[str] = []
        self.clicks: list[tuple[float, float]] = []
        self.keys: list[str] = []
        self.probe_calls = 0
        self.send_click_count = 0
        self.editor_text = str(script.get("initial_editor", ""))
        self.mention_menu_open = False
        self.mention_selected = False
        self.submitted = False
        self.closed = False

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        return {}

    def mouse_click(self, x: float, y: float) -> None:
        self.clicks.append((x, y))
        if (x, y) == (120.0, 220.0):
            # Clicked mention option
            self.mention_menu_open = False
            self.mention_selected = True
            self.editor_text = "WinControl\ufeff"
        elif (x, y) == (500.0, 600.0):
            # Clicked Send button
            self.send_click_count += 1
            succeed_on = int(self.script.get("submit_succeed_on_click", 1))
            if succeed_on > 0 and self.send_click_count >= succeed_on:
                self.submitted = True
                self.editor_text = ""

    def press_key(self, key: str, code: str, vk: int) -> None:
        self.keys.append(key)
        if key == "Enter" and self.script.get("submit_succeed_on_enter"):
            self.submitted = True
            self.editor_text = ""

    def insert_text(self, text: str) -> None:
        self.inserted.append(text)
        self.editor_text += text
        if text.startswith("@") and self.script.get("has_mention_menu", True):
            self.mention_menu_open = True

    def pop_event(self, method: str) -> dict[str, Any] | None:
        return None

    def close(self) -> None:
        self.closed = True

    def eval_js(self, expr: str, *, await_promise: bool = False, timeout: float = 10.0) -> Any:
        # 1. Probe JS (must check BEFORE generic keyword matches because probe embeds selector names)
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
                    "editorTextLen": len(self.editor_text),
                    "hasSendBtn": True,
                    "sendEnabled": True,
                    "isGenerating": False,
                    "activeApprovalCard": False,
                    "rateLimited": False,
                    "responseCount": 0,
                    "userCount": 0,
                    "thinkingTextLen": 0,
                    "lastReply": "",
                }
            seq = self.script.get("post_submit_probes") or []
            idx = min(max(0, self.probe_calls - 3), len(seq) - 1) if seq else -1
            if idx >= 0:
                base = {
                    "readyState": "complete",
                    "url": self.script.get("conv_url", "https://gemini.google.com/u/0/app/abc123456789"),
                    "conversationId": "abc123456789",
                    "needsLogin": False,
                    "hasCaptcha": False,
                    "hasInput": True,
                    "editorTextLen": 0,
                    "hasSendBtn": True,
                    "sendEnabled": False,
                    "isGenerating": False,
                    "activeApprovalCard": False,
                    "rateLimited": False,
                    "responseCount": 1,
                    "userCount": 1,
                    "thinkingTextLen": 0,
                    "lastReply": "",
                }
                base.update(seq[idx])
                return base
            return {
                "readyState": "complete",
                "url": self.script.get("conv_url", "https://gemini.google.com/u/0/app/abc123456789"),
                "conversationId": "abc123456789",
                "needsLogin": False,
                "hasCaptcha": False,
                "hasInput": True,
                "editorTextLen": 0,
                "hasSendBtn": True,
                "sendEnabled": False,
                "isGenerating": False,
                "activeApprovalCard": False,
                "rateLimited": False,
                "responseCount": 1,
                "userCount": 1,
                "thinkingTextLen": 0,
                "lastReply": self.script.get("reply_text", "已完成检查"),
            }
        # 2. Focus & clear editor
        if "deleteContentBackward" in expr:
            self.editor_text = ""
            return {"x": 100.0, "y": 200.0}
        # 3. Mention option search
        if "const needle =" in expr:
            if self.mention_menu_open:
                return {"x": 120.0, "y": 220.0, "text": "wincontrol"}
            return None
        # 4. Send button search
        if "const disabled = Boolean" in expr and "aria-disabled" in expr:
            return {"x": 500.0, "y": 600.0, "disabled": False}
        # 5. Diagnostics snapshot
        if "visible_buttons" in expr and "dialogs_or_cards" in expr:
            return {
                "url": self.script.get("conv_url") if self.submitted else "https://gemini.google.com/u/0/app",
                "readyState": "complete",
                "editor_preview": self.editor_text[:100],
                "editor_len": len(self.editor_text),
                "visible_buttons": [{"text": "Send message", "aria": "Send message", "disabled": False}],
                "dialogs_or_cards": [],
            }
        return None


def main() -> int:
    print("=== WinControl_MCP v0.3.3 CDP Resilience Test Suite ===")

    # 1. Pure-CSS selector compliance (zero Playwright pseudo-classes)
    bad_sels = [
        f"{k}:{s}"
        for k, vals in cdp_driver.DEFAULT_SELECTORS.items()
        for s in vals
        if ":has-text(" in s or "text=/" in s
    ]
    check("selectors_pure_css_only", len(bad_sels) == 0, str(bad_sels))
    cdp_src = (BASE_DIR / "cdp_driver.py").read_text(encoding="utf-8")
    check("trusted_types_no_innerhtml_assign", ".innerHTML =" not in cdp_src and ".innerHTML=" not in cdp_src)

    # 2. Blank Gemini home & conversation URL helpers
    check("blank_home_matches_u0_and_root", cdp_driver.is_blank_gemini_home("https://gemini.google.com/u/0/app") and cdp_driver.is_blank_gemini_home("https://gemini.google.com/app"))
    check("blank_home_rejects_active_conv", not cdp_driver.is_blank_gemini_home("https://gemini.google.com/u/0/app/a1b2c3d4e5f6"))
    check("extract_conv_id", cdp_driver.extract_conversation_id("https://gemini.google.com/u/0/app/9f8e7d6c5b4a") == "9f8e7d6c5b4a")

    # 3. Tab reuse: managed_profile reuses redirected /u/0/app when configured authuser=1; attach_existing does not cross slots
    orig_get = cdp_driver._http_get_json
    orig_put = cdp_driver._http_put_json
    put_calls: list[str] = []
    try:
        cdp_driver._http_get_json = lambda url, timeout=4.0: [
            {"type": "page", "url": "https://gemini.google.com/u/0/app", "webSocketDebuggerUrl": "ws://tab-u0"}
        ]
        cdp_driver._http_put_json = lambda url, timeout=5.0: (put_calls.append(url) or {"webSocketDebuggerUrl": "ws://new-tab"})

        t_managed = cdp_driver.open_or_reuse_gemini_tab(9223, authuser=1, new_chat=True, browser_mode="managed_profile")
        check("managed_profile_reuses_redirected_blank_tab", t_managed["webSocketDebuggerUrl"] == "ws://tab-u0" and len(put_calls) == 0)

        t_attach = cdp_driver.open_or_reuse_gemini_tab(9222, authuser=7, new_chat=True, browser_mode="attach_existing")
        check("attach_existing_respects_authuser_isolation", t_attach["webSocketDebuggerUrl"] == "ws://new-tab" and len(put_calls) == 1)
    finally:
        cdp_driver._http_get_json = orig_get
        cdp_driver._http_put_json = orig_put

    with tempfile.TemporaryDirectory() as td:
        diag_dir = Path(td) / "diag"

        # 4. Two-stage @WinControl mention + retry submit succeeding on 2nd click + conversation_url callback
        conv_urls_seen: list[str] = []
        s_tag, e_tag = cdp_driver.result_delimiters("n123")
        fake1 = FakeCdp({
            "has_mention_menu": True,
            "submit_succeed_on_click": 2,
            "conv_url": "https://gemini.google.com/u/0/app/conv99887766",
            "reply_text": f"{s_tag}\n体检完成\n{e_tag}",
        })
        res1 = cdp_driver.run_gemini_web_turn(
            ws_url="ws://fake1",
            prompt="请做系统体检",
            nonce="n123",
            mention_app="WinControl",
            on_conversation_url=lambda u: conv_urls_seen.append(u),
            diag_dir=diag_dir,
            task_id="dl_test_retry",
            cdp_factory=lambda _: fake1,
            sleep_fn=lambda _: None,
        )
        check(
            "two_stage_mention_and_retry_submit_ok",
            res1["status"] == "completed"
            and res1["reply"] == "体检完成"
            and fake1.mention_selected is True
            and fake1.inserted[0] == "@WinControl"
            and fake1.send_click_count == 2
            and conv_urls_seen == ["https://gemini.google.com/u/0/app/conv99887766"],
            f"res={res1}, clicks={fake1.send_click_count}, inserted={fake1.inserted}",
        )

        # 5. All 3 submit attempts fail -> fast fail send_not_submitted + diag JSON written
        fake2 = FakeCdp({"has_mention_menu": True, "submit_succeed_on_click": 99})
        res2 = cdp_driver.run_gemini_web_turn(
            ws_url="ws://fake2",
            prompt="测试失败快退",
            nonce="n456",
            mention_app="WinControl",
            diag_dir=diag_dir,
            task_id="dl_test_sendfail",
            cdp_factory=lambda _: fake2,
            sleep_fn=lambda _: None,
        )
        diag_p = Path(res2.get("diag_path", ""))
        check(
            "submit_3x_fail_fast_exits_with_diag",
            res2["status"] == "failed"
            and res2.get("error_code") == "send_not_submitted"
            and fake2.send_click_count == 3
            and diag_p.is_file()
            and "send_not_submitted" in diag_p.read_text(encoding="utf-8"),
            f"res={res2}",
        )

        # 6. Dual-source idle timeout: silent DOM + silent MCP -> triggers idle_timeout with conversation_url & harvest hint
        fake_clock = [1000.0]
        orig_time = cdp_driver.time.time
        try:
            cdp_driver.time.time = lambda: fake_clock[0]
            def _adv(sec: float) -> None:
                fake_clock[0] += max(0.5, float(sec))

            fake3 = FakeCdp({
                "has_mention_menu": False,
                "submit_succeed_on_click": 1,
                "conv_url": "https://gemini.google.com/u/0/app/conv_idle_9999",
                "post_submit_probes": [{"responseCount": 0, "lastReply": "", "isGenerating": False}],
            })
            res3 = cdp_driver.run_gemini_web_turn(
                ws_url="ws://fake3",
                prompt="测试无进展超时",
                nonce="n789",
                timeout_sec=240.0,
                idle_timeout_sec=30.0,
                poll_gateway_progress=lambda: (0.0, 0, False),
                diag_dir=diag_dir,
                task_id="dl_test_idle",
                cdp_factory=lambda _: fake3,
                sleep_fn=_adv,
            )
            check(
                "dual_timeout_idle_triggers_early_with_harvest_hint",
                res3["status"] == "failed"
                and res3.get("error_code") == "idle_timeout"
                and "harvest dl_test_idle" in res3.get("error", "")
                and res3.get("conversation_url") == "https://gemini.google.com/u/0/app/conv_idle_9999"
                and (fake_clock[0] - 1000.0) < 100.0,
                f"elapsed={fake_clock[0]-1000.0}, res={res3}",
            )

            # 7. Active MCP gateway tool_calls reset idle timer even when DOM text is quiet
            fake_clock[0] = 2000.0
            gw_ticks = [0]
            def _active_gw() -> tuple[float, int, bool]:
                gw_ticks[0] += 1
                return (fake_clock[0], gw_ticks[0], True)

            done_after = [0]
            def _ext_done() -> dict[str, Any] | None:
                done_after[0] += 1
                if (fake_clock[0] - 2000.0) >= 45.0:
                    return {"status": "completed", "exit_code": 0, "summary": "MCP 后台工具长跑成功"}
                return None

            fake4 = FakeCdp({
                "has_mention_menu": False,
                "submit_succeed_on_click": 1,
                "conv_url": "https://gemini.google.com/u/0/app/conv_mcp_busy",
                "post_submit_probes": [{"responseCount": 0, "lastReply": "", "isGenerating": False}],
            })
            res4 = cdp_driver.run_gemini_web_turn(
                ws_url="ws://fake4",
                prompt="长工具任务",
                nonce="n000",
                timeout_sec=240.0,
                idle_timeout_sec=25.0,
                poll_external_done=_ext_done,
                poll_gateway_progress=_active_gw,
                cdp_factory=lambda _: fake4,
                sleep_fn=_adv,
            )
            check(
                "mcp_gateway_progress_prevents_false_idle_timeout",
                res4["status"] == "completed" and res4.get("external_closed") is True,
                f"res={res4}",
            )
        finally:
            cdp_driver.time.time = orig_time

        # 8. Zero-quota harvest reads existing conversation without sending any prompt
        fake_hv = FakeCdp({
            "conv_url": "https://gemini.google.com/u/0/app/conv_hv_8888",
            "reply_text": "这是网页端已完成的零额度拾取报告。",
        })
        fake_hv.submitted = True
        hv_res = cdp_driver.harvest_gemini_conversation(
            ws_url="ws://fake_hv",
            wait_finish_sec=10.0,
            cdp_factory=lambda _: fake_hv,
            sleep_fn=lambda _: None,
        )
        check(
            "zero_quota_harvest_reads_without_sending",
            hv_res["ok"] is True
            and "零额度拾取报告" in hv_res["reply"]
            and len(fake_hv.inserted) == 0
            and len(fake_hv.clicks) == 0,
            f"hv={hv_res}",
        )

        # 9. task_bus compact report exposes conversation_url, diag_path & harvest_cmd on timeout
        bus = task_bus.TaskBus(Path(td) / "rt", redaction.SecretRedactor())
        t_rec = bus.create_task(prompt="demo", cwd=td, host_agent="antigravity")
        bus.update_task(t_rec["task_id"], conversation_url="https://gemini.google.com/u/0/app/conv12345678", diag_path=str(diag_p))
        bus.report_task_done(t_rec["task_id"], status="failed", error="idle_timeout", exit_code=1)
        rep = task_bus.TaskBus.build_compact_report(bus.get_task(t_rec["task_id"]) or {})
        check(
            "task_bus_report_includes_harvest_and_diag",
            rep.get("conversation_url") == "https://gemini.google.com/u/0/app/conv12345678"
            and "wincontrol harvest" in rep.get("harvest_cmd", "")
            and rep.get("diag_path") == str(diag_p),
            f"rep={rep}",
        )

        # 10. Unified SKILL.md template has no unexpanded {cli_str}
        skill_txt = delegate_cli._render_unified_skill("antigravity", BASE_DIR / "wincontrol.bat")
        check("skill_template_interpolates_cli_str", "{cli_str}" not in skill_txt and "harvest <task_id>" in skill_txt)

        # 11. External win_report_task_done with short summary still waits to capture full rich web reply
        rich_body = "# 完整体检报告\n" + ("详细系统指标表格行\n" * 60)
        ext_done_called = [0]
        def _ext_short() -> dict[str, Any] | None:
            ext_done_called[0] += 1
            return {
                "status": "completed",
                "exit_code": 0,
                "summary": "简短 20 字摘要",
                "report_path": "",
            }

        fake_enrich = FakeCdp({
            "has_mention_menu": False,
            "submit_succeed_on_click": 1,
            "conv_url": "https://gemini.google.com/u/0/app/conv_enrich_7777",
            "post_submit_probes": [
                {"isGenerating": True, "lastReply": "# 完整体检报告\n正在输出..."},
                {"isGenerating": False, "lastReply": rich_body},
                {"isGenerating": False, "lastReply": rich_body},
            ],
        })
        res_enrich = cdp_driver.run_gemini_web_turn(
            ws_url="ws://fake_enrich",
            prompt="体检",
            nonce="nenr",
            poll_external_done=_ext_short,
            cdp_factory=lambda _: fake_enrich,
            sleep_fn=lambda _: None,
        )
        check(
            "external_closed_enriches_full_web_reply",
            res_enrich["status"] == "completed"
            and res_enrich.get("external_closed") is True
            and res_enrich.get("reply") == "简短 20 字摘要"
            and len(res_enrich.get("raw_reply", "")) >= len(rich_body),
            f"raw_len={len(res_enrich.get('raw_reply', ''))}",
        )

    print(f"\nResult: {passed}/{passed + failed} passed, {failed} failed.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
