"""Regression tests for WinControl_MCP v0.4.9 P0/P1 reliability & dedup fixes."""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import fs_atomic
import gemini_skills
import server
import task_bus
import tray_app
import tunnel_manager
import ui_state


class TestV049Reliability(unittest.TestCase):
    def test_01_fs_atomic_retries_permission_error_and_cleans_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "item.json"
            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
                calls["n"] += 1
                if calls["n"] < 2:
                    raise PermissionError(32, "simulated lock")
                real_replace(src, dst)

            with mock.patch("fs_atomic.os.replace", side_effect=flaky_replace):
                fs_atomic.atomic_write_json(target, {"ok": True}, retries=3, backoff_base=0.005)
            self.assertEqual(calls["n"], 2)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})
            self.assertEqual([p.name for p in Path(td).iterdir()], ["item.json"])

            # LF normalization check
            lf_path = Path(td) / "SKILL.md"
            fs_atomic.atomic_write_text(lf_path, "a\r\nb\rc\n", newline="\n")
            self.assertEqual(lf_path.read_bytes(), b"a\nb\nc\n")

    def test_02_gemini_skills_atomic_write_retries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "meta.json"
            real_replace = os.replace
            calls = {"n": 0}

            def flaky(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise PermissionError(32, "busy")
                real_replace(src, dst)

            with mock.patch("fs_atomic.os.replace", side_effect=flaky):
                gemini_skills._atomic_write_json(target, {"name": "win-plan"})
            self.assertEqual(calls["n"], 2)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"name": "win-plan"})

    def test_03_task_bus_compacts_terminal_prompt_and_preserves_ui_title(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            long_prompt = "请深度分析当前项目架构并给出可执行的分阶段优化建议。" * 60
            bus = task_bus.TaskBus(Path(td))
            t = bus.create_task(prompt=long_prompt, cwd=td)
            tid = t["task_id"]
            # Active task keeps full prompt
            self.assertEqual(bus.get_task(tid)["prompt"], long_prompt)
            size_active = bus.tasks_file.stat().st_size

            # Terminal transition strips prompt and saves prompt_preview
            done = bus.report_task_done(tid, status="completed", summary="done ok")
            self.assertIsNotNone(done)
            self.assertNotIn("prompt", done)
            self.assertTrue(done["prompt_preview"].startswith("请深度分析"))
            self.assertLessEqual(len(done["prompt_preview"]), 143)
            size_term = bus.tasks_file.stat().st_size
            self.assertLess(size_term, size_active * 0.5, "Terminal tasks.json should shrink sharply")

            # ui_state activity stream still builds non-empty title from prompt_preview
            feed = ui_state.build_unified_activity_feed({}, None, {"tasks": [done]}, filter_kind="all", limit=5)
            self.assertEqual(len(feed), 1)
            self.assertTrue(feed[0]["title"].startswith("请深度分析"))

            # Reloading a legacy terminal record with full prompt auto-compacts it
            legacy_data = {
                "dl_legacy_1": {
                    "task_id": "dl_legacy_1",
                    "status": "completed",
                    "prompt": "legacy-" + ("X" * 2000),
                    "created_at": time.time(),
                }
            }
            bus.tasks_file.write_text(json.dumps(legacy_data), encoding="utf-8")
            bus2 = task_bus.TaskBus(Path(td))
            rec = bus2.get_task("dl_legacy_1")
            self.assertNotIn("prompt", rec)
            self.assertTrue(rec["prompt_preview"].startswith("legacy-"))

    def test_04_task_bus_heartbeat_throttles_disk_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bus = task_bus.TaskBus(Path(td))
            bus.heartbeat_persist_interval_sec = 25.0
            t = bus.create_task(prompt="long running", cwd=td)
            tid = t["task_id"]
            with mock.patch.object(bus, "_save_tasks_locked", wraps=bus._save_tasks_locked) as spy:
                # First heartbeat persists (since _last_hb_persist starts at 0)
                bus.heartbeat(tid)
                self.assertEqual(spy.call_count, 1)
                # Subsequent heartbeats within 25s update memory without rewriting tasks.json
                bus.heartbeat(tid)
                bus.heartbeat(tid)
                self.assertEqual(spy.call_count, 1)
                # Simulate interval expiry -> persists again
                bus._last_hb_persist[tid] = time.time() - 30.0
                bus.heartbeat(tid)
                self.assertEqual(spy.call_count, 2)

    def test_05_cf_cache_generation_prevents_stale_writeback(self) -> None:
        with tunnel_manager._CF_PID_CACHE_LOCK:
            orig_cache = dict(tunnel_manager._CF_PID_CACHE)
            orig_gen = tunnel_manager._CF_PID_CACHE_GEN
        try:
            tray_app._invalidate_cloudflared_cache()
            fake_proc = mock.Mock()
            fake_proc.info = {"pid": 43210, "name": "cloudflared.exe", "create_time": 100.0}
            fake_proc.cmdline.return_value = [str(tray_app.BASE_DIR / "bin" / "cloudflared.exe")]

            def racing_iter(_attrs: list[str]):
                # Simulate invalidate() happening mid-scan
                tray_app._invalidate_cloudflared_cache()
                return [fake_proc]

            with mock.patch("tunnel_manager.psutil.process_iter", side_effect=racing_iter):
                res = tray_app._find_cloudflared_pids()
            self.assertEqual(res, [43210])
            self.assertEqual(tunnel_manager._CF_PID_CACHE, {}, "Stale scan result must not overwrite post-invalidate cache")
        finally:
            with tunnel_manager._CF_PID_CACHE_LOCK:
                tunnel_manager._CF_PID_CACHE.clear()
                tunnel_manager._CF_PID_CACHE.update(orig_cache)
                tunnel_manager._CF_PID_CACHE_GEN = orig_gen

    def test_06_profile_cache_concurrent_access(self) -> None:
        orig_cfg = server.CONFIG_PATH
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "config.json"
            cfg_p.write_text(json.dumps({"security_profile": "L1", "l2_allowlist": ["git"]}), encoding="utf-8")
            server.CONFIG_PATH = cfg_p
            server._CFG_CACHE.invalidate()
            server._invalidate_profile_cache()
            errors: list[Exception] = []
            try:
                def _reader() -> None:
                    try:
                        for _ in range(40):
                            prof, allow = server._get_security_state()
                            self.assertIn(prof, {"L0", "L1", "L2", "L3"})
                            self.assertIsInstance(allow, list)
                            _ = server._get_vision_cfg()
                    except Exception as exc:
                        errors.append(exc)

                def _invalidator() -> None:
                    try:
                        for _ in range(20):
                            server._invalidate_profile_cache()
                            time.sleep(0.001)
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=_reader) for _ in range(4)] + [threading.Thread(target=_invalidator)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join()
                self.assertEqual(errors, [])
            finally:
                server.CONFIG_PATH = orig_cfg
                server._CFG_CACHE.invalidate()
                server._invalidate_profile_cache()

    def test_07_watchdog_and_tray_log_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wd_log = Path(td) / "watchdog.log"
            tray_app._append_tunnel_heal_log("first " + ("A" * 800), log_path=wd_log, max_bytes=500)
            tray_app._append_tunnel_heal_log("second event", log_path=wd_log, max_bytes=500)
            self.assertTrue(wd_log.is_file())
            self.assertTrue(wd_log.with_suffix(".log.1").is_file())
            self.assertIn("second event", wd_log.read_text(encoding="utf-8"))

            t_log = Path(td) / "tray.log"
            stream = tray_app._RotatingTextStream(t_log, max_bytes=1024)
            try:
                stream.write("X" * 1100 + "\n")
                stream.write("after-rotate\n")
                stream.flush()
            finally:
                stream.close()
            self.assertTrue(t_log.with_suffix(".log.1").is_file())
            self.assertIn("after-rotate", t_log.read_text(encoding="utf-8"))

    def test_08_audit_uses_rotating_handler(self) -> None:
        orig_log = server.AUDIT_LOG
        orig_handler = server._AUDIT_HANDLER
        with tempfile.TemporaryDirectory() as td:
            server.AUDIT_LOG = Path(td) / "audit.log"
            server._AUDIT_HANDLER = None
            try:
                server._audit("unit_test", "hello world")
                self.assertIsNotNone(server._AUDIT_HANDLER)
                self.assertIn("unit_test | hello world", server.AUDIT_LOG.read_text(encoding="utf-8"))
            finally:
                if server._AUDIT_HANDLER is not None:
                    server._AUDIT_HANDLER.close()
                server._AUDIT_HANDLER = orig_handler
                server.AUDIT_LOG = orig_log

    def test_09_static_hygiene_guards(self) -> None:
        self.assertFalse((BASE_DIR / "admin_server.py").exists())
        self.assertFalse((BASE_DIR / "generate_icons.py").exists())
        self.assertTrue((BASE_DIR / "scripts" / "generate_icons.py").is_file())

        unused_checks = [
            ("cdp_driver.py", "hashlib"),
            ("local_mcp_bridge.py", "Any"),
            ("task_bus.py", "fnmatch"),
            ("tray_app.py", "task_bus"),
        ]
        for fname, sym in unused_checks:
            src = (BASE_DIR / fname).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=fname)
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        imported.add(a.asname or a.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    for a in node.names:
                        imported.add(a.asname or a.name)
            self.assertNotIn(sym, imported, f"{fname} should not import unused {sym}")

        # apr_*.json must not use bare write_text
        self.assertNotIn('req_file.write_text(', (BASE_DIR / "server.py").read_text(encoding="utf-8"))
        self.assertNotIn('req_file.write_text(', (BASE_DIR / "tray_app.py").read_text(encoding="utf-8"))
        # tray_app must not write directly to server.log
        self.assertNotIn('(LOG_DIR / "server.log").open("a"', (BASE_DIR / "tray_app.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
