"""Tests for v0.6.2 silent Chrome root-cause fixes (zero popup / focus stealing)."""

from __future__ import annotations

import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cdp_driver
import cdp_flow
import cdp_media
import cdp_protocol
import gemini_skills


class _FakeBrowserCdp:
    def __init__(self, ws_url: str, timeout: float = 8.0, *, target_id: str = "T_BG_1", fail: Exception | None = None) -> None:
        self.ws_url = ws_url
        self.timeout = timeout
        self.target_id = target_id
        self.fail = fail
        self.sent: list[tuple[str, dict | None]] = []
        self.closed = False

    def send(self, method: str, params=None, timeout: float = 8.0):
        self.sent.append((method, params))
        if self.fail is not None:
            raise self.fail
        if method == "Target.createTarget":
            return {"targetId": self.target_id}
        return {}

    def close(self) -> None:
        self.closed = True


class _FakeWinCdp:
    def __init__(self, win_state: str = "minimized", vp_w: int = 100, vp_h: int = 100) -> None:
        self.win_state = win_state
        self.vp_w = vp_w
        self.vp_h = vp_h
        self.calls: list[tuple[str, dict | None]] = []

    def send(self, method: str, params=None, timeout: float = 4.0):
        self.calls.append((method, params))
        if method == "Browser.getWindowForTarget":
            return {"windowId": 42, "bounds": {"windowState": self.win_state}}
        return {}

    def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
        return {"vis": "hidden", "w": self.vp_w, "h": self.vp_h}


