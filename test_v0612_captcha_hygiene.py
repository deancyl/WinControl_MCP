from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cdp_driver
import cdp_protocol
import task_bus
import tray_app
import worker_executor


class TestCaptchaHygieneV0612(unittest.TestCase):
    def test_gemini_app_url_managed_vs_attach(self) -> None:
        self.assertEqual(cdp_protocol.gemini_app_url(0, browser_mode="managed_profile"), "https://gemini.google.com/app")
        self.assertEqual(cdp_protocol.gemini_app_url(None, browser_mode="managed_profile"), "https://gemini.google.com/app")
        self.assertEqual(cdp_protocol.gemini_app_url(1, browser_mode="attach_existing"), "https://gemini.google.com/u/1/app")
        self.assertEqual(cdp_protocol.gemini_app_url(1), "https://gemini.google.com/u/1/app")

    def test_open_or_reuse_normalizes_stale_managed_authuser(self) -> None:
        created_urls: list[str] = []
        fake_tabs = [
            {
                "id": "T0",
                "type": "page",
                "url": "https://gemini.google.com/u/0/app/abcdef1234",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/T0",
            }
        ]

        def _fake_create(port, url, **kwargs):
            created_urls.append(url)
            return {"id": "T1", "type": "page", "url": url, "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/T1"}

        with mock.patch.object(cdp_protocol, "create_tab_in_background", side_effect=_fake_create):
            cdp_protocol.open_or_reuse_gemini_tab(
                9223,
                1,
                browser_mode="managed_profile",
                force_new_tab=True,
                _http_get_json_fn=lambda *a, **k: fake_tabs,
            )
        self.assertEqual(created_urls, ["https://gemini.google.com/app"])

    def test_find_reusable_gemini_tab_skips_sorry_login_and_leased(self) -> None:
        fake_tabs = [
            {"id": "BAD1", "type": "page", "url": "https://www.google.com/sorry/index?continue=x", "webSocketDebuggerUrl": "ws://1"},
            {"id": "BAD2", "type": "page", "url": "https://accounts.google.com/signin", "webSocketDebuggerUrl": "ws://2"},
            {"id": "LEASED", "type": "page", "url": "https://gemini.google.com/u/0/app", "webSocketDebuggerUrl": "ws://3"},
            {"id": "CONV_NEW", "type": "page", "url": "https://gemini.google.com/u/0/app/new1234567", "webSocketDebuggerUrl": "ws://4"},
            {"id": "CONV_OLD", "type": "page", "url": "https://gemini.google.com/u/0/app/old1234567", "webSocketDebuggerUrl": "ws://5"},
        ]
        tab = cdp_protocol.find_reusable_gemini_tab(
            9223,
            exclude_tab_ids={"LEASED"},
            _http_get_json_fn=lambda *a, **k: fake_tabs,
        )
        self.assertIsNotNone(tab)
        self.assertEqual(tab["id"], "CONV_OLD")

        # Blank home tab takes priority over conversation tab
        fake_tabs.append({"id": "HOME", "type": "page", "url": "https://gemini.google.com/app", "webSocketDebuggerUrl": "ws://6"})
        tab2 = cdp_protocol.find_reusable_gemini_tab(
            9223,
            exclude_tab_ids={"LEASED"},
            _http_get_json_fn=lambda *a, **k: fake_tabs,
        )
        self.assertEqual(tab2["id"], "HOME")

    def test_acquire_isolated_tab_warm_reuse_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(Path(td))
            t1 = tb.create_task(prompt="p", cwd=td, account_id="acc1")

            class _FakeGw:
                def claim_tab_lease(self, tid, tab_id, *, cdp_port=0, account_id=""):
                    return tb.claim_tab_lease(tid, tab_id, cdp_port=cdp_port, account_id=account_id)

                def list_leased_tabs(self, cdp_port=0, exclude_task_id=""):
                    return tb.get_leased_tab_ids(cdp_port=cdp_port, exclude_task_id=exclude_task_id)

            ctx = worker_executor._WorkerRuntime(
                task_id=t1["task_id"],
                acc={"id": "acc1"},
                acc_id="acc1",
                exec_mode="mcp_duplex",
                port=9223,
                authuser=0,
                bmode="managed_profile",
                effective_cwd=Path(td),
                strategy={},
                live_prog={},
                exec_started_mono=0.0,
                nonce="n",
                start_tag="<s>",
                end_tag="</s>",
            )
            open_calls: list[bool] = []
            chosen = worker_executor._acquire_isolated_tab(
                ctx,
                _FakeGw(),
                lambda rn: (open_calls.append(rn) or {"id": "NEW", "webSocketDebuggerUrl": "ws://new"}),
                allow_warm_reuse=True,
                warm_finder_fn=lambda port, exclude_tab_ids=None: {"id": "WARM", "webSocketDebuggerUrl": "ws://warm"},
            )
            self.assertEqual(chosen["id"], "WARM")
            self.assertTrue(chosen.get("_reused_warm"))
            self.assertEqual(open_calls, [])

            # If warm tab is already leased by another task, falls back to cold new tab
            t2 = tb.create_task(prompt="p2", cwd=td, account_id="acc1")
            ctx.task_id = t2["task_id"]
            chosen2 = worker_executor._acquire_isolated_tab(
                ctx,
                _FakeGw(),
                lambda rn: (open_calls.append(rn) or {"id": "COLD", "webSocketDebuggerUrl": "ws://cold"}),
                allow_warm_reuse=True,
                warm_finder_fn=lambda port, exclude_tab_ids=None: {"id": "WARM", "webSocketDebuggerUrl": "ws://warm"},
            )
            self.assertEqual(chosen2["id"], "COLD")
            self.assertEqual(open_calls, [True])

    def test_reset_tab_to_new_chat_success_and_failure(self) -> None:
        class _OkCdp:
            def eval_js(self, expr, await_promise=False, timeout=5.0):
                if "querySelectorAll" in expr:
                    return True
                return {"url": "https://gemini.google.com/app", "hasInput": True}

        ok, st = cdp_driver._reset_tab_to_new_chat(_OkCdp(), cdp_driver.load_selectors(), "PROBE", sleep_fn=lambda _: None)
        self.assertTrue(ok)
        self.assertIsNotNone(st)

        class _FailCdp:
            def eval_js(self, expr, await_promise=False, timeout=5.0):
                return False

        ok2, st2 = cdp_driver._reset_tab_to_new_chat(_FailCdp(), cdp_driver.load_selectors(), "PROBE", sleep_fn=lambda _: None)
        self.assertFalse(ok2)
        self.assertIsNone(st2)

    def test_task_bus_pacing_wait_and_clear_account_cooldowns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(Path(td))
            self.assertEqual(tb.get_account_pacing_wait("acc_x", 25.0), 0.0)
            t = tb.create_task(prompt="p", cwd=td, account_id="acc_x")
            tb.report_task_done(t["task_id"], status="completed", summary="ok", exit_code=0)
            wait_s = tb.get_account_pacing_wait("acc_x", 25.0)
            self.assertGreater(wait_s, 20.0)
            self.assertEqual(tb.get_account_pacing_wait("acc_x", 0.0), 0.0)

            tb.set_cooldown("account:acc_x", 300, "needs_human")
            tb.set_cooldown("account:acc_x:chat", 120, "rate_limited")
            tb.set_cooldown("account:acc_other", 300, "needs_human")
            cleared = tb.clear_account_cooldowns("acc_x")
            self.assertEqual(cleared, 2)
            self.assertEqual(tb.get_cooldown_remaining("account:acc_x"), 0)
            self.assertEqual(tb.get_cooldown_remaining("account:acc_x:chat"), 0)
            self.assertGreater(tb.get_cooldown_remaining("account:acc_other"), 0)

    def test_extract_human_needed_tasks_uses_account_id_and_dismissed(self) -> None:
        tasks = [
            {"task_id": "t1", "account_id": "acc_alpha", "status": "needs_human", "created_at": 100.0},
            {"task_id": "t2", "resolved_account": "acc_beta", "status": "needs_human", "created_at": 150.0},
            {"task_id": "t3", "account_id": "acc_done", "status": "needs_human", "created_at": 100.0},
            {"task_id": "t4", "account_id": "acc_done", "status": "completed", "created_at": 200.0},
        ]
        got = tray_app._extract_human_needed_tasks(tasks, dismissed_ids={"t1"})
        self.assertEqual([t["task_id"] for t in got], ["t2"])


if __name__ == "__main__":
    unittest.main()
