"""Offline regression tests for WinControl_MCP v0.5.0 [Beta] dual-brain closed loop."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import delegate_cli
import loop_bus
import server
import task_bus
import ui_state


async def _asgi_call(app, method: str, path: str, *, body: dict | None = None, headers: list[tuple[bytes, bytes]] | None = None):
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    req_headers = list(headers or [])
    if body is not None:
        req_headers.append((b"content-type", b"application/json"))
    sent_events: list[dict] = []
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        sent_events.append(msg)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path.split("?", 1)[0],
        "raw_path": path.split("?", 1)[0].encode("utf-8"),
        "query_string": (path.split("?", 1)[1] if "?" in path else "").encode("utf-8"),
        "headers": req_headers,
        "client": ("127.0.0.1", 54321),
    }
    await app(scope, receive, send)
    status = next((e["status"] for e in sent_events if e["type"] == "http.response.start"), 500)
    chunks = b"".join(e.get("body", b"") for e in sent_events if e["type"] == "http.response.body")
    try:
        data = json.loads(chunks.decode("utf-8")) if chunks else {}
    except Exception:
        data = {"raw": chunks.decode("utf-8", errors="replace")}
    return status, data


class TestV050BetaLoop(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.bus = loop_bus.LoopBus(self.tmp)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_01_early_exit_and_exit_gate(self) -> None:
        lp = self.bus.create_loop(
            goal="Fix auth bug",
            cwd=str(self.tmp),
            verify_cmd="pytest -q",
            max_rounds=4,
            max_evidence_rounds=2,
        )
        lid = lp["loop_id"]
        # Web claims converged, but local verify fails -> MUST NOT converge
        self.bus.attach_web_step(
            lid,
            task_id="dl_1",
            conversation_url="https://gemini.google.com/app/abcdef123456",
            account_id="acc_1",
            web_verdict="converged",
            web_summary="looks good",
            has_p0=False,
        )
        lp_fail = self.bus.record_local_outcome(
            lid,
            kind="round",
            summary="ran pytest",
            verify_exit_code=1,
            failed_checks=2,
            error_tail="AssertionError: token mismatch",
            local_passed=False,
        )
        self.assertEqual(lp_fail["status"], "active")
        self.assertEqual(lp_fail["round_index"], 1)

        # Round 2 passes verify_exit_code=0 -> early exit even though max_rounds=4
        self.bus.attach_web_step(
            lid,
            task_id="dl_2",
            conversation_url="https://gemini.google.com/app/abcdef123456",
            account_id="acc_1",
            web_verdict="converged",
            web_summary="verified",
            has_p0=False,
        )
        lp_ok = self.bus.record_local_outcome(
            lid,
            kind="round",
            summary="all tests pass",
            verify_exit_code=0,
            failed_checks=0,
            local_passed=True,
        )
        self.assertEqual(lp_ok["status"], "converged")
        self.assertEqual(lp_ok["verification_mode"], "verified_exit_0")
        self.assertEqual(lp_ok["round_index"], 2)

        # Without verify_cmd -> consensus_only
        lp2 = self.bus.create_loop(goal="Review design", cwd=str(self.tmp), verify_cmd="", max_rounds=3)
        self.bus.attach_web_step(lp2["loop_id"], task_id="dl_a", conversation_url="https://gemini.google.com/app/zzzz111111", web_verdict="converged")
        lp2_done = self.bus.record_local_outcome(lp2["loop_id"], kind="round", summary="agreed", local_passed=True)
        self.assertEqual(lp2_done["status"], "converged")
        self.assertEqual(lp2_done["verification_mode"], "consensus_only")

    def test_02_stagnation_oscillation_and_budgets(self) -> None:
        # Consecutive identical normalized error (timestamps/line numbers differ) -> halted_stagnant
        lp = self.bus.create_loop(goal="Debug crash", cwd=str(self.tmp), verify_cmd="py test.py", max_rounds=5)
        lid = lp["loop_id"]
        self.bus.attach_web_step(lid, task_id="t1", conversation_url="https://gemini.google.com/app/conv00001")
        self.bus.record_local_outcome(
            lid, kind="round", verify_exit_code=1, failed_checks=2,
            error_tail="2026-12-24 09:00:01 file.py:12:5 ValueError: bad key 0xdeadbeef",
        )
        self.bus.attach_web_step(lid, task_id="t2", conversation_url="https://gemini.google.com/app/conv00001")
        lp_st = self.bus.record_local_outcome(
            lid, kind="round", verify_exit_code=1, failed_checks=2,
            error_tail="2026-12-24 09:05:44 file.py:98:1 ValueError: bad key 0xcafebabe",
        )
        self.assertEqual(lp_st["status"], "halted_stagnant")

        # k-2 oscillation -> halted_stagnant
        lp_osc = self.bus.create_loop(goal="Osc", cwd=str(self.tmp), verify_cmd="py test.py", max_rounds=6)
        oid = lp_osc["loop_id"]
        self.bus.attach_web_step(oid, task_id="o1", conversation_url="https://gemini.google.com/app/conv00002")
        self.bus.record_local_outcome(oid, kind="round", files_changed=["a.py"], verify_exit_code=1, failed_checks=2, error_tail="ErrA")
        self.bus.attach_web_step(oid, task_id="o2", conversation_url="https://gemini.google.com/app/conv00002")
        self.bus.record_local_outcome(oid, kind="round", files_changed=["b.py"], verify_exit_code=1, failed_checks=1, error_tail="ErrB")
        self.bus.attach_web_step(oid, task_id="o3", conversation_url="https://gemini.google.com/app/conv00002")
        lp_o3 = self.bus.record_local_outcome(oid, kind="round", files_changed=["a.py"], verify_exit_code=1, failed_checks=2, error_tail="ErrA")
        self.assertEqual(lp_o3["status"], "halted_stagnant")

        # Evidence rounds do not consume round_index, but max_evidence_rounds halts loop
        lp_ev = self.bus.create_loop(goal="Need logs", cwd=str(self.tmp), max_rounds=3, max_evidence_rounds=1)
        eid = lp_ev["loop_id"]
        self.bus.attach_web_step(eid, task_id="e1", conversation_url="https://gemini.google.com/app/conv00003", web_verdict="need_evidence")
        lp_e1 = self.bus.record_local_outcome(eid, kind="evidence", summary="provided log")
        self.assertEqual(lp_e1["round_index"], 0)
        self.assertEqual(lp_e1["evidence_index"], 1)
        self.assertEqual(lp_e1["status"], "halted_max_rounds")

    def test_03_session_lock_envelope_fallback_and_resume(self) -> None:
        # Malformed or missing envelope fails safe to continue
        env1 = loop_bus.parse_web_loop_envelope("plain text without json")
        self.assertEqual(env1["web_verdict"], "continue")
        self.assertTrue(env1["parse_fallback"])
        env2 = loop_bus.parse_web_loop_envelope("```wincontrol-loop\n{broken\n```")
        self.assertEqual(env2["web_verdict"], "continue")
        self.assertTrue(env2["parse_fallback"])
        env3 = loop_bus.parse_web_loop_envelope(
            'done\n```wincontrol-loop\n{"verdict":"converged","has_p0":false,"summary":"ok","next_actions":[],"need_files":[]}\n```'
        )
        self.assertEqual(env3["web_verdict"], "converged")
        self.assertFalse(env3["parse_fallback"])

        # Mismatched conversation_url -> halted_session_lost
        lp = self.bus.create_loop(goal="Session lock", cwd=str(self.tmp))
        lid = lp["loop_id"]
        self.bus.attach_web_step(lid, task_id="s1", conversation_url="https://gemini.google.com/app/orig111111")
        lp_lost = self.bus.attach_web_step(lid, task_id="s2", conversation_url="https://gemini.google.com/app/diff222222")
        self.assertEqual(lp_lost["status"], "halted_session_lost")

        # halted_needs_human -> resume keeps round count & URL
        lp_h = self.bus.create_loop(goal="Human gate", cwd=str(self.tmp), max_rounds=3)
        hid = lp_h["loop_id"]
        self.bus.attach_web_step(hid, task_id="h1", conversation_url="https://gemini.google.com/app/hum333333")
        self.bus.record_local_outcome(hid, kind="round", summary="r1", verify_exit_code=1, error_tail="err1")
        self.bus.mark_halted_needs_human(hid, task_id="h2", reason="captcha")
        ok_r, _, lp_res = self.bus.resume_loop(hid)
        self.assertTrue(ok_r)
        self.assertEqual(lp_res["status"], "active")
        self.assertEqual(lp_res["round_index"], 1)
        self.assertEqual(lp_res["conversation_url"], "https://gemini.google.com/app/hum333333")

        # Compact view strictly <= 4KB
        view = loop_bus.build_compact_loop_view(lp_res)
        self.assertLessEqual(len(json.dumps(view, ensure_ascii=False).encode("utf-8")), 4096)

    def test_04_server_gate_and_readonly_loop_guard(self) -> None:
        auth_hdr = [(b"authorization", f"Bearer {server.BEARER_TOKEN}".encode("latin-1"))] if server.BEARER_TOKEN else []
        with mock.patch.object(server, "_is_delegate_enabled", return_value=True), \
             mock.patch.object(server, "_is_beta_loop_enabled", return_value=False):
            st, data = asyncio.run(_asgi_call(server.app, "POST", "/_internal/loop/create", body={"goal": "x"}, headers=auth_hdr))
            self.assertEqual(st, 403)
            self.assertEqual(data.get("error"), "beta_loop_disabled")

        # Scoped web_readonly guard blocks mutating/exec tools inside active loop cwd, NOT outside
        ws_a = self.tmp / "repo_a"
        ws_b = self.tmp / "repo_b"
        ws_a.mkdir()
        ws_b.mkdir()
        (ws_a / "f.py").write_text("x = 1\n", encoding="utf-8")
        (ws_b / "g.py").write_text("y = 2\n", encoding="utf-8")

        tb = task_bus.TaskBus(self.tmp / "rt_tb")
        t = tb.create_task(prompt="p", cwd=str(ws_a), loop_id="lp_x", loop_readonly=True)
        tb.update_task(t["task_id"], status="running")
        prev_prof_cache = dict(server._PROFILE_CACHE)
        try:
            with mock.patch.object(server, "TASK_BUS", tb):
                with mock.patch.object(server, "_effective_allowed_roots", return_value=[ws_a, ws_b]):
                    self.assertIn("web_readonly", server._check_readonly_loop_guard("win_edit", ws_a / "f.py"))
                    self.assertIn("web_readonly", server._check_readonly_loop_guard("win_exec", ws_a))
                    self.assertEqual(server._check_readonly_loop_guard("win_edit", ws_b / "g.py"), "")
                    self.assertIn("web_readonly", server.win_write(str(ws_a / "n.py"), "hi"))
                    self.assertIn("web_readonly", server.win_exec(command="echo hi", cwd=str(ws_a)))
                    self.assertIn("web_readonly", server.win_run_python("print(1)", cwd=str(ws_a)))
                    self.assertIn("web_readonly", server.win_fs(action="mkdir", path=str(ws_a / "sub")))
                    # Read-only win_read still works!
                    read_out = server.win_read(str(ws_a / "f.py"))
                    self.assertIn("x = 1", read_out)
        finally:
            with server._PROFILE_CACHE_LOCK:
                server._PROFILE_CACHE.clear()
                server._PROFILE_CACHE.update(prev_prof_cache)

        # Guard releases automatically once Web turn completes
        tb.report_task_done(t["task_id"], status="completed", summary="done")
        with mock.patch.object(server, "TASK_BUS", tb):
            self.assertEqual(server._check_readonly_loop_guard("win_edit", ws_a / "f.py"), "")

    def test_05_beta_skill_triggers_isolation_and_ui_badge(self) -> None:
        self.assertEqual(delegate_cli.loop_trigger_syntax_for_agent("codex"), "$wincontrol-loop")
        for ag in ("antigravity", "claude", "trae", "workbuddy"):
            self.assertEqual(delegate_cli.loop_trigger_syntax_for_agent(ag), "/wincontrol-loop")

        # Isolated install/uninstall touches ONLY wincontrol-loop/, never wincontrol/
        fake_root = self.tmp / "skills_root"
        main_skill = fake_root / "wincontrol" / "SKILL.md"
        main_skill.parent.mkdir(parents=True)
        main_skill.write_text("main skill intact\n", encoding="utf-8")
        cli_bat = BASE_DIR / "wincontrol.bat"
        with mock.patch.object(delegate_cli, "global_rule_target", return_value=(fake_root, main_skill)):
            res_in = delegate_cli.install_beta_loop_skill("antigravity", cli_bat, scope="global")
            self.assertTrue(res_in["ok"])
            self.assertTrue((fake_root / "wincontrol-loop" / "SKILL.md").is_file())
            self.assertEqual(main_skill.read_text(encoding="utf-8"), "main skill intact\n")
            res_un = delegate_cli.uninstall_beta_loop_skill("antigravity", scope="global")
            self.assertTrue(res_un["removed"])
            self.assertFalse((fake_root / "wincontrol-loop").exists())
            self.assertTrue(main_skill.is_file())

        # UI activity stream renders Beta loop badge
        feed = ui_state.build_unified_activity_feed(
            {"delegate": {"accounts": []}},
            {},
            {"tasks": [{"task_id": "dl_1", "loop_id": "lp_9", "status": "completed", "host_agent": "antigravity", "prompt_preview": "loop task", "updated_at": 100.0}]},
            loops_snap={"loops": [{"loop_id": "lp_9", "round_label": "2/3", "status": "waiting_local", "status_zh": "等待本地"}]},
        )
        self.assertTrue(any("Beta 闭环 · R2/3" in it["badge"] for it in feed))


if __name__ == "__main__":
    unittest.main()
