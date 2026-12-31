"""Regression tests for v0.6.13:
- Bilingual needs_login/captcha detection & error_code propagation
- @WinControl editor-clear & caret-collapse anti-interleaving guard
- require_mention_chip pre-send abort (zero send when extension not mounted)
- Per-task MCP call delta & zero-MCP false-positive guard
- delegate --account auto failover on captcha/needs_login/mcp_unavailable
- harvest & open_or_attach_conversation_tab authuser URL alignment
- 12s fast submit-stall probe with single resubmit + fast fail
"""

from __future__ import annotations

import argparse
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import cdp_driver
import cdp_protocol
import delegate_cli
import worker_executor


class _FakeGateway:
    def __init__(self, task: dict, *, clients_snap: dict | None = None) -> None:
        self.task = dict(task)
        self.clients_snap = clients_snap or {"accounts": []}
        self.cooldowns: dict[str, dict] = {}
        self.done_payload: dict | None = None
        self.updates: list[dict] = []

    def get_task(self, tid: str) -> tuple[bool, dict]:
        return True, {"task": dict(self.task)}

    def update_task(self, payload: dict) -> tuple[bool, dict]:
        self.updates.append(dict(payload))
        self.task.update(payload)
        return True, {}

    def report_done(self, payload: dict) -> tuple[bool, dict]:
        self.done_payload = dict(payload)
        self.task.update(payload)
        return True, {}

    def list_clients(self) -> tuple[bool, dict]:
        return True, self.clients_snap

    def list_cooldowns(self) -> dict:
        return dict(self.cooldowns)

    def set_cooldown(self, key: str, sec: int, reason: str) -> None:
        self.cooldowns[key] = {"remaining_sec": int(sec), "reason": reason}


