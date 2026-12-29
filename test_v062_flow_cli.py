"""WinControl_MCP v0.6.2 unit tests: Flow CLI/detach passthrough, Flow pacing decoupling,
Flow tab close/anti-leak, claimed key exclusion, prompt aspect stripping, metadata preservation,
and Skill v0.6.2 alignment.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cdp_flow  # noqa: E402
import delegate_cli  # noqa: E402
import host_skills_installer as hsi  # noqa: E402
import media_store  # noqa: E402
import server  # noqa: E402
import task_bus  # noqa: E402
import worker_executor  # noqa: E402


async def _call_asgi(app, method: str, path: str, *, query: str = "", body: dict | None = None, headers: dict[str, str] | None = None):
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    hdr_list = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    if body is not None:
        hdr_list.append((b"content-type", b"application/json"))
    scope = {
        "type": "http",
        "method": method.upper(),
        "path": path,
        "query_string": query.encode("latin-1"),
        "headers": hdr_list,
        "client": ("127.0.0.1", 55555),
    }
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 0
    chunks: list[bytes] = []

    async def send(msg):
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = int(msg["status"])
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    await app(scope, receive, send)
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw) if raw else {}
    except Exception:
        parsed = {"raw": raw}
    return status_code, parsed


class _FakeGateway:
    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.done: list[dict] = []
        self.media_events: list[tuple[str, dict]] = []
        self.released_tabs: list[str] = []

    def update_task(self, payload: dict) -> tuple[bool, dict]:
        self.updates.append(dict(payload))
        return True, {"ok": True}

    def report_done(self, payload: dict) -> tuple[bool, dict]:
        self.done.append(dict(payload))
        return True, {"ok": True}

    def media_guard(self, action: str = "state", **kwargs) -> tuple[bool, dict]:
        self.media_events.append((action, dict(kwargs)))
        return True, {"circuit_open": False, "wait_sec": 0.0}

    def claim_tab_lease(self, task_id: str, tab_id: str, *, cdp_port: int = 0, account_id: str = "") -> tuple[bool, dict]:
        return True, {"ok": True}

    def release_tab_lease(self, task_id: str) -> tuple[bool, dict]:
        self.released_tabs.append(task_id)
        return True, {"ok": True}


class TestV062FlowCli(unittest.TestCase):
    def _make_ctx(self, td: Path, **overrides) -> worker_executor._WorkerRuntime:
        out_dir = td / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        defaults = dict(
            task_id="t_v062_1",
            acc={"id": "acc1", "label": "A1", "cdp_port": 9223},
            acc_id="acc1",
            exec_mode="image_gen",
            port=9223,
            authuser=0,
            bmode="managed_profile",
            effective_cwd=td,
            strategy={"max_wait_sec": 180.0, "ui_mode": "chat", "thinking_level": "", "preset": "balanced", "ui_mode_fallback_reason": ""},
            live_prog={"ui_mode": "chat", "thinking_level": "", "model": "", "mcp_calls": 0, "last_stderr_mono": 0.0},
            exec_started_mono=0.0,
            nonce="abc1234567",
            start_tag="<<<S>>>",
            end_tag="<<<E>>>",
            web_prompt="a glowing lantern\n画面比例：16:9。",
            image_out_dir=out_dir,
            image_filename_stem="cover_01",
            image_aspect="16:9",
            image_style="cinematic",
            image_no_text=True,
            image_count=1,
            image_resolution="",
            model_override="",
            image_engine_policy="flow_first",
            show_browser=False,
        )
        defaults.update(overrides)
        return worker_executor._WorkerRuntime(**defaults)

    def test_01_cli_parsers_accept_flow_image_flags(self) -> None:
        parser = delegate_cli.build_parser()
        ns_img = parser.parse_args([
            "image",
            "--task", "a mountain lake",
            "--engine", "flow",
            "--model", "Nano Banana 3",
            "--count", "3",
            "--resolution", "2K",
            "--show-browser",
        ])
        self.assertEqual(ns_img.engine, "flow")
        self.assertEqual(ns_img.model, "Nano Banana 3")
        self.assertEqual(ns_img.count, 3)
        self.assertEqual(ns_img.resolution, "2k")
        self.assertTrue(ns_img.show_browser)

        ns_wk = parser.parse_args([
            "_worker",
            "--task-id", "t_1",
            "--engine", "flow",
            "--model", "Nano Banana 3",
            "--count", "4",
            "--resolution", "1k",
            "--show-browser",
        ])
        self.assertEqual(ns_wk.engine, "flow")
        self.assertEqual(ns_wk.model, "Nano Banana 3")
        self.assertEqual(ns_wk.count, 4)
        self.assertEqual(ns_wk.resolution, "1k")
        self.assertTrue(ns_wk.show_browser)

        with self.assertRaises(SystemExit):
            parser.parse_args(["image", "--task", "x", "--count", "5"])
        with self.assertRaises(SystemExit):
            parser.parse_args(["image", "--task", "x", "--resolution", "4k"])

    def test_02_cmd_delegate_detach_passes_through_flow_flags(self) -> None:
        parser = delegate_cli.build_parser()
        args = parser.parse_args([
            "image",
            "--task", "cyberpunk skyline",
            "--engine", "flow",
            "--model", "Nano Banana 3",
            "--count", "2",
            "--resolution", "2k",
            "--show-browser",
            "--detach",
            "--format", "json",
        ])
        spawned: list[list[str]] = []

        class _FakeProc:
            pid = 43210

        def _fake_popen(cmd, **kwargs):
            spawned.append(list(cmd))
            return _FakeProc()

        fake_cfg = {"delegate": {"enabled": True}, "allowed_roots": [str(ROOT)]}
        buf = io.StringIO()
        with mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg), \
             mock.patch.object(delegate_cli.GatewayClient, "health", return_value=(True, {"ok": True})), \
             mock.patch.object(delegate_cli.GatewayClient, "create_task", return_value=(True, {"task": {"task_id": "t_det_1"}})), \
             mock.patch.object(delegate_cli.GatewayClient, "update_task", return_value=(True, {"ok": True})), \
             mock.patch.object(delegate_cli, "record_host_verification", return_value={}), \
             mock.patch.object(delegate_cli.subprocess, "Popen", side_effect=_fake_popen):
            with redirect_stdout(buf):
                rc = delegate_cli.cmd_image(args)

        self.assertEqual(rc, 0)
        self.assertEqual(len(spawned), 1)
        cmd = spawned[0]
        self.assertIn("_worker", cmd)
        self.assertIn("--engine", cmd)
        self.assertEqual(cmd[cmd.index("--engine") + 1], "flow")
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "Nano Banana 3")
        self.assertIn("--count", cmd)
        self.assertEqual(cmd[cmd.index("--count") + 1], "2")
        self.assertIn("--resolution", cmd)
        self.assertEqual(cmd[cmd.index("--resolution") + 1], "2k")
        self.assertIn("--show-browser", cmd)

        # Ensure default values are omitted cleanly
        args_default = parser.parse_args(["image", "--task", "simple", "--detach", "--format", "json"])
        spawned.clear()
        with mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg), \
             mock.patch.object(delegate_cli.GatewayClient, "health", return_value=(True, {"ok": True})), \
             mock.patch.object(delegate_cli.GatewayClient, "create_task", return_value=(True, {"task": {"task_id": "t_det_2"}})), \
             mock.patch.object(delegate_cli.GatewayClient, "update_task", return_value=(True, {"ok": True})), \
             mock.patch.object(delegate_cli, "record_host_verification", return_value={}), \
             mock.patch.object(delegate_cli.subprocess, "Popen", side_effect=_fake_popen):
            with redirect_stdout(io.StringIO()):
                rc2 = delegate_cli.cmd_image(args_default)
        self.assertEqual(rc2, 0)
        cmd2 = spawned[0]
        for flag in ("--engine", "--model", "--count", "--resolution", "--show-browser"):
            self.assertNotIn(flag, cmd2)

    def test_03_flow_pacing_decoupled_in_task_bus_and_internal_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(Path(td))
            tb.record_media_guard_event("start", account_id="acc1", engine="flow")
            st_flow_same = tb.get_media_guard_state(account_id="acc1", engine="flow")
            st_flow_other = tb.get_media_guard_state(account_id="acc2", engine="flow")
            st_gem_same = tb.get_media_guard_state(account_id="acc1", engine="gemini")

            self.assertEqual(st_flow_same["engine"], "flow")
            self.assertGreater(st_flow_same["account_wait_sec"], 2.0)
            self.assertLessEqual(st_flow_same["account_wait_sec"], 4.0)
            self.assertGreater(st_flow_other["global_wait_sec"], 0.5)
            self.assertLessEqual(st_flow_other["global_wait_sec"], 2.0)
            # Flow events must NOT throttle Gemini Web timestamps
            self.assertEqual(st_gem_same["wait_sec"], 0.0)

            # Gemini Web keeps 25s / 12s defaults
            tb.record_media_guard_event("start", account_id="acc1", engine="gemini")
            st_gem_after = tb.get_media_guard_state(account_id="acc1", engine="gemini")
            self.assertGreater(st_gem_after["account_wait_sec"], 20.0)
            self.assertGreater(tb.get_media_guard_state(account_id="acc2")["global_wait_sec"], 8.0)

            # Gateway /_internal/delegate/media_guard passes engine="flow" properly
            old_bus = server.TASK_BUS
            try:
                server.TASK_BUS = tb
                hdrs = {"Authorization": f"Bearer {server.BEARER_TOKEN}"} if server.BEARER_TOKEN else {}
                c1, _ = asyncio.run(_call_asgi(
                    server.app,
                    "POST",
                    "/_internal/delegate/media_guard",
                    body={"action": "start", "account_id": "acc_gw", "engine": "flow"},
                    headers=hdrs,
                ))
                self.assertEqual(c1, 200)
                c2, data_flow = asyncio.run(_call_asgi(
                    server.app,
                    "POST",
                    "/_internal/delegate/media_guard",
                    body={"action": "state", "account_id": "acc_gw", "engine": "flow"},
                    headers=hdrs,
                ))
                self.assertEqual(c2, 200)
                self.assertEqual(data_flow.get("engine"), "flow")
                self.assertLessEqual(float(data_flow.get("account_wait_sec", 0)), 4.0)
                self.assertGreater(float(data_flow.get("account_wait_sec", 0)), 2.0)
            finally:
                server.TASK_BUS = old_bus

    def test_04_try_flow_image_turn_forwards_params_excludes_claimed_and_closes_tab(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / ".runtime"
            dedicated = "https://flow.google.com/project/p_shared_01"
            cdp_flow.save_dedicated_flow_project_url(rt_dir, "acc1", dedicated)

            store = media_store.MediaReceiptStore(rt_dir)
            store.record_pending(
                task_id="t_other",
                account_id="acc1",
                conversation_url=dedicated,
                cwd=str(Path(td)),
                output_dir=str(Path(td) / "out"),
                filename="other",
            )
            store.mark_harvested("t_other", claimed_asset_keys=["key_already_claimed"])

            ctx = self._make_ctx(
                Path(td),
                task_id="t_curr",
                image_count=3,
                image_resolution="2k",
                model_override="Nano Banana 3",
                show_browser=True,
                image_aspect="16:9",
                image_style="minimalist",
                image_no_text=True,
            )
            gw = _FakeGateway()
            captured_kwargs: dict = {}

            def _fake_turn(**kwargs):
                captured_kwargs.update(kwargs)
                return {
                    "status": "completed",
                    "exit_code": 0,
                    "engine_used": "flow",
                    "submit_state": "Accepted",
                    "images": [
                        {
                            "path": str(Path(td) / "out" / "cover_01.jpg"),
                            "width": 2720,
                            "height": 1530,
                            "download_source": "flow_card_download_button",
                            "degraded_thumbnail": False,
                        }
                    ],
                    "conversation_url": dedicated,
                }

            fake_tab = {"id": "TAB_FLOW_TEMP", "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/TAB_FLOW_TEMP"}
            close_calls: list[tuple[int, dict]] = []

            def _fake_close(port: int, tab: dict) -> bool:
                close_calls.append((port, dict(tab)))
                return True

            with mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value=fake_tab), \
                 mock.patch.object(cdp_flow, "run_flow_image_turn", side_effect=_fake_turn), \
                 mock.patch.object(worker_executor, "_close_cdp_tab_best_effort", side_effect=_fake_close):
                turn, fb = worker_executor._try_flow_image_turn(
                    ctx,
                    {"prompt": "serene alpine lake"},
                    gw,
                    lambda _: None,
                    lambda _: None,
                )

            self.assertEqual(fb, "")
            self.assertIsNotNone(turn)
            self.assertEqual(captured_kwargs["count"], 3)
            self.assertEqual(captured_kwargs["resolution"], "2k")
            self.assertEqual(captured_kwargs["model"], "Nano Banana 3")
            self.assertTrue(captured_kwargs["allow_foreground"])
            self.assertIn("key_already_claimed", captured_kwargs["exclude_claimed_keys"])
            # Flow prompt must NOT contain redundant Chinese aspect ratio suffix
            self.assertNotIn("画面比例：", captured_kwargs["prompt"])
            self.assertIn("画面风格：minimalist", captured_kwargs["prompt"])
            self.assertIn("不要出现任何文字", captured_kwargs["prompt"])
            # Temporary Flow tab must be closed before releasing tab lease
            self.assertEqual(len(close_calls), 1)
            self.assertEqual(close_calls[0][1]["id"], "TAB_FLOW_TEMP")
            self.assertEqual(gw.released_tabs, ["t_curr"])

    def test_05_gemini_prompt_keeps_aspect_and_finalize_preserves_degraded_metadata(self) -> None:
        # Existing Gemini Web prompt behavior unchanged
        gem_prompt = delegate_cli._build_image_generation_prompt("sunset", aspect="16:9", style="oil", no_text=True)
        self.assertIn("画面比例：16:9", gem_prompt)
        flow_prompt = delegate_cli._build_image_generation_prompt(
            "sunset", aspect="16:9", style="oil", no_text=True, include_aspect_hint=False
        )
        self.assertNotIn("画面比例：", flow_prompt)
        self.assertIn("画面风格：oil", flow_prompt)

        with tempfile.TemporaryDirectory() as td:
            ctx = self._make_ctx(Path(td), task_id="t_deg_1")
            gw = _FakeGateway()
            turn = {
                "engine_used": "flow",
                "submit_state": "Accepted",
                "images": [
                    {
                        "path": str(Path(td) / "out" / "thumb.webp"),
                        "width": 512,
                        "height": 512,
                        "download_source": "flow_page_fetch",
                        "degraded_thumbnail": True,
                    }
                ],
            }
            with mock.patch.object(delegate_cli, "RUNTIME_DIR", Path(td) / ".runtime"):
                rc = worker_executor._finalize_image_gen_turn(ctx, {"prompt": "test", "no_manifest": True}, turn, gw, lambda _: None)
            self.assertEqual(rc, 0)
            self.assertEqual(len(gw.done), 1)
            done = gw.done[0]
            self.assertTrue(done.get("degraded_thumbnail"))
            self.assertEqual(done["images"][0]["download_source"], "flow_page_fetch")
            self.assertTrue(done["images"][0]["degraded_thumbnail"])
            # Media guard success recorded with engine="flow"
            self.assertIn(("success", {"account_id": "acc1", "engine": "flow"}), gw.media_events)

    def test_06_skill_version_062_and_unified_dual_engine_guidance(self) -> None:
        skill_tuple = tuple(int(x) for x in hsi.SKILL_VERSION.split(".")[:3])
        self.assertGreaterEqual(skill_tuple, (0, 6, 2))
        cli_bat = ROOT / "wincontrol.bat"
        for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
            txt = hsi._render_unified_skill(ag, cli_bat)
            self.assertIn(f'version: "{hsi.SKILL_VERSION}"', txt, ag)
            # No contradiction claiming Gemini-Web-only in 1.5
            self.assertNotIn("合规 Gemini Web 通道、零 Flow 积分", txt, ag)
            self.assertIn("flow_first", txt, ag)
            for req_token in (
                "--task-file",
                "--aspect",
                "--filename",
                "--engine",
                "--count",
                "--resolution",
                "--show-browser",
                "images[0].path",
                "download_source",
                "degraded_thumbnail",
                "flow_only",
            ):
                self.assertIn(req_token, txt, f"{ag} missing {req_token}")


if __name__ == "__main__":
    unittest.main()
