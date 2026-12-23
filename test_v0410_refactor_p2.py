"""Regression tests for WinControl_MCP v0.4.10 P2 modular splits, exception hardening & polling."""

from __future__ import annotations

import argparse
import ast
import asyncio
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import bundle_fallback
import cdp_driver
import delegate_cli
import gemini_skills
import server
import tray_app


async def _call_asgi(app, method: str, path: str, *, body: dict | None = None, headers: list[tuple[bytes, bytes]] | None = None, query: str = "", client: tuple[str, int] = ("127.0.0.1", 12345)) -> tuple[int, dict]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    hdrs = list(headers or [])
    if body is not None:
        hdrs.append((b"content-type", b"application/json"))
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.disconnect"}

    status = 0
    chunks: list[bytes] = []

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "headers": hdrs,
        "client": client,
    }
    await app(scope, receive, send)
    payload = json.loads(b"".join(chunks).decode("utf-8")) if chunks and b"".join(chunks) else {}
    return status, payload


class _FakeGateway:
    def __init__(self, task: dict) -> None:
        self.task = dict(task)
        self.updates: list[dict] = []
        self.reports: list[dict] = []
        self.cooldowns: dict = {}

    def get_task(self, tid: str) -> tuple[bool, dict]:
        return True, {"task": dict(self.task)}

    def update_task(self, payload: dict) -> tuple[bool, dict]:
        self.updates.append(dict(payload))
        self.task.update({k: v for k, v in payload.items() if k != "task_id"})
        return True, {"task": dict(self.task)}

    def report_done(self, payload: dict) -> tuple[bool, dict]:
        self.reports.append(dict(payload))
        self.task.update(payload)
        return True, {"task": dict(self.task)}

    def list_cooldowns(self) -> dict:
        return dict(self.cooldowns)

    def set_cooldown(self, key: str, sec: float, reason: str) -> tuple[bool, dict]:
        self.cooldowns[key] = {"remaining_sec": sec, "reason": reason}
        return True, {}

    def list_clients(self) -> tuple[bool, dict]:
        return True, {"accounts": []}

    def media_guard(self, action: str, **kwargs) -> tuple[bool, dict]:
        return True, {"circuit_open": False, "wait_sec": 0}


