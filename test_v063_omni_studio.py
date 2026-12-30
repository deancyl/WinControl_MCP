"""Unit tests for v0.6.3 Omni-Media Mode: Flow tab reuse + studio_runner orchestrator."""

from __future__ import annotations

import json
import struct
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

import cdp_flow
import studio_runner


def _make_png_bytes(width: int, height: int, *, tag: str = "") -> bytes:
    """Create a minimal valid PNG header+IHDR+IDAT+IEND with given dimensions (pure stdlib)."""
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # Minimal 1-row compressed payload (not decoded by probe_image_dimensions, valid for header check)
    raw_scanline = b"\x00" + b"\x00\x00\x00" * min(width, 4)
    idat = zlib.compress(raw_scanline)
    text = _chunk(b"tEXt", b"name\x00" + tag.encode("utf-8", errors="ignore")) if tag else b""
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + text + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _write_png(path: Path, width: int, height: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_make_png_bytes(width, height, tag=path.name))
    return path


class _FakeCdp:
    def __init__(self, href: str = "https://labs.google/fx/tools/flow/project/test-proj") -> None:
        self.href = href
        self.closed = False
        self.sent: list[str] = []

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
        self.sent.append(method)
        return {}

    def eval_js(self, expr: str, timeout: float = 5.0) -> Any:
        if "location.href" in expr:
            return self.href
        return None

    def close(self) -> None:
        self.closed = True


