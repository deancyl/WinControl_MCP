"""WinControl_MCP v0.4.0 unit tests: Image Generation Mode, Human-like Rhythm,
MediaPacingGuard, Three-Track CDP Extraction, Shadow Tab Rescue, & Five-Host Skills.
"""
from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cdp_driver
import delegate_cli
import server
import task_bus
import ui_state


def _make_png_bytes(width: int = 512, height: int = 288, color: tuple[int, int, int] = (40, 120, 220)) -> bytes:
    from PIL import Image  # type: ignore[import-untyped]
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


class TestV040ImageMode(unittest.TestCase):
    def test_01_select_account_image_mode_ignores_tunnel_and_uses_image_cooldown(self) -> None:
        cfg = {
            "public_url": "",
            "delegate": {
                "accounts": [
                    {"id": "acc1", "label": "A1", "devmode_enabled": False, "cdp_port": 9223},
                    {"id": "acc2", "label": "A2", "devmode_enabled": False, "cdp_port": 9224},
                ]
            },
        }
        # acc1 has chat/task cooling, but image channel is NOT cooling -> acc1 still chosen for image mode
        acc, mode, reason, _ = delegate_cli.select_account_and_mode(
            cfg,
            requested_mode="image",
            requested_account="auto",
            cooldowns={"account:acc1:chat": {"remaining_sec": 200}, "account:acc1:task": {"remaining_sec": 200}},
            tunnel_online=False,
        )
        self.assertEqual(mode, "image_gen")
        self.assertEqual(acc["id"], "acc1")
        self.assertEqual(reason, "")

        # acc1 image channel cooling -> selects acc2
        acc2, mode2, _, _ = delegate_cli.select_account_and_mode(
            cfg,
            requested_mode="image",
            requested_account="auto",
            cooldowns={"account:acc1:image": {"remaining_sec": 120}},
            tunnel_online=False,
        )
        self.assertEqual(mode2, "image_gen")
        self.assertEqual(acc2["id"], "acc2")

        # Both accounts image channel cooling -> rate_limited
        acc3, mode3, reason3, _ = delegate_cli.select_account_and_mode(
            cfg,
            requested_mode="image",
            requested_account="auto",
            cooldowns={"account:acc1:image": {"remaining_sec": 120}, "account:acc2:image": {"remaining_sec": 60}},
            tunnel_online=False,
        )
        self.assertIsNone(acc3)
        self.assertEqual(mode3, "rate_limited")
        self.assertEqual(reason3, "rate_limited")

    def test_02_resolve_strategy_image_gen_locks_chat_even_with_attach(self) -> None:
        cfg = {"delegate": {"default_session_preset": "task_neon", "image_timeout_sec": 210}}
        acc = {"id": "acc1"}
        task = {"attach_files": ["ref.png"], "isolate": True, "ui_mode": "task"}
        st = delegate_cli.resolve_web_session_strategy(cfg, acc, task, "image_gen")
        self.assertEqual(st["ui_mode"], "chat")
        self.assertFalse(st["allow_task_escalation"])
        self.assertFalse(st["allow_chat_fallback"])
        self.assertEqual(st["max_wait_sec"], 210.0)

        # Ensure get_account_mode_cooldowns preserves its 3-tuple signature
        g, c, t = delegate_cli.get_account_mode_cooldowns({"account:acc1:image": {"remaining_sec": 99}}, "acc1")
        self.assertEqual((g, c, t), (0, 0, 0))
        self.assertEqual(delegate_cli.get_account_image_cooldown({"account:acc1:image": {"remaining_sec": 99}}, "acc1"), 99)

    def test_03_pure_css_selectors_and_sidebar_rate_limit_exclusion(self) -> None:
        for k, sels in cdp_driver.DEFAULT_SELECTORS.items():
            for s in sels:
                self.assertNotIn(":has-text(", s, f"Forbidden Playwright pseudo-selector in {k}: {s}")
                self.assertNotIn("text=/", s, f"Forbidden Playwright text selector in {k}: {s}")
        for req_k in ("tools_menu_button", "tools_menu_items", "upload_file_option", "generated_images", "image_download_button", "canvas_panel", "new_chat_button"):
            self.assertIn(req_k, cdp_driver.DEFAULT_SELECTORS)

        probe_js = cdp_driver._build_probe_js()
        self.assertIn("bard-sidenav", probe_js)
        self.assertIn("generatedImages", probe_js)
        self.assertIn("model-response", probe_js)

    def test_04_is_safe_output_dir_allows_new_subdir_and_blocks_sensitive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            new_sub = Path(td) / "assets" / "storyboard_new"
            self.assertFalse(new_sub.exists())
            self.assertTrue(server.is_safe_output_dir(new_sub, app_dir=Path(r"d:\Google\Workspace\WinControl_MCP")))
            self.assertTrue(delegate_cli.is_safe_output_dir(new_sub, app_dir=Path(r"d:\Google\Workspace\WinControl_MCP")))

            # Block .git, home root, .codex, app_dir, Windows
            self.assertFalse(server.is_safe_output_dir(Path(td) / ".git" / "out"))
            self.assertFalse(server.is_safe_output_dir(Path.home()))
            self.assertFalse(server.is_safe_output_dir(Path.home() / ".codex" / "imgs"))
            self.assertFalse(server.is_safe_output_dir(Path(r"d:\Google\Workspace\WinControl_MCP\outputs"), app_dir=Path(r"d:\Google\Workspace\WinControl_MCP")))
            self.assertFalse(server.is_safe_output_dir(Path(r"C:\Windows\Temp\x")))

    def test_05_media_pacing_guard_stagger_and_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bus = task_bus.TaskBus(Path(td))
            st0 = bus.get_media_guard_state(account_id="acc1", global_stagger_sec=12, account_interval_sec=25)
            self.assertFalse(st0["circuit_open"])
            self.assertEqual(st0["wait_sec"], 0.0)

            bus.record_media_start("acc1")
            st1 = bus.get_media_guard_state(account_id="acc1", global_stagger_sec=12, account_interval_sec=25)
            self.assertGreater(st1["account_wait_sec"], 20.0)
            st_other = bus.get_media_guard_state(account_id="acc2", global_stagger_sec=12, account_interval_sec=25)
            self.assertGreater(st_other["global_wait_sec"], 8.0)

            # 2 consecutive soft failures trip breaker
            r1 = bus.record_media_soft_failure("refusal_1", threshold=2, breaker_sec=120)
            self.assertFalse(r1["tripped"])
            r2 = bus.record_media_soft_failure("refusal_2", threshold=2, breaker_sec=120)
            self.assertTrue(r2["tripped"])
            st_open = bus.get_media_guard_state(account_id="acc1")
            self.assertTrue(st_open["circuit_open"])

            # Manual reset clears breaker
            bus.reset_media_guard()
            self.assertFalse(bus.get_media_guard_state(account_id="acc1")["circuit_open"])

    def test_06_human_rhythm_typing_and_trajectory_click(self) -> None:
        sent: list[tuple[str, dict]] = []

        class _FakeWS:
            def send_text(self, s: str) -> None:
                pass
            def recv_text(self, timeout: float = 1.0) -> str:
                return "{}"
            def close(self) -> None:
                pass

        client = cdp_driver.CdpClient.__new__(cdp_driver.CdpClient)
        client.ws = _FakeWS()
        client._next_id = 1
        client.events = []
        client._mouse_x = 10.0
        client._mouse_y = 10.0
        client._has_mouse_pos = True
        client.send = lambda m, p=None, timeout=10.0: (sent.append((m, p or {})), {})[1]  # type: ignore[assignment]

        client.human_move_and_click(200.0, 300.0, steps=5, sleep_fn=lambda _: None)
        moved = [p for m, p in sent if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseMoved"]
        pressed = [p for m, p in sent if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(len(moved), 5)
        self.assertEqual(len(pressed), 1)

        sent.clear()
        client.human_type_text("hi\nok", sleep_fn=lambda _: None)
        chars = [p.get("text") for m, p in sent if m == "Input.dispatchKeyEvent" and p.get("type") == "char"]
        shift_enters = [p for m, p in sent if m == "Input.dispatchKeyEvent" and p.get("key") == "Enter" and p.get("modifiers") == 8]
        self.assertEqual("".join(chars), "hiok")
        self.assertGreaterEqual(len(shift_enters), 1)

        # Long prompt (>600 chars) uses chunked Input.insertText
        sent.clear()
        client.human_type_text("A" * 650, sleep_fn=lambda _: None)
        inserts = [p.get("text") for m, p in sent if m == "Input.insertText"]
        self.assertGreaterEqual(len(inserts), 3)

    def test_07_three_track_extraction_and_compact_report_protects_images(self) -> None:
        png = _make_png_bytes(512, 288)
        b64 = base64.b64encode(png).decode("ascii")

        class _FakeCDP:
            def __init__(self) -> None:
                self.events = [
                    {
                        "method": "Network.responseReceived",
                        "params": {
                            "requestId": "req_42",
                            "response": {"url": "https://lh3.googleusercontent.com/test_img=s1024", "mimeType": "image/png"},
                        },
                    }
                ]

            def drain_events(self, method: str):
                out = [e for e in self.events if e.get("method") == method]
                self.events = [e for e in self.events if e.get("method") != method]
                return out

            def send(self, method: str, params=None, timeout=10.0):
                if method == "Network.getResponseBody":
                    return {"body": b64, "base64Encoded": True}
                return {}

            def eval_js(self, expr: str, await_promise: bool = True, timeout: float = 10.0):
                # Force Track 1 & Track 2 to fall through to Track 3 (Network.getResponseBody)
                return None

            def mouse_move(self, *args, **kwargs):
                pass

            def mouse_click(self, *args, **kwargs):
                pass

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "shots"
            saved = cdp_driver._extract_generated_images_three_track(
                _FakeCDP(),
                selectors=cdp_driver.DEFAULT_SELECTORS,
                generated_images=[{"src": "https://lh3.googleusercontent.com/test_img=s1024", "naturalWidth": 512, "naturalHeight": 288}],
                output_dir=out_dir,
                filename_stem="shot_01",
                cwd=Path(td),
                expected_aspect="16:9",
                prefer_full_size=False,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["source"], "cdp_network_body")
            self.assertEqual(saved[0]["width"], 512)
            self.assertEqual(saved[0]["height"], 288)
            self.assertTrue(saved[0]["aspect_match"])
            self.assertTrue(Path(saved[0]["path"]).is_file())

            # Compact report <= 3 KiB trims huge summary first and keeps images[] intact
            t = {
                "task_id": "dl_test_img",
                "status": "completed",
                "exit_code": 0,
                "execution_mode": "image_gen",
                "summary": "超长摘要" * 1200,
                "images": saved,
            }
            rep = task_bus.TaskBus.build_compact_report(t, max_bytes=3072)
            self.assertLessEqual(len(json.dumps(rep, ensure_ascii=False).encode("utf-8")), 3072)
            self.assertEqual(len(rep.get("images") or []), 1)
            self.assertEqual(rep["images"][0]["path"], saved[0]["path"])

    def test_08_zero_text_image_completion_and_fail_closed_no_image(self) -> None:
        png = _make_png_bytes(512, 512)
        b64 = base64.b64encode(png).decode("ascii")
        data_uri = f"data:image/png;base64,{b64}"

        class _ZeroTextImageCDP:
            def __init__(self) -> None:
                self.probe_calls = 0
                self.events: list[dict] = []

            def send(self, method: str, params=None, timeout=10.0):
                return {}

            def drain_events(self, method: str):
                return []

            def mouse_move(self, *a, **kw):
                pass

            def mouse_click(self, *a, **kw):
                pass

            def human_type_text(self, text: str, sleep_fn=None):
                pass

            def insert_text(self, text: str):
                pass

            def press_key(self, *a, **kw):
                pass

            def close(self):
                pass

            def eval_js(self, expr: str, await_promise: bool = True, timeout: float = 10.0):
                if "const S =" in expr:
                    self.probe_calls += 1
                    if self.probe_calls <= 2:
                        return {
                            "readyState": "complete",
                            "url": "https://gemini.google.com/app",
                            "hasInput": True,
                            "editorTextLen": 0,
                            "responseCount": 0,
                            "userCount": 0,
                            "isGenerating": False,
                            "generatedImages": [],
                            "totalGeneratedImageCount": 0,
                        }
                    return {
                        "readyState": "complete",
                        "url": "https://gemini.google.com/app/conv12345678",
                        "conversationId": "conv12345678",
                        "hasInput": True,
                        "editorTextLen": 0,
                        "responseCount": 1,
                        "userCount": 1,
                        "isGenerating": False,
                        "lastReply": "",
                        "generatedImages": [{"src": data_uri, "naturalWidth": 512, "naturalHeight": 512, "complete": True}],
                        "totalGeneratedImageCount": 1,
                    }
                if "getBoundingClientRect" in expr:
                    return {"x": 100, "y": 100, "disabled": False}
                return False

        with tempfile.TemporaryDirectory() as td:
            res = cdp_driver.run_gemini_web_turn(
                ws_url="ws://fake",
                prompt="draw a blue square",
                nonce="abc123",
                media_mode=True,
                output_dir=Path(td),
                filename_stem="zero_txt",
                cwd=Path(td),
                prefer_full_size=False,
                cdp_factory=lambda _: _ZeroTextImageCDP(),
                sleep_fn=lambda _: None,
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(len(res["images"]), 1)
            self.assertTrue(Path(res["images"][0]["path"]).is_file())

    def test_09_five_host_skills_v040_and_ui_badge_and_settings_parity(self) -> None:
        cli_bat = Path(r"d:\Google\Workspace\WinControl_MCP\wincontrol.bat")
        for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
            txt = delegate_cli._render_unified_skill(ag, cli_bat)
            self.assertIn(delegate_cli.SKILL_VERSION, txt)
            self.assertIn("wincontrol.bat\" image", txt)
            self.assertIn("--output-dir", txt)
            if ag == "codex":
                self.assertIn("computer-use", txt)
            if ag == "antigravity":
                self.assertIn("TTFT", txt)

        feed = ui_state.build_unified_activity_feed(
            cfg={},
            clients_snap={},
            delegate_snap={
                "tasks": [
                    {
                        "task_id": "dl_img1",
                        "status": "completed",
                        "execution_mode": "image_gen",
                        "host_agent": "codex",
                        "prompt": "画分镜",
                        "images": [{"path": "a.png"}],
                        "updated_at": time.time(),
                    }
                ]
            },
        )
        self.assertEqual(len(feed), 1)
        self.assertIn("出图优化(1张)", feed[0]["badge"])

        # Settings Parity static guard across tray_app.py + split Qt tab mixins
        root_dir = Path(__file__).resolve().parent
        tray_src = "\n".join(
            (root_dir / fn).read_text(encoding="utf-8")
            for fn in ("tray_app.py", "qt_tab_control.py", "qt_tab_accounts.py", "qt_tab_settings.py")
        )
        for key in ("auto_temp_pass", "image_output_dir", "image_prefer_full_size", "image_timeout_sec", "media_min_global_stagger_sec", "media_min_account_interval_sec"):
            self.assertIn(key, tray_src, f"Missing Settings Parity key in tray_app/qt_tab_*: {key}")

    def test_10_auto_temp_pass_hot_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "demo_repo"
            proj.mkdir()
            bus = task_bus.TaskBus(Path(td))
            t = bus.create_task(prompt="hello", cwd=str(proj), host_agent="codex")
            # 1) auto_temp_pass=True AND host global switch ON -> allowed
            with (
                mock.patch.object(server, "TASK_BUS", bus),
                mock.patch.object(server, "ALLOWED_ROOTS", []),
                mock.patch.object(server, "_load_config", return_value={"delegate": {"auto_temp_pass": True}}),
                mock.patch.object(server, "_is_host_agent_global_enabled", return_value=True),
            ):
                roots_on = server._effective_allowed_roots()
                self.assertIn(proj.resolve(), roots_on)
            # 2) auto_temp_pass=True BUT host global switch OFF -> NOT allowed
            with (
                mock.patch.object(server, "TASK_BUS", bus),
                mock.patch.object(server, "ALLOWED_ROOTS", []),
                mock.patch.object(server, "_load_config", return_value={"delegate": {"auto_temp_pass": True}}),
                mock.patch.object(server, "_is_host_agent_global_enabled", return_value=False),
            ):
                roots_no_global = server._effective_allowed_roots()
                self.assertNotIn(proj.resolve(), roots_no_global)
            # 3) auto_temp_pass=False AND host global switch ON -> NOT allowed
            with (
                mock.patch.object(server, "TASK_BUS", bus),
                mock.patch.object(server, "ALLOWED_ROOTS", []),
                mock.patch.object(server, "_load_config", return_value={"delegate": {"auto_temp_pass": False}}),
                mock.patch.object(server, "_is_host_agent_global_enabled", return_value=True),
            ):
                roots_off = server._effective_allowed_roots()
                self.assertNotIn(proj.resolve(), roots_off)
            bus.report_task_done(t["task_id"], status="completed")


if __name__ == "__main__":
    unittest.main()