class TestV0613ReqWc001(unittest.TestCase):
    def test_01_probe_js_bilingual_needs_login_and_captcha(self) -> None:
        js = cdp_driver._build_probe_js()
        self.assertIn("登录|登入|立即登录", js)
        self.assertIn("ServiceLogin", js)
        self.assertIn("异常流量", js)
        self.assertIn("/sorry/", js)

    def test_02_wait_for_editor_ready_returns_needs_login_error_code(self) -> None:
        class _CdpLogin:
            def eval_js(self, expr, await_promise=False, timeout=8.0):
                return {"needsLogin": True, "hasCaptcha": False, "url": "https://gemini.google.com/app"}

        human_events: list[tuple[str, str, str]] = []
        with tempfile.TemporaryDirectory() as td:
            probe, err = cdp_driver._wait_for_editor_ready(
                _CdpLogin(),
                "PROBE",
                task_id="dl_login_1",
                diag_dir=Path(td),
                on_awaiting_human=lambda k, m, u: human_events.append((k, m, u)),
                sleep_fn=lambda _: None,
            )
        self.assertIsNone(probe)
        self.assertIsNotNone(err)
        self.assertEqual(err["status"], "needs_human")
        self.assertEqual(err["exit_code"], 4)
        self.assertEqual(err["error_code"], "needs_login")
        self.assertEqual(human_events[0][0], "login")

    def test_03_submit_turn_prompt_maps_insert_failed_to_needs_login(self) -> None:
        class _CdpProbeLogin:
            def eval_js(self, expr, await_promise=False, timeout=5.0):
                return {"needsLogin": True, "hasCaptcha": False, "url": "https://gemini.google.com/app"}

        mode_meta = {
            "resolved_ui_mode": "task",
            "resolved_model": "Neon",
            "resolved_thinking_level": "task_native",
            "ui_mode_fallback_reason": "",
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(cdp_driver, "_insert_mention_and_prompt", return_value=(False, False, "无法定位 Gemini 输入框")):
            _, _, _, err = cdp_driver._submit_turn_prompt(
                _CdpProbeLogin(),
                cdp_driver.load_selectors(),
                {"responseCount": 0, "userCount": 0, "url": "https://gemini.google.com/app"},
                "PROBE",
                mode_meta,
                prompt="hi",
                mention_app="WinControl",
                resume_existing=False,
                media_mode=False,
                task_id="dl_ins_login",
                diag_dir=Path(td),
                on_conversation_url=None,
                sleep_fn=lambda _: None,
            )
        self.assertIsNotNone(err)
        self.assertEqual(err["status"], "needs_human")
        self.assertEqual(err["exit_code"], 4)
        self.assertEqual(err["error_code"], "needs_login")

    def test_04_mention_attempt2_skips_duplicate_insert_when_editor_stuck(self) -> None:
        class _StubbornQuillCdp:
            def __init__(self) -> None:
                self.editor_text = ""
                self.inserted: list[str] = []
                self.keys: list[tuple] = []
                self.collapsed = 0

            def mouse_click(self, x, y):
                pass

            def press_key(self, key, code="", windows_vk=0, modifiers=0):
                self.keys.append((key, modifiers))

            def insert_text(self, text):
                self.inserted.append(text)
                self.editor_text += text

            def eval_js(self, expr, await_promise=False, timeout=5.0):
                if "deleteContentBackward" in expr:
                    # Simulate Quill refusing to clear existing mention text
                    return {"x": 100.0, "y": 200.0}
                if "range.collapse(false)" in expr:
                    self.collapsed += 1
                    return True
                if "replace(/\\u200b/g" in expr and "innerText" in expr:
                    return self.editor_text
                if "const needle =" in expr:
                    return None
                if "const disabled = Boolean" in expr:
                    return {"x": 500.0, "y": 600.0, "disabled": False}
                return None

        fake = _StubbornQuillCdp()
        ok, chip_ok, err = cdp_driver._insert_mention_and_prompt(
            fake,
            selectors=cdp_driver.load_selectors(),
            mention_app="WinControl",
            prompt="do task",
            sleep_fn=lambda _: None,
        )
        self.assertTrue(ok)
        self.assertFalse(chip_ok)
        self.assertEqual(err, "")
        # Should NOT have inserted '@' or 'WinControl' a second time
        self.assertEqual(fake.inserted.count("@WinControl"), 1)
        self.assertNotIn("@", fake.inserted)
        self.assertNotIn("WinControl", fake.inserted)
        self.assertGreaterEqual(fake.collapsed, 1)

    def test_05_require_mention_chip_aborts_before_send(self) -> None:
        class _DummyCdp:
            def eval_js(self, expr, await_promise=False, timeout=5.0):
                return None

        mode_meta = {
            "resolved_ui_mode": "task",
            "resolved_model": "Neon",
            "resolved_thinking_level": "task_native",
            "ui_mode_fallback_reason": "",
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(cdp_driver, "_insert_mention_and_prompt", return_value=(True, False, "")), \
             mock.patch.object(cdp_driver, "_submit_with_verification") as mock_sub:
            _, _, _, err = cdp_driver._submit_turn_prompt(
                _DummyCdp(),
                cdp_driver.load_selectors(),
                {"responseCount": 0, "userCount": 0, "url": "https://gemini.google.com/app"},
                "PROBE",
                mode_meta,
                prompt="hi",
                mention_app="WinControl",
                resume_existing=False,
                media_mode=False,
                require_mention_chip=True,
                task_id="dl_no_chip",
                diag_dir=Path(td),
                on_conversation_url=None,
                sleep_fn=lambda _: None,
            )
        mock_sub.assert_not_called()
        self.assertIsNotNone(err)
        self.assertEqual(err["error_code"], "mcp_extension_not_mounted")
        self.assertFalse(err["mention_chip_confirmed"])

    def test_06_zero_mcp_false_positive_guard(self) -> None:
        bad, _ = worker_executor._detect_mcp_tool_unavailable(
            {"status": "completed", "reply": "状态：failed（工具不可用）", "raw_reply": ""},
            exec_mode="mcp_duplex",
            task_started=False,
            task_mcp_calls=0,
            is_resume=False,
        )
        self.assertTrue(bad)

        bad2, _ = worker_executor._detect_mcp_tool_unavailable(
            {"status": "completed", "reply": "done", "mention_chip_confirmed": False},
            exec_mode="mcp_duplex",
            task_started=False,
            task_mcp_calls=0,
            is_resume=False,
        )
        self.assertTrue(bad2)

        bad3, _ = worker_executor._detect_mcp_tool_unavailable(
            {"status": "completed", "reply": "done", "resolved_ui_mode": "task", "conversation_url": "https://gemini.google.com/u/0/app/abcd1234"},
            exec_mode="mcp_duplex",
            task_started=False,
            task_mcp_calls=0,
            is_resume=False,
        )
        self.assertTrue(bad3)

        # Mocked simple "backup ok" without task URL / markers / chip=False stays allowed
        ok_mock, _ = worker_executor._detect_mcp_tool_unavailable(
            {"status": "completed", "reply": "backup ok", "raw_reply": "backup ok"},
            exec_mode="mcp_duplex",
            task_started=False,
            task_mcp_calls=0,
            is_resume=False,
        )
        self.assertFalse(ok_mock)

        # Any real MCP activity bypasses the guard
        ok_real, _ = worker_executor._detect_mcp_tool_unavailable(
            {"status": "completed", "reply": "状态：failed", "resolved_ui_mode": "task", "conversation_url": "https://gemini.google.com/u/0/app/abcd1234"},
            exec_mode="mcp_duplex",
            task_started=False,
            task_mcp_calls=2,
            is_resume=False,
        )
        self.assertFalse(ok_real)

    def test_07_per_task_mcp_delta_and_failover_on_needs_login(self) -> None:
        acc1 = {"id": "acc_alpha", "label": "Alpha", "cdp_port": 9222, "app_mention": "WinControl", "browser_mode": "managed_profile", "devmode_enabled": True}
        acc2 = {"id": "acc_beta", "label": "Beta", "cdp_port": 9233, "app_mention": "WinControl", "browser_mode": "managed_profile", "devmode_enabled": True}
        cfg = {
            "public_url": "https://example.trycloudflare.com",
            "allowed_roots": [str(delegate_cli.BASE_DIR)],
            "delegate": {"enabled": True, "accounts": [acc1, acc2]},
        }
        task = {"task_id": "dl_fo_login", "cwd": str(delegate_cli.BASE_DIR), "prompt": "hi", "requested_mode": "mcp", "account_id": "auto"}
        # Primary already has 109 historical cumulative tool_calls; must NOT block failover!
        clients_snap = {"accounts": [{"raw_account": "acc_alpha", "account_name": "Alpha", "tool_calls": 109, "is_local": False}]}
        gw = _FakeGateway(task, clients_snap=clients_snap)
        args = argparse.Namespace(attach_any=False, max_wait_sec=None, idle_timeout_sec=None, resume_url="", context_file=[])

        seen_ports: list[int] = []
        seen_require_chip: list[bool] = []

        def fake_open_tab(port, authuser, new_chat=True, browser_mode="managed_profile", force_new_tab=False):
            seen_ports.append(int(port))
            return {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/page"}

        def fake_run_turn(**kwargs):
            seen_require_chip.append(bool(kwargs.get("require_mention_chip", False)))
            if len(seen_ports) == 1:
                return {"status": "needs_human", "exit_code": 4, "error_code": "needs_login", "error": "login required"}
            return {"status": "completed", "exit_code": 0, "reply": "backup ok", "raw_reply": "backup ok"}

        with mock.patch.object(delegate_cli, "check_tunnel_online", return_value=(True, "")), \
             mock.patch.object(delegate_cli, "select_account_and_mode", return_value=(acc1, "mcp_duplex", "", "")), \
             mock.patch.object(delegate_cli, "select_failover_account", return_value=acc2), \
             mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")), \
             mock.patch.object(delegate_cli.cdp_driver, "open_or_reuse_gemini_tab", side_effect=fake_open_tab), \
             mock.patch.object(delegate_cli.cdp_driver, "run_gemini_web_turn", side_effect=fake_run_turn), \
             mock.patch.object(delegate_cli, "load_config", return_value=cfg):
            rc = delegate_cli._execute_worker_task(args, "dl_fo_login", cfg, gw)

        self.assertEqual(rc, 0)
        self.assertEqual(seen_ports, [9222, 9233])
        self.assertEqual(seen_require_chip, [False, True])
        self.assertEqual(gw.task.get("resolved_account"), "acc_beta")

    def test_08_approval_timeout_never_fails_over(self) -> None:
        self.assertFalse(
            delegate_cli.can_failover_after_turn_failure(
                requested_account="auto",
                is_resume=False,
                already_failed_over=False,
                turn={"status": "needs_human", "error_code": "approval_timeout"},
                gateway_tool_calls=0,
            )
        )
        self.assertTrue(
            delegate_cli.can_failover_after_turn_failure(
                requested_account="auto",
                is_resume=False,
                already_failed_over=False,
                turn={"status": "needs_human", "error_code": "captcha"},
                gateway_tool_calls=0,
            )
        )

    def test_09_normalize_and_harvest_authuser_alignment(self) -> None:
        u0_targets = [{"type": "page", "url": "https://gemini.google.com/u/0/app/existing1234", "webSocketDebuggerUrl": "ws://0"}]
        self.assertEqual(
            cdp_protocol.normalize_gemini_conversation_url(
                "https://gemini.google.com/u/2/app/target123456",
                authuser=2,
                browser_mode="managed_profile",
                targets=u0_targets,
            ),
            "https://gemini.google.com/u/0/app/target123456",
        )
        self.assertEqual(
            cdp_protocol.normalize_gemini_conversation_url(
                "https://gemini.google.com/u/0/app/target123456",
                authuser=1,
                browser_mode="attach_existing",
            ),
            "https://gemini.google.com/u/1/app/target123456",
        )

        # cmd_harvest passes acc authuser & browser_mode to open_or_attach_conversation_tab
        captured: dict = {}
        fake_cfg = {"delegate": {"accounts": [{"id": "acc_alpha", "cdp_port": 9223, "authuser": 2, "browser_mode": "managed_profile"}]}}
        fake_task = {
            "task_id": "dl_hv_align",
            "status": "failed",
            "submit_state": "Accepted",
            "account_id": "acc_alpha",
            "conversation_url": "https://gemini.google.com/u/0/app/hvconv123456",
            "execution_mode": "mcp_duplex",
            "nonce": "NONCE_A",
        }

        class _HvGw:
            def __init__(self, cfg):
                pass

            def get_task(self, tid):
                return True, {"task": fake_task}

            def report_done(self, payload):
                return True, {}

        def _fake_open(port, url, **kwargs):
            captured["port"] = port
            captured["url"] = url
            captured.update(kwargs)
            return {"webSocketDebuggerUrl": "ws://hv"}

        with mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg), \
             mock.patch.object(delegate_cli, "GatewayClient", _HvGw), \
             mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")), \
             mock.patch.object(cdp_driver, "open_or_attach_conversation_tab", side_effect=_fake_open), \
             mock.patch.object(cdp_driver, "harvest_gemini_conversation", return_value={"ok": True, "status": "completed", "exit_code": 0, "reply": "ok", "raw_reply": "ok"}):
            with redirect_stdout(io.StringIO()):
                rc = delegate_cli.main(["harvest", "dl_hv_align", "--format", "json"])
        self.assertEqual(rc, 0)
        self.assertEqual(captured.get("authuser"), 2)
        self.assertEqual(captured.get("browser_mode"), "managed_profile")

    def test_10_fast_submit_stall_probe_resubmits_then_fast_fails(self) -> None:
        clock = [1000.0]
        resubmits = [0]

        class _StuckCdp:
            def eval_js(self, expr, await_promise=False, timeout=8.0):
                if expr == "PROBE":
                    return {
                        "readyState": "complete",
                        "url": "https://gemini.google.com/u/0/app",
                        "conversationId": "",
                        "needsLogin": False,
                        "hasCaptcha": False,
                        "hasInput": True,
                        "editorTextLen": 433,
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
                if "const disabled = Boolean" in expr:
                    return {"x": 500.0, "y": 600.0, "disabled": False}
                return None

            def mouse_click(self, x, y):
                resubmits[0] += 1

        def _adv(sec: float) -> None:
            clock[0] += max(0.5, float(sec))

        mode_meta = {
            "resolved_ui_mode": "task",
            "resolved_model": "Neon",
            "resolved_thinking_level": "task_native",
            "ui_mode_fallback_reason": "",
        }
        baselines = {
            "baseline_count": 0,
            "baseline_users": 0,
            "baseline_img_total": 0,
            "baseline_img_srcs": set(),
            "baseline_reply": "",
            "had_conv_id": False,
            "mention_chip_confirmed": True,
        }
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(cdp_driver.time, "time", side_effect=lambda: clock[0]):
            clock_adv = lambda sec: clock.__setitem__(0, clock[0] + max(0.5, float(sec)))
            res = cdp_driver._poll_turn_until_done(
                _StuckCdp(),
                cdp_driver.load_selectors(),
                "PROBE",
                mode_meta,
                baselines,
                {},
                prompt="hi",
                nonce="n",
                reported_conv_url="",
                network_image_requests=[],
                image_tool_activated=False,
                image_tool_detail="",
                timeout_sec=240.0,
                idle_timeout_sec=240.0,
                early_check_sec=12.0,
                chat_pending_stall_sec=90.0,
                human_grace_sec=120.0,
                poll_external_done=None,
                poll_gateway_progress=None,
                on_conversation_url=None,
                on_awaiting_human=None,
                on_human_resolved=None,
                on_heartbeat=None,
                diag_dir=Path(td),
                task_id="dl_fast_probe",
                resume_existing=False,
                media_mode=False,
                output_dir=None,
                filename_stem="",
                cwd=None,
                expected_aspect="",
                prefer_full_size=True,
                shadow_probe_after_sec=60.0,
                cdp_port=9223,
                cdp_factory=None,
                sleep_fn=clock_adv,
            )
        elapsed = clock[0] - 1000.0
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["error_code"], "send_not_submitted")
        self.assertGreaterEqual(resubmits[0], 1)
        self.assertLess(elapsed, 30.0)

    def test_11_failover_skips_unmounted_backup_with_clear_reason(self) -> None:
        acc1 = {"id": "acc_alpha", "label": "Alpha", "cdp_port": 9222, "app_mention": "WinControl", "browser_mode": "managed_profile", "devmode_enabled": True}
        acc2 = {"id": "acc_beta", "label": "Beta", "cdp_port": 9233, "app_mention": "WinControl", "browser_mode": "managed_profile", "devmode_enabled": True}
        cfg = {
            "public_url": "https://example.trycloudflare.com",
            "allowed_roots": [str(delegate_cli.BASE_DIR)],
            "delegate": {"enabled": True, "accounts": [acc1, acc2]},
        }
        task = {"task_id": "dl_fo_skip", "cwd": str(delegate_cli.BASE_DIR), "prompt": "hi", "requested_mode": "mcp", "account_id": "auto"}
        gw = _FakeGateway(task)
        args = argparse.Namespace(attach_any=False, max_wait_sec=None, idle_timeout_sec=None, resume_url="", context_file=[])

        seen_ports: list[int] = []

        def fake_open_tab(port, authuser, new_chat=True, browser_mode="managed_profile", force_new_tab=False):
            seen_ports.append(int(port))
            return {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/page"}

        def fake_run_turn(**kwargs):
            if len(seen_ports) == 1:
                return {"status": "needs_human", "exit_code": 4, "error_code": "captcha", "error": "captcha detected"}
            return {"status": "failed", "exit_code": 1, "error_code": "mcp_extension_not_mounted", "error": "not mounted"}

        with mock.patch.object(delegate_cli, "check_tunnel_online", return_value=(True, "")), \
             mock.patch.object(delegate_cli, "select_account_and_mode", return_value=(acc1, "mcp_duplex", "", "")), \
             mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")), \
             mock.patch.object(delegate_cli.cdp_driver, "open_or_reuse_gemini_tab", side_effect=fake_open_tab), \
             mock.patch.object(delegate_cli.cdp_driver, "run_gemini_web_turn", side_effect=fake_run_turn), \
             mock.patch.object(delegate_cli, "load_config", return_value=cfg):
            rc = delegate_cli._execute_worker_task(args, "dl_fo_skip", cfg, gw)

        self.assertEqual(rc, 4)
        self.assertEqual(seen_ports, [9222, 9233])
        self.assertIn("account:acc_alpha", gw.cooldowns)
        self.assertIn("account:acc_beta", gw.cooldowns)
        self.assertIsNotNone(gw.done_payload)
        self.assertIn("acc_beta", str(gw.done_payload.get("error", "")))
        self.assertIn("mcp_extension_not_mounted", str(gw.done_payload.get("error", "")))

    def test_12_on_human_pops_browser_window_to_front(self) -> None:
        acc = {"id": "acc_alpha", "label": "Alpha", "cdp_port": 9234, "app_mention": "WinControl", "browser_mode": "managed_profile"}
        task = {"task_id": "dl_pop_human", "cwd": str(delegate_cli.BASE_DIR), "prompt": "hi"}
        gw = _FakeGateway(task)
        ctx = worker_executor._WorkerRuntime(
            task_id="dl_pop_human",
            acc=acc,
            acc_id="acc_alpha",
            exec_mode="mcp_duplex",
            port=9234,
            authuser=0,
            bmode="managed_profile",
            effective_cwd=delegate_cli.BASE_DIR,
            strategy={"ui_mode": "task", "thinking_level": "task_native"},
            live_prog={"ui_mode": "task", "thinking_level": "task_native", "model": "", "mcp_calls": 0, "last_stderr_mono": 0.0},
            exec_started_mono=0.0,
            nonce="n",
            start_tag="<s>",
            end_tag="</s>",
        )
        captured_restore: list[tuple] = []
        captured_run_kwargs: dict = {}

        def fake_run_turn(**kwargs):
            captured_run_kwargs.update(kwargs)
            cb = kwargs.get("on_awaiting_human")
            if callable(cb):
                cb("approval", "Allow/Deny", "https://gemini.google.com/u/0/app/convdemo12345678")
            return {"status": "needs_human", "exit_code": 4, "error_code": "approval_timeout"}

        cbs = worker_executor._make_worker_callbacks(ctx, task, gw, 180, lambda _: None)
        with mock.patch.object(delegate_cli.cdp_driver, "run_gemini_web_turn", side_effect=fake_run_turn), \
             mock.patch.object(
                 cdp_protocol,
                 "restore_chrome_window",
                 side_effect=lambda port, **kw: (captured_restore.append((port, kw)) or True),
             ):
            cbs["run_one_turn"](
                ws_url="ws://127.0.0.1:9234/page",
                ui_mode="task",
                thinking_level="task_native",
                model_candidates=["Neon"],
                timeout_sec=120.0,
                idle_timeout_sec=60.0,
            )

        self.assertEqual(len(captured_restore), 1)
        self.assertEqual(captured_restore[0][0], 9234)
        self.assertEqual(captured_restore[0][1]["preferred_url_substrings"][0], "convdemo12345678")


if __name__ == "__main__":
    unittest.main()
