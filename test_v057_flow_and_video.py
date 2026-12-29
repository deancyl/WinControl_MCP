"""Offline unit test suite for WinControl_MCP v0.5.7 Dual-Engine Image & Video (Google Flow + Gemini Web).

Covers:
1. `settings_presets.py`: new image/video/model presets, bidirectional label maps, `FORBIDDEN_SCENE_KEYS` protection.
2. `cdp_flow.py`: quote/balance parsers, 4-state `SubmitState`, `--no-spend`, missing `--confirm-credits`,
   `quoted > max_credits`, `INDETERMINATE` never retries, default `x1` count guard, Flow/Gemini tab isolation.
3. `worker_executor.py` & `delegate_cli.py`: `flow_first` success, Flow fallback to `gemini_web`, `--resume` forces
   `gemini_web`, `video_engine="off"` fail-closed block, Gemini 5h rate-limit never silently switches to paid Flow,
   CLI `image --engine` and `video` argument parsing.
4. `media_store.py`: video item manifest writing & backward compatibility for legacy `images=[...]` callers.
5. Compliance scan: zero `playwright` / `patchright` / `browser_cookie3` / `grecaptcha.enterprise.execute` /
   `aisandbox-pa` in `cdp_flow.py` and `cdp_media.py`.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import cdp_flow
import cdp_media
import delegate_cli
import redaction
import task_bus
import media_store
import settings_presets
import worker_executor


class _FakeCdp:
    """Minimal deterministic mock CDP client for offline `cdp_flow` tests."""

    def __init__(self, *, raise_after_click: bool = False) -> None:
        self.calls: list[str] = []
        self.closed = False
        self.raise_after_click = raise_after_click

    def send(self, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
        self.calls.append(method)
        return {}

    def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
        return None

    def press_key(self, *args, **kwargs) -> None:
        pass

    def insert_text(self, text: str) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakeGateway:
    """Minimal in-memory GatewayClient stub for `worker_executor` branch tests."""

    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.done_payloads: list[dict] = []

    def update_task(self, payload: dict) -> tuple[bool, dict]:
        self.updates.append(dict(payload))
        return True, {}

    def report_done(self, payload: dict) -> tuple[bool, dict]:
        self.done_payloads.append(dict(payload))
        return True, {}

    def media_guard(self, action: str, **kwargs) -> tuple[bool, dict]:
        return True, {"circuit_open": False, "wait_sec": 0}


class TestSettingsPresetsV057(unittest.TestCase):
    def test_new_presets_and_reverse_maps(self) -> None:
        self.assertEqual(set(settings_presets.IMAGE_ENGINE_PRESETS.keys()), {"flow_first", "gemini_web", "flow_only"})
        for code, lbl in settings_presets.IMAGE_ENGINE_PRESETS.items():
            self.assertEqual(settings_presets.IMAGE_ENGINE_LABEL_TO_CODE[lbl], code)

        self.assertEqual(set(settings_presets.VIDEO_ENGINE_PRESETS.keys()), {"gemini_web_first", "off", "flow"})
        for code, lbl in settings_presets.VIDEO_ENGINE_PRESETS.items():
            self.assertEqual(settings_presets.VIDEO_ENGINE_LABEL_TO_CODE[lbl], code)

        self.assertEqual(
            set(settings_presets.FLOW_VIDEO_MODEL_PRESETS.keys()),
            {"veo_3_1_lite", "omni_1_2_flash_720p", "omni_1_2_flash_360p"},
        )
        for code, lbl in settings_presets.FLOW_VIDEO_MODEL_PRESETS.items():
            self.assertEqual(settings_presets.FLOW_VIDEO_MODEL_LABEL_TO_CODE[lbl], code)

    def test_forbidden_scene_keys_protects_paid_video_settings(self) -> None:
        required = {
            "video_engine",
            "flow_video_model",
            "flow_video_max_credits",
            "flow_video_confirm_before_spend",
        }
        self.assertTrue(required.issubset(settings_presets.FORBIDDEN_SCENE_KEYS))
        for preset_name, info in settings_presets.SCENE_PRESETS.items():
            overlap = set(info["values"].keys()) & set(settings_presets.FORBIDDEN_SCENE_KEYS)
            self.assertEqual(overlap, set(), f"Scene preset {preset_name} leaks forbidden keys: {overlap}")


class TestCdpFlowGuardsAndParsers(unittest.TestCase):
    def test_parse_flow_credit_quote_and_balance(self) -> None:
        self.assertEqual(cdp_flow.parse_flow_credit_quote("Generating will use 0 credits"), 0)
        self.assertEqual(cdp_flow.parse_flow_credit_quote("Generating will use 48 credits"), 48)
        self.assertEqual(cdp_flow.parse_flow_credit_quote("预计消耗 1,200 积分"), 1200)
        self.assertIsNone(cdp_flow.parse_flow_credit_quote("no pricing info"))

        self.assertEqual(cdp_flow.parse_flow_credit_balance("1,050 Google Flow credits"), 1050)
        self.assertEqual(cdp_flow.parse_flow_credit_balance("剩余 320 个积分"), 320)
        self.assertIsNone(cdp_flow.parse_flow_credit_balance(""))

    def test_submit_state_constants(self) -> None:
        self.assertEqual(cdp_flow.SubmitState.NOT_SENT, "NotSent")
        self.assertEqual(cdp_flow.SubmitState.ACCEPTED, "Accepted")
        self.assertEqual(cdp_flow.SubmitState.REFUSED_NOT_BILLED, "RefusedNotBilled")
        self.assertEqual(cdp_flow.SubmitState.INDETERMINATE, "Indeterminate")

    def test_open_or_reuse_flow_tab_isolates_gemini_tabs(self) -> None:
        gemini_only = [
            {"type": "page", "url": "https://gemini.google.com/app/abc", "webSocketDebuggerUrl": "ws://gemini"},
        ]
        created_urls: list[str] = []

        def _fake_put(url: str, timeout: float = 6.0) -> dict:
            created_urls.append(url)
            return {"type": "page", "url": "https://flow.google.com/", "webSocketDebuggerUrl": "ws://new-flow"}

        tab = cdp_flow.open_or_reuse_flow_tab(
            9223,
            _http_get_json_fn=lambda url, timeout=4.0: gemini_only,
            _http_put_json_fn=_fake_put,
        )
        self.assertEqual(tab["webSocketDebuggerUrl"], "ws://new-flow")
        self.assertEqual(len(created_urls), 1)
        self.assertIn("flow.google.com", created_urls[0])

        # When both exist, strictly reuse Flow project tab, never Gemini tab
        mixed = [
            {"type": "page", "url": "https://gemini.google.com/app/abc", "webSocketDebuggerUrl": "ws://gemini"},
            {"type": "page", "url": "https://flow.google.com/project/p1", "webSocketDebuggerUrl": "ws://flow-p1"},
        ]
        tab2 = cdp_flow.open_or_reuse_flow_tab(
            9223,
            _http_get_json_fn=lambda url, timeout=4.0: mixed,
            _http_put_json_fn=lambda *a, **k: self.fail("Should reuse existing Flow project tab"),
        )
        self.assertEqual(tab2["webSocketDebuggerUrl"], "ws://flow-p1")

    def test_flow_video_guards_no_spend_confirm_and_max_credits(self) -> None:
        fake = _FakeCdp()
        click_mock = mock.MagicMock(return_value=(True, ""))
        with mock.patch.object(cdp_flow, "_ensure_flow_workspace", return_value=(True, "", "https://flow.google.com/project/p1")), \
             mock.patch.object(cdp_flow, "read_flow_credit_balance", return_value=1050), \
             mock.patch.object(cdp_flow, "configure_flow_composer", return_value={
                 "ok": True, "resolved_model": "Omni 1.2 Flash", "quoted_credits": 24, "count": 1,
             }) as cfg_mock, \
             mock.patch.object(cdp_flow, "_click_flow_start_generation", click_mock):

            # 1) --no-spend returns dry_run quote without clicking
            r_dry = cdp_flow.run_flow_video_turn(
                ws_url="ws://flow", prompt="test", no_spend=True, cdp_factory=lambda _: fake, sleep_fn=lambda _: None
            )
            self.assertEqual(r_dry["status"], "completed")
            self.assertTrue(r_dry["dry_run"])
            self.assertEqual(r_dry["quoted_credits"], 24)
            self.assertEqual(r_dry["charged"], "no")
            self.assertEqual(cfg_mock.call_args.kwargs["count"], 1)  # default x1 guard
            click_mock.assert_not_called()

            # 2) confirm_before_spend=True without confirm_credits -> credit_guard_blocked
            r_no_confirm = cdp_flow.run_flow_video_turn(
                ws_url="ws://flow", prompt="test", max_credits=30, confirm_credits=None, confirm_before_spend=True,
                cdp_factory=lambda _: fake, sleep_fn=lambda _: None,
            )
            self.assertEqual(r_no_confirm["status"], "failed")
            self.assertEqual(r_no_confirm["error_code"], "credit_guard_blocked")
            self.assertEqual(r_no_confirm["charged"], "no")
            self.assertEqual(r_no_confirm["submit_state"], cdp_flow.SubmitState.NOT_SENT)
            click_mock.assert_not_called()

            # 3) quoted (24) > max_credits (15) -> credit_guard_blocked even with confirm_credits=30
            r_over_max = cdp_flow.run_flow_video_turn(
                ws_url="ws://flow", prompt="test", max_credits=15, confirm_credits=30, confirm_before_spend=True,
                cdp_factory=lambda _: fake, sleep_fn=lambda _: None,
            )
            self.assertEqual(r_over_max["status"], "failed")
            self.assertEqual(r_over_max["error_code"], "credit_guard_blocked")
            self.assertEqual(r_over_max["charged"], "no")
            click_mock.assert_not_called()

    def test_flow_video_indeterminate_never_retries_on_exception(self) -> None:
        fake = _FakeCdp()
        click_mock = mock.MagicMock(return_value=(True, ""))
        with mock.patch.object(cdp_flow, "_ensure_flow_workspace", return_value=(True, "", "https://flow.google.com/project/p1")), \
             mock.patch.object(cdp_flow, "read_flow_credit_balance", return_value=1050), \
             mock.patch.object(cdp_flow, "configure_flow_composer", return_value={
                 "ok": True, "resolved_model": "Veo 3.1 - Lite", "quoted_credits": 10, "count": 1,
             }), \
             mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", return_value=[]), \
             mock.patch.object(cdp_flow, "_insert_flow_prompt", return_value=True), \
             mock.patch.object(cdp_flow, "_click_flow_start_generation", click_mock), \
             mock.patch.object(cdp_flow, "_detect_flow_page_blocker", side_effect=RuntimeError("ws dropped mid-poll")):
            res = cdp_flow.run_flow_video_turn(
                ws_url="ws://flow",
                prompt="ocean waves",
                max_credits=30,
                confirm_credits=10,
                confirm_before_spend=True,
                cdp_factory=lambda _: fake,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["submit_state"], cdp_flow.SubmitState.INDETERMINATE)
        self.assertEqual(res["charged"], "maybe")
        self.assertEqual(res["next_action"], "reconcile")
        self.assertEqual(click_mock.call_count, 1)  # clicked exactly once, NEVER retried


class TestWorkerRoutingAndCliV057(unittest.TestCase):
    def _make_ctx(self, td: Path, **overrides) -> worker_executor._WorkerRuntime:
        defaults = dict(
            task_id="t_v057_demo",
            acc={"id": "acc1", "label": "Main", "cdp_port": 9223},
            acc_id="acc1",
            exec_mode="image_gen",
            port=9223,
            authuser=None,
            bmode="managed_profile",
            effective_cwd=td,
            strategy={"ui_mode": "chat", "thinking_level": "", "max_wait_sec": 180.0},
            live_prog={"ui_mode": "chat", "thinking_level": "", "model": "", "mcp_calls": 0, "last_stderr_mono": 0.0},
            exec_started_mono=0.0,
            nonce="abc123",
            start_tag="S",
            end_tag="E",
            wt_info=None,
            image_out_dir=td / "outputs",
            image_filename_stem="shot_01",
            web_prompt="a sunny studio",
            image_engine_policy="flow_first",
            video_engine_policy="gemini_web_first",
            video_model="veo_3_1_lite",
            video_resolution="720p",
            video_max_credits=30,
            video_confirm_credits=None,
            video_confirm_before_spend=True,
            video_no_spend=False,
        )
        defaults.update(overrides)
        return worker_executor._WorkerRuntime(**defaults)

    def test_image_policy_resume_forces_gemini_web(self) -> None:
        args = argparse.Namespace(engine="auto")
        self.assertEqual(worker_executor._resolve_image_engine_policy(args, {"image_engine": "flow_first"}, is_resume=True), "gemini_web")
        self.assertEqual(worker_executor._resolve_image_engine_policy(args, {"image_engine": "flow_first"}, is_resume=False), "flow_first")
        self.assertEqual(worker_executor._resolve_image_engine_policy(argparse.Namespace(engine="flow"), {}, is_resume=False), "flow_only")
        self.assertEqual(worker_executor._resolve_image_engine_policy(argparse.Namespace(engine="gemini"), {}, is_resume=False), "gemini_web")

    def test_try_flow_image_success_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctx = self._make_ctx(Path(td), image_engine_policy="flow_first")
            gw = _FakeGateway()
            notices: list[str] = []

            # 1) Flow succeeds -> direct return with engine_used="flow"
            with mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow"}), \
                 mock.patch.object(cdp_flow, "run_flow_image_turn", return_value={
                     "status": "completed", "exit_code": 0, "images": [{"path": str(Path(td) / "a.png")}], "engine_used": "flow",
                 }):
                turn, fb = worker_executor._try_flow_image_turn(ctx, {}, gw, lambda _: None, notices.append)
            self.assertIsNotNone(turn)
            self.assertEqual(turn["engine_used"], "flow")
            self.assertEqual(fb, "")

            # 2) Flow returns fallback-eligible error -> returns (None, reason) for transparent Gemini Web fallback
            with mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow"}), \
                 mock.patch.object(cdp_flow, "run_flow_image_turn", return_value={
                     "status": "failed", "exit_code": 1, "error_code": "flow_geo_blocked", "error": "geo",
                 }):
                turn2, fb2 = worker_executor._try_flow_image_turn(ctx, {}, gw, lambda _: None, notices.append)
            self.assertIsNone(turn2)
            self.assertEqual(fb2, "flow_geo_blocked")

    def test_video_branch_off_blocks_and_5h_limit_never_switches_to_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            gw = _FakeGateway()
            args = argparse.Namespace(max_wait_sec=60)

            # 1) video_engine == "off" -> fail-closed exit 2
            ctx_off = self._make_ctx(td_path, exec_mode="video_gen", video_engine_policy="off")
            rc = worker_executor._execute_video_gen_branch(ctx_off, {"prompt": "cat"}, args, {}, gw, [], lambda _: None)
            self.assertEqual(rc, 2)
            self.assertEqual(gw.done_payloads[-1]["error_code"], "video_engine_disabled")
            self.assertEqual(gw.done_payloads[-1]["charged"], "no")

            # 2) gemini_web_first hits 5h rate limit -> NEVER calls cdp_flow.run_flow_video_turn
            ctx_gem = self._make_ctx(td_path, exec_mode="video_gen", video_engine_policy="gemini_web_first")
            flow_vid_spy = mock.MagicMock()
            with mock.patch.object(delegate_cli.cdp_driver, "open_or_reuse_gemini_tab", return_value={"webSocketDebuggerUrl": "ws://gem"}), \
                 mock.patch.object(cdp_media, "run_gemini_video_turn", return_value={
                     "status": "failed", "exit_code": 15, "error_code": "gemini_5h_rate_limited",
                     "error": "5h limit", "charged": "no", "next_action": "wait_or_switch_flow",
                 }), \
                 mock.patch.object(cdp_flow, "run_flow_video_turn", flow_vid_spy):
                rc2 = worker_executor._execute_video_gen_branch(ctx_gem, {"prompt": "cat"}, args, {}, gw, [], lambda _: None)
            self.assertEqual(rc2, 15)
            self.assertEqual(gw.done_payloads[-1]["error_code"], "gemini_5h_rate_limited")
            self.assertEqual(gw.done_payloads[-1]["charged"], "no")
            flow_vid_spy.assert_not_called()

    def test_cli_arg_parsing_image_engine_and_video(self) -> None:
        parser = delegate_cli.build_parser()
        ns_img = parser.parse_args(["image", "--task", "draw a cat", "--engine", "flow"])
        self.assertEqual(ns_img.cmd, "image")
        self.assertEqual(ns_img.engine, "flow")

        ns_vid = parser.parse_args([
            "video", "--task", "waves", "--engine", "flow", "--model", "veo_3_1_lite",
            "--aspect", "16:9", "--max-credits", "25", "--confirm-credits", "10", "--no-spend",
        ])
        self.assertEqual(ns_vid.cmd, "video")
        self.assertEqual(ns_vid.engine, "flow")
        self.assertEqual(ns_vid.model, "veo_3_1_lite")
        self.assertEqual(ns_vid.max_credits, 25)
        self.assertEqual(ns_vid.confirm_credits, 10)
        self.assertTrue(ns_vid.no_spend)


class TestMediaStoreAndComplianceV057(unittest.TestCase):
    def test_storyboard_manifest_video_and_legacy_images_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "shots"
            # Legacy image call unchanged
            m1, warn1 = media_store.update_storyboard_manifest(
                out_dir,
                cwd=Path(td),
                task_id="img_1",
                images=[{"path": str(out_dir / "shot_01.png"), "width": 1920, "height": 1080, "bytes": 12345}],
                prompt_summary="opening frame",
            )
            self.assertEqual(warn1, "")
            # New video call appends cleanly with media_type/engine/credits/duration
            m2, warn2 = media_store.update_storyboard_manifest(
                out_dir,
                cwd=Path(td),
                task_id="vid_1",
                videos=[{"path": str(out_dir / "clip_01.mp4"), "bytes": 999999, "duration_sec": 8.0}],
                media_type="video",
                engine="flow",
                estimated_credits=10,
                prompt_summary="camera pan",
            )
            self.assertEqual(warn2, "")
            self.assertEqual(m1, m2)
            data = json.loads(m2.read_text(encoding="utf-8"))
            self.assertEqual(len(data["shots"]), 2)
            self.assertEqual(data["shots"][0]["media_type"], "image")
            self.assertEqual(data["shots"][1]["media_type"], "video")
            self.assertEqual(data["shots"][1]["engine"], "flow")
            self.assertEqual(data["shots"][1]["estimated_credits"], 10)
            self.assertEqual(data["shots"][1]["duration_sec"], 8.0)

    def test_compliance_forbidden_deps_and_patterns_absent(self) -> None:
        forbidden_imports = {"playwright", "patchright", "browser_cookie3"}
        forbidden_substrings = ("grecaptcha.enterprise.execute", "aisandbox-pa")
        for mod_name in ("cdp_flow.py", "cdp_media.py"):
            src = (BASE_DIR / mod_name).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=mod_name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, forbidden_imports, f"{mod_name} imports forbidden {top}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, forbidden_imports, f"{mod_name} imports forbidden {top}")
            for bad in forbidden_substrings:
                self.assertNotIn(bad, src, f"{mod_name} contains forbidden string: {bad}")


class TestFlowRootCauseFixesV057(unittest.TestCase):
    def test_dismiss_flow_overlays_closes_glue_cookie_bar(self) -> None:
        seen_js: list[str] = []
        responses = [
            {"acted": True, "cookieVisible": True},
            {"acted": False, "cookieVisible": False},
        ]

        class _OverlayCdp(_FakeCdp):
            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                seen_js.append(expr)
                return responses.pop(0) if responses else {"acted": False, "cookieVisible": False}

        ok = cdp_flow.dismiss_flow_overlays(_OverlayCdp(), sleep_fn=lambda _: None)
        self.assertTrue(ok)
        self.assertTrue(any(".glue-cookie-notification-bar" in s for s in seen_js))

    def test_start_button_occluded_blocks_before_indeterminate(self) -> None:
        fake = _FakeCdp()
        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
             mock.patch.object(cdp_flow, "_probe_flow_start_button", return_value={
                 "found": True,
                 "disabled": False,
                 "occluded": True,
                 "topElInsideBtn": False,
                 "topDesc": "SPAN.glue-cookie-notification-bar__label",
                 "x": 1065.0,
                 "y": 765.0,
                 "boxX": 1049.0,
                 "boxY": 749.0,
                 "width": 32.0,
                 "height": 32.0,
             }):
            ok_click, err = cdp_flow._click_flow_start_generation(fake, sleep_fn=lambda _: None)
        self.assertFalse(ok_click)
        self.assertIn("start_button_occluded", err)

        # In run_flow_video_turn, occluded button stays NOT_SENT and charged="no"
        with mock.patch.object(cdp_flow, "_ensure_flow_workspace", return_value=(True, "", "https://flow.google.com/project/p1")), \
             mock.patch.object(cdp_flow, "read_flow_credit_balance", return_value=1050), \
             mock.patch.object(cdp_flow, "configure_flow_composer", return_value={
                 "ok": True, "resolved_model": "Veo 3.1 - Lite", "quoted_credits": 10, "count": 1,
             }), \
             mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", return_value=[]), \
             mock.patch.object(cdp_flow, "_insert_flow_prompt", return_value=True), \
             mock.patch.object(cdp_flow, "_click_flow_start_generation", return_value=(False, "start_button_occluded: cookie bar")):
            res = cdp_flow.run_flow_video_turn(
                ws_url="ws://flow",
                prompt="bear",
                max_credits=30,
                confirm_credits=10,
                confirm_before_spend=True,
                cdp_factory=lambda _: fake,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(res["submit_state"], cdp_flow.SubmitState.NOT_SENT)
        self.assertEqual(res["charged"], "no")

    def test_zero_credit_submit_not_accepted_fast_fails_and_falls_back(self) -> None:
        self.assertIn("flow_submit_not_accepted", cdp_flow.FALLBACK_ELIGIBLE_ERROR_CODES)
        self.assertIn("flow_submit_not_accepted", worker_executor.FLOW_FALLBACK_ERROR_CODES)

        fake = _FakeCdp()
        with mock.patch.object(cdp_flow, "_ensure_flow_workspace", return_value=(True, "", "https://flow.google.com/project/p1")), \
             mock.patch.object(cdp_flow, "read_flow_credit_balance", return_value=1050), \
             mock.patch.object(cdp_flow, "configure_flow_composer", return_value={
                 "ok": True, "resolved_model": "Nano Banana 3", "quoted_credits": 0, "count": 1,
             }), \
             mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", return_value=[]), \
             mock.patch.object(cdp_flow, "_insert_flow_prompt", return_value=True), \
             mock.patch.object(cdp_flow, "_read_flow_editor_len", return_value=120), \
             mock.patch.object(cdp_flow, "_click_flow_start_generation", return_value=(True, "")), \
             mock.patch.object(cdp_flow, "_check_flow_submit_accepted", return_value=(False, "no_submit_signal")):
            res = cdp_flow.run_flow_image_turn(
                ws_url="ws://flow",
                prompt="a cute bear",
                cdp_factory=lambda _: fake,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["error_code"], "flow_submit_not_accepted")
        self.assertEqual(res["submit_state"], cdp_flow.SubmitState.NOT_SENT)

        # Verify flow_first transparently falls back to Gemini Web on flow_submit_not_accepted
        with tempfile.TemporaryDirectory() as td:
            ctx = TestWorkerRoutingAndCliV057()._make_ctx(Path(td), image_engine_policy="flow_first")
            gw = _FakeGateway()
            with mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow"}), \
                 mock.patch.object(cdp_flow, "run_flow_image_turn", return_value=res):
                turn, fb = worker_executor._try_flow_image_turn(ctx, {"prompt": "bear"}, gw, lambda _: None, lambda _: None)
            self.assertIsNone(turn)
            self.assertEqual(fb, "flow_submit_not_accepted")

    def test_download_flow_media_targets_specific_card_not_global_query(self) -> None:
        target_url = "https://flow.google.com/asb/new_bear_12345"
        eval_calls: list[str] = []

        class _DlCdp(_FakeCdp):
            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                eval_calls.append(expr)
                if "const targetUrl =" in expr:
                    return False  # skip actual file wait, verify JS logic then fall back cleanly
                if "fetch(" in expr:
                    import base64
                    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 2048).decode("ascii")
                return None

        raw, src = cdp_flow._download_flow_media_bytes(
            _DlCdp(),
            media_url=target_url,
            media_kind="image",
            sleep_fn=lambda _: None,
        )
        self.assertIsNotNone(raw)
        card_js = next((s for s in eval_calls if "const targetUrl =" in s), "")
        self.assertIn(target_url, card_js)
        self.assertIn("mediaCount === 1", card_js)
        self.assertIn("cur.querySelectorAll", card_js)
        self.assertNotIn('document.querySelector("button[aria-label=\'Download\']")', card_js)

    def test_try_flow_image_turn_pending_receipt_cleanup_vs_keep(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / ".runtime"
            store = media_store.MediaReceiptStore(rt_dir)

            # Case 1: NotSent -> pending receipt recorded on conv_url, then cleaned up on fallback
            ctx1 = TestWorkerRoutingAndCliV057()._make_ctx(Path(td), task_id="t_notsent", image_engine_policy="flow_first")
            gw1 = _FakeGateway()

            def _fake_not_sent(**kwargs):
                kwargs["on_conversation_url"]("https://flow.google.com/project/p_clean")
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "flow_submit_not_accepted",
                    "submit_state": cdp_flow.SubmitState.NOT_SENT,
                    "error": "not accepted",
                }

            with mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow"}), \
                 mock.patch.object(cdp_flow, "run_flow_image_turn", side_effect=_fake_not_sent):
                turn1, fb1 = worker_executor._try_flow_image_turn(ctx1, {"prompt": "bear"}, gw1, lambda _: None, lambda _: None)
            self.assertIsNone(turn1)
            self.assertEqual(fb1, "flow_submit_not_accepted")
            self.assertEqual([r["task_id"] for r in store.list_pending()], [])

            # Case 2: Indeterminate hard_timeout -> pending receipt MUST be kept for zero-quota harvest
            ctx2 = TestWorkerRoutingAndCliV057()._make_ctx(Path(td), task_id="t_indet", image_engine_policy="flow_only")
            gw2 = _FakeGateway()

            def _fake_indet(**kwargs):
                kwargs["on_conversation_url"]("https://flow.google.com/project/p_keep")
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "hard_timeout",
                    "submit_state": cdp_flow.SubmitState.INDETERMINATE,
                    "error": "timeout",
                }

            with mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow"}), \
                 mock.patch.object(cdp_flow, "run_flow_image_turn", side_effect=_fake_indet):
                turn2, fb2 = worker_executor._try_flow_image_turn(ctx2, {"prompt": "bear"}, gw2, lambda _: None, lambda _: None)
            self.assertIsNotNone(turn2)
            self.assertEqual(fb2, "")
            self.assertIn("t_indet", [r["task_id"] for r in store.list_pending()])

    def test_cmd_harvest_routes_flow_url_to_harvest_flow_media(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            img_path = out_dir / "bear_harvest.png"
            img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"1" * 2048)
            rt_dir = Path(td) / ".runtime"

            fake_task = {
                "task_id": "t_flow_hv",
                "resolved_account": "acc1",
                "execution_mode": "image_gen",
                "engine_used": "flow",
                "conversation_url": "https://flow.google.com/project/11111111-2222-3333-4444-555555555555",
                "cwd": td,
                "output_dir": str(out_dir),
                "filename": "bear_harvest",
                "aspect": "1:1",
                "prompt": "cute bear",
            }
            fake_cfg = {
                "bind_host": "127.0.0.1",
                "bind_port": 8767,
                "delegate": {
                    "accounts": [{"id": "acc1", "label": "Main", "cdp_port": 9223, "browser_mode": "managed_profile"}],
                },
            }

            class _HvGw(_FakeGateway):
                def get_task(self, tid: str):
                    return True, {"task": fake_task}

            gemini_hv_spy = mock.MagicMock()
            flow_hv_mock = mock.MagicMock(return_value={
                "ok": True,
                "status": "completed",
                "exit_code": 0,
                "images": [{"path": str(img_path), "width": 1024, "height": 1024, "bytes": 2056, "mime": "image/png"}],
                "reply": "harvested",
                "engine_used": "flow",
                "conversation_url": fake_task["conversation_url"],
            })
            args = argparse.Namespace(
                task_id="t_flow_hv",
                list_pending=False,
                output_dir="",
                filename="",
                wait_finish_sec=10.0,
                no_manifest=True,
                format="json",
            )
            with mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg), \
                 mock.patch.object(delegate_cli, "GatewayClient", return_value=_HvGw()), \
                 mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")), \
                 mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow-reuse"}) as open_tab_spy, \
                 mock.patch.object(cdp_flow, "harvest_flow_media", flow_hv_mock), \
                 mock.patch.object(delegate_cli.cdp_driver, "harvest_gemini_conversation", gemini_hv_spy), \
                 mock.patch("sys.stdout"):
                rc = delegate_cli.cmd_harvest(args)

            self.assertEqual(rc, 0)
            open_tab_spy.assert_called_once()
            flow_hv_mock.assert_called_once()
            gemini_hv_spy.assert_not_called()

    def test_click_flow_start_generation_never_uses_untrusted_dom_click(self) -> None:
        events: list[tuple[str, object]] = []

        class _OrderCdp(_FakeCdp):
            def send(self, method: str, params: dict | None = None, timeout: float = 5.0):
                events.append((method, params))
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                events.append(("eval_js", expr))
                return None

        fake = _OrderCdp()
        probe_calls: list[bool] = []

        def _fake_probe(_cdp, *, scroll_into_view: bool = False):
            events.append(("probe", scroll_into_view))
            probe_calls.append(scroll_into_view)
            return {
                "found": True,
                "disabled": False,
                "occluded": False,
                "topElInsideBtn": True,
                "topDesc": "MAT-ICON",
                "x": 1065.0,
                "y": 765.0,
                "boxX": 1049.0,
                "boxY": 749.0,
                "width": 32.0,
                "height": 32.0,
            }

        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
             mock.patch.object(cdp_flow, "_probe_flow_start_button", side_effect=_fake_probe):
            ok_c, err = cdp_flow._click_flow_start_generation(
                fake, direct_center_click=True, allow_foreground=True, sleep_fn=lambda _: None
            )

        self.assertTrue(ok_c, err)
        self.assertTrue(probe_calls and probe_calls[0])
        methods = [m for m, _ in events]
        self.assertIn("Page.bringToFront", methods)
        self.assertLess(methods.index("Page.bringToFront"), methods.index("probe"))
        for m, payload in events:
            if m == "eval_js":
                self.assertNotIn("b.click()", str(payload))
        pressed = [p for m, p in events if m == "Input.dispatchMouseEvent" and isinstance(p, dict) and p.get("type") == "mousePressed"]
        self.assertEqual(len(pressed), 1)
        self.assertEqual(pressed[0].get("buttons"), 1)
        released = [p for m, p in events if m == "Input.dispatchMouseEvent" and isinstance(p, dict) and p.get("type") == "mouseReleased"]
        self.assertEqual(len(released), 1)
        self.assertEqual(released[0].get("buttons"), 0)

        # Deprecated force_dom_click parameter must be removed from _click_flow_start_generation
        import inspect
        self.assertNotIn("force_dom_click", inspect.signature(cdp_flow._click_flow_start_generation).parameters)

    def test_run_flow_image_turn_rescue_uses_enter_then_direct_click_and_emits_baseline(self) -> None:
        fake = _FakeCdp()
        old_url = "https://flow.google.com/asb/old_bear_1"
        seen_baseline: list[list[str]] = []
        click_modes: list[bool] = []

        def _fake_click(_cdp, *, direct_center_click: bool = False, sleep_fn=None, **_kw):
            click_modes.append(bool(direct_center_click))
            return True, ""

        with mock.patch.object(cdp_flow, "_ensure_flow_workspace", return_value=(True, "", "https://flow.google.com/project/p1")), \
             mock.patch.object(cdp_flow, "read_flow_credit_balance", return_value=1050), \
             mock.patch.object(cdp_flow, "configure_flow_composer", return_value={
                 "ok": True, "resolved_model": "Nano Banana 3", "quoted_credits": 0, "count": 1,
             }), \
             mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", return_value=[old_url]), \
             mock.patch.object(cdp_flow, "_insert_flow_prompt", return_value=True), \
             mock.patch.object(cdp_flow, "_read_flow_editor_len", return_value=120), \
             mock.patch.object(cdp_flow, "_click_flow_start_generation", side_effect=_fake_click), \
             mock.patch.object(cdp_flow, "_submit_flow_prompt_via_enter", return_value=True) as enter_spy, \
             mock.patch.object(cdp_flow, "_check_flow_submit_accepted", return_value=(False, "no_submit_signal")):
            res = cdp_flow.run_flow_image_turn(
                ws_url="ws://flow",
                prompt="golden puppy",
                on_baseline_media=lambda urls: seen_baseline.append(list(urls)),
                cdp_factory=lambda _: fake,
                sleep_fn=lambda _: None,
            )

        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["error_code"], "flow_submit_not_accepted")
        self.assertEqual(res["submit_state"], cdp_flow.SubmitState.NOT_SENT)
        self.assertNotIn("自动回退", res["error"])
        self.assertEqual(res["baseline_media_urls"], [old_url])
        self.assertEqual(seen_baseline, [[old_url]])
        enter_spy.assert_called_once()
        self.assertEqual(click_modes, [False, True])

    def test_worker_flow_only_adds_explanation_and_persists_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / ".runtime"
            ctx = TestWorkerRoutingAndCliV057()._make_ctx(Path(td), task_id="t_fo", image_engine_policy="flow_only")
            gw = _FakeGateway()
            old_url = "https://flow.google.com/asb/old_bear_2"

            def _fake_flow(**kwargs):
                kwargs["on_conversation_url"]("https://flow.google.com/project/p_fo")
                kwargs["on_baseline_media"]([old_url])
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "flow_submit_not_accepted",
                    "submit_state": cdp_flow.SubmitState.NOT_SENT,
                    "charged": "no",
                    "next_action": "fallback_gemini",
                    "quoted_credits": 0,
                    "credit_balance": 1050,
                    "baseline_media_urls": [old_url],
                    "error": "未提交。",
                }

            with mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow"}), \
                 mock.patch.object(cdp_flow, "run_flow_image_turn", side_effect=_fake_flow):
                turn, fb = worker_executor._try_flow_image_turn(ctx, {"prompt": "puppy"}, gw, lambda _: None, lambda _: None)

            self.assertIsNotNone(turn)
            self.assertEqual(fb, "")
            self.assertIn("flow_only", turn["error"])
            self.assertTrue(any(u.get("baseline_media_urls") == [old_url] for u in gw.updates))
            self.assertTrue(any(u.get("submit_state") == "NotSent" and u.get("error_code") == "flow_submit_not_accepted" for u in gw.updates))

    def test_task_bus_omits_harvest_cmd_for_notsent_and_exposes_flow_fields(self) -> None:
        import task_bus as tb

        with tempfile.TemporaryDirectory() as td:
            bus = tb.TaskBus(Path(td))
            t = bus.create_task(prompt="puppy", cwd=td, requested_mode="image")
            bus.update_task(t["task_id"], conversation_url="https://flow.google.com/project/p1")
            done = bus.report_task_done(
                t["task_id"],
                status="failed",
                error="not accepted",
                error_code="flow_submit_not_accepted",
                engine_used="flow",
                submit_state="NotSent",
                charged="no",
                next_action="fallback_gemini",
                quoted_credits=0,
                credit_balance=1050,
                exit_code=1,
            )
            rep = bus.build_compact_report(done)
            self.assertNotIn("harvest_cmd", rep)
            self.assertEqual(rep.get("engine_used"), "flow")
            self.assertEqual(rep.get("submit_state"), "NotSent")
            self.assertEqual(rep.get("charged"), "no")
            self.assertEqual(rep.get("next_action"), "fallback_gemini")
            self.assertEqual(rep.get("quoted_credits"), 0)
            self.assertEqual(rep.get("credit_balance"), 1050)

    def test_cmd_harvest_refuses_notsent_task(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_task = {
                "task_id": "t_notsent_hv",
                "status": "failed",
                "submit_state": "NotSent",
                "error_code": "flow_submit_not_accepted",
                "engine_used": "flow",
                "conversation_url": "https://flow.google.com/project/p1",
                "cwd": td,
            }

            class _HvGw(_FakeGateway):
                def get_task(self, tid: str):
                    return True, {"task": fake_task}

            args = argparse.Namespace(
                task_id="t_notsent_hv",
                list_pending=False,
                clear_receipt="",
                cwd=td,
                url="",
                wait_finish_sec=10.0,
                no_manifest=True,
                format="json",
            )
            with mock.patch.object(delegate_cli, "load_config", return_value={"bind_host": "127.0.0.1", "bind_port": 8767, "delegate": {"accounts": [{"id": "acc1", "cdp_port": 9223}]}}), \
                 mock.patch.object(delegate_cli, "GatewayClient", return_value=_HvGw()), \
                 mock.patch.object(delegate_cli, "RUNTIME_DIR", Path(td) / ".runtime"), \
                 mock.patch.object(cdp_flow, "harvest_flow_media") as hv_spy, \
                 mock.patch("sys.stdout"):
                rc = delegate_cli.cmd_harvest(args)

            self.assertEqual(rc, 2)
            hv_spy.assert_not_called()

    def test_harvest_flow_media_excludes_baseline_urls(self) -> None:
        old_bear = "https://flow.google.com/asb/old_bear_xyz"

        class _HvCdp(_FakeCdp):
            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "generating:" in expr:
                    return {"url": "https://flow.google.com/project/p1", "text": "", "generating": False}
                return None

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
             mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", return_value=[old_bear]), \
             mock.patch.object(cdp_flow, "_download_flow_media_bytes") as dl_spy:
            res = cdp_flow.harvest_flow_media(
                ws_url="ws://flow",
                media_kind="image",
                output_dir=Path(td),
                filename_stem="puppy",
                wait_finish_sec=0.1,
                exclude_urls={old_bear},
                cdp_factory=lambda _: _HvCdp(),
                sleep_fn=lambda _: None,
            )

        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "no_new_media_found")
        dl_spy.assert_not_called()


class TestMultiAgentSkillUpgradeV057(unittest.TestCase):
    def test_is_version_older_prevents_stale_downgrade(self) -> None:
        import host_skills_installer as hsi

        self.assertFalse(hsi._is_version_older("0.5.7", "0.4.10"))
        self.assertFalse(hsi._is_version_older("0.5.7", "0.5.7"))
        self.assertTrue(hsi._is_version_older("0.4.10", "0.5.7"))
        self.assertTrue(hsi._is_version_older("", "0.5.7"))

    def test_upgrade_all_connected_hosts_multi_agent_and_beta_loop_sync(self) -> None:
        import host_skills_installer as hsi

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            proj = home / "my_proj"
            proj.mkdir(parents=True, exist_ok=True)
            cfg_path = home / "config.json"

            # Fake global targets for 3 connected hosts + 2 untouched hosts
            targets = {
                "antigravity": (home / ".gemini/config/skills/wincontrol", home / ".gemini/config/skills/wincontrol/SKILL.md"),
                "codex": (home / ".codex/skills/wincontrol", home / ".codex/skills/wincontrol/SKILL.md"),
                "claude": (home / ".claude/skills/wincontrol", home / ".claude/skills/wincontrol/SKILL.md"),
                "trae": (home / ".trae-cn/skills/wincontrol", home / ".trae-cn/skills/wincontrol/SKILL.md"),
                "workbuddy": (home / ".workbuddy/skills/wincontrol", home / ".workbuddy/skills/wincontrol/SKILL.md"),
            }

            old_skill = (
                "---\nname: wincontrol\nmetadata:\n  version: \"0.4.10\"\n  managed-by: \"wincontrol-mcp\"\n---\n"
                "# WinControl v0.4.10 delegate\n"
            )
            old_loop = (
                "---\nname: wincontrol-loop\nmetadata:\n  version: \"0.4.0\"\n  managed-by: \"wincontrol-mcp\"\n---\n"
                "# WinControl v0.4.0 loop\n"
            )
            for ag in ("antigravity", "codex", "trae"):
                t_md = targets[ag][1]
                t_md.parent.mkdir(parents=True, exist_ok=True)
                t_md.write_text(old_skill, encoding="utf-8")
            # Install outdated beta loop skill ONLY on codex
            codex_loop = home / ".codex/skills/wincontrol-loop/SKILL.md"
            codex_loop.parent.mkdir(parents=True, exist_ok=True)
            codex_loop.write_text(old_loop, encoding="utf-8")
            # Single-project cursor rule
            cursor_rule = proj / ".cursor/rules/wincontrol-delegate.mdc"
            cursor_rule.parent.mkdir(parents=True, exist_ok=True)
            cursor_rule.write_text("<!-- wincontrol-version: 0.4.10; managed-by: wincontrol-mcp -->\n# WinControl v0.4.10 delegate\n", encoding="utf-8")

            fake_cfg = {
                "allowed_roots": [str(proj)],
                "delegate": {
                    "connected_hosts": [
                        {"agent": "cursor", "scope": "project", "target_dir": str(proj), "rule_path": str(cursor_rule)},
                    ],
                },
            }
            with mock.patch.object(delegate_cli, "global_rule_target", side_effect=lambda a: targets.get(a)), \
                 mock.patch.object(delegate_cli, "CONFIG_PATH", cfg_path), \
                 mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg), \
                 mock.patch.object(delegate_cli, "_save_config_atomic"):
                res = hsi.upgrade_all_connected_hosts(fake_cfg)

            self.assertTrue(res["ok"])
            self.assertEqual(res["upgraded_count"], 4)  # antigravity + codex + trae + cursor
            self.assertEqual(res["failed_count"], 0)
            for ag in ("antigravity", "codex", "trae"):
                txt = targets[ag][1].read_text(encoding="utf-8")
                self.assertIn(f'version: "{hsi.SKILL_VERSION}"', txt)
            self.assertIn(f'version: "{hsi.BETA_LOOP_SKILL_VERSION}"', codex_loop.read_text(encoding="utf-8"))
            self.assertIn(f"wincontrol-version: {hsi.SKILL_VERSION}", cursor_rule.read_text(encoding="utf-8"))
            # Untouched hosts must NOT be installed
            self.assertFalse(targets["claude"][1].exists())
            self.assertFalse(targets["workbuddy"][1].exists())

    def test_summarize_local_agents_upgradeable_count(self) -> None:
        import ui_state

        hosts = [
            {"agent": "antigravity", "scope": "global", "valid": True, "installed_version": "0.4.10", "needs_upgrade": True, "cli_path_valid": True},
            {"agent": "codex", "scope": "global", "valid": True, "installed_version": "0.5.7", "needs_upgrade": False, "cli_path_valid": True},
            {"agent": "cursor", "scope": "project", "target_dir": "D:/proj", "valid": True, "needs_upgrade": True, "cli_path_valid": True},
            {"agent": "generic", "scope": "project", "target_dir": "D:/proj2", "valid": True, "needs_upgrade": False, "cli_path_valid": True},
        ]
        summary = ui_state.summarize_local_agents(hosts)
        self.assertEqual(summary["total_valid"], 4)
        self.assertEqual(summary["upgradeable_count"], 2)

    def test_cli_install_rule_all_connected_parsing(self) -> None:
        parser = delegate_cli.build_parser()
        a1 = parser.parse_args(["install-rule", "--all-connected", "--format", "json"])
        self.assertTrue(a1.all_connected)
        self.assertFalse(a1.force)
        a2 = parser.parse_args(["install-rule", "--agent", "all", "--force", "--format", "json"])
        self.assertEqual(a2.agent, "all")
        self.assertTrue(a2.force)


class TestV059RootCauseHardening(unittest.TestCase):
    def test_ensure_window_visible_restores_minimized_window(self) -> None:
        calls: list[tuple[str, dict | None]] = []

        class _MinWinCdp:
            def send(self, method: str, params: dict | None = None, timeout: float = 4.0):
                calls.append((method, params))
                if method == "Browser.getWindowForTarget":
                    return {"windowId": 42}
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                return {"vis": "hidden", "w": 0, "h": 0}

        import cdp_protocol
        cli = object.__new__(cdp_protocol.CdpClient)
        cli.send = _MinWinCdp().send  # type: ignore[method-assign]
        cli.eval_js = _MinWinCdp().eval_js  # type: ignore[method-assign]
        ok = cli.ensure_window_visible(sleep_fn=lambda _: None)
        self.assertTrue(ok)
        self.assertIn(("Browser.getWindowForTarget", {}), calls)
        self.assertIn(("Browser.setWindowBounds", {"windowId": 42, "bounds": {"windowState": "normal"}}), calls)

    def test_mouse_move_fast_fails_on_first_step_timeout(self) -> None:
        import cdp_protocol

        sent: list[dict] = []

        def _fake_send(method: str, params: dict | None = None, timeout: float = 10.0):
            sent.append({"method": method, "params": params, "timeout": timeout})
            raise TimeoutError("timed out")

        cli = object.__new__(cdp_protocol.CdpClient)
        cli._has_mouse_pos = True
        cli._mouse_x = 10.0
        cli._mouse_y = 10.0
        cli.send = _fake_send  # type: ignore[method-assign]
        with self.assertRaises(TimeoutError):
            cli.mouse_move(100.0, 100.0, steps=7, event_timeout=2.5, sleep_fn=lambda _: None)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["timeout"], 2.5)

    def test_human_move_and_click_skips_mouse_released_on_press_timeout(self) -> None:
        import cdp_protocol

        events: list[str] = []

        def _fake_send(method: str, params: dict | None = None, timeout: float = 10.0):
            ev_type = (params or {}).get("type", "")
            events.append(ev_type)
            if ev_type == "mousePressed":
                raise TimeoutError("press timed out")
            return {}

        cli = object.__new__(cdp_protocol.CdpClient)
        cli._has_mouse_pos = True
        cli._mouse_x = 10.0
        cli._mouse_y = 10.0
        cli.send = _fake_send  # type: ignore[method-assign]
        with self.assertRaises(TimeoutError):
            cli.human_move_and_click(50.0, 50.0, steps=2, event_timeout=2.5, sleep_fn=lambda _: None)
        self.assertIn("mousePressed", events)
        self.assertNotIn("mouseReleased", events)

    def test_submit_with_verification_breaks_to_dom_click_after_mouse_timeout(self) -> None:
        import cdp_driver

        calls = {"mouse": 0, "enter": 0, "dom_click": 0, "vis_recover": 0}

        class _TimeoutSubmitCdp:
            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                if "b.click()" in expr:
                    calls["dom_click"] += 1
                    return True
                if "editorTextLen" in expr:
                    return {"editorTextLen": 0 if calls["dom_click"] > 0 else 10, "isGenerating": False}
                return False

            def mouse_click(self, x: float, y: float):
                calls["mouse"] += 1
                raise TimeoutError("mouse timed out")

            def press_key(self, key: str, code: str = "", windows_vk: int = 0, modifiers: int = 0):
                calls["enter"] += 1
                return None

            def ensure_window_visible(self, sleep_fn=None):
                calls["vis_recover"] += 1
                return True

        with mock.patch.object(cdp_driver, "_find_send_button_point", return_value={"x": 100.0, "y": 200.0, "disabled": False}):
            ok_bg, _ = cdp_driver._submit_with_verification(
                _TimeoutSubmitCdp(),
                selectors=cdp_driver.DEFAULT_SELECTORS,
                probe_js="editorTextLen",
                baseline_responses=0,
                baseline_users=0,
                had_conv_id=False,
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok_bg)
        self.assertEqual(calls["vis_recover"], 0)
        calls.update({"mouse": 0, "enter": 0, "dom_click": 0, "vis_recover": 0})
        with mock.patch.object(cdp_driver, "_find_send_button_point", return_value={"x": 100.0, "y": 200.0, "disabled": False}):
            ok, _ = cdp_driver._submit_with_verification(
                _TimeoutSubmitCdp(),
                selectors=cdp_driver.DEFAULT_SELECTORS,
                probe_js="editorTextLen",
                baseline_responses=0,
                baseline_users=0,
                had_conv_id=False,
                allow_foreground=True,
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok)
        self.assertEqual(calls["mouse"], 1)
        self.assertEqual(calls["vis_recover"], 1)
        self.assertEqual(calls["enter"], 1)
        self.assertEqual(calls["dom_click"], 1)

    def test_submit_with_verification_skips_enter_when_both_timeout(self) -> None:
        import cdp_driver

        calls = {"mouse": 0, "enter": 0, "dom_click": 0}

        class _BothTimeoutCdp:
            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                if "b.click()" in expr:
                    calls["dom_click"] += 1
                    return True
                if "editorTextLen" in expr:
                    return {"editorTextLen": 0 if calls["dom_click"] > 0 else 10, "isGenerating": False}
                return False

            def mouse_click(self, x: float, y: float):
                calls["mouse"] += 1
                raise TimeoutError("mouse timed out")

            def press_key(self, key: str, code: str = "", windows_vk: int = 0, modifiers: int = 0):
                calls["enter"] += 1
                raise TimeoutError("enter timed out")

        with mock.patch.object(cdp_driver, "_find_send_button_point", return_value={"x": 100.0, "y": 200.0, "disabled": False}):
            ok, _ = cdp_driver._submit_with_verification(
                _BothTimeoutCdp(),
                selectors=cdp_driver.DEFAULT_SELECTORS,
                probe_js="editorTextLen",
                baseline_responses=0,
                baseline_users=0,
                had_conv_id=False,
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok)
        self.assertEqual(calls["mouse"], 1)
        self.assertEqual(calls["enter"], 1)
        self.assertEqual(calls["dom_click"], 1)

    def test_select_ui_mode_model_and_insert_handle_mouse_timeout(self) -> None:
        import cdp_driver

        class _MouseTimeoutCdp:
            def __init__(self) -> None:
                self.dom_clicks = 0
                self.inserted: list[str] = []

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                if "document.elementFromPoint" in expr:
                    self.dom_clicks += 1
                    return True
                if "hasModePicker" in expr or "pickerPoint" in expr:
                    return {"ok": True, "pickerPoint": {"x": 10.0, "y": 10.0}, "pickerText": "Auto"}
                return [{"text": "Task", "x": 10.0, "y": 10.0, "pressed": False, "disabled": False}]

            def mouse_click(self, x: float, y: float):
                raise TimeoutError("mouse timed out")

            def mouse_move(self, x: float, y: float):
                raise TimeoutError("hover timed out")

            def press_key(self, key: str, code: str = "", windows_vk: int = 0, modifiers: int = 0):
                return None

            def insert_text(self, text: str):
                self.inserted.append(text)

        fake = _MouseTimeoutCdp()
        mode, reason = cdp_driver._select_ui_mode_on_page(fake, cdp_driver.DEFAULT_SELECTORS, "task", sleep_fn=lambda _: None)
        self.assertEqual((mode, reason), ("chat", "task_switch_unconfirmed"))

        model, menu_open = cdp_driver._select_model_on_page(fake, cdp_driver.DEFAULT_SELECTORS, ["Neon"], sleep_fn=lambda _: None)
        self.assertEqual((model, menu_open), ("Auto", False))

        thinking = cdp_driver._select_thinking_level_on_page(fake, cdp_driver.DEFAULT_SELECTORS, "high", sleep_fn=lambda _: None)
        self.assertEqual(thinking, "")

        with (
            mock.patch.object(cdp_driver, "_focus_and_clear_editor", return_value={"x": 20.0, "y": 20.0}),
            mock.patch.object(cdp_driver, "_find_mention_option", return_value={"x": 30.0, "y": 30.0}),
            mock.patch.object(cdp_driver, "_find_send_button_point", return_value={"x": 40.0, "y": 40.0, "disabled": False}),
        ):
            ok_ins, chip_ok, err = cdp_driver._insert_mention_and_prompt(
                fake,
                selectors=cdp_driver.DEFAULT_SELECTORS,
                mention_app="WinControl",
                prompt="hello",
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok_ins)
        self.assertTrue(chip_ok)
        self.assertEqual(err, "")
        self.assertGreaterEqual(fake.dom_clicks, 1)
        self.assertIn("hello", fake.inserted)

    def test_wait_flow_start_button_ready_waits_for_disabled_to_enable(self) -> None:
        probes = [
            {"found": True, "disabled": True, "occluded": False, "x": 1, "y": 1, "boxX": 0, "boxY": 0, "width": 20, "height": 20},
            {"found": True, "disabled": True, "occluded": False, "x": 1, "y": 1, "boxX": 0, "boxY": 0, "width": 20, "height": 20},
            {"found": True, "disabled": False, "occluded": False, "x": 10, "y": 20, "boxX": 0, "boxY": 10, "width": 20, "height": 20},
        ]
        with mock.patch.object(cdp_flow, "_probe_flow_start_button", side_effect=probes):
            btn = cdp_flow._wait_flow_start_button_ready(_FakeCdp(), timeout_sec=3.0, sleep_fn=lambda _: None)
        self.assertTrue(btn["found"])
        self.assertFalse(btn["disabled"])
        self.assertEqual(btn["x"], 10)

    def test_network_request_monitor_confirms_post_and_recaptcha(self) -> None:
        class _NetCdp(_FakeCdp):
            def __init__(self, events: list[dict]) -> None:
                super().__init__()
                self._events = list(events)

            def drain_events(self, method: str) -> list[dict]:
                if method == "Network.requestWillBeSent":
                    out = list(self._events)
                    self._events.clear()
                    return out
                return []

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                return {"edLen": 100, "btnDisabled": False, "hasProgress": False}

        # Telemetry POST ignored; generation POST immediately confirms accepted
        c_post = _NetCdp([
            {"params": {"request": {"method": "POST", "url": "https://play.google.com/log?format=json"}}},
            {"params": {"request": {"method": "POST", "url": "https://flow.google.com/api/v1/generate"}}},
        ])
        ok, sig = cdp_flow._check_flow_submit_accepted(
            c_post, editor_len_before=100, baseline_media=set(), media_kind="image", wait_sec=2.0, sleep_fn=lambda _: None
        )
        self.assertTrue(ok)
        self.assertEqual(sig, "network_post_dispatched")

        # reCAPTCHA reload in flight also prevents premature double-submit
        c_cap = _NetCdp([
            {"params": {"request": {"method": "POST", "url": "https://www.google.com/recaptcha/enterprise/reload?k=abc"}}},
        ])
        with mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", return_value=[]):
            ok2, sig2 = cdp_flow._check_flow_submit_accepted(
                c_cap, editor_len_before=100, baseline_media=set(), media_kind="image", wait_sec=1.0, sleep_fn=lambda _: None
            )
        self.assertTrue(ok2)
        self.assertEqual(sig2, "recaptcha_in_flight")

    def test_paid_video_fast_fails_when_network_armed_and_zero_signals(self) -> None:
        click_mock = mock.MagicMock(return_value=(True, ""))

        class _IdleVideoCdp(_FakeCdp):
            def drain_events(self, method: str) -> list[dict]:
                return []

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "btnFound" in expr:
                    return {"edLen": 50, "btnFound": True, "btnDisabled": False, "hasProgress": False}
                return {"edLen": 50, "btnDisabled": False, "hasProgress": False}

        with mock.patch.object(cdp_flow, "_ensure_flow_workspace", return_value=(True, "", "https://flow.google.com/project/p1")), \
             mock.patch.object(cdp_flow, "read_flow_credit_balance", return_value=1050), \
             mock.patch.object(cdp_flow, "configure_flow_composer", return_value={
                 "ok": True, "resolved_model": "Veo 3.1 - Lite", "quoted_credits": 10, "count": 1,
             }), \
             mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", return_value=[]), \
             mock.patch.object(cdp_flow, "_insert_flow_prompt", return_value=True), \
             mock.patch.object(cdp_flow, "_read_flow_editor_len", return_value=50), \
             mock.patch.object(cdp_flow, "_click_flow_start_generation", click_mock):
            res = cdp_flow.run_flow_video_turn(
                ws_url="ws://flow",
                prompt="ocean waves",
                max_credits=30,
                confirm_credits=10,
                confirm_before_spend=True,
                cdp_factory=lambda _: _IdleVideoCdp(),
                sleep_fn=lambda _: None,
            )
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["error_code"], "flow_submit_not_accepted")
        self.assertEqual(res["submit_state"], cdp_flow.SubmitState.NOT_SENT)
        self.assertEqual(res["charged"], "no")
        self.assertEqual(click_mock.call_count, 1)  # NEVER clicked twice!

    def test_canonical_flow_media_key_normalizes_signatures_and_sizes(self) -> None:
        k1 = cdp_flow.canonical_flow_media_key("https://lh3.googleusercontent.com/asb/abc123=s512?token=old&expires=1")
        k2 = cdp_flow.canonical_flow_media_key("https://lh3.googleusercontent.com/asb/abc123=w2048-h2048-rj?token=new&expires=2")
        self.assertEqual(k1, k2)
        k_a = cdp_flow.canonical_flow_media_key("https://flow.google.com/media?id=asset_a&sig=111")
        k_b = cdp_flow.canonical_flow_media_key("https://flow.google.com/media?id=asset_b&sig=111")
        k_a2 = cdp_flow.canonical_flow_media_key("https://flow.google.com/media?sig=222&id=asset_a")
        self.assertEqual(k_a, k_a2)
        self.assertNotEqual(k_a, k_b)

    def test_task_bus_whitelist_harvestability(self) -> None:
        ok1, _ = task_bus.is_task_harvestable({"status": "failed", "submit_state": "Accepted"})
        self.assertTrue(ok1)
        ok2, _ = task_bus.is_task_harvestable({"status": "failed", "submit_state": "Indeterminate"})
        self.assertTrue(ok2)
        ok3, _ = task_bus.is_task_harvestable({"status": "failed", "submit_state": "UnknownFutureState"})
        self.assertFalse(ok3)
        ok4, _ = task_bus.is_task_harvestable({"status": "failed", "error_code": "flow_ui_unavailable"})
        self.assertFalse(ok4)
        ok5, _ = task_bus.is_task_harvestable({"status": "rate_limited", "error_code": "gemini_5h_rate_limited"})
        self.assertFalse(ok5)
        ok6, _ = task_bus.is_task_harvestable({"status": "failed"})  # legacy task without submit_state
        self.assertTrue(ok6)

    def test_cmd_harvest_baseline_missing_claimed_exclusion_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / ".runtime"
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            img_ok = out_dir / "done.png"
            img_ok.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 512)
            conv_url = "https://flow.google.com/project/shared_p1"
            fake_cfg = {"bind_host": "127.0.0.1", "bind_port": 8767, "delegate": {"accounts": [{"id": "acc_test_isolated", "cdp_port": 19999}]}}

            # 1) Already-completed task short-circuits idempotently without CDP
            done_task = {
                "task_id": "t_done",
                "status": "completed",
                "execution_mode": "image_gen",
                "engine_used": "flow",
                "conversation_url": conv_url,
                "images": [{"path": str(img_ok)}],
                "summary": "ok",
            }
            class _GwMap(_FakeGateway):
                def __init__(self, m):
                    super().__init__()
                    self._m = m
                def get_task(self, tid: str):
                    return True, {"task": self._m[tid]}

            out_buf = io.StringIO()
            args_done = argparse.Namespace(task_id="t_done", list_pending=False, force=False, format="json")
            with mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg), \
                 mock.patch.object(delegate_cli, "GatewayClient", return_value=_GwMap({"t_done": done_task})), \
                 mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(cdp_flow, "open_or_reuse_flow_tab") as tab_spy, \
                 mock.patch("sys.stdout", out_buf):
                rc = delegate_cli.cmd_harvest(args_done)
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out_buf.getvalue())["already_completed"])
            tab_spy.assert_not_called()

            # 2) Missing baseline blocks blind harvest unless --force is passed
            miss_task = {
                "task_id": "t_miss",
                "status": "failed",
                "execution_mode": "image_gen",
                "engine_used": "flow",
                "submit_state": "Indeterminate",
                "baseline_captured": False,
                "conversation_url": conv_url,
                "cwd": td,
            }
            out_buf2 = io.StringIO()
            args_miss = argparse.Namespace(task_id="t_miss", list_pending=False, force=False, format="json")
            with mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg), \
                 mock.patch.object(delegate_cli, "GatewayClient", return_value=_GwMap({"t_miss": miss_task})), \
                 mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(delegate_cli, "_ensure_account_chrome") as chrome_spy, \
                 mock.patch("sys.stdout", out_buf2):
                rc2 = delegate_cli.cmd_harvest(args_miss)
            self.assertEqual(rc2, 2)
            self.assertEqual(json.loads(out_buf2.getvalue())["error_code"], "harvest_baseline_missing")
            chrome_spy.assert_not_called()

            # 3) Assets claimed by another task in the same Flow project are excluded from harvest_flow_media
            rs = media_store.MediaReceiptStore(rt_dir)
            rs.mark_harvested(
                "t_other",
                images=[{"path": str(img_ok)}],
                claimed_asset_keys=["https://lh3.googleusercontent.com/asb/claimed_by_b"],
                conversation_url=conv_url,
                media_kind="image",
            )
            hv_task = {
                "task_id": "t_a",
                "status": "failed",
                "resolved_account": "acc1",
                "execution_mode": "image_gen",
                "engine_used": "flow",
                "submit_state": "Indeterminate",
                "baseline_captured": True,
                "baseline_media_urls": ["https://lh3.googleusercontent.com/asb/old_0"],
                "conversation_url": conv_url,
                "cwd": td,
                "output_dir": str(out_dir),
            }
            hv_spy = mock.MagicMock(return_value={"ok": False, "exit_code": 1, "error_code": "no_new_media_found"})
            args_hv = argparse.Namespace(task_id="t_a", list_pending=False, force=False, no_manifest=True, wait_finish_sec=5, format="json")
            with mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg), \
                 mock.patch.object(delegate_cli, "GatewayClient", return_value=_GwMap({"t_a": hv_task})), \
                 mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")), \
                 mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow"}), \
                 mock.patch.object(cdp_flow, "harvest_flow_media", hv_spy), \
                 mock.patch("sys.stdout", io.StringIO()):
                delegate_cli.cmd_harvest(args_hv)
            passed_excl = hv_spy.call_args.kwargs["exclude_urls"]
            self.assertIn("https://lh3.googleusercontent.com/asb/old_0", passed_excl)
            self.assertIn("https://lh3.googleusercontent.com/asb/claimed_by_b", passed_excl)

    def test_video_receipt_parity_dry_run_roundtrip_and_video_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / ".runtime"
            # 1) Flow video branch records pending receipt visible in list_pending
            ctx = TestWorkerRoutingAndCliV057()._make_ctx(
                Path(td), task_id="t_vid_rec", exec_mode="video_gen", video_engine_policy="flow_only"
            )
            gw = _FakeGateway()

            def _fake_flow_vid(**kwargs):
                kwargs["on_conversation_url"]("https://flow.google.com/project/vp1")
                kwargs["on_baseline_media"](["https://flow.google.com/vid/old1"])
                kwargs["on_submit_state"]("Indeterminate")
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "error_code": "hard_timeout",
                    "engine_used": "flow",
                    "submit_state": "Indeterminate",
                    "charged": "maybe",
                    "quoted_credits": 10,
                    "credit_balance": 1050,
                    "next_action": "reconcile",
                    "error": "timeout",
                }

            with mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow"}), \
                 mock.patch.object(cdp_flow, "run_flow_video_turn", side_effect=_fake_flow_vid):
                rc = worker_executor._execute_video_gen_branch(
                    ctx, {"prompt": "sea", "output_dir": str(Path(td) / "vout")},
                    argparse.Namespace(max_wait_sec=30), {}, gw, [], lambda _: None
                )
            self.assertEqual(rc, 1)
            pending = media_store.MediaReceiptStore(rt_dir).list_pending()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["task_id"], "t_vid_rec")
            self.assertEqual(pending[0]["media_kind"], "video")
            self.assertTrue(pending[0]["baseline_captured"])

            # 2) dry_run survives TaskBus.report_task_done -> build_compact_report -> _normalize_cli_report
            #    and videos[] metadata is redacted
            tb = task_bus.TaskBus(rt_dir, redaction.SecretRedactor())
            t = tb.create_task(prompt="quote", cwd=td, host_agent="cli")
            tid = t["task_id"]
            tb.report_task_done(
                tid,
                status="completed",
                summary="dry run",
                engine_used="flow",
                dry_run=True,
                quoted_credits=10,
                videos=[{"path": "out/v.mp4", "note": "Bearer sk-1234567890abcdefghijklmnop"}],
            )
            t_after = tb.get_task(tid)
            self.assertIsNotNone(t_after)
            self.assertTrue(t_after["dry_run"])
            self.assertNotIn("sk-1234567890abcdefghijklmnop", json.dumps(t_after["videos"]))
            rep = tb.build_compact_report(t_after)
            self.assertTrue(rep.get("dry_run"))
            norm_rep = delegate_cli._normalize_cli_report({}, t_after)
            self.assertTrue(norm_rep.get("dry_run"))

    def test_detect_flow_page_blocker_catches_localized_service_login_link(self) -> None:
        class _AboutCdp(_FakeCdp):
            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 6.0):
                return {
                    "url": "https://flow.google.com/about",
                    "text": "Google Flow 您的专属 AI 创意工作室 使用 Google Flow 创建",
                    "hasServiceLoginLink": True,
                }

        code, msg = cdp_flow._detect_flow_page_blocker(_AboutCdp())
        self.assertEqual(code, "flow_auth_required")
        self.assertIn("登录", msg)

    def test_dedicated_flow_workspace_store_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / ".runtime"
            self.assertEqual(cdp_flow.load_dedicated_flow_project_url(rt, "acc_a"), "")
            url_a = "https://flow.google.com/project/11111111-aaaa-bbbb-cccc-222222222222"
            cdp_flow.save_dedicated_flow_project_url(rt, "acc_a", url_a)
            self.assertEqual(cdp_flow.load_dedicated_flow_project_url(rt, "acc_a"), url_a)
            self.assertEqual(cdp_flow.load_dedicated_flow_project_url(rt, "acc_b"), "")
            cdp_flow.clear_dedicated_flow_project_url(rt, "acc_a")
            self.assertEqual(cdp_flow.load_dedicated_flow_project_url(rt, "acc_a"), "")

    def test_ensure_flow_workspace_never_reuses_personal_project_and_creates_dedicated(self) -> None:
        state = {"url": "https://flow.google.com/project/user-personal-proj", "navs": [], "clicked_new": False}

        class _FlowWsCdp(_FakeCdp):
            def send(self, method: str, params: dict | None = None, timeout: float = 5.0):
                if method == "Page.navigate":
                    target = str((params or {}).get("url") or "")
                    state["navs"].append(target)
                    state["url"] = target
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "location.href || ''" in expr:
                    return state["url"]
                if "hasServiceLoginLink" in expr:
                    return {"url": state["url"], "text": "", "hasServiceLoginLink": False}
                if "document.title" in expr:
                    return "Jan 01 - 00:00 | Flow"
                if "ProseMirror" in expr and "Settings trigger" in expr:
                    return True
                if "wantTitle" in expr:
                    state["clicked_new"] = True
                    state["url"] = "https://flow.google.com/project/new-wincontrol-uuid"
                    return {"action": "clicked_new"}
                return {}

        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
             mock.patch.object(cdp_flow, "_try_rename_flow_project", return_value=True) as ren_spy:
            ok, err, url = cdp_flow._ensure_flow_workspace(
                _FlowWsCdp(),
                dedicated_project_url="",
                create_dedicated=True,
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok, err)
        self.assertEqual(url, "https://flow.google.com/project/new-wincontrol-uuid")
        self.assertTrue(state["clicked_new"])
        self.assertIn("https://flow.google.com/", state["navs"])
        ren_spy.assert_called_once()

    def test_ensure_flow_workspace_navigates_to_saved_dedicated_project(self) -> None:
        saved_url = "https://flow.google.com/project/wc-saved-uuid"
        state = {"url": "https://flow.google.com/project/user-personal-proj", "navs": []}

        class _SavedWsCdp(_FakeCdp):
            def send(self, method: str, params: dict | None = None, timeout: float = 5.0):
                if method == "Page.navigate":
                    target = str((params or {}).get("url") or "")
                    state["navs"].append(target)
                    state["url"] = target
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "location.href || ''" in expr:
                    return state["url"]
                if "hasServiceLoginLink" in expr:
                    return {"url": state["url"], "text": "", "hasServiceLoginLink": False}
                if "ProseMirror" in expr and "Settings trigger" in expr:
                    return True
                return {}

        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False):
            ok, err, url = cdp_flow._ensure_flow_workspace(
                _SavedWsCdp(),
                dedicated_project_url=saved_url,
                create_dedicated=True,
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok, err)
        self.assertEqual(url, saved_url)
        self.assertEqual(state["navs"], [saved_url])

    def test_ensure_flow_workspace_reuses_existing_titled_card_on_home(self) -> None:
        wc_url = "https://flow.google.com/project/wc-existing-uuid"
        state = {"url": "https://flow.google.com/", "navs": []}

        class _HomeCardCdp(_FakeCdp):
            def send(self, method: str, params: dict | None = None, timeout: float = 5.0):
                if method == "Page.navigate":
                    target = str((params or {}).get("url") or "")
                    state["navs"].append(target)
                    state["url"] = target
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "location.href || ''" in expr:
                    return state["url"]
                if "hasServiceLoginLink" in expr:
                    return {"url": state["url"], "text": "", "hasServiceLoginLink": False}
                if "wantTitle" in expr:
                    return {"action": "nav_dedicated", "url": wc_url}
                if "ProseMirror" in expr and "Settings trigger" in expr:
                    return True
                return {}

        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False):
            ok, err, url = cdp_flow._ensure_flow_workspace(
                _HomeCardCdp(),
                dedicated_project_url="",
                create_dedicated=True,
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok, err)
        self.assertEqual(url, wc_url)
        self.assertEqual(state["navs"], [wc_url])

    def test_try_flow_image_turn_persists_and_reuses_dedicated_project_url(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / ".runtime"
            dedicated = "https://flow.google.com/project/wc-persisted-01"
            seen_ded: list[str] = []
            ctx = TestWorkerRoutingAndCliV057()._make_ctx(Path(td), task_id="t_ded_1", image_engine_policy="flow_only")
            gw = _FakeGateway()

            def _fake_turn(**kwargs):
                seen_ded.append(str(kwargs.get("dedicated_project_url") or ""))
                kwargs["on_conversation_url"](dedicated)
                return {
                    "status": "completed",
                    "exit_code": 0,
                    "engine_used": "flow",
                    "submit_state": "Accepted",
                    "images": [],
                    "conversation_url": dedicated,
                }

            with mock.patch.object(delegate_cli, "RUNTIME_DIR", rt_dir), \
                 mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"webSocketDebuggerUrl": "ws://flow"}) as tab_spy, \
                 mock.patch.object(cdp_flow, "run_flow_image_turn", side_effect=_fake_turn):
                worker_executor._try_flow_image_turn(ctx, {"prompt": "cat"}, gw, lambda _: None, lambda _: None)
                self.assertEqual(cdp_flow.load_dedicated_flow_project_url(rt_dir, ctx.acc_id), dedicated)
                worker_executor._try_flow_image_turn(ctx, {"prompt": "dog"}, gw, lambda _: None, lambda _: None)

            self.assertEqual(seen_ded, ["", dedicated])
            self.assertEqual(tab_spy.call_args_list[1].kwargs.get("project_url"), dedicated)


if __name__ == "__main__":
    unittest.main()
