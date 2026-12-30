"""Regression tests for v0.6.7: default account priority, Flow usage-limit failover,
SHA-256 batch deduplication, tab rotation, and Qt '设为默认' controls.
"""

from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

import cdp_flow
import delegate_cli
import studio_runner


def _write_png_unique(path: Path, width: int, height: int, seed: int = 0) -> Path:
    """Write a valid RGB PNG whose pixel bytes depend on `seed` so SHA-256 is controllable."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    b = bytes([seed & 0xFF, (seed >> 8) & 0xFF, (seed * 37) & 0xFF])
    row = b"\x00" + (b * width)
    idat = zlib.compress(row * height, level=1)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    return path


class _DummyCdp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def send(self, method: str, params=None, timeout: float = 5.0):
        self.calls.append((method, params))
        return {}

    def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
        return ""

    def close(self) -> None:
        pass


class TestDefaultAccountPriority(unittest.TestCase):
    def test_get_accounts_promotes_default_account_preserving_order(self) -> None:
        cfg = {
            "delegate": {
                "default_account": "acc2",
                "accounts": [
                    {"id": "acc1", "label": "First", "cdp_port": 9223},
                    {"id": "acc2", "label": "Second", "cdp_port": 9224},
                    {"id": "acc3", "label": "Third", "cdp_port": 9225},
                ],
            }
        }
        accs = delegate_cli.get_accounts(cfg)
        self.assertEqual([a["id"] for a in accs], ["acc2", "acc1", "acc3"])

    def test_get_accounts_handles_missing_or_unknown_default(self) -> None:
        cfg = {
            "delegate": {
                "default_account": "nonexistent",
                "accounts": [
                    {"id": "acc1", "label": "First", "cdp_port": 9223},
                    {"id": "acc2", "label": "Second", "cdp_port": 9224},
                ],
            }
        }
        self.assertEqual([a["id"] for a in delegate_cli.get_accounts(cfg)], ["acc1", "acc2"])


class TestFlowBlockerUsageLimit(unittest.TestCase):
    def test_detects_usage_limit_in_tail_and_alerts(self) -> None:
        class _TailLimitCdp:
            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 6.0):
                return {
                    "url": "https://flow.google.com/project/p1",
                    "head": "Normal header content",
                    "tail": "You have reached your usage limit. Please try again later.",
                    "alerts": "",
                    "hasServiceLoginLink": False,
                }

        code, msg = cdp_flow._detect_flow_page_blocker(_TailLimitCdp())
        self.assertEqual(code, "flow_quota_exhausted")
        self.assertTrue(msg)

        class _AlertLimitCdp:
            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 6.0):
                return {
                    "url": "https://flow.google.com/project/p1",
                    "head": "Normal header content",
                    "tail": "Normal footer content",
                    "alerts": "已达到今日使用上限",
                    "hasServiceLoginLink": False,
                }

        code2, _ = cdp_flow._detect_flow_page_blocker(_AlertLimitCdp())
        self.assertEqual(code2, "flow_quota_exhausted")


class TestFlowAutoFailoverAndRotation(unittest.TestCase):
    def test_auto_failover_switches_account_on_quota_exhausted(self) -> None:
        cfg = {
            "delegate": {
                "accounts": [
                    {"id": "acc1", "label": "A1", "cdp_port": 9223},
                    {"id": "acc2", "label": "A2", "cdp_port": 9224},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            p2 = _write_png_unique(out_dir / "shot.png", 1024, 1024, seed=2)
            sess = studio_runner._FlowTabSession(cfg=cfg, account="auto", show_browser=False, reuse_tab=True)
            tried: list[str] = []

            def _fake_turn(**kwargs):
                tried.append(sess.acc_id)
                if sess.acc_id == "acc1":
                    return cdp_flow._make_flow_result(
                        media_kind="image",
                        status="failed",
                        exit_code=1,
                        resolved_model="Nano Banana 3",
                        conv_url="https://flow.google.com/project/p1",
                        quoted_credits=0,
                        credit_balance=None,
                        submit_state="RefusedNotBilled",
                        charged="no",
                        next_action="fallback_gemini",
                        error_code="flow_quota_exhausted",
                        error="usage limit reached",
                    )
                return cdp_flow._make_flow_result(
                    media_kind="image",
                    status="completed",
                    exit_code=0,
                    resolved_model="Nano Banana 3",
                    conv_url="https://flow.google.com/project/p2",
                    quoted_credits=0,
                    credit_balance=None,
                    submit_state="Accepted",
                    charged="no",
                    next_action="none",
                    items=[{"path": str(p2), "width": 1024, "height": 1024, "source": "flow_card_download_button"}],
                )

            with (
                mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")),
                mock.patch.object(cdp_flow, "load_dedicated_flow_project_url", return_value="https://flow.google.com/project/p"),
                mock.patch.object(studio_runner.cdp_protocol, "_http_get_json", return_value=[]),
                mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"id": "t", "webSocketDebuggerUrl": "ws://t"}),
                mock.patch.object(studio_runner.cdp_protocol, "CdpClient", return_value=_DummyCdp()),
                mock.patch.object(cdp_flow, "run_flow_image_turn", side_effect=_fake_turn),
            ):
                res = sess.run_image({"id": "j1", "task": "t", "output_dir": str(out_dir), "filename": "shot"}, [])

        self.assertEqual(tried, ["acc1", "acc2"])
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["account_used"], "acc2")

    def test_explicit_account_does_not_failover(self) -> None:
        cfg = {
            "delegate": {
                "accounts": [
                    {"id": "acc1", "label": "A1", "cdp_port": 9223},
                    {"id": "acc2", "label": "A2", "cdp_port": 9224},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as td:
            sess = studio_runner._FlowTabSession(cfg=cfg, account="acc1", show_browser=False, reuse_tab=True)
            tried: list[str] = []

            def _fake_turn(**kwargs):
                tried.append(sess.acc_id)
                return cdp_flow._make_flow_result(
                    media_kind="image",
                    status="failed",
                    exit_code=1,
                    resolved_model="Nano Banana 3",
                    conv_url="",
                    quoted_credits=0,
                    credit_balance=None,
                    submit_state="RefusedNotBilled",
                    charged="no",
                    next_action="fallback_gemini",
                    error_code="flow_quota_exhausted",
                    error="usage limit reached",
                )

            with (
                mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")),
                mock.patch.object(cdp_flow, "load_dedicated_flow_project_url", return_value=""),
                mock.patch.object(studio_runner.cdp_protocol, "_http_get_json", return_value=[]),
                mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"id": "t", "webSocketDebuggerUrl": "ws://t"}),
                mock.patch.object(studio_runner.cdp_protocol, "CdpClient", return_value=_DummyCdp()),
                mock.patch.object(cdp_flow, "run_flow_image_turn", side_effect=_fake_turn),
            ):
                res = sess.run_image({"id": "j1", "task": "t", "output_dir": td, "filename": "shot"}, [])

        self.assertEqual(tried, ["acc1"])
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["error_code"], "flow_quota_exhausted")

    def test_rotates_tab_every_6_completed_jobs(self) -> None:
        cfg = {"delegate": {"accounts": [{"id": "acc1", "label": "A1", "cdp_port": 9223}]}}
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            sess = studio_runner._FlowTabSession(cfg=cfg, account="auto", show_browser=False, reuse_tab=True)
            rotate_count = {"n": 0}
            orig_rotate = sess.rotate_tab

            def _counting_rotate() -> None:
                rotate_count["n"] += 1
                orig_rotate()

            sess.rotate_tab = _counting_rotate  # type: ignore[method-assign]
            seq = {"i": 0}

            def _fake_turn(**kwargs):
                seq["i"] += 1
                fp = _write_png_unique(out_dir / f"s_{seq['i']}.png", 1024, 1024, seed=seq["i"])
                return cdp_flow._make_flow_result(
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
                    items=[{"path": str(fp), "width": 1024, "height": 1024, "source": "flow_card_download_button"}],
                )

            with (
                mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")),
                mock.patch.object(cdp_flow, "load_dedicated_flow_project_url", return_value="https://flow.google.com/project/p1"),
                mock.patch.object(studio_runner.cdp_protocol, "_http_get_json", return_value=[{"id": "warm"}]),
                mock.patch.object(cdp_flow, "open_or_reuse_flow_tab", return_value={"id": "warm", "webSocketDebuggerUrl": "ws://warm"}),
                mock.patch.object(studio_runner.cdp_protocol, "CdpClient", return_value=_DummyCdp()),
                mock.patch.object(cdp_flow, "run_flow_image_turn", side_effect=_fake_turn),
            ):
                for k in range(7):
                    r = sess.run_image({"id": f"j{k}", "task": "t", "output_dir": str(out_dir), "filename": f"s_{k}"}, [])
                    self.assertEqual(r["status"], "completed")

        self.assertEqual(rotate_count["n"], 1)


class TestSha256BatchDedup(unittest.TestCase):
    def test_duplicate_image_is_deleted_retried_and_fails_when_persistent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            _write_png_unique(out_dir / "img_1.png", 1024, 1024, seed=42)
            mpath = root / "dedup.json"
            mpath.write_text(
                json.dumps(
                    {
                        "output_dir": str(out_dir),
                        "resume": True,
                        "defaults": {"min_px": 1024},
                        "jobs": [
                            {"id": "j1", "kind": "image", "filename": "img_1", "task": "first"},
                            {"id": "j2", "kind": "image", "filename": "img_2", "task": "dup_forever"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            calls = {"j2": 0}

            def _fake_flow(job: dict[str, Any], _attaches: list[Path]) -> dict[str, Any]:
                calls["j2"] += 1
                # Always write identical bytes to img_1.png (SHA-256 collision)
                fp = _write_png_unique(out_dir / "img_2.png", 1024, 1024, seed=42)
                return {"status": "completed", "exit_code": 0, "path": str(fp), "width": 1024, "height": 1024}

            _, plan, _ = studio_runner._validate_and_prepare_plan(
                json.loads(mpath.read_text(encoding="utf-8")),
                manifest_path=mpath,
                cfg={"delegate": {}},
            )
            assert plan is not None
            rc, summ = studio_runner._execute_plan(
                plan,
                cfg={"delegate": {}},
                flow_executor=_fake_flow,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(calls["j2"], 2)  # initial + 1 retry
            self.assertFalse((out_dir / "img_2.png").exists())  # dirty duplicate deleted
            r2 = next(r for r in summ["results"] if r["id"] == "j2")
            self.assertEqual(r2["error_code"], "duplicate_media_detected")


class TestQtDefaultAccountControls(unittest.TestCase):
    def test_default_badge_and_set_default_button(self) -> None:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QLabel, QPushButton
        import qt_core
        import tray_app

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            init_cfg = {
                "bind_port": 8767,
                "delegate": {
                    "default_account": "a1",
                    "accounts": [
                        {"id": "a1", "label": "Primary", "browser_mode": "managed_profile", "cdp_port": 9223},
                        {"id": "a2", "label": "Backup", "browser_mode": "managed_profile", "cdp_port": 9224},
                    ],
                },
            }
            cfg_path.write_text(json.dumps(init_cfg), encoding="utf-8")
            with mock.patch.object(qt_core, "CONFIG_PATH", cfg_path):
                win = tray_app.WinControlDesktopApp(start_minimized=True)
                u_accs = [
                    {
                        "id": "a1", "label": "Primary", "browser_mode": "managed_profile", "cdp_port": 9223,
                        "authuser": 0, "cdp_reachable": True, "standby_ready": True, "mcp_ready": True,
                        "downgrade_reason": "", "downgrade_short": "", "cooldown_sec": 0, "cooldown_task_sec": 0, "cooldown_chat_sec": 0,
                        "session_preset": "task_neon", "mcp_status": "standby", "mcp_tool_calls": 0,
                        "is_executing": False, "skills_count": 0, "raw_account_cfg": init_cfg["delegate"]["accounts"][0],
                    },
                    {
                        "id": "a2", "label": "Backup", "browser_mode": "managed_profile", "cdp_port": 9224,
                        "authuser": 0, "cdp_reachable": True, "standby_ready": True, "mcp_ready": False,
                        "downgrade_reason": "", "downgrade_short": "", "cooldown_sec": 0, "cooldown_task_sec": 0, "cooldown_chat_sec": 0,
                        "session_preset": "task_neon", "mcp_status": "standby", "mcp_tool_calls": 0,
                        "is_executing": False, "skills_count": 0, "raw_account_cfg": init_cfg["delegate"]["accounts"][1],
                    },
                ]
                win._render_accounts_section(u_accs)
                labels = [w.text() for w in win.acc_rows_wrap.findChildren(QLabel)] if hasattr(win, "acc_rows_wrap") else [w.text() for w in win.findChildren(QLabel)]
                btns = [w.text() for w in win.findChildren(QPushButton)]
                self.assertIn("★ 默认", labels)
                self.assertIn("设为默认", btns)

                win._set_default_account("a2", "Backup")
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["delegate"]["default_account"], "a2")
                win.close()
        _ = app


if __name__ == "__main__":
    unittest.main()