class TestV0410RefactorP2(unittest.TestCase):
    def test_01_top4_functions_reduced(self) -> None:
        limits = [
            ("server.py", "app", 60),
            ("tray_app.py", "_render_unified_views", 60),
            ("delegate_cli.py", "_execute_worker_task", 260),
            ("cdp_driver.py", "run_gemini_web_turn", 520),
        ]
        for fname, fnname, max_lines in limits:
            tree = ast.parse((BASE_DIR / fname).read_text(encoding="utf-8"), filename=fname)
            node = next(
                n for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fnname
            )
            span = node.end_lineno - node.lineno + 1
            self.assertLessEqual(span, max_lines, f"{fname}:{fnname} has {span} lines > {max_lines}")

    def test_02_server_app_route_contracts(self) -> None:
        code, data = asyncio.run(_call_asgi(server.app, "GET", "/health"))
        self.assertEqual(code, 200)
        self.assertEqual(data.get("status"), "ok")

        # Internal endpoint rejects non-local IP with 403
        code_ext, _ = asyncio.run(
            _call_asgi(server.app, "GET", "/_internal/delegate/tasks", client=("8.8.8.8", 5555))
        )
        self.assertEqual(code_ext, 403)

        # Internal endpoint rejects missing bearer when BEARER_TOKEN set
        with mock.patch.object(server, "BEARER_TOKEN", "unit-test-secret"):
            code_unauth, _ = asyncio.run(_call_asgi(server.app, "GET", "/_internal/delegate/tasks"))
            self.assertEqual(code_unauth, 401)
            code_ok, ok_data = asyncio.run(
                _call_asgi(
                    server.app,
                    "GET",
                    "/_internal/delegate/tasks",
                    headers=[(b"authorization", b"Bearer unit-test-secret")],
                )
            )
            self.assertEqual(code_ok, 200)
            self.assertTrue(ok_data.get("ok"))

            # Public route requires auth
            code_pub, _ = asyncio.run(_call_asgi(server.app, "POST", "/mcp", client=("8.8.8.8", 5555)))
            self.assertEqual(code_pub, 401)

    def test_03_delegate_failover_uses_new_account_in_callbacks(self) -> None:
        acc1 = {"id": "acc1", "label": "Primary", "cdp_port": 9222, "app_mention": "WinControl1", "browser_mode": "managed_profile"}
        acc2 = {"id": "acc2", "label": "Backup", "cdp_port": 9233, "app_mention": "WinControl2", "browser_mode": "managed_profile"}
        cfg = {"allowed_roots": [str(BASE_DIR)], "delegate": {"enabled": True, "accounts": [acc1, acc2]}}
        task = {"task_id": "dl_fo_test", "cwd": str(BASE_DIR), "prompt": "hi", "requested_mode": "mcp", "account_id": "auto"}
        gw = _FakeGateway(task)
        args = argparse.Namespace(attach_any=False, max_wait_sec=None, idle_timeout_sec=None, resume_url="", context_file=[])

        opened_ports: list[int] = []
        turn_calls: list[dict] = []

        def fake_open_tab(port, authuser, new_chat=True, browser_mode="managed_profile", force_new_tab=False):
            opened_ports.append(int(port))
            return {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/page"}

        def fake_run_turn(**kwargs):
            turn_calls.append({"ws_url": kwargs["ws_url"], "mention_app": kwargs["mention_app"], "cdp_port": kwargs["cdp_port"]})
            if len(turn_calls) == 1:
                return {"status": "rate_limited", "exit_code": 15, "error": "429", "resolved_model": "Neon"}
            return {"status": "completed", "exit_code": 0, "reply": "backup ok", "raw_reply": "backup ok", "resolved_model": "Neon"}

        with mock.patch.object(delegate_cli, "check_tunnel_online", return_value=(True, "")), \
             mock.patch.object(delegate_cli, "select_account_and_mode", return_value=(acc1, "mcp_duplex", "", "")), \
             mock.patch.object(delegate_cli, "select_failover_account", return_value=acc2), \
             mock.patch.object(delegate_cli, "_ensure_account_chrome", return_value=(True, "ok")), \
             mock.patch.object(delegate_cli.cdp_driver, "open_or_reuse_gemini_tab", side_effect=fake_open_tab), \
             mock.patch.object(delegate_cli.cdp_driver, "run_gemini_web_turn", side_effect=fake_run_turn), \
             mock.patch.object(delegate_cli, "load_config", return_value=cfg):
            rc = delegate_cli._execute_worker_task(args, "dl_fo_test", cfg, gw)

        self.assertEqual(rc, 0)
        self.assertEqual(opened_ports, [9222, 9233], "Failover must open backup account CDP port, not stale primary port")
        self.assertEqual(len(turn_calls), 2)
        self.assertEqual(turn_calls[1]["cdp_port"], 9233)
        self.assertEqual(turn_calls[1]["mention_app"], "WinControl2")
        self.assertEqual(gw.task.get("resolved_account"), "acc2")

    def test_04_tier1_exception_observability(self) -> None:
        # tray_app._log_warn writes formatted warning to stderr
        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            tray_app._log_warn("unit_tag", RuntimeError("boom"))
        self.assertIn("[WARN] unit_tag: RuntimeError: boom", buf.getvalue())

        # bundle_fallback surfaces rollback failure instead of silently reporting rolled_back=True
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "a.txt"
            fp.write_text("orig", encoding="utf-8")
            bad_cp = SimpleNamespace(
                create_checkpoint=lambda *a, **k: ("cp1", {}),
                finalize_checkpoint=lambda *a, **k: None,
                restore_checkpoint=lambda *a, **k: (_ for _ in ()).throw(OSError("restore denied")),
            )
            call_n = {"n": 0}
            real_write = bundle_fallback.checkpoints._atomic_write_bytes

            def fail_second(p, data, retries=3):
                call_n["n"] += 1
                if call_n["n"] == 2:
                    raise OSError("disk full")
                return real_write(p, data, retries=retries)

            with mock.patch.object(bundle_fallback.checkpoints, "_atomic_write_bytes", side_effect=fail_second):
                res = bundle_fallback.apply_bundle_changes_safely(
                    file_blocks=[("a.txt", "one"), ("b.txt", "two")],
                    cwd=Path(td),
                    checkpoint_store=bad_cp,
                    allow_write=[],
                    forbid_write=[],
                    verify_cmd="",
                    writes_paused=False,
                    security_profile="L1",
                )
            self.assertFalse(res["ok"])
            self.assertFalse(res["rolled_back"])
            self.assertIn("部分回滚失败", res["error"])
            self.assertIn("cp1", res["error"])

        # server._request_desktop_approval logs warning when approval JSON is malformed
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(server, "APPROVAL_DIR", Path(td)), \
                 mock.patch.object(server.fs_atomic, "atomic_write_json", side_effect=lambda p, d, **k: Path(p).write_text("{bad-json", encoding="utf-8")), \
                 mock.patch.object(server.logger, "warning") as mock_warn:
                ok, reason = server._request_desktop_approval("win_exec", "echo hi", timeout_sec=0.05)
            self.assertFalse(ok)
            self.assertIn("timed out", reason)
            self.assertTrue(any("Approval poll read error" in str(c.args[0]) for c in mock_warn.call_args_list))

    def test_05_gemini_skills_poll_until_semantics(self) -> None:
        # Immediate hit never sleeps
        sleeps: list[float] = []
        val = gemini_skills._poll_until(lambda: "ready", timeout=2.0, sleep_fn=sleeps.append)
        self.assertEqual(val, "ready")
        self.assertEqual(sleeps, [])

        # Backoff until hit
        seq = iter([None, False, "ok"])
        sleeps.clear()
        val2 = gemini_skills._poll_until(lambda: next(seq), timeout=2.0, interval=0.1, max_interval=0.2, sleep_fn=sleeps.append)
        self.assertEqual(val2, "ok")
        self.assertEqual(len(sleeps), 2)
        self.assertAlmostEqual(sleeps[0], 0.1, places=3)
        self.assertAlmostEqual(sleeps[1], 0.125, places=3)

        # ignore_exceptions=True swallows transient errors and succeeds
        tries = {"n": 0}
        def flaky():
            tries["n"] += 1
            if tries["n"] < 2:
                raise RuntimeError("navigating")
            return True
        self.assertTrue(gemini_skills._poll_until(flaky, timeout=1.0, interval=0.02, ignore_exceptions=True, sleep_fn=lambda _: None))

        # ignore_exceptions=False propagates immediately
        with self.assertRaises(RuntimeError):
            gemini_skills._poll_until(lambda: (_ for _ in ()).throw(RuntimeError("fatal")), timeout=1.0, ignore_exceptions=False)


if __name__ == "__main__":
    unittest.main()