class TestSilentChromeFixes(unittest.TestCase):
    def test_create_tab_in_background_uses_target_create_target(self) -> None:
        instances: list[_FakeBrowserCdp] = []
        put_called: list[str] = []

        def _fake_get(url: str, timeout: float = 4.0):
            if url.endswith("/json/version"):
                return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/B1"}
            if url.endswith("/json/list"):
                return [
                    {"id": "T_OTHER", "type": "page", "url": "https://gemini.google.com/app", "webSocketDebuggerUrl": "ws://other"},
                    {"id": "T_BG_1", "type": "page", "url": "https://flow.google.com/", "webSocketDebuggerUrl": "ws://bg1"},
                ]
            return []

        def _fake_cls(ws_url: str, timeout: float = 8.0):
            inst = _FakeBrowserCdp(ws_url, timeout=timeout, target_id="T_BG_1")
            instances.append(inst)
            return inst

        tab = cdp_protocol.create_tab_in_background(
            9223,
            "https://flow.google.com/",
            background=True,
            _http_get_json_fn=_fake_get,
            _http_put_json_fn=lambda url, timeout=6.0: (put_called.append(url) or {}),
            _cdp_cls=_fake_cls,
        )
        self.assertIsNotNone(tab)
        self.assertEqual(tab["webSocketDebuggerUrl"], "ws://bg1")
        self.assertEqual(put_called, [], "Must NOT call /json/new when browser WS Target.createTarget succeeds")
        self.assertEqual(len(instances), 1)
        self.assertTrue(instances[0].closed)
        self.assertEqual(
            instances[0].sent,
            [("Target.createTarget", {"url": "https://flow.google.com/", "background": True})],
        )

    def test_create_tab_in_background_falls_back_to_json_new_with_warn(self) -> None:
        put_called: list[str] = []
        stderr_buf = io.StringIO()

        def _fake_get(url: str, timeout: float = 4.0):
            if url.endswith("/json/version"):
                return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/B1"}
            return []

        with mock.patch("sys.stderr", stderr_buf):
            tab = cdp_protocol.create_tab_in_background(
                9223,
                "https://gemini.google.com/app",
                background=True,
                _http_get_json_fn=_fake_get,
                _http_put_json_fn=lambda url, timeout=6.0: (
                    put_called.append(url) or {"id": "FB1", "webSocketDebuggerUrl": "ws://fb1"}
                ),
                _cdp_cls=lambda ws, timeout=8.0: _FakeBrowserCdp(ws, timeout=timeout, fail=RuntimeError("ws down")),
            )
        self.assertEqual(tab["webSocketDebuggerUrl"], "ws://fb1")
        self.assertEqual(len(put_called), 1)
        self.assertIn("/json/new?", put_called[0])
        self.assertIn("WARN", stderr_buf.getvalue())

    def test_launch_account_chrome_sets_sw_showminnoactive_when_hidden(self) -> None:
        captured: dict = {}

        class _FakeProc:
            def poll(self):
                return None

        def _fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return _FakeProc()

        check_calls = {"n": 0}

        def _fake_check(port, timeout=1.0):
            check_calls["n"] += 1
            return (check_calls["n"] >= 2, {})

        with tempfile.TemporaryDirectory() as td:
            acc = {"id": "t_acc", "cdp_port": 9299, "user_data_dir": str(Path(td) / "prof")}
            with mock.patch.object(cdp_protocol.subprocess, "Popen", side_effect=_fake_popen):
                ok, msg = cdp_protocol.launch_account_chrome(
                    acc,
                    visible=False,
                    _find_chrome_fn=lambda _: "C:/fake/chrome.exe",
                    _is_cdp_reachable_fn=_fake_check,
                )
        self.assertTrue(ok, msg)
        self.assertIn("--start-minimized", captured["cmd"])
        self.assertIn("--disable-features=CalculateNativeWinOcclusion", captured["cmd"])
        self.assertIn("--disable-background-timer-throttling", captured["cmd"])
        self.assertIn("--disable-renderer-backgrounding", captured["cmd"])
        self.assertIn("--disable-backgrounding-occluded-windows", captured["cmd"])
        if os.name == "nt" and hasattr(subprocess, "STARTUPINFO"):
            si = captured["kwargs"].get("startupinfo")
            self.assertIsNotNone(si, "Windows hidden launch must pass STARTUPINFO")
            self.assertTrue(si.dwFlags & getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
            self.assertEqual(si.wShowWindow, 7)

    def test_launch_account_chrome_existing_open_url_uses_background_helper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            acc = {"id": "t_acc2", "cdp_port": 9298, "user_data_dir": str(Path(td) / "prof")}
            with mock.patch.object(cdp_protocol, "create_tab_in_background", return_value={"id": "T1"}) as m_bg:
                ok, _ = cdp_protocol.launch_account_chrome(
                    acc,
                    open_url="https://flow.google.com/",
                    visible=False,
                    _find_chrome_fn=lambda _: "C:/fake/chrome.exe",
                    _is_cdp_reachable_fn=lambda port, timeout=1.0: (True, {}),
                )
        self.assertTrue(ok)
        m_bg.assert_called_once()
        self.assertTrue(m_bg.call_args.kwargs.get("background"))

    def test_open_or_reuse_flow_tab_passes_background_flag(self) -> None:
        with mock.patch.object(
            cdp_protocol,
            "create_tab_in_background",
            return_value={"type": "page", "url": "https://flow.google.com/", "webSocketDebuggerUrl": "ws://flow-bg"},
        ) as m_bg:
            tab = cdp_flow.open_or_reuse_flow_tab(
                9223,
                force_new_tab=True,
                allow_foreground=False,
            )
            self.assertEqual(tab["webSocketDebuggerUrl"], "ws://flow-bg")
            self.assertTrue(m_bg.call_args.kwargs.get("background"))

            cdp_flow.open_or_reuse_flow_tab(
                9223,
                force_new_tab=True,
                allow_foreground=True,
            )
            self.assertFalse(m_bg.call_args.kwargs.get("background"))

    def test_ensure_flow_window_visible_never_pops_minimized_when_silent(self) -> None:
        # Minimized + tiny viewport + allow_foreground=False -> zero setWindowBounds & zero bringToFront
        c_min = _FakeWinCdp(win_state="minimized", vp_w=100, vp_h=100)
        cdp_flow._ensure_flow_window_visible(c_min, allow_foreground=False, sleep_fn=lambda _: None)
        methods = [m for m, _ in c_min.calls]
        self.assertNotIn("Browser.setWindowBounds", methods)
        self.assertNotIn("Page.bringToFront", methods)

        # allow_foreground=True -> restores normal & brings to front
        c_fg = _FakeWinCdp(win_state="minimized", vp_w=100, vp_h=100)
        cdp_flow._ensure_flow_window_visible(c_fg, allow_foreground=True, sleep_fn=lambda _: None)
        fg_methods = [m for m, _ in c_fg.calls]
        self.assertIn("Browser.setWindowBounds", fg_methods)
        self.assertIn("Page.bringToFront", fg_methods)

    def test_gemini_video_turn_gates_bring_to_front(self) -> None:
        class _StopAfterInit(RuntimeError):
            pass

        class _VidCdp:
            def __init__(self) -> None:
                self.methods: list[str] = []

            def send(self, method: str, params=None, timeout: float = 5.0):
                self.methods.append(method)
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                raise _StopAfterInit("done checking bringToFront gate")

            def close(self) -> None:
                pass

        c_silent = _VidCdp()
        with self.assertRaises(_StopAfterInit):
            cdp_media.run_gemini_video_turn(
                ws_url="ws://vid",
                prompt="test",
                allow_foreground=False,
                cdp_factory=lambda _: c_silent,
                sleep_fn=lambda _: None,
            )
        self.assertNotIn("Page.bringToFront", c_silent.methods)

        c_fg = _VidCdp()
        with self.assertRaises(_StopAfterInit):
            cdp_media.run_gemini_video_turn(
                ws_url="ws://vid",
                prompt="test",
                allow_foreground=True,
                cdp_factory=lambda _: c_fg,
                sleep_fn=lambda _: None,
            )
        self.assertIn("Page.bringToFront", c_fg.methods)

    def test_shadow_probe_and_skills_use_create_tab_in_background(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(cdp_protocol, "create_tab_in_background", return_value=None) as m_bg:
                res = cdp_media._probe_shadow_tab_for_images(
                    cdp_port=9223,
                    conversation_url="https://gemini.google.com/app/abcdef123456",
                    selectors={},
                    output_dir=Path(td),
                    filename_stem="test_shot",
                    build_probe_js_fn=lambda _: "({})",
                )
                self.assertIsNone(res)
                m_bg.assert_called_once()
                self.assertTrue(m_bg.call_args.kwargs.get("background"))

        class _SkillCdp:
            def __init__(self, ws_url: str, timeout: float = 25.0) -> None:
                pass

            def send(self, method: str, params=None, timeout: float = 5.0):
                return {}

            def eval_js(self, expr: str, timeout: float = 5.0):
                return {
                    "href": "https://gemini.google.com/u/0/customize/skills",
                    "ready": "complete",
                    "hasPage": True,
                    "hasCard": True,
                    "hasCreate": True,
                }

            def close(self) -> None:
                pass

        with mock.patch.object(cdp_driver, "launch_account_chrome", return_value=(True, "ok")), \
             mock.patch.object(cdp_driver, "_http_get_json", return_value=[]), \
             mock.patch.object(
                 cdp_driver.cdp_protocol,
                 "create_tab_in_background",
                 return_value={"id": "SK1", "webSocketDebuggerUrl": "ws://sk1"},
             ) as m_sk_bg, \
             mock.patch.object(cdp_driver, "CdpClient", _SkillCdp):
            _cdp, tid, created = gemini_skills._open_skills_tab(
                {"id": "a1", "cdp_port": 9223}, visible=False
            )
        self.assertEqual(tid, "SK1")
        self.assertTrue(created)
        m_sk_bg.assert_called_once()
        self.assertTrue(m_sk_bg.call_args.kwargs.get("background"))

    def test_ensure_window_visible_enables_focus_emulation_when_still_hidden(self) -> None:
        calls: list[tuple[str, dict | None]] = []

        class _OccludedCdp:
            def send(self, method: str, params=None, timeout: float = 4.0):
                calls.append((method, params))
                if method == "Browser.getWindowForTarget":
                    return {"windowId": 12}
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                return {"vis": "hidden", "w": 1037, "h": 799}

        cli = object.__new__(cdp_protocol.CdpClient)
        fake = _OccludedCdp()
        cli.send = fake.send  # type: ignore[method-assign]
        cli.eval_js = fake.eval_js  # type: ignore[method-assign]
        ok = cli.ensure_window_visible(sleep_fn=lambda _: None)
        self.assertTrue(ok)
        self.assertIn(("Emulation.setFocusEmulationEnabled", {"enabled": True}), calls)

    def test_prune_unused_tabs_respects_priority_and_protections(self) -> None:
        tabs = [
            {"id": "T_ACTIVE", "type": "page", "url": "https://gemini.google.com/u/0/app/active111"},
            {"id": "T_FLOW_WARM", "type": "page", "url": "https://flow.google.com/project/p1"},
            {"id": "T_HOME_KEEP", "type": "page", "url": "https://gemini.google.com/u/0/app"},
            {"id": "T_AUTH", "type": "page", "url": "https://accounts.google.com/signin"},
            {"id": "T_CONV_NEW", "type": "page", "url": "https://gemini.google.com/u/0/app/new222"},
            {"id": "T_CONV_OLD", "type": "page", "url": "https://gemini.google.com/u/0/app/old333"},
            {"id": "T_HOME_DUP", "type": "page", "url": "https://gemini.google.com/u/0/app"},
            {"id": "T_BLANK", "type": "page", "url": "about:blank"},
        ]
        closed: list[str] = []
        res = cdp_protocol.prune_unused_tabs(
            9223,
            max_tabs=5,
            protect_ids={"T_ACTIVE"},
            _http_get_json_fn=lambda _u, timeout=4.0: tabs,
            _close_tab_fn=lambda _p, tid: (closed.append(tid) or True),
        )
        self.assertEqual(res, ["T_BLANK", "T_HOME_DUP", "T_CONV_OLD"])
        self.assertEqual(closed, ["T_BLANK", "T_HOME_DUP", "T_CONV_OLD"])
        for keep in ("T_ACTIVE", "T_FLOW_WARM", "T_HOME_KEEP", "T_AUTH", "T_CONV_NEW"):
            self.assertNotIn(keep, closed)

    def test_create_tab_in_background_prunes_to_leave_headroom(self) -> None:
        tabs = [
            {"id": "T1", "type": "page", "url": "https://gemini.google.com/u/0/app"},
            {"id": "T2", "type": "page", "url": "https://gemini.google.com/u/0/app/c2"},
            {"id": "T3", "type": "page", "url": "https://gemini.google.com/u/0/app/c3"},
            {"id": "T4", "type": "page", "url": "https://gemini.google.com/u/0/app/c4"},
            {"id": "T5", "type": "page", "url": "about:blank"},
        ]
        prune_calls: list[int] = []

        def _fake_prune(port: int, **kwargs):
            prune_calls.append(int(kwargs.get("max_tabs", 0)))
            return ["T5"]

        def _fake_get(url: str, timeout: float = 4.0):
            if url.endswith("/json/version"):
                return {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/browser/B1"}
            return tabs + [{"id": "T_BG_1", "type": "page", "url": "https://flow.google.com/", "webSocketDebuggerUrl": "ws://bg1"}]

        with mock.patch.object(cdp_protocol, "prune_unused_tabs", side_effect=_fake_prune):
            tab = cdp_protocol.create_tab_in_background(
                9223,
                "https://flow.google.com/",
                background=True,
                max_tabs=5,
                _http_get_json_fn=_fake_get,
                _cdp_cls=_FakeBrowserCdp,
            )
        self.assertIsNotNone(tab)
        self.assertEqual(prune_calls, [4])

    def test_prepare_turn_session_silent_enables_focus_emulation_without_bring_to_front(self) -> None:
        methods: list[tuple[str, dict | None]] = []

        class _SilentTurnCdp:
            def send(self, method: str, params=None, timeout: float = 5.0):
                methods.append((method, params))
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                return {}

        fake = _SilentTurnCdp()
        with mock.patch.object(cdp_driver, "_wait_for_editor_ready", return_value=({"ready": True}, None)), \
             mock.patch.object(
                 cdp_driver,
                 "_configure_turn_mode_and_image_tool",
                 return_value=({"ready": True}, {"resolved_ui_mode": "task", "tool_requested": "none"}, False, ""),
             ):
            probe, meta, _act, _det, err = cdp_driver._prepare_turn_session(
                fake,
                cdp_driver.load_selectors(),
                "({})",
                ui_mode="task",
                thinking_level="",
                model_candidates=None,
                attach_files=None,
                resume_existing=False,
                expected_conversation_id="",
                media_mode=False,
                allow_foreground=False,
                task_id="t_silent",
                diag_dir=None,
                on_mode_resolved=None,
                on_awaiting_human=None,
                sleep_fn=lambda _: None,
            )
        self.assertIsNone(err)
        self.assertIsNotNone(probe)
        self.assertEqual(meta.get("resolved_ui_mode"), "task")
        self.assertIn(("Emulation.setFocusEmulationEnabled", {"enabled": True}), methods)
        sent_names = [m for m, _ in methods]
        self.assertNotIn("Page.bringToFront", sent_names)
        self.assertNotIn("Browser.setWindowBounds", sent_names)

    def test_run_gemini_video_turn_silent_enables_focus_emulation(self) -> None:
        class _StopAfterInit(RuntimeError):
            pass

        calls: list[tuple[str, dict | None]] = []

        class _VidSilentCdp:
            def send(self, method: str, params=None, timeout: float = 5.0):
                calls.append((method, params))
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                raise _StopAfterInit("stop after init")

            def close(self) -> None:
                pass

        with self.assertRaises(_StopAfterInit):
            cdp_media.run_gemini_video_turn(
                ws_url="ws://vid-silent",
                prompt="test",
                allow_foreground=False,
                cdp_factory=lambda _: _VidSilentCdp(),
                sleep_fn=lambda _: None,
            )
        self.assertIn(("Emulation.setFocusEmulationEnabled", {"enabled": True}), calls)
        self.assertNotIn("Page.bringToFront", [m for m, _ in calls])

    def test_select_ui_mode_task_falls_back_to_dom_click_on_timeout(self) -> None:
        eval_calls: list[str] = []
        state = {"pressed": False}

        class _TimeoutModeCdp:
            def __init__(self) -> None:
                self.focus_called = False

            def ensure_focus_emulation(self) -> bool:
                self.focus_called = True
                return True

            def mouse_click(self, x: float, y: float) -> None:
                raise TimeoutError("mocked occluded click timeout")

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                eval_calls.append(expr)
                if "b.click()" in expr:
                    state["pressed"] = True
                    return True
                return [
                    {"text": "Chat", "pressed": not state["pressed"], "disabled": False, "x": 100, "y": 50},
                    {"text": "Task", "pressed": state["pressed"], "disabled": False, "x": 180, "y": 50},
                ]

        fake = _TimeoutModeCdp()
        resolved, reason = cdp_driver._select_ui_mode_on_page(
            fake,
            cdp_driver.load_selectors(),
            "task",
            sleep_fn=lambda _: None,
        )
        self.assertTrue(fake.focus_called)
        self.assertEqual(resolved, "task")
        self.assertEqual(reason, "")
        self.assertTrue(any("b.click()" in e for e in eval_calls))

    def test_select_model_falls_back_to_dom_click_and_swallows_escape_timeout(self) -> None:
        dom_clicks: list[str] = []

        class _TimeoutModelCdp:
            def ensure_focus_emulation(self) -> bool:
                return True

            def mouse_click(self, x: float, y: float) -> None:
                raise TimeoutError("mocked model click timeout")

            def press_key(self, key: str, code: str = "", windows_vk: int = 0, modifiers: int = 0) -> None:
                raise TimeoutError("mocked escape timeout")

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "elementFromPoint" in expr:
                    dom_clicks.append(expr)
                    return True
                if "pickerPoint" in expr:
                    return {"ok": True, "pickerPoint": {"x": 200, "y": 60}, "pickerText": "Auto"}
                return [
                    {"text": "Deeper analysis Neon", "checked": False, "disabled": False, "x": 220, "y": 140},
                ]

        resolved, menu_open = cdp_driver._select_model_on_page(
            _TimeoutModelCdp(),
            cdp_driver.load_selectors(),
            ["Neon"],
            sleep_fn=lambda _: None,
        )
        self.assertEqual(resolved, "Deeper analysis Neon")
        self.assertFalse(menu_open)
        self.assertEqual(len(dom_clicks), 2)

    def test_submit_with_verification_dom_fallback_polls_until_submitted(self) -> None:
        probe_calls = {"n": 0}
        dom_clicked = {"ok": False}

        class _SlowSubmitCdp:
            def ensure_focus_emulation(self) -> bool:
                return True

            def mouse_click(self, x: float, y: float) -> None:
                raise TimeoutError("mocked send click timeout")

            def press_key(self, key: str, code: str = "", windows_vk: int = 0, modifiers: int = 0) -> None:
                raise TimeoutError("mocked enter timeout")

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "Send message" in expr or "sendSels" in expr:
                    if "PointerEvent" in expr:
                        dom_clicked["ok"] = True
                        return True
                    return {"x": 960, "y": 470, "disabled": False}
                if "cdk-overlay-pane" in expr:
                    return False
                if "editorTextLen" in expr or expr == "PROBE":
                    probe_calls["n"] += 1
                    if probe_calls["n"] == 1:
                        return {"editorTextLen": 433, "isGenerating": False, "responseCount": 0, "userCount": 0}
                    return {"editorTextLen": 0, "isGenerating": True, "responseCount": 0, "userCount": 1}
                return {"x": 960, "y": 470, "disabled": False}

        ok, st = cdp_driver._submit_with_verification(
            _SlowSubmitCdp(),
            selectors=cdp_driver.load_selectors(),
            probe_js="PROBE",
            baseline_responses=0,
            baseline_users=0,
            had_conv_id=False,
            sleep_fn=lambda _: None,
        )
        self.assertTrue(dom_clicked["ok"])
        self.assertTrue(ok)
        self.assertEqual(probe_calls["n"], 2)
        self.assertTrue(st.get("isGenerating"))

    def test_run_gemini_web_turn_converts_prepare_timeout_to_cdp_renderer_timeout(self) -> None:
        class _DummyCdp:
            def close(self) -> None:
                pass

        with mock.patch.object(cdp_driver, "_prepare_turn_session", side_effect=TimeoutError("timed out")):
            res = cdp_driver.run_gemini_web_turn(
                ws_url="ws://127.0.0.1:9223/devtools/page/ZOMBIE",
                prompt="hello",
                nonce="n1",
                cdp_factory=lambda _: _DummyCdp(),
                sleep_fn=lambda _: None,
            )
        self.assertEqual(res.get("status"), "failed")
        self.assertEqual(res.get("error_code"), "cdp_renderer_timeout")

    def test_self_heal_retries_cdp_renderer_timeout_and_closes_stale_tab(self) -> None:
        import delegate_cli

        opened: list[bool] = []
        closed: list[str] = []
        seq_tabs = iter([
            {"id": "T_BAD", "webSocketDebuggerUrl": "ws://bad"},
            {"id": "T_GOOD", "webSocketDebuggerUrl": "ws://good"},
        ])
        seq_turns = iter([
            {"status": "failed", "exit_code": 1, "error_code": "cdp_renderer_timeout", "error": "timed out"},
            {"status": "completed", "exit_code": 0, "resolved_ui_mode": "task", "reply": "ok"},
        ])

        res = delegate_cli._run_turn_with_self_heal(
            acc_id="acc1",
            strategy={
                "ui_mode": "task",
                "thinking_level": "task_native",
                "max_wait_sec": 60,
                "idle_timeout_sec": 30,
            },
            model_cands=["Neon"],
            open_tab_fn=lambda req_new: (opened.append(req_new) or next(seq_tabs)),
            run_turn_fn=lambda **_: next(seq_turns),
            set_cooldown_fn=lambda *_: None,
            close_tab_fn=lambda tb: closed.append(str(tb.get("id") or "")),
        )
        self.assertEqual(res.get("status"), "completed")
        self.assertEqual(res.get("mode_escalated_reason"), "cdp_renderer_timeout_cold_retry")
        self.assertEqual(closed, ["T_BAD"])
        self.assertEqual(opened, [False, True])

    def test_minimize_chrome_window_sets_minimized_when_normal(self) -> None:
        calls: list[tuple[str, dict | None]] = []
        state = {"win": "normal"}

        class _WinCdp:
            def __init__(self, ws_url: str, timeout: float = 2.5) -> None:
                pass

            def send(self, method: str, params=None, timeout: float = 2.5):
                calls.append((method, params))
                if method == "Browser.getWindowForTarget":
                    return {"windowId": 77, "bounds": {"windowState": state["win"]}}
                return {}

            def close(self) -> None:
                pass

        fake_tabs = [{"id": "P1", "type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/P1"}]
        ok1 = cdp_protocol.minimize_chrome_window(
            9223,
            _http_get_json_fn=lambda *a, **k: fake_tabs,
            _cdp_cls=_WinCdp,
        )
        self.assertTrue(ok1)
        self.assertIn(
            ("Browser.setWindowBounds", {"windowId": 77, "bounds": {"windowState": "minimized"}}),
            calls,
        )

        # Already minimized -> must not call setWindowBounds again
        calls.clear()
        state["win"] = "minimized"
        ok2 = cdp_protocol.minimize_chrome_window(
            9223,
            _http_get_json_fn=lambda *a, **k: fake_tabs,
            _cdp_cls=_WinCdp,
        )
        self.assertTrue(ok2)
        self.assertNotIn("Browser.setWindowBounds", [m for m, _ in calls])

    def test_launch_account_chrome_hidden_calls_minimize_after_ready(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            acc = {"id": "acc1", "cdp_port": 9229, "browser_mode": "managed_profile", "user_data_dir": td}

            class _FakeProc:
                def poll(self):
                    return None

            seq = iter([(False, ""), (True, "ok")])
            with mock.patch.object(cdp_protocol.subprocess, "Popen", return_value=_FakeProc()), \
                 mock.patch.object(cdp_protocol, "minimize_chrome_window", return_value=True) as m_min_h:
                ok_hidden, _ = cdp_protocol.launch_account_chrome(
                    acc,
                    chrome_path="C:/Chrome/chrome.exe",
                    visible=False,
                    _is_cdp_reachable_fn=lambda *a, **k: next(seq),
                )
            self.assertTrue(ok_hidden)
            m_min_h.assert_called_once()

            seq_v = iter([(False, ""), (True, "ok")])
            with mock.patch.object(cdp_protocol.subprocess, "Popen", return_value=_FakeProc()), \
                 mock.patch.object(cdp_protocol, "minimize_chrome_window", return_value=True) as m_min_v:
                ok_vis, _ = cdp_protocol.launch_account_chrome(
                    acc,
                    chrome_path="C:/Chrome/chrome.exe",
                    visible=True,
                    _is_cdp_reachable_fn=lambda *a, **k: next(seq_v),
                )
            self.assertTrue(ok_vis)
            m_min_v.assert_not_called()

    def test_restore_chrome_window_prefers_sorry_tab_and_restores_minimized(self) -> None:
        calls: list[tuple[str, dict | None]] = []
        front_titles: list[str] = []

        class _RestoreCdp:
            def __init__(self, ws_url: str, timeout: float = 2.5) -> None:
                calls.append(("__connect__", {"ws_url": ws_url}))

            def send(self, method: str, params=None, timeout: float = 2.5):
                calls.append((method, params))
                if method == "Browser.getWindowForTarget":
                    return {"windowId": 42, "bounds": {"windowState": "minimized"}}
                return {}

            def close(self) -> None:
                pass

        fake_tabs = [
            {
                "id": "G1",
                "type": "page",
                "title": "Google Gemini",
                "url": "https://gemini.google.com/u/0/app",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/G1",
            },
            {
                "id": "S1",
                "type": "page",
                "title": "https://gemini.google.com/u/1/app",
                "url": "https://www.google.com/sorry/index?continue=https://gemini.google.com/u/1/app",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/S1",
            },
        ]
        ok = cdp_protocol.restore_chrome_window(
            9223,
            _http_get_json_fn=lambda *a, **k: fake_tabs,
            _cdp_cls=_RestoreCdp,
            _bring_front_fn=lambda t: (front_titles.append(t) or True),
        )
        self.assertTrue(ok)
        self.assertIn(("__connect__", {"ws_url": "ws://127.0.0.1:9223/devtools/page/S1"}), calls)
        self.assertIn(
            ("Browser.setWindowBounds", {"windowId": 42, "bounds": {"windowState": "normal"}}),
            calls,
        )
        self.assertIn(("Page.bringToFront", {}), calls)
        if cdp_protocol.os.name == "nt":
            self.assertEqual(front_titles, ["https://gemini.google.com/u/1/app"])

    def test_launch_account_chrome_visible_reuse_calls_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            acc = {"id": "acc1", "cdp_port": 9229, "browser_mode": "managed_profile", "user_data_dir": td}
            with mock.patch.object(cdp_protocol, "restore_chrome_window", return_value=True) as m_res:
                ok, msg = cdp_protocol.launch_account_chrome(
                    acc,
                    chrome_path="C:/Chrome/chrome.exe",
                    visible=True,
                    _is_cdp_reachable_fn=lambda *a, **k: (True, {}),
                )
            self.assertTrue(ok)
            self.assertIn("已唤起", msg)
            m_res.assert_called_once_with(9229, timeout=2.5)

    def test_launch_account_chrome_hidden_reuse_does_not_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            acc = {"id": "acc1", "cdp_port": 9229, "browser_mode": "managed_profile", "user_data_dir": td}
            with mock.patch.object(cdp_protocol, "restore_chrome_window", return_value=True) as m_res:
                ok, _ = cdp_protocol.launch_account_chrome(
                    acc,
                    chrome_path="C:/Chrome/chrome.exe",
                    visible=False,
                    _is_cdp_reachable_fn=lambda *a, **k: (True, {}),
                )
            self.assertTrue(ok)
            m_res.assert_not_called()

    def test_extract_human_needed_tasks(self) -> None:
        import tray_app

        tasks = [
            {"task_id": "t_old", "account": "acc_a", "status": "needs_human", "created_at": 100.0},
            {"task_id": "t_new_ok", "account": "acc_a", "status": "completed", "created_at": 200.0},
            {"task_id": "t_b_nh", "account": "acc_b", "status": "needs_human", "created_at": 150.0},
            {"task_id": "t_c_aw", "account": "acc_c", "status": "awaiting_human", "created_at": 120.0},
        ]
        got = tray_app._extract_human_needed_tasks(tasks)
        got_ids = [t["task_id"] for t in got]
        self.assertEqual(got_ids, ["t_c_aw", "t_b_nh"])


if __name__ == "__main__":
    unittest.main()
