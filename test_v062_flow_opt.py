"""Unit tests for v0.6.2 Google Flow core optimizations (`cdp_flow.py`, `cdp_protocol.py`).

Covers:
1. Transient loading overlay waiting (`FLOW-LOADING-PAGE`, `fade-out`, `spinner`, `backdrop`).
2. `trusted_click` 6.0s default timeout & `NotSent` 1.5s backoff single retry (0-credit image only).
3. Card download scrollIntoView + hover retry before `flow_page_fetch`, plus `degraded_thumbnail` detection.
4. Background-silent `_ensure_flow_window_visible`, 0-credit balance skip, ingredient chip polling,
   `exclude_claimed_keys`, multi-image `count > 1` waiting, and `harvest_flow_media(max_items=...)`.
"""

from __future__ import annotations

import inspect
import io
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

import cdp_flow
import cdp_protocol


def _make_png(width: int, height: int) -> bytes:
    """Create a valid minimal RGB PNG with exact `width x height` dimensions (pure stdlib)."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # Single zeroed scanline repeated; zlib compresses heavily even for 1024x1024
    raw_row = b"\x00" + (b"\x00\x00\x00" * width)
    idat = zlib.compress(raw_row * height, level=1)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


class TestFlowCoreOptimizationsV062(unittest.TestCase):
    def test_transient_loading_overlay_waits_and_clicks_when_cleared(self) -> None:
        sleeps: list[float] = []
        clicked: list[tuple[float, float]] = []
        probe_count = {"n": 0}

        class _Cdp:
            def send(self, method: str, params=None, timeout: float = 4.0):
                if method == "Browser.getWindowForTarget":
                    return {"windowId": 1, "bounds": {"windowState": "normal"}}
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                return {"vis": "visible", "w": 1280, "h": 800}

            def trusted_click(self, x: float, y: float, **kwargs):
                clicked.append((x, y))

        def _fake_probe(_cdp, *, scroll_into_view: bool = False):
            probe_count["n"] += 1
            occluded = probe_count["n"] <= 4
            return {
                "found": True,
                "disabled": False,
                "occluded": occluded,
                "topElInsideBtn": not occluded,
                "topDesc": "FLOW-LOADING-PAGE.loading-page-fade-out" if occluded else "MAT-ICON",
                "x": 900.0,
                "y": 700.0,
                "boxX": 880.0,
                "boxY": 680.0,
                "width": 40.0,
                "height": 40.0,
            }

        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
             mock.patch.object(cdp_flow, "_probe_flow_start_button", side_effect=_fake_probe):
            ok, err = cdp_flow._click_flow_start_generation(
                _Cdp(),
                sleep_fn=lambda s: sleeps.append(float(s)),
            )

        self.assertTrue(ok, err)
        self.assertEqual(len(clicked), 1)
        self.assertGreaterEqual(sleeps.count(0.4), 2)

    def test_stuck_fadeout_overlay_clears_and_clicks(self) -> None:
        sleeps: list[float] = []
        clicked: list[tuple[float, float]] = []
        state = {"cleared": False}

        class _Cdp:
            def send(self, method: str, params=None, timeout: float = 4.0):
                return {"windowId": 1, "bounds": {"windowState": "minimized"}}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                if "animationend" in expr:
                    return True
                if "pointerEvents = \"none\"" in expr:
                    state["cleared"] = True
                    return True
                return {"vis": "hidden", "w": 1037, "h": 799}

            def trusted_click(self, x: float, y: float, **kwargs):
                clicked.append((x, y))

        def _fake_probe(_cdp, *, scroll_into_view: bool = False):
            occluded = not state["cleared"]
            return {
                "found": True,
                "disabled": False,
                "occluded": occluded,
                "topElInsideBtn": not occluded,
                "topDesc": "FLOW-LOADING-PAGE.loading-page-fade-out" if occluded else "MAT-ICON",
                "x": 882.0,
                "y": 665.0,
                "boxX": 866.0,
                "boxY": 649.0,
                "width": 32.0,
                "height": 32.0,
            }

        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
             mock.patch.object(cdp_flow, "_probe_flow_start_button", side_effect=_fake_probe):
            ok, err = cdp_flow._click_flow_start_generation(
                _Cdp(),
                sleep_fn=lambda s: sleeps.append(float(s)),
            )

        self.assertTrue(ok, err)
        self.assertTrue(state["cleared"])
        self.assertEqual(len(clicked), 1)
        # Should unblock around poll_idx == 5 (~2.4s) rather than stalling the full 10s
        self.assertLessEqual(sleeps.count(0.4), 7)

    def test_non_transient_overlay_fails_without_polling_loop(self) -> None:
        sleeps: list[float] = []

        class _Cdp:
            def send(self, method: str, params=None, timeout: float = 4.0):
                return {"windowId": 1, "bounds": {"windowState": "normal"}}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                return {"vis": "visible", "w": 1280, "h": 800}

        blocked_btn = {
            "found": True,
            "disabled": False,
            "occluded": True,
            "topElInsideBtn": False,
            "topDesc": "DIV.blocking-consent-dialog",
            "x": 900.0,
            "y": 700.0,
            "boxX": 880.0,
            "boxY": 680.0,
            "width": 40.0,
            "height": 40.0,
        }
        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
             mock.patch.object(cdp_flow, "_probe_flow_start_button", return_value=blocked_btn):
            ok, err = cdp_flow._click_flow_start_generation(
                _Cdp(),
                sleep_fn=lambda s: sleeps.append(float(s)),
            )

        self.assertFalse(ok)
        self.assertIn("start_button_occluded", err)
        self.assertEqual(sleeps.count(0.4), 0)

    def test_trusted_click_default_timeout_and_mouse_move_preserved(self) -> None:
        sig_tc = inspect.signature(cdp_protocol.CdpClient.trusted_click)
        sig_mm = inspect.signature(cdp_protocol.CdpClient.mouse_move)
        self.assertEqual(sig_tc.parameters["event_timeout"].default, 6.0)
        self.assertEqual(sig_mm.parameters["event_timeout"].default, 2.5)

    def test_click_flow_start_generation_timeout_retry_policy(self) -> None:
        ready_btn = {
            "found": True,
            "disabled": False,
            "occluded": False,
            "topElInsideBtn": True,
            "topDesc": "BUTTON",
            "x": 500.0,
            "y": 600.0,
            "boxX": 480.0,
            "boxY": 580.0,
            "width": 40.0,
            "height": 40.0,
        }

        class _FlakyCdp:
            def __init__(self) -> None:
                self.attempts = 0

            def send(self, method: str, params=None, timeout: float = 4.0):
                return {"windowId": 1, "bounds": {"windowState": "normal"}}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                return {"vis": "visible", "w": 1280, "h": 800}

            def trusted_click(self, x: float, y: float, **kwargs):
                self.attempts += 1
                if self.attempts == 1:
                    raise TimeoutError("timed out")

        # 1. Allowed (0-credit image): backs off 1.5s and succeeds on retry #2
        sleeps: list[float] = []
        cdp_ok = _FlakyCdp()
        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
             mock.patch.object(cdp_flow, "_probe_flow_start_button", return_value=ready_btn):
            ok, err = cdp_flow._click_flow_start_generation(
                cdp_ok,
                allow_timeout_retry=True,
                sleep_fn=lambda s: sleeps.append(float(s)),
            )
        self.assertTrue(ok, err)
        self.assertEqual(cdp_ok.attempts, 2)
        self.assertIn(1.5, sleeps)

        # 2. Disallowed (paid video / default): fails immediately on attempt #1, never retries
        cdp_no = _FlakyCdp()
        with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
             mock.patch.object(cdp_flow, "_probe_flow_start_button", return_value=ready_btn):
            ok2, err2 = cdp_flow._click_flow_start_generation(
                cdp_no,
                allow_timeout_retry=False,
                sleep_fn=lambda _: None,
            )
        self.assertFalse(ok2)
        self.assertIn("timed out", err2)
        self.assertEqual(cdp_no.attempts, 1)

    def test_download_flow_media_bytes_scroll_hover_retry_before_page_fetch(self) -> None:
        dl_dir_holder: list[Path] = []
        hovered = {"js": False, "mouse_move": False}
        click_calls = {"n": 0}
        fake_payload = b"\xff\xd8\xff" + (b"A" * 2048)

        class _HoverDlCdp:
            def send(self, method: str, params=None, timeout: float = 5.0):
                if method == "Browser.setDownloadBehavior" and isinstance(params, dict) and params.get("downloadPath"):
                    dl_dir_holder.append(Path(params["downloadPath"]))
                return {}

            def mouse_move(self, x: float, y: float, **kwargs):
                hovered["mouse_move"] = True

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "scrollIntoView" in expr and "mouseenter" in expr:
                    hovered["js"] = True
                    return {"x": 320.0, "y": 240.0}
                if "dlBtns[0].click()" in expr:
                    click_calls["n"] += 1
                    if click_calls["n"] == 1:
                        return False  # First attempt fails (button hidden until hover)
                    # Second attempt (after hover) triggers file download
                    (dl_dir_holder[0] / "flow_2k.jpg").write_bytes(fake_payload)
                    return True
                if "cdk-overlay-pane" in expr:
                    return False
                if "await fetch(" in expr:
                    raise AssertionError("Should not fall back to flow_page_fetch when hover retry succeeds")
                return None

        raw, src = cdp_flow._download_flow_media_bytes(
            _HoverDlCdp(),
            media_url="https://flow.google.com/asb/img_2k",
            media_kind="image",
            sleep_fn=lambda _: None,
        )
        self.assertEqual(raw, fake_payload)
        self.assertEqual(src, "flow_card_download_button")
        self.assertTrue(hovered["js"])
        self.assertTrue(hovered["mouse_move"])
        self.assertEqual(click_calls["n"], 2)

    def test_annotate_flow_image_meta_degraded_thumbnail_flag_and_warn(self) -> None:
        buf = io.StringIO()
        with mock.patch("sys.stderr", buf):
            m_deg = cdp_flow._annotate_flow_image_meta(
                {"path": "a.webp", "width": 512, "height": 512},
                "flow_page_fetch",
            )
            m_full = cdp_flow._annotate_flow_image_meta(
                {"path": "b.jpg", "width": 2048, "height": 2048},
                "flow_card_download_button",
            )
            m_fetch_hd = cdp_flow._annotate_flow_image_meta(
                {"path": "c.png", "width": 1024, "height": 1024},
                "flow_page_fetch",
            )
        self.assertEqual(m_deg["download_source"], "flow_page_fetch")
        self.assertTrue(m_deg["degraded_thumbnail"])
        self.assertIn("degraded thumbnail", buf.getvalue())
        self.assertEqual(m_full["download_source"], "flow_card_download_button")
        self.assertFalse(m_full["degraded_thumbnail"])
        self.assertEqual(m_fetch_hd["download_source"], "flow_page_fetch")
        self.assertFalse(m_fetch_hd["degraded_thumbnail"])

    def test_ensure_flow_window_visible_background_silent_vs_minimized_vs_foreground(self) -> None:
        class _WinCdp:
            def __init__(self, win_state: str) -> None:
                self.win_state = win_state
                self.calls: list[tuple[str, dict | None]] = []

            def send(self, method: str, params=None, timeout: float = 4.0):
                self.calls.append((method, params))
                if method == "Browser.getWindowForTarget":
                    return {"windowId": 7, "bounds": {"windowState": self.win_state}}
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 4.0):
                return {"vis": "hidden", "w": 1280, "h": 800}

        # 1. Normal background window + allow_foreground=False -> no bringToFront, no setWindowBounds
        c_norm = _WinCdp("normal")
        cdp_flow._ensure_flow_window_visible(c_norm, allow_foreground=False, sleep_fn=lambda _: None)
        methods_norm = [m for m, _ in c_norm.calls]
        self.assertNotIn("Page.bringToFront", methods_norm)
        self.assertNotIn("Browser.setWindowBounds", methods_norm)

        # 2. Minimized window + allow_foreground=False -> NEVER restores normal bounds or brings to front
        c_min = _WinCdp("minimized")
        cdp_flow._ensure_flow_window_visible(c_min, allow_foreground=False, sleep_fn=lambda _: None)
        methods_min = [m for m, _ in c_min.calls]
        self.assertNotIn("Browser.setWindowBounds", methods_min)
        self.assertNotIn("Page.bringToFront", methods_min)

        # 3. allow_foreground=True -> calls Page.bringToFront
        c_fg = _WinCdp("normal")
        cdp_flow._ensure_flow_window_visible(c_fg, allow_foreground=True, sleep_fn=lambda _: None)
        self.assertIn("Page.bringToFront", [m for m, _ in c_fg.calls])

    def test_upload_flow_ingredients_polls_for_chip_immediately(self) -> None:
        sleeps: list[float] = []
        chip_checks = {"n": 0}

        class _UploadCdp:
            def send(self, method: str, params=None, timeout: float = 5.0):
                return {}

            def pop_event(self, name: str):
                return {"params": {"backendNodeId": 99}} if name == "Page.fileChooserOpened" else None

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "Add ingredients" in expr:
                    return True
                if "ingredient" in expr:
                    chip_checks["n"] += 1
                    return chip_checks["n"] >= 2
                return False

        with tempfile.TemporaryDirectory() as td:
            ref = Path(td) / "ref.png"
            ref.write_bytes(_make_png(64, 64))
            ok = cdp_flow.upload_flow_ingredients(_UploadCdp(), [ref], sleep_fn=lambda s: sleeps.append(float(s)))

        self.assertTrue(ok)
        self.assertEqual(chip_checks["n"], 2)
        self.assertNotIn(1.5, sleeps)
        self.assertIn(0.3, sleeps)

    def test_run_flow_image_turn_skips_balance_excludes_claimed_and_waits_for_count(self) -> None:
        png_hd = _make_png(1024, 1024)
        png_thumb = _make_png(512, 512)
        old_url = "https://flow.google.com/asb/old_0"
        claimed_other = "https://flow.google.com/asb/other_task_1"
        new_1 = "https://flow.google.com/asb/new_1"
        new_2 = "https://flow.google.com/asb/new_2"
        snap_seq = [
            [old_url],                                    # baseline
            [old_url, claimed_other, new_1],              # poll 1: only 1 of 2 ready, still generating
            [old_url, claimed_other, new_1, new_2],       # poll 2: both ready!
        ]
        snap_idx = {"i": 0}

        def _fake_snap(_cdp, _kind):
            i = min(snap_idx["i"], len(snap_seq) - 1)
            snap_idx["i"] += 1
            return list(snap_seq[i])

        def _fake_dl(_cdp, *, media_url: str, media_kind: str, **_kw):
            if media_url == new_1:
                return png_hd, "flow_card_download_button"
            return png_thumb, "flow_page_fetch"

        class _StubCdp:
            def send(self, method: str, params=None, timeout: float = 5.0):
                return {}

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            with mock.patch.object(cdp_flow, "_ensure_flow_workspace", return_value=(True, "", "https://flow.google.com/project/p1")), \
                 mock.patch.object(cdp_flow, "read_flow_credit_balance", side_effect=AssertionError("must skip balance on 0-credit")), \
                 mock.patch.object(cdp_flow, "configure_flow_composer", return_value={
                     "ok": True, "resolved_model": "Nano Banana 3", "quoted_credits": 0, "count": 2,
                 }), \
                 mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", side_effect=_fake_snap), \
                 mock.patch.object(cdp_flow, "_insert_flow_prompt", return_value=True), \
                 mock.patch.object(cdp_flow, "_read_flow_editor_len", return_value=50), \
                 mock.patch.object(cdp_flow, "_arm_flow_network_monitor", return_value=True), \
                 mock.patch.object(cdp_flow, "_click_flow_start_generation", return_value=(True, "")), \
                 mock.patch.object(cdp_flow, "_check_flow_submit_accepted", return_value=(True, "network_post_dispatched")), \
                 mock.patch.object(cdp_flow, "_detect_flow_page_blocker", return_value=("", "")), \
                 mock.patch.object(cdp_flow, "_is_flow_generating", return_value=True), \
                 mock.patch.object(cdp_flow, "_download_flow_media_bytes", side_effect=_fake_dl):
                res = cdp_flow.run_flow_image_turn(
                    ws_url="ws://flow",
                    prompt="two shots",
                    count=2,
                    resolution="2k",
                    model="Nano Banana 3",
                    allow_foreground=False,
                    exclude_claimed_keys={claimed_other},
                    output_dir=out_dir,
                    filename_stem="batch_shot",
                    cwd=Path(td),
                    cdp_factory=lambda _: _StubCdp(),
                    sleep_fn=lambda _: None,
                )

        self.assertEqual(res["status"], "completed")
        self.assertEqual(len(res["images"]), 2)
        self.assertEqual(res["images"][0]["download_source"], "flow_card_download_button")
        self.assertFalse(res["images"][0]["degraded_thumbnail"])
        self.assertEqual(res["images"][1]["download_source"], "flow_page_fetch")
        self.assertTrue(res["images"][1]["degraded_thumbnail"])
        self.assertEqual(len(res["claimed_media_urls"]), 2)
        self.assertNotIn(cdp_flow.canonical_flow_media_key(claimed_other), res["claimed_media_urls"])

    def test_harvest_flow_media_batch_max_items(self) -> None:
        png_hd = _make_png(1024, 1024)
        urls = [
            "https://flow.google.com/asb/batch_a",
            "https://flow.google.com/asb/batch_b",
            "https://flow.google.com/asb/batch_c",
        ]

        class _HarvestCdp:
            def send(self, method: str, params=None, timeout: float = 5.0):
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                return {"url": "https://flow.google.com/project/p1", "text": "", "generating": False}

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "harvest"
            with mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False), \
                 mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", return_value=urls), \
                 mock.patch.object(cdp_flow, "_download_flow_media_bytes", return_value=(png_hd, "flow_card_download_button")):
                res = cdp_flow.harvest_flow_media(
                    ws_url="ws://flow",
                    media_kind="image",
                    output_dir=out_dir,
                    filename_stem="hv_batch",
                    cwd=Path(td),
                    max_items=2,
                    cdp_factory=lambda _: _HarvestCdp(),
                    sleep_fn=lambda _: None,
                )

        self.assertTrue(res["ok"])
        self.assertEqual(len(res["images"]), 2)
        self.assertEqual(res["images"][0]["download_source"], "flow_card_download_button")
        self.assertFalse(res["images"][0]["degraded_thumbnail"])
        self.assertEqual(len(res["claimed_media_urls"]), 2)

    def test_ensure_flow_workspace_waits_for_blank_and_handles_navigate_timeout(self) -> None:
        ded_url = "https://flow.google.com/project/515f24c6-912c-4c16-84e0-54fcb30bc2b6"

        # Case 1: about:blank commits on its own within blank_polls -> zero Page.navigate calls
        navs_1: list[str] = []
        polls_1 = {"n": 0}

        class _CommittingCdp:
            def send(self, method: str, params=None, timeout: float = 5.0):
                if method == "Page.navigate":
                    navs_1.append(str((params or {}).get("url") or ""))
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "location.href" in expr:
                    polls_1["n"] += 1
                    return "about:blank" if polls_1["n"] <= 3 else ded_url
                if "ProseMirror" in expr:
                    return True
                return {}

        with mock.patch.object(cdp_flow, "_detect_flow_page_blocker", return_value=("", "")), \
             mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False):
            ok1, err1, url1 = cdp_flow._ensure_flow_workspace(
                _CommittingCdp(),
                dedicated_project_url=ded_url,
                create_dedicated=True,
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok1, err1)
        self.assertEqual(url1, ded_url)
        self.assertEqual(navs_1, [])

        # Case 2: Page.navigate raises TimeoutError -> survives and succeeds once URL commits
        navs_2: list[str] = []
        polls_2 = {"n": 0}

        class _TimeoutNavCdp:
            def send(self, method: str, params=None, timeout: float = 5.0):
                if method == "Page.navigate":
                    navs_2.append(str((params or {}).get("url") or ""))
                    raise TimeoutError("timed out")
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
                if "location.href" in expr:
                    polls_2["n"] += 1
                    return ded_url if navs_2 else "https://flow.google.com/"
                if "ProseMirror" in expr:
                    return True
                return {}

        with mock.patch.object(cdp_flow, "_detect_flow_page_blocker", return_value=("", "")), \
             mock.patch.object(cdp_flow, "dismiss_flow_overlays", return_value=False):
            ok2, err2, url2 = cdp_flow._ensure_flow_workspace(
                _TimeoutNavCdp(),
                dedicated_project_url=ded_url,
                create_dedicated=True,
                sleep_fn=lambda _: None,
            )
        self.assertTrue(ok2, err2)
        self.assertEqual(url2, ded_url)
        self.assertEqual(navs_2, [ded_url])


if __name__ == "__main__":
    unittest.main()
