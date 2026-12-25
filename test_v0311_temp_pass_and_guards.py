"""WinControl_MCP v0.3.11 tests: task-scoped temp pass, cross-session collision guard, and Codex anti-CUA skill."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cdp_driver  # noqa: E402
import delegate_cli  # noqa: E402
import task_bus  # noqa: E402


class TestV0311TempPassAndGuards(unittest.TestCase):
    def test_task_bus_active_delegate_cwds_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            tb = task_bus.TaskBus(pathlib.Path(td))
            proj = str(pathlib.Path(td) / "my_project")
            pathlib.Path(proj).mkdir()
            t = tb.create_task(prompt="hello", cwd=proj, host_agent="antigravity")
            tid = t["task_id"]
            self.assertIn(proj, tb.get_active_delegate_cwds())

            # Once completed, temp pass is revoked immediately
            tb.report_task_done(tid, status="completed", summary="done", exit_code=0)
            self.assertNotIn(proj, tb.get_active_delegate_cwds())

    def test_safe_temp_delegate_root_blocks_sensitive_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            proj = pathlib.Path(td) / "demo_repo"
            proj.mkdir()
            self.assertTrue(delegate_cli.is_safe_temp_delegate_root(proj))
        # Drive root, user home root, and system dirs must be rejected
        self.assertFalse(delegate_cli.is_safe_temp_delegate_root(pathlib.Path.home()))
        self.assertFalse(delegate_cli.is_safe_temp_delegate_root(pathlib.Path("C:\\")))
        if pathlib.Path("C:\\Windows").exists():
            self.assertFalse(delegate_cli.is_safe_temp_delegate_root(pathlib.Path("C:\\Windows")))
        codex_dir = pathlib.Path.home() / ".codex"
        if codex_dir.exists():
            self.assertFalse(delegate_cli.is_safe_temp_delegate_root(codex_dir))

    def test_server_effective_allowed_roots_wired_to_temp_pass(self):
        src = "\n".join(
            (ROOT / name).read_text(encoding="utf-8")
            for name in ("server.py", "server_security.py", "server_internal_api.py", "tools_git_fs.py")
        )
        self.assertIn("def _is_safe_temp_delegate_root(", src)
        self.assertIn("TASK_BUS.get_active_delegate_cwds()", src)
        self.assertIn("_is_safe_temp_delegate_root(cp)", src)

    def test_codex_skill_explicitly_forbids_computer_use_and_supports_slash(self):
        sk = delegate_cli._render_unified_skill("codex", ROOT / "wincontrol.bat")
        self.assertIn("computer-use", sk)
        self.assertIn("@oai/sky", sk)
        self.assertIn("$wincontrol", sk)
        self.assertIn("/wincontrol", sk)
        self.assertIn("新聊天", sk)

    def test_cross_session_guard_blocks_foreign_conversation_harvest(self):
        """When the browser tab shows another conversation (e.g. OpenRWR), do not prematurely return it."""
        prompt = '请调用 `win_get_pending_task(task_id="dl_20261216_target_1")` 完成分析'
        states = [
            # Initial probe on blank page
            {
                "readyState": "complete",
                "url": "https://gemini.google.com/u/0/app",
                "conversationId": "",
                "needsLogin": False,
                "hasCaptcha": False,
                "hasInput": True,
                "hasSendBtn": True,
                "sendEnabled": False,
                "isGenerating": False,
                "responseCount": 0,
                "userCount": 0,
                "lastUserQuery": "",
                "lastReply": "",
                "editorTextLen": 0,
                "thinkingTextLen": 0,
                "taskStepCount": 0,
                "hasCopyBtn": False,
                "activeApprovalCard": None,
                "rateLimited": False,
            },
        ]
        # Poll loop sees foreign conversation (OpenRWR) settled, then external_done arrives for our real task
        foreign_st = {
            "readyState": "complete",
            "url": "https://gemini.google.com/u/0/app/0c344572abd7a619",
            "conversationId": "0c344572abd7a619",
            "needsLogin": False,
            "hasCaptcha": False,
            "hasInput": True,
            "hasSendBtn": True,
            "sendEnabled": False,
            "isGenerating": False,
            "responseCount": 1,
            "userCount": 1,
            "lastUserQuery": "继续执行 OpenRWR: Frontline Rifles 五维迭代",
            "lastReply": "已完成 OpenRWR: Frontline Rifles v1.9.63",
            "editorTextLen": 0,
            "thinkingTextLen": 0,
            "taskStepCount": 0,
            "hasCopyBtn": True,
            "activeApprovalCard": None,
            "rateLimited": False,
        }

        class _FakeCDP:
            def __init__(self):
                self.calls = 0

            def send(self, *args, **kwargs):
                return {}

            def eval_js(self, expr, await_promise=False, timeout=5.0):
                self.calls += 1
                if self.calls <= 2:
                    return dict(states[0])
                return dict(foreign_st)

            def close(self):
                pass

        ext_calls = {"n": 0}

        def _poll_ext():
            ext_calls["n"] += 1
            # Let the loop run 6 ticks seeing foreign_st; without the guard it would return OpenRWR on tick 3
            if ext_calls["n"] >= 6:
                return {"status": "completed", "exit_code": 0, "summary": "REAL TRAE REPORT", "report_path": ""}
            return None

        with (
            mock.patch.object(cdp_driver, "_insert_mention_and_prompt", return_value=(True, True, "")),
            mock.patch.object(cdp_driver, "_submit_with_verification", return_value=(True, dict(foreign_st))),
        ):
            res = cdp_driver.run_gemini_web_turn(
                ws_url="ws://127.0.0.1:9223/devtools/page/fake",
                prompt=prompt,
                mention_app="WinControl",
                task_id="dl_20261216_target_1",
                nonce="N999",
                poll_external_done=_poll_ext,
                cdp_factory=lambda _ws: _FakeCDP(),
                sleep_fn=lambda _s: None,
            )

        self.assertEqual(res.get("status"), "completed")
        self.assertTrue(res.get("external_closed"))
        self.assertEqual(res.get("reply"), "REAL TRAE REPORT")


if __name__ == "__main__":
    unittest.main()
