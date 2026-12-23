"""Regression & verification tests for WinControl_MCP performance, atomicity, and bug fixes."""

from __future__ import annotations

import asyncio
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
sys.path.insert(0, str(BASE_DIR))

import cdp_driver
import checkpoints
import delegate_cli
import gemini_skills
import redaction
import server
import task_bus
import tray_app


async def _call_asgi(
    app,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    query: str = "",
    client: tuple[str, int] = ("127.0.0.1", 50000),
) -> tuple[int, dict]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    hdr_list = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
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

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "headers": hdr_list,
        "client": client,
    }
    await app(scope, receive, send)
    payload = b"".join(chunks).decode("utf-8", errors="replace")
    try:
        return status_code, json.loads(payload) if payload else {}
    except Exception:
        return status_code, {"raw": payload}


class TestOptimizationsAndFixes(unittest.TestCase):
    def test_01_media_guard_route_reachable_and_authenticated(self) -> None:
        hdrs = {"Authorization": f"Bearer {server.BEARER_TOKEN}"} if server.BEARER_TOKEN else {}
        orig_bus = server.TASK_BUS
        with tempfile.TemporaryDirectory() as td:
            server.TASK_BUS = task_bus.TaskBus(Path(td))
            try:
                # Unauthorized rejected when token configured
                if server.BEARER_TOKEN:
                    code_unauth, _ = asyncio.run(_call_asgi(server.app, "POST", "/_internal/delegate/media_guard", body={"action": "state"}))
                    self.assertEqual(code_unauth, 401)

                # Proxied request rejected
                code_proxy, _ = asyncio.run(
                    _call_asgi(
                        server.app,
                        "POST",
                        "/_internal/delegate/media_guard",
                        body={"action": "state"},
                        headers={**hdrs, "CF-Connecting-IP": "1.2.3.4"},
                    )
                )
                self.assertEqual(code_proxy, 403)

                # POST state / start / soft_failure / reset + GET state
                code, data = asyncio.run(_call_asgi(server.app, "POST", "/_internal/delegate/media_guard", body={"action": "state", "account_id": "a1"}, headers=hdrs))
                self.assertEqual(code, 200)
                self.assertFalse(data["circuit_open"])

                code, _ = asyncio.run(_call_asgi(server.app, "POST", "/_internal/delegate/media_guard", body={"action": "start", "account_id": "a1"}, headers=hdrs))
                self.assertEqual(code, 200)

                code, data = asyncio.run(_call_asgi(server.app, "GET", "/_internal/delegate/media_guard", query="account_id=a1", headers=hdrs))
                self.assertEqual(code, 200)
                self.assertGreater(data["account_wait_sec"], 0)

                code, data = asyncio.run(
                    _call_asgi(server.app, "POST", "/_internal/delegate/media_guard", body={"action": "soft_failure", "reason": "r1", "threshold": 1}, headers=hdrs)
                )
                self.assertEqual(code, 200)
                self.assertTrue(data["tripped"])

                code, data = asyncio.run(_call_asgi(server.app, "POST", "/_internal/delegate/media_guard", body={"action": "reset"}, headers=hdrs))
                self.assertEqual(code, 200)
                self.assertFalse(data["circuit_open"])
            finally:
                server.TASK_BUS = orig_bus

    def test_02_server_config_cache_isolation_and_atomic_update(self) -> None:
        orig_cfg = server.CONFIG_PATH
        orig_key = server._CFG_CACHE_KEY
        orig_data = server._CFG_CACHE_DATA
        orig_pmt = server._PROFILE_CACHE["mtime_ns"]
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "config.json"
            cfg_p.write_text(json.dumps({"security_profile": "L1", "nested": {"x": 1}}), encoding="utf-8")
            server.CONFIG_PATH = cfg_p
            server._CFG_CACHE_KEY = ("", -1, -1)
            server._CFG_CACHE_DATA = {}
            try:
                c1 = server._load_config()
                c1["nested"]["x"] = 999
                c2 = server._load_config()
                self.assertEqual(c2["nested"]["x"], 1, "Mutating returned config must not corrupt cache")

                with mock.patch.object(server.Path, "read_text", wraps=Path.read_text) as spy:
                    c3 = server._load_config()
                    self.assertEqual(c3["nested"]["x"], 1)
                    self.assertEqual(spy.call_count, 0, "Cached _load_config must not hit disk")

                # Atomic update invalidates _PROFILE_CACHE and leaves no .tmp files
                server._PROFILE_CACHE["mtime_ns"] = 123456
                changed = server._update_config_atomic(lambda d: d.__setitem__("security_profile", "L2") or True)
                self.assertTrue(changed)
                self.assertEqual(server._PROFILE_CACHE["mtime_ns"], -1)
                self.assertEqual(server._load_config()["security_profile"], "L2")
                self.assertEqual([p.name for p in Path(td).iterdir()], ["config.json"])

                # No-op mutator returns False and skips write
                self.assertFalse(server._update_config_atomic(lambda d: False))
            finally:
                server.CONFIG_PATH = orig_cfg
                server._CFG_CACHE_KEY = orig_key
                server._CFG_CACHE_DATA = orig_data
                server._PROFILE_CACHE["mtime_ns"] = orig_pmt

    def test_11_save_client_alias_and_delegate_toggle_use_atomic_and_invalidate(self) -> None:
        orig_cfg = server.CONFIG_PATH
        orig_key = server._CFG_CACHE_KEY
        orig_data = server._CFG_CACHE_DATA
        orig_pmt = server._PROFILE_CACHE["mtime_ns"]
        orig_psz = server._PROFILE_CACHE.get("size", -1)
        orig_akey = server._ALIASES_CACHE["key"]
        orig_adata = server._ALIASES_CACHE["data"]
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "config.json"
            cfg_p.write_text(json.dumps({"security_profile": "L1", "delegate": {"enabled": False}}), encoding="utf-8")
            server.CONFIG_PATH = cfg_p
            server._CFG_CACHE_KEY = ("", -1, -1)
            server._CFG_CACHE_DATA = {}
            server._ALIASES_CACHE["key"] = ("", -1, -1)
            server._ALIASES_CACHE["data"] = {}
            try:
                server._PROFILE_CACHE.pop("mtime", None)
                server._PROFILE_CACHE["mtime_ns"] = 12345
                server._PROFILE_CACHE["size"] = 99
                self.assertTrue(server._set_delegate_enabled(True))
                self.assertTrue(server._load_config()["delegate"]["enabled"])
                self.assertEqual(server._PROFILE_CACHE["mtime_ns"], -1)
                self.assertEqual(server._PROFILE_CACHE["size"], -1)

                server._PROFILE_CACHE["mtime_ns"] = 54321
                acc, tsk = server._save_client_alias("cid_1", "AccountA", "Task1")
                self.assertEqual((acc, tsk), ("AccountA", "Task1"))
                self.assertNotIn("mtime", server._PROFILE_CACHE, "Must not write dead 'mtime' key")
                self.assertEqual(server._PROFILE_CACHE["mtime_ns"], -1)
                aliases = server._load_client_aliases()
                self.assertEqual(aliases["cid_1"], {"account": "AccountA", "task": "Task1"})
                # Mutating returned aliases dict must not corrupt cache
                aliases["cid_1"]["account"] = "POISONED"
                self.assertEqual(server._load_client_aliases()["cid_1"]["account"], "AccountA")
                self.assertEqual([p.name for p in Path(td).iterdir()], ["config.json"])
            finally:
                server.CONFIG_PATH = orig_cfg
                server._CFG_CACHE_KEY = orig_key
                server._CFG_CACHE_DATA = orig_data
                server._PROFILE_CACHE["mtime_ns"] = orig_pmt
                server._PROFILE_CACHE["size"] = orig_psz
                server._ALIASES_CACHE["key"] = orig_akey
                server._ALIASES_CACHE["data"] = orig_adata

    def test_12_skills_cache_deepcopy_and_size_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / "skills_cache.json"
            snap = {"installed": [{"name": "win-plan"}]}
            gemini_skills.save_account_skills_cache("acc1", snap, cache_path=cp)
            snap["installed"].append({"name": "mutated-after-save"})
            d1 = gemini_skills.load_skills_cache(cache_path=cp)
            self.assertEqual(len(d1["acc1"]["installed"]), 1)
            d1["acc1"]["installed"].append({"name": "mutated-returned"})
            d2 = gemini_skills.load_skills_cache(cache_path=cp)
            self.assertEqual(len(d2["acc1"]["installed"]), 1)

            # Same mtime_ns, different file size must invalidate cache
            orig_mt = cp.stat().st_mtime_ns
            new_payload = json.dumps({"acc1": {"installed": [{"name": "v2"}, {"name": "v3"}]}})
            cp.write_text(new_payload, encoding="utf-8")
            os.utime(cp, ns=(orig_mt, orig_mt))
            d3 = gemini_skills.load_skills_cache(cache_path=cp)
            self.assertEqual([x["name"] for x in d3["acc1"]["installed"]], ["v2", "v3"])

    def test_13_concurrent_tray_cfg_writes_and_cf_negative_cache_invalidation(self) -> None:
        orig_cfg = tray_app.CONFIG_PATH
        orig_mt = tray_app._CFG_CACHE_MTIME_NS
        orig_sz = tray_app._CFG_CACHE_SIZE
        orig_data = tray_app._CFG_CACHE_DATA
        orig_cf_cache = tray_app._CF_PROC_CACHE
        orig_cf_ts = tray_app._CF_LAST_SCAN_MONO
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "config.json"
            tray_app.CONFIG_PATH = cfg_p
            tray_app._CFG_CACHE_MTIME_NS = -1
            tray_app._CFG_CACHE_SIZE = -1
            tray_app._CFG_CACHE_DATA = {}
            errors: list[Exception] = []
            try:
                tray_app._write_cfg({"counter": 0})

                def _writer(wid: int) -> None:
                    try:
                        for i in range(15):
                            tray_app._write_cfg({"counter": wid * 100 + i, "pad": "x" * (i % 7)})
                            _ = tray_app._read_cfg()
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=_writer, args=(w,)) for w in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(errors, [])
                on_disk = json.loads(cfg_p.read_text(encoding="utf-8"))
                cached = tray_app._read_cfg()
                self.assertEqual(cached, on_disk, "Cache must match on-disk config after concurrent writes")
                self.assertEqual([p.name for p in Path(td).iterdir()], ["config.json"])

                # Verify _invalidate_cloudflared_cache clears negative cache
                tray_app._CF_PROC_CACHE = []
                tray_app._CF_LAST_SCAN_MONO = time.monotonic()
                tray_app._invalidate_cloudflared_cache()
                self.assertEqual(tray_app._CF_LAST_SCAN_MONO, 0.0)
                self.assertEqual(tray_app._CF_PROC_CACHE, [])
            finally:
                tray_app.CONFIG_PATH = orig_cfg
                tray_app._CFG_CACHE_MTIME_NS = orig_mt
                tray_app._CFG_CACHE_SIZE = orig_sz
                tray_app._CFG_CACHE_DATA = orig_data
                tray_app._CF_PROC_CACHE = orig_cf_cache
                tray_app._CF_LAST_SCAN_MONO = orig_cf_ts

    def test_14_task_bus_report_done_missing_task_no_orphan_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bus = task_bus.TaskBus(Path(td))
            res = bus.report_task_done("dl_nonexistent", status="completed", full_markdown="# Orphan")
            self.assertIsNone(res)
            self.assertEqual(list(bus.reports_dir.iterdir()), [])

    def test_15_server_config_size_invalidation_and_media_store_atomic(self) -> None:
        import media_store

        orig_cfg = server.CONFIG_PATH
        orig_key = server._CFG_CACHE_KEY
        orig_data = server._CFG_CACHE_DATA
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "config.json"
            cfg_p.write_text(json.dumps({"security_profile": "L1"}), encoding="utf-8")
            server.CONFIG_PATH = cfg_p
            server._CFG_CACHE_KEY = ("", -1, -1)
            server._CFG_CACHE_DATA = {}
            try:
                self.assertEqual(server._load_config()["security_profile"], "L1")
                orig_mt = cfg_p.stat().st_mtime_ns
                cfg_p.write_text(json.dumps({"security_profile": "L2", "extra": "padding"}), encoding="utf-8")
                os.utime(cfg_p, ns=(orig_mt, orig_mt))
                self.assertEqual(server._load_config()["security_profile"], "L2")
            finally:
                server.CONFIG_PATH = orig_cfg
                server._CFG_CACHE_KEY = orig_key
                server._CFG_CACHE_DATA = orig_data

            mp = Path(td) / "manifest.json"
            media_store._atomic_write_json(mp, {"ok": True})
            self.assertEqual(json.loads(mp.read_text(encoding="utf-8")), {"ok": True})
            self.assertFalse(any(p.name.endswith(".tmp") for p in Path(td).iterdir()))

    def test_03_tray_read_write_cfg_deepcopy_and_atomic(self) -> None:
        orig_cfg = tray_app.CONFIG_PATH
        orig_mt = tray_app._CFG_CACHE_MTIME_NS
        orig_sz = tray_app._CFG_CACHE_SIZE
        orig_data = tray_app._CFG_CACHE_DATA
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "config.json"
            tray_app.CONFIG_PATH = cfg_p
            tray_app._CFG_CACHE_MTIME_NS = -1
            tray_app._CFG_CACHE_SIZE = -1
            tray_app._CFG_CACHE_DATA = {}
            try:
                tray_app._write_cfg({"delegate": {"enabled": True, "tags": ["a"]}})
                self.assertEqual([p.name for p in Path(td).iterdir()], ["config.json"])
                d1 = tray_app._read_cfg()
                d1["delegate"]["tags"].append("mutated")
                d2 = tray_app._read_cfg()
                self.assertEqual(d2["delegate"]["tags"], ["a"])
            finally:
                tray_app.CONFIG_PATH = orig_cfg
                tray_app._CFG_CACHE_MTIME_NS = orig_mt
                tray_app._CFG_CACHE_SIZE = orig_sz
                tray_app._CFG_CACHE_DATA = orig_data

    def test_04_shared_path_guards_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "proj"
            proj.mkdir()
            new_out = Path(td) / "out" / "sub"
            for fn_mod in (redaction, server, delegate_cli):
                self.assertTrue(fn_mod.is_safe_output_dir(new_out, app_dir=BASE_DIR))
                self.assertFalse(fn_mod.is_safe_output_dir(Path(td) / ".git" / "x"))
                self.assertFalse(fn_mod.is_safe_output_dir(Path.home()))
                self.assertFalse(fn_mod.is_safe_output_dir(BASE_DIR / "sub", app_dir=BASE_DIR))
            self.assertTrue(redaction.is_safe_temp_delegate_root(proj))
            self.assertTrue(server._is_safe_temp_delegate_root(proj))
            self.assertTrue(delegate_cli.is_safe_temp_delegate_root(proj))
            self.assertFalse(server._is_safe_temp_delegate_root(Path.home()))
            self.assertFalse(delegate_cli.is_safe_temp_delegate_root(Path("C:\\")))

    def test_05_task_bus_redacts_on_entry_and_skips_reredact_on_heartbeat(self) -> None:
        fake_secret = "sk-" + "A" * 28
        with tempfile.TemporaryDirectory() as td:
            red = redaction.SecretRedactor(enabled=True)
            bus = task_bus.TaskBus(Path(td), redactor=red)
            t = bus.create_task(prompt=f"use {fake_secret}", cwd=td, verify_cmd=f"echo {fake_secret}")
            tid = t["task_id"]
            self.assertNotIn(fake_secret, t["prompt"])
            self.assertNotIn(fake_secret, t["verify_cmd"])
            self.assertGreaterEqual(t["redacted_secrets"], 2)

            # Seed multiple tasks and verify heartbeat does not call redact_json
            for i in range(10):
                bus.create_task(prompt=f"task {i}", cwd=td)

            with mock.patch.object(red, "redact_json", wraps=red.redact_json) as spy:
                bus.heartbeat(tid)
                bus.heartbeat(tid)
                self.assertEqual(spy.call_count, 0, "heartbeat must not re-redact entire task table")

            done = bus.report_task_done(tid, status="completed", commands_run=[f"curl -H 'Bearer {fake_secret}'"])
            self.assertNotIn(fake_secret, done["commands_run"][0])

    def test_06_checkpoint_store_cache_and_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = checkpoints.CheckpointStore(Path(td) / "cp")
            self.assertEqual(store.count_checkpoints(), 0)
            target = Path(td) / "hello.txt"
            target.write_text("v1", encoding="utf-8")
            cp_id, _ = store.create_checkpoint(target, display_path="hello.txt", action="write")
            self.assertTrue(cp_id)
            target.write_text("v2", encoding="utf-8")
            store.finalize_checkpoint(cp_id, target)
            self.assertEqual(store.count_checkpoints(), 1)
            with mock.patch.object(Path, "read_text", wraps=Path.read_text) as spy:
                self.assertEqual(store.count_checkpoints(), 1)
                self.assertEqual(len(store.list_checkpoints(limit=10)), 1)
                self.assertEqual(spy.call_count, 0, "Unchanged index.json must hit cache")

    def test_07_skills_cache_mtime_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / "skills_cache.json"
            gemini_skills.save_account_skills_cache("acc1", {"installed": [{"name": "win-plan"}]}, cache_path=cp)
            with mock.patch.object(Path, "read_text", wraps=Path.read_text) as spy:
                d1 = gemini_skills.load_skills_cache(cache_path=cp)
                d2 = gemini_skills.load_skills_cache(cache_path=cp)
                self.assertEqual(d1["acc1"]["installed"][0]["name"], "win-plan")
                self.assertEqual(d2["acc1"]["installed"][0]["name"], "win-plan")
                self.assertEqual(spy.call_count, 0, "load_skills_cache must hit in-memory cache")

    def test_08_ws_xor_mask_and_cdp_event_cap(self) -> None:
        mask = b"\x37\xfa\x21\x3d"
        for length in (0, 1, 2, 3, 4, 5, 125, 126, 4096, 70000):
            payload = bytes((i * 31 + 7) & 0xFF for i in range(length))
            expected = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            actual = cdp_driver._xor_ws_mask(payload, mask)
            self.assertEqual(actual, expected, f"Mismatch at len={length}")
            self.assertEqual(cdp_driver._xor_ws_mask(actual, mask), payload)

        # Verify CdpClient.events is bounded
        class _FakeWS:
            def __init__(self) -> None:
                self._queue = [json.dumps({"method": "Network.dataReceived", "params": {"n": i}}) for i in range(cdp_driver._MAX_CDP_EVENTS + 250)]
                self._queue.append(json.dumps({"id": 1, "result": {"ok": True}}))

            def send_text(self, s: str) -> None:
                pass

            def recv_text(self, timeout: float = 10.0) -> str:
                return self._queue.pop(0)

            def close(self) -> None:
                pass

        with mock.patch.object(cdp_driver, "MiniWSClient", return_value=_FakeWS()):
            cli = cdp_driver.CdpClient("ws://127.0.0.1:9222/devtools/page/1")
            res = cli.send("Runtime.evaluate", {"expression": "1"})
            self.assertTrue(res["ok"])
            self.assertLessEqual(len(cli.events), cdp_driver._MAX_CDP_EVENTS)
            self.assertEqual(cli.events[-1]["params"]["n"], cdp_driver._MAX_CDP_EVENTS + 249)

    def test_09_shadow_tab_uses_no_proxy_opener(self) -> None:
        src = (BASE_DIR / "cdp_driver.py").read_text(encoding="utf-8")
        self.assertNotIn("urllib.request.urlopen(", src)

    def test_10_delegate_cli_config_cache_handles_path_switch(self) -> None:
        orig_cfg = delegate_cli.CONFIG_PATH
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "c1.json"
            p2 = Path(td) / "c2.json"
            p1.write_text(json.dumps({"v": 1, "arr": [1]}), encoding="utf-8")
            p2.write_text(json.dumps({"v": 2, "arr": [2]}), encoding="utf-8")
            try:
                delegate_cli.CONFIG_PATH = p1
                d1 = delegate_cli.load_config()
                d1["arr"].append(99)
                self.assertEqual(delegate_cli.load_config()["arr"], [1])
                delegate_cli.CONFIG_PATH = p2
                self.assertEqual(delegate_cli.load_config()["v"], 2)
                delegate_cli._save_config_atomic({"v": 3, "arr": [3]})
                self.assertEqual(delegate_cli.load_config()["v"], 3)
                self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["c1.json", "c2.json"])
            finally:
                delegate_cli.CONFIG_PATH = orig_cfg


if __name__ == "__main__":
    unittest.main()