class TestFlowTabReuse(unittest.TestCase):
    def test_run_flow_image_turn_reuses_cdp_skips_workspace_and_close(self) -> None:
        shared_cdp = _FakeCdp()
        factory_called = False

        def _should_not_call_factory(_ws: str) -> Any:
            nonlocal factory_called
            factory_called = True
            return _FakeCdp()

        snap_calls = {"n": 0}

        def _fake_snapshot(_cdp: Any, _kind: str) -> list[str]:
            snap_calls["n"] += 1
            if snap_calls["n"] == 1:
                return ["https://lh3.googleusercontent.com/old_img_1"]
            return [
                "https://lh3.googleusercontent.com/old_img_1",
                "https://lh3.googleusercontent.com/new_img_2",
            ]

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            fake_saved = _write_png(out_dir / "shot_02.png", 2048, 1152)

            with (
                mock.patch.object(cdp_flow, "_ensure_flow_workspace") as m_ws,
                mock.patch.object(
                    cdp_flow,
                    "configure_flow_composer",
                    return_value={"ok": True, "resolved_model": "Nano Banana 3", "quoted_credits": 0},
                ),
                mock.patch.object(cdp_flow, "_snapshot_flow_media_srcs", side_effect=_fake_snapshot),
                mock.patch.object(cdp_flow, "_insert_flow_prompt", return_value=True),
                mock.patch.object(cdp_flow, "_read_flow_editor_len", return_value=20),
                mock.patch.object(cdp_flow, "_arm_flow_network_monitor"),
                mock.patch.object(cdp_flow, "_click_flow_start_generation", return_value=(True, "")),
                mock.patch.object(cdp_flow, "_check_flow_submit_accepted", return_value=(True, "ok")),
                mock.patch.object(cdp_flow, "_detect_flow_page_blocker", return_value=("", "")),
                mock.patch.object(
                    cdp_flow,
                    "_download_flow_media_bytes",
                    return_value=(b"fake-bytes", "flow_card_download_button"),
                ),
                mock.patch.object(
                    cdp_flow.cdp_media,
                    "_validate_and_save_image_bytes",
                    return_value={
                        "path": str(fake_saved),
                        "width": 2048,
                        "height": 1152,
                        "source": "flow_card_download_button",
                    },
                ),
            ):
                res = cdp_flow.run_flow_image_turn(
                    ws_url="ws://127.0.0.1:9223/devtools/page/reused",
                    prompt="A sleek editorial desk",
                    output_dir=out_dir,
                    filename_stem="shot_02",
                    cdp=shared_cdp,
                    skip_workspace_ensure=True,
                    skip_close=True,
                    cdp_factory=_should_not_call_factory,
                    sleep_fn=lambda _s: None,
                )

        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["status"], "completed")
        self.assertFalse(factory_called)
        m_ws.assert_not_called()
        self.assertFalse(shared_cdp.closed)
        self.assertTrue(res["baseline_captured"])
        self.assertGreaterEqual(snap_calls["n"], 2)

    def test_run_flow_image_turn_default_still_closes_cdp(self) -> None:
        fresh_cdp = _FakeCdp()
        with mock.patch.object(cdp_flow, "_ensure_flow_workspace", return_value=(False, "flow_ui_unavailable", "err")):
            res = cdp_flow.run_flow_image_turn(
                ws_url="ws://127.0.0.1:9223/devtools/page/single",
                prompt="test",
                cdp_factory=lambda _ws: fresh_cdp,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(res["exit_code"], 1)
        self.assertTrue(fresh_cdp.closed)


class TestStudioRunner(unittest.TestCase):
    def test_dry_run_and_batch_list_shorthand(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            batch_file = root / "batch.json"
            batch_file.write_text(
                json.dumps(
                    [
                        {"filename": "cover_01", "task": "Sunset over mountains"},
                        {"filename": "cover_02", "task": "Misty pine forest", "aspect": "1:1"},
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with mock.patch.object(studio_runner, "_load_runtime_config", return_value={"delegate": {}}):
                rc, res = studio_runner.run_image_batch_file(
                    str(batch_file),
                    cwd=str(root),
                    aspect="16:9",
                    resolution="2k",
                    no_text=True,
                    dry_run=True,
                )
        self.assertEqual(rc, 0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["execution_order"], ["cover_01", "cover_02"])
        self.assertEqual(res["min_px"], 1024)
        self.assertEqual(res["jobs"][0]["aspect"], "16:9")
        self.assertEqual(res["jobs"][1]["aspect"], "1:1")

    def test_dependency_cycle_and_video_credit_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cyc = root / "cycle.json"
            cyc.write_text(
                json.dumps(
                    {
                        "jobs": [
                            {"id": "a", "kind": "image", "task": "A", "depends_on": ["b"]},
                            {"id": "b", "kind": "image", "task": "B", "style_ref": "@job:a"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(studio_runner, "_load_runtime_config", return_value={"delegate": {}}):
                rc_c, res_c = studio_runner.run_studio_manifest(str(cyc), dry_run=True)
            self.assertEqual(rc_c, 2)
            self.assertEqual(res_c["error_code"], "dependency_cycle")
            self.assertCountEqual(res_c["cycle_ids"], ["a", "b"])

            vid = root / "video.json"
            vid.write_text(
                json.dumps({"jobs": [{"id": "clip_1", "kind": "video", "task": "Drone shot"}]}),
                encoding="utf-8",
            )
            with mock.patch.object(studio_runner, "_load_runtime_config", return_value={"delegate": {}}):
                rc_v, res_v = studio_runner.run_studio_manifest(str(vid), dry_run=True)
            self.assertEqual(rc_v, 2)
            self.assertEqual(res_v["error_code"], "credit_guard_blocked")

    def test_style_ref_job_chaining_and_summary_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            mpath = root / "studio.json"
            mpath.write_text(
                json.dumps(
                    {
                        "output_dir": str(out_dir),
                        "style_groups": {"series_a": {"style_ref": "@job:anchor", "aspect": "1:1"}},
                        "jobs": [
                            {"id": "anchor", "kind": "image", "filename": "anchor", "task": "Minimalist style anchor"},
                            {"id": "card_1", "kind": "image", "group": "series_a", "filename": "card_1", "task": "Card one"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            received_attaches: dict[str, list[str]] = {}

            def _fake_flow(job: dict[str, Any], attaches: list[Path]) -> dict[str, Any]:
                received_attaches[job["id"]] = [str(p) for p in attaches]
                fp = _write_png(Path(job["output_dir"]) / f"{job['filename']}.png", 2048, 2048)
                return {
                    "status": "completed",
                    "exit_code": 0,
                    "path": str(fp),
                    "width": 2048,
                    "height": 2048,
                    "download_source": "flow_card_download_button",
                    "degraded_thumbnail": False,
                }

            rc, plan, _ = studio_runner._validate_and_prepare_plan(
                json.loads(mpath.read_text(encoding="utf-8")),
                manifest_path=mpath,
                cfg={"delegate": {}},
            )
            self.assertEqual(rc, 0)
            assert plan is not None
            run_rc, summary = studio_runner._execute_plan(
                plan,
                cfg={"delegate": {}},
                flow_executor=_fake_flow,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(run_rc, 0)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["succeeded"], 2)
            self.assertEqual(received_attaches["anchor"], [])
            self.assertEqual(received_attaches["card_1"], [str((out_dir / "anchor.png").resolve())])
            disk_summary = json.loads((out_dir / "studio_summary.json").read_text(encoding="utf-8"))
            self.assertTrue(disk_summary["ok"])
            self.assertEqual(disk_summary["failed_ids"], [])

    def test_degraded_thumbnail_gate_retries_and_fails_when_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            mpath = root / "deg.json"
            mpath.write_text(
                json.dumps(
                    {
                        "output_dir": str(out_dir),
                        "defaults": {"min_px": 1024, "degraded_retry": 1},
                        "jobs": [
                            {"id": "recovers", "kind": "image", "filename": "recovers", "task": "Recoverable"},
                            {"id": "always_small", "kind": "image", "filename": "always_small", "task": "Always 512"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            calls: dict[str, int] = {"recovers": 0, "always_small": 0}

            def _fake_flow(job: dict[str, Any], _attaches: list[Path]) -> dict[str, Any]:
                jid = job["id"]
                calls[jid] += 1
                if jid == "recovers" and calls[jid] == 2:
                    fp = _write_png(out_dir / "recovers.png", 2048, 2048)
                    return {
                        "status": "completed",
                        "exit_code": 0,
                        "path": str(fp),
                        "width": 2048,
                        "height": 2048,
                        "download_source": "flow_card_download_button",
                        "degraded_thumbnail": False,
                    }
                fp = _write_png(out_dir / f"{jid}.png", 512, 512)
                return {
                    "status": "completed",
                    "exit_code": 0,
                    "path": str(fp),
                    "width": 512,
                    "height": 512,
                    "download_source": "flow_page_fetch",
                    "degraded_thumbnail": True,
                }

            _, plan, _ = studio_runner._validate_and_prepare_plan(
                json.loads(mpath.read_text(encoding="utf-8")),
                manifest_path=mpath,
                cfg={"delegate": {}},
            )
            assert plan is not None
            run_rc, summary = studio_runner._execute_plan(
                plan,
                cfg={"delegate": {}},
                flow_executor=_fake_flow,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(run_rc, 1)
            self.assertFalse(summary["ok"])
            self.assertEqual(calls["recovers"], 2)
            self.assertEqual(calls["always_small"], 2)
            self.assertEqual(summary["failed_ids"], ["always_small"])
            self.assertEqual(summary["degraded_ids"], ["always_small"])

    def test_notsent_transient_retry_vs_indeterminate_no_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            mpath = root / "retry.json"
            mpath.write_text(
                json.dumps(
                    {
                        "output_dir": str(out_dir),
                        "defaults": {"transient_retry": 2},
                        "jobs": [
                            {"id": "transient_ok", "kind": "image", "filename": "transient_ok", "task": "Transient"},
                            {"id": "indet_stop", "kind": "image", "filename": "indet_stop", "task": "Indeterminate"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            calls: dict[str, int] = {"transient_ok": 0, "indet_stop": 0}
            sleeps: list[float] = []

            def _fake_flow(job: dict[str, Any], _attaches: list[Path]) -> dict[str, Any]:
                jid = job["id"]
                calls[jid] += 1
                if jid == "transient_ok":
                    if calls[jid] == 1:
                        return {
                            "status": "failed",
                            "exit_code": 1,
                            "submit_state": "NotSent",
                            "error_code": "flow_submit_not_accepted",
                            "error": "start_button_occluded",
                        }
                    fp = _write_png(out_dir / "transient_ok.png", 2048, 2048)
                    return {"status": "completed", "exit_code": 0, "path": str(fp), "width": 2048, "height": 2048}
                return {
                    "status": "failed",
                    "exit_code": 1,
                    "submit_state": "Indeterminate",
                    "error_code": "hard_timeout",
                    "error": "timed out after submit",
                }

            _, plan, _ = studio_runner._validate_and_prepare_plan(
                json.loads(mpath.read_text(encoding="utf-8")),
                manifest_path=mpath,
                cfg={"delegate": {}},
            )
            assert plan is not None
            run_rc, summary = studio_runner._execute_plan(
                plan,
                cfg={"delegate": {}},
                flow_executor=_fake_flow,
                sleep_fn=lambda s: sleeps.append(s),
            )
            self.assertEqual(run_rc, 1)
            self.assertEqual(calls["transient_ok"], 2)
            self.assertEqual(calls["indet_stop"], 1)  # Never retry Indeterminate
            self.assertEqual(sleeps, [3.0])
            self.assertEqual(summary["failed_ids"], ["indet_stop"])

    def test_resume_skips_valid_and_reruns_small_image(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            _write_png(out_dir / "good.png", 2048, 2048)
            _write_png(out_dir / "small.png", 512, 512)
            mpath = root / "resume.json"
            mpath.write_text(
                json.dumps(
                    {
                        "output_dir": str(out_dir),
                        "resume": True,
                        "defaults": {"min_px": 1024},
                        "jobs": [
                            {"id": "good", "kind": "image", "filename": "good", "task": "Already valid"},
                            {"id": "small", "kind": "image", "filename": "small", "task": "Needs rerun"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            executed: list[str] = []

            def _fake_flow(job: dict[str, Any], _attaches: list[Path]) -> dict[str, Any]:
                executed.append(job["id"])
                fp = _write_png(out_dir / f"{job['filename']}.png", 2048, 2048)
                return {"status": "completed", "exit_code": 0, "path": str(fp), "width": 2048, "height": 2048}

            _, plan, _ = studio_runner._validate_and_prepare_plan(
                json.loads(mpath.read_text(encoding="utf-8")),
                manifest_path=mpath,
                cfg={"delegate": {}},
            )
            assert plan is not None
            run_rc, summary = studio_runner._execute_plan(
                plan,
                cfg={"delegate": {}},
                flow_executor=_fake_flow,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(run_rc, 0)
            self.assertEqual(executed, ["small"])
            self.assertEqual(summary["skipped"], 1)
            self.assertEqual(summary["succeeded"], 1)

    def test_heterogeneous_concurrency_respects_flow_serial_and_max_3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            mpath = root / "mixed.json"
            mpath.write_text(
                json.dumps(
                    {
                        "output_dir": str(out_dir),
                        "jobs": [
                            {"id": "dr_1", "kind": "deep_research", "task": "Research A"},
                            {"id": "cv_1", "kind": "canvas", "task": "Canvas B"},
                            {"id": "img_1", "kind": "image", "filename": "img_1", "task": "Image 1"},
                            {"id": "img_2", "kind": "image", "filename": "img_2", "task": "Image 2"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            lock = threading.Lock()
            state = {"flow": 0, "gemini": 0, "max_flow": 0, "max_total": 0}

            def _fake_flow(job: dict[str, Any], _attaches: list[Path]) -> dict[str, Any]:
                with lock:
                    state["flow"] += 1
                    state["max_flow"] = max(state["max_flow"], state["flow"])
                    state["max_total"] = max(state["max_total"], state["flow"] + state["gemini"])
                time.sleep(0.05)
                fp = _write_png(out_dir / f"{job['filename']}.png", 2048, 2048)
                with lock:
                    state["flow"] -= 1
                return {"status": "completed", "exit_code": 0, "path": str(fp), "width": 2048, "height": 2048}

            def _fake_delegate(job: dict[str, Any], _attaches: list[Path], _cwd: Path) -> dict[str, Any]:
                with lock:
                    state["gemini"] += 1
                    state["max_total"] = max(state["max_total"], state["flow"] + state["gemini"])
                time.sleep(0.05)
                fp = out_dir / f"{job['id']}.md"
                fp.write_text("# ok\n", encoding="utf-8")
                with lock:
                    state["gemini"] -= 1
                return {"status": "completed", "exit_code": 0, "path": str(fp)}

            _, plan, _ = studio_runner._validate_and_prepare_plan(
                json.loads(mpath.read_text(encoding="utf-8")),
                manifest_path=mpath,
                cfg={"delegate": {"max_concurrent_per_account": 3}},
            )
            assert plan is not None
            run_rc, summary = studio_runner._execute_plan(
                plan,
                cfg={"delegate": {"max_concurrent_per_account": 3}},
                flow_executor=_fake_flow,
                delegate_executor=_fake_delegate,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(run_rc, 0)
            self.assertEqual(summary["succeeded"], 4)
            self.assertEqual(state["max_flow"], 1)  # Flow strictly serial
            self.assertLessEqual(state["max_total"], 3)  # Never exceeds 3


class TestFlowTabSessionEnsureOpen(unittest.TestCase):
    def test_ensure_open_calls_delegate_cli_ensure_account_chrome(self) -> None:
        import delegate_cli
        import worker_executor

        acc = {"id": "acc1", "label": "Primary", "cdp_port": 9223}
        cfg = {"delegate": {"chrome_path": r"C:\Chrome\chrome.exe"}}
        sess = studio_runner._FlowTabSession(cfg=cfg, account="acc1", show_browser=False, reuse_tab=True)

        fake_tab = {"id": "tab-1", "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/tab-1"}
        with (
            mock.patch.object(delegate_cli, "get_accounts", return_value=[acc]),
            mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")) as m_ensure,
            mock.patch.object(cdp_flow, "load_dedicated_flow_project_url", return_value="https://labs.google/fx/tools/flow/project/p1"),
            mock.patch.object(studio_runner.cdp_protocol, "_http_get_json", return_value=[{"id": "tab-1"}]),
            mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value=fake_tab) as m_open,
            mock.patch.object(studio_runner.cdp_protocol, "CdpClient", return_value=_FakeCdp()),
        ):
            ok, err = sess._ensure_open()

        self.assertTrue(ok, msg=err)
        self.assertEqual(err, "")
        m_ensure.assert_called_once()
        args, kwargs = m_ensure.call_args
        self.assertIsInstance(args[0], delegate_cli.GatewayClient)
        self.assertEqual(args[1], acc)
        self.assertEqual(kwargs.get("chrome_path"), r"C:\Chrome\chrome.exe")
        self.assertFalse(kwargs.get("visible"))
        m_open.assert_called_once()
        self.assertFalse(m_open.call_args.kwargs.get("force_new_tab"))
        self.assertFalse(sess._created_tab)

        with mock.patch.object(worker_executor, "_close_cdp_tab_best_effort") as m_close:
            sess.reset()
            m_close.assert_not_called()

        # Newly created tab must still be closed on reset()
        sess2 = studio_runner._FlowTabSession(cfg=cfg, account="acc1", show_browser=False, reuse_tab=True)
        fake_new = {"id": "tab-new", "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/tab-new"}
        with (
            mock.patch.object(delegate_cli, "get_accounts", return_value=[acc]),
            mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")),
            mock.patch.object(cdp_flow, "load_dedicated_flow_project_url", return_value="https://labs.google/fx/tools/flow/project/p1"),
            mock.patch.object(studio_runner.cdp_protocol, "_http_get_json", return_value=[{"id": "tab-1"}]),
            mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value=fake_new),
            mock.patch.object(studio_runner.cdp_protocol, "CdpClient", return_value=_FakeCdp()),
        ):
            ok2, _ = sess2._ensure_open()
        self.assertTrue(ok2)
        self.assertTrue(sess2._created_tab)
        with mock.patch.object(worker_executor, "_close_cdp_tab_best_effort") as m_close2:
            sess2.reset()
            m_close2.assert_called_once_with(9223, fake_new)


class TestNormalizeFlowTurnResult(unittest.TestCase):
    def test_extracts_images_key_from_make_flow_result(self) -> None:
        turn = cdp_flow._make_flow_result(
            media_kind="image",
            status="completed",
            exit_code=0,
            resolved_model="Nano Banana 3",
            conv_url="https://flow.google.com/project/p1",
            quoted_credits=0,
            credit_balance=None,
            submit_state="Accepted",
            charged="no",
            next_action="none",
            items=[
                {
                    "path": r"D:\out\evergreen_m1_b03_slot1_raw.jpg",
                    "width": 2048,
                    "height": 1152,
                    "source": "flow_download",
                }
            ],
        )
        self.assertNotIn("items", turn)
        self.assertIn("images", turn)

        norm = studio_runner._normalize_flow_turn_result(turn)
        self.assertEqual(norm["status"], "completed")
        self.assertEqual(norm["exit_code"], 0)
        self.assertEqual(norm["path"], r"D:\out\evergreen_m1_b03_slot1_raw.jpg")
        self.assertEqual(norm["width"], 2048)
        self.assertEqual(norm["height"], 1152)
        self.assertEqual(norm["download_source"], "flow_download")


if __name__ == "__main__":
    unittest.main()
