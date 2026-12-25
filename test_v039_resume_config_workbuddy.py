"""WinControl_MCP v0.3.9 regression & compliance test suite.

Covers:
1. Phase 1 fixes: worktree_iso (prune/gpgsign/committed patch), cdp_driver (Enter text, DOM diag, resume_existing baseline/mismatch),
   delegate_cli (send_not_submitted cold-retry gates, harvest nonce, allowed_roots precheck).
2. Phase 2: /wincontrol-resume dual-skill management + cmd_resume + strictly read-only redacted `config list/get`.
3. Phase 3: WorkBuddy 5th global host (zero intrusion, no workbuddy.json) + TRAE 4 reinforcements + UI/static parity.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import cdp_driver
import delegate_cli
import ui_state
import worktree_iso


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "a.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


class TestV039Phase1Hardening(unittest.TestCase):
    def test_worktree_orphan_branch_cleanup_and_committed_patch_abort(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wc_v039_wt_") as td:
            root = Path(td)
            repo = root / "repo"
            wt_base = root / "wt_base"
            _init_git_repo(repo)

            # Create an orphan branch with the same task_id beforehand
            subprocess.run(["git", "branch", "wincontrol/t_orphan"], cwd=str(repo), check=True, capture_output=True)
            info = worktree_iso.create_isolated_worktree(repo, "t_orphan", base_dir=wt_base)
            self.assertTrue(info.worktree_path.is_dir())
            self.assertTrue(worktree_iso.is_worktree_clean(info))

            # Commit a change inside worktree, then call abort_and_preserve_patch
            (info.worktree_path / "a.txt").write_text("hello\nworld\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.txt"], cwd=str(info.worktree_path), check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", "inner"],
                cwd=str(info.worktree_path),
                check=True,
                capture_output=True,
            )
            self.assertFalse(worktree_iso.is_worktree_clean(info))
            reports_dir = root / "reports"
            saved = worktree_iso.abort_and_preserve_patch(info, "t_orphan", reports_dir)
            self.assertTrue(saved and Path(saved).is_file())
            self.assertIn("+world", Path(saved).read_text(encoding="utf-8"))
            self.assertFalse(info.worktree_path.exists())

    def test_worktree_finalize_uses_no_gpgsign_and_no_verify(self) -> None:
        src = (BASE_DIR / "worktree_iso.py").read_text(encoding="utf-8")
        self.assertIn("commit.gpgsign=false", src)
        self.assertIn("--no-verify", src)

    def test_cdp_press_key_enter_includes_cr_text_only_for_enter(self) -> None:
        sent: list[tuple[str, dict]] = []

        class _DummyCdp(cdp_driver.CdpClient):
            def __init__(self) -> None:
                pass

            def send(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
                sent.append((method, dict(params or {})))
                return {}

        c = _DummyCdp()
        c.press_key("Enter", "Enter", 13)
        c.press_key("Escape", "Escape", 27)
        self.assertEqual(sent[0][1].get("type"), "keyDown")
        self.assertEqual(sent[0][1].get("text"), "\r")
        self.assertEqual(sent[0][1].get("unmodifiedText"), "\r")
        self.assertNotIn("text", sent[1][1])
        self.assertNotIn("text", sent[2][1])

    def test_cdp_resume_existing_rejects_mismatched_conversation_id(self) -> None:
        class _FakeCdp:
            def send(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
                return {}

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 10.0):
                return {
                    "hasInput": True,
                    "readyState": "complete",
                    "url": "https://gemini.google.com/app/other999",
                    "conversationId": "other999",
                    "responseCount": 1,
                    "userCount": 1,
                    "lastReply": "old reply",
                    "isGenerating": False,
                }

            def close(self) -> None:
                pass

        res = cdp_driver.run_gemini_web_turn(
            ws_url="ws://dummy",
            prompt="follow up",
            nonce="N1",
            resume_existing=True,
            expected_conversation_id="target123",
            cdp_factory=lambda _: _FakeCdp(),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res.get("error_code"), "resume_conversation_mismatch")

    def test_cdp_resume_existing_skips_baseline_reply_and_captures_new(self) -> None:
        probes = [
            # init ready hit 1 & 2
            {"hasInput": True, "readyState": "complete", "url": "https://gemini.google.com/app/abc123", "conversationId": "abc123", "responseCount": 1, "userCount": 1, "lastReply": "OLD_TURN_REPLY", "isGenerating": False},
            {"hasInput": True, "readyState": "complete", "url": "https://gemini.google.com/app/abc123", "conversationId": "abc123", "responseCount": 1, "userCount": 1, "lastReply": "OLD_TURN_REPLY", "isGenerating": False},
            # submit verification: editor cleared
            {"hasInput": True, "readyState": "complete", "url": "https://gemini.google.com/app/abc123", "conversationId": "abc123", "responseCount": 1, "userCount": 2, "editorTextLen": 0, "lastReply": "OLD_TURN_REPLY", "isGenerating": False},
            # watchdog still sees old reply first -> must NOT complete on OLD_TURN_REPLY
            {"hasInput": True, "readyState": "complete", "url": "https://gemini.google.com/app/abc123", "conversationId": "abc123", "responseCount": 1, "userCount": 2, "lastReply": "OLD_TURN_REPLY", "isGenerating": False},
            # then new reply arrives with nonce
            {"hasInput": True, "readyState": "complete", "url": "https://gemini.google.com/app/abc123", "conversationId": "abc123", "responseCount": 2, "userCount": 2, "lastReply": "[[[WC_RESULT_N42]]]NEW_FOLLOWUP_ANSWER[[[END_WC_RESULT_N42]]]", "isGenerating": False},
        ]
        idx = {"i": 0}

        class _FakeCdp:
            def send(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
                return {}

            def mouse_click(self, x: float, y: float) -> None:
                pass

            def insert_text(self, text: str) -> None:
                pass

            def press_key(self, key: str, code: str = "", windows_vk: int = 0) -> None:
                pass

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 10.0):
                if "ql-editor" in expr and "el.focus()" in expr and "getBoundingClientRect" in expr:
                    return {"x": 100, "y": 100}
                if "const sels =" in expr and "disabled" in expr:
                    return {"x": 200, "y": 200, "disabled": False}
                i = min(idx["i"], len(probes) - 1)
                idx["i"] += 1
                return probes[i]

            def close(self) -> None:
                pass

        res = cdp_driver.run_gemini_web_turn(
            ws_url="ws://dummy",
            prompt="follow up question",
            nonce="N42",
            resume_existing=True,
            expected_conversation_id="abc123",
            cdp_factory=lambda _: _FakeCdp(),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["reply"], "NEW_FOLLOWUP_ANSWER")

    def test_self_heal_send_not_submitted_cold_retry_and_gates(self) -> None:
        strategy = {
            "ui_mode": "task",
            "thinking_level": "",
            "fallback_chat_thinking_level": "high",
            "max_wait_sec": 300.0,
            "idle_timeout_sec": 120.0,
            "task_cooldown_sec": 0,
            "chat_cooldown_sec": 0,
            "allow_task_escalation": True,
            "allow_chat_fallback": True,
            "ui_mode_fallback_reason": "",
        }
        calls: list[bool] = []

        def _open(force_new: bool) -> dict:
            calls.append(force_new)
            return {"webSocketDebuggerUrl": f"ws://tab/{len(calls)}"}

        turns = [
            {"status": "failed", "error_code": "send_not_submitted", "resolved_ui_mode": "task"},
            {"status": "completed", "reply": "ok after cold retry", "resolved_ui_mode": "task"},
        ]

        def _run(**kwargs) -> dict:
            return turns.pop(0)

        res = delegate_cli._run_turn_with_self_heal(
            acc_id="acc1",
            strategy=strategy,
            model_cands=["Neon"],
            open_tab_fn=_open,
            run_turn_fn=_run,
            set_cooldown_fn=lambda *a: None,
            is_resume=False,
            can_retry_send_not_submitted_fn=lambda: True,
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["mode_escalated_reason"], "send_not_submitted_cold_retry")
        self.assertEqual(calls, [False, True])

        # When gate denies (e.g., gateway already received call) or is_resume=True -> MUST NOT retry
        calls2: list[bool] = []
        res_no = delegate_cli._run_turn_with_self_heal(
            acc_id="acc1",
            strategy=strategy,
            model_cands=["Neon"],
            open_tab_fn=lambda fn: (calls2.append(fn) or {"webSocketDebuggerUrl": "ws://t"}),
            run_turn_fn=lambda **kw: {"status": "failed", "error_code": "send_not_submitted", "resolved_ui_mode": "task"},
            set_cooldown_fn=lambda *a: None,
            is_resume=False,
            can_retry_send_not_submitted_fn=lambda: False,
        )
        self.assertEqual(res_no["status"], "failed")
        self.assertEqual(len(calls2), 1)


class TestV039Phase2ConfigAndResume(unittest.TestCase):
    def test_config_list_get_strictly_redacted_and_read_only(self) -> None:
        fake_cfg = {
            "bearer_token": "SUPER_SECRET_BEARER_12345",
            "cloudflare_tunnel_token": "CF_SECRET_TOKEN_99999",
            "vision_api_key": "SK_VISION_SECRET_777",
            "client_aliases": {"secret_id": "MySecretAlias"},
            "allowed_roots": ["D:\\Google\\Workspace"],
            "mcp_port": 8767,
            "delegate": {
                "enabled": True,
                "default_session_preset": "task_neon",
                "accounts": [
                    {"id": "deancyla", "label": "deancyla", "cdp_port": 9223, "custom_secret": "HIDDEN_VAL"},
                ],
            },
        }
        with mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg):
            # 1. config list -> must redact all secrets
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = delegate_cli.main(["config", "list", "--format", "json"])
            self.assertEqual(rc, 0)
            out_s = buf.getvalue()
            for leaked in ("SUPER_SECRET_BEARER_12345", "CF_SECRET_TOKEN_99999", "SK_VISION_SECRET_777", "MySecretAlias", "HIDDEN_VAL"):
                self.assertNotIn(leaked, out_s)
            data = json.loads(out_s)
            self.assertTrue(data["read_only"])
            self.assertEqual(data["config"]["bearer_token"], "***REDACTED***")
            self.assertEqual(data["config"]["delegate"]["accounts"][0]["custom_secret"], "***REDACTED***")

            # 2. config get with alias & nested account id
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = delegate_cli.main(["config", "get", "preset", "--format", "json"])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["value"], "task_neon")

            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = delegate_cli.main(["config", "get", "delegate.accounts.deancyla.cdp_port", "--format", "json"])
            self.assertEqual(rc3, 0)
            self.assertEqual(json.loads(buf3.getvalue())["value"], 9223)

            # 3. missing key -> exit 2 with did_you_mean
            buf4 = io.StringIO()
            with redirect_stdout(buf4):
                rc4 = delegate_cli.main(["config", "get", "allowed_root", "--format", "json"])
            self.assertEqual(rc4, 2)
            d4 = json.loads(buf4.getvalue())
            self.assertIn("allowed_roots", d4.get("did_you_mean", []))

        # 4. Ensure `config set` does not exist in parser
        parser = delegate_cli.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["config", "set", "mcp_port", "9999"])

    def test_harvest_passes_task_nonce(self) -> None:
        captured: dict = {}
        fake_task = {
            "task_id": "dl_test_1",
            "conversation_url": "https://gemini.google.com/app/conv777",
            "resolved_account": "deancyla",
            "nonce": "NONCE_XYZ",
            "summary": "",
        }
        fake_cfg = {"delegate": {"accounts": [{"id": "deancyla", "cdp_port": 9223}]}}

        class _FakeGw:
            def __init__(self, cfg):
                pass

            def get_task(self, tid):
                return True, {"task": fake_task, "report": {"ok": True, "task_id": tid, "reply": "CLEAN"}}

            def report_done(self, payload):
                return True, {}

        def _fake_harvest(**kwargs):
            captured.update(kwargs)
            return {"ok": True, "status": "completed", "exit_code": 0, "reply": "CLEAN", "raw_reply": "CLEAN"}

        with (
            mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg),
            mock.patch.object(delegate_cli, "GatewayClient", _FakeGw),
            mock.patch.object(cdp_driver, "launch_account_chrome", return_value=(True, "ok")),
            mock.patch.object(cdp_driver, "open_or_attach_conversation_tab", return_value={"webSocketDebuggerUrl": "ws://x"}),
            mock.patch.object(cdp_driver, "harvest_gemini_conversation", side_effect=_fake_harvest),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = delegate_cli.main(["harvest", "dl_test_1", "--format", "json"])
            self.assertEqual(rc, 0)
            self.assertEqual(captured.get("nonce"), "NONCE_XYZ")


class TestV039Phase3WorkBuddyAndTraeDualSkills(unittest.TestCase):
    def test_workbuddy_global_dual_skill_zero_intrusion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wc_v039_wb_") as td:
            wb_home = Path(td) / ".workbuddy"
            wb_home.mkdir(parents=True)
            # Plant simulated WorkBuddy internal files that must NEVER be touched
            internal_store = wb_home / "buddy-skill-store"
            internal_store.mkdir()
            store_marker = internal_store / "state.json"
            store_marker.write_text('{"keep": true}', encoding="utf-8")
            creds = wb_home / "credentials"
            creds.write_text("do-not-touch", encoding="utf-8")

            with (
                mock.patch.dict(os.environ, {"WORKBUDDY_HOME": str(wb_home)}),
                mock.patch.object(delegate_cli, "CONFIG_PATH", Path(td) / "no_cfg.json"),
                mock.patch.object(delegate_cli, "HOST_VERIFY_PATH", Path(td) / "verify.json"),
            ):
                self.assertTrue(delegate_cli.detect_host_installed("workbuddy"))
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = delegate_cli.main(["install-rule", "--agent", "workbuddy", "--scope", "global", "--format", "json"])
                self.assertEqual(rc, 0)

                main_skill = wb_home / "skills" / "wincontrol" / "SKILL.md"
                resume_skill = wb_home / "skills" / "wincontrol-resume" / "SKILL.md"
                self.assertTrue(main_skill.is_file())
                self.assertTrue(resume_skill.is_file())
                # Never generate workbuddy.json
                self.assertFalse((wb_home / "skills" / "wincontrol" / "workbuddy.json").exists())
                self.assertFalse((wb_home / "skills" / "wincontrol-resume" / "workbuddy.json").exists())

                m_txt = main_skill.read_text(encoding="utf-8")
                self.assertIn('display_name: "WinControl 省额委派"', m_txt)
                self.assertIn("~/WorkBuddy/<timestamp>", m_txt)
                self.assertIn("config get allowed_roots", m_txt)

                # Scan & summarize should discover WorkBuddy as 5th global row
                hosts = delegate_cli.scan_connected_hosts({})
                wb_entries = [h for h in hosts if h["agent"] == "workbuddy" and h["scope"] == "global"]
                self.assertEqual(len(wb_entries), 1)
                self.assertTrue(wb_entries[0]["valid"])
                self.assertFalse(wb_entries[0]["needs_upgrade"])

                summ = ui_state.summarize_local_agents(hosts)
                self.assertIn("workbuddy", summ["global_rows"])
                self.assertTrue(summ["global_rows"]["workbuddy"]["connected"])

                # Deleting companion resume skill should trigger needs_upgrade
                resume_skill.unlink()
                hosts_after = delegate_cli.scan_connected_hosts({})
                wb_after = [h for h in hosts_after if h["agent"] == "workbuddy" and h["scope"] == "global"][0]
                self.assertTrue(wb_after["needs_upgrade"])

                # Re-install then uninstall cleanly
                with redirect_stdout(io.StringIO()):
                    delegate_cli.main(["install-rule", "--agent", "workbuddy", "--scope", "global", "--format", "json"])
                    rc_u = delegate_cli.main(["uninstall-rule", "--agent", "workbuddy", "--scope", "global", "--format", "json"])
                self.assertEqual(rc_u, 0)
                self.assertFalse(main_skill.exists())
                self.assertFalse(resume_skill.exists())
                # Internal files untouched
                self.assertEqual(store_marker.read_text(encoding="utf-8"), '{"keep": true}')
                self.assertEqual(creds.read_text(encoding="utf-8"), "do-not-touch")

    def test_trae_project_dual_skill_and_4_reinforcements(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wc_v039_trae_") as td:
            proj = Path(td) / "my_proj"
            proj.mkdir()
            with mock.patch.object(delegate_cli, "CONFIG_PATH", Path(td) / "no_cfg.json"):
                with redirect_stdout(io.StringIO()):
                    rc = delegate_cli.main([
                        "install-rule", "--agent", "trae", "--scope", "project", "--target", str(proj), "--format", "json"
                    ])
                self.assertEqual(rc, 0)
                s1 = proj / ".trae" / "skills" / "wincontrol" / "SKILL.md"
                s2 = proj / ".trae" / "skills" / "wincontrol-resume" / "SKILL.md"
                self.assertTrue(s1.is_file())
                self.assertTrue(s2.is_file())
                txt = s1.read_text(encoding="utf-8")
                self.assertIn("git cherry-pick", txt)
                self.assertIn("cmd 或 Git Bash", txt)
                self.assertIn("/wincontrol-resume", txt)
                self.assertIn("纯只读代码审查", txt)

                with redirect_stdout(io.StringIO()):
                    rc_u = delegate_cli.main([
                        "uninstall-rule", "--agent", "trae", "--scope", "project", "--target", str(proj), "--format", "json"
                    ])
                self.assertEqual(rc_u, 0)
                self.assertFalse(s1.exists())
                self.assertFalse(s2.exists())

    def test_tray_app_static_workbuddy_and_ui_invariants(self) -> None:
        src = "\n".join(
            (BASE_DIR / fn).read_text(encoding="utf-8")
            for fn in ("tray_app.py", "qt_tab_control.py", "qt_tab_accounts.py", "qt_tab_settings.py")
        )
        self.assertIn('("workbuddy", "WorkBuddy"', src)
        self.assertTrue(
            (f"WinControl MCP 控制台 v{delegate_cli.APP_VERSION}" in src)
            or ("WinControl MCP 控制台 v{delegate_cli.APP_VERSION}" in src),
            "Missing window title version invariant",
        )
        self.assertNotIn("SetWindowLongW(hwnd, GWL_EXSTYLE", src)


if __name__ == "__main__":
    unittest.main()
