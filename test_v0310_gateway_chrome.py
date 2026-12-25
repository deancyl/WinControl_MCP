"""WinControl_MCP v0.3.10 regression tests: gateway-delegated Chrome launch & early-exit diagnostics."""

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


class _FakeProc:
    def __init__(self, rc: int | None):
        self._rc = rc

    def poll(self):
        return self._rc


class TestV0310GatewayChrome(unittest.TestCase):
    def test_launch_chrome_fast_fails_on_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as td:
            acc = {"id": "acc_test", "cdp_port": 19223, "browser_mode": "managed_profile", "user_data_dir": td}
            with (
                mock.patch.object(cdp_driver, "find_chrome_executable", return_value="chrome.exe"),
                mock.patch.object(cdp_driver, "is_cdp_reachable", return_value=(False, None)),
                mock.patch.object(cdp_driver.subprocess, "Popen", return_value=_FakeProc(1)),
                mock.patch.object(cdp_driver.time, "sleep", return_value=None),
            ):
                t_vals = [100.0, 100.1, 100.2, 100.9, 101.0, 102.0]
                idx = {"i": 0}

                def _fake_time():
                    i = min(idx["i"], len(t_vals) - 1)
                    idx["i"] += 1
                    return t_vals[i]

                with mock.patch.object(cdp_driver.time, "time", side_effect=_fake_time):
                    ok, msg = cdp_driver.launch_account_chrome(acc, visible=False)
            self.assertFalse(ok)
            self.assertIn("exit=1", msg)
            self.assertIn("沙箱", msg)

    def test_launch_chrome_fast_fails_on_zero_exit_without_cdp(self):
        with tempfile.TemporaryDirectory() as td:
            acc = {"id": "acc_test0", "cdp_port": 19224, "browser_mode": "managed_profile", "user_data_dir": td}
            with (
                mock.patch.object(cdp_driver, "find_chrome_executable", return_value="chrome.exe"),
                mock.patch.object(cdp_driver, "is_cdp_reachable", return_value=(False, None)),
                mock.patch.object(cdp_driver.subprocess, "Popen", return_value=_FakeProc(0)),
                mock.patch.object(cdp_driver.time, "sleep", return_value=None),
            ):
                t_vals = [100.0, 100.1, 100.2, 102.5, 103.0]
                idx = {"i": 0}

                def _fake_time():
                    i = min(idx["i"], len(t_vals) - 1)
                    idx["i"] += 1
                    return t_vals[i]

                with mock.patch.object(cdp_driver.time, "time", side_effect=_fake_time):
                    ok, msg = cdp_driver.launch_account_chrome(acc, visible=False)
            self.assertFalse(ok)
            self.assertIn("exit=0", msg)

    def test_launch_chrome_retries_without_breakaway_on_oserror(self):
        with tempfile.TemporaryDirectory() as td:
            acc = {"id": "acc_brk", "cdp_port": 19225, "browser_mode": "managed_profile", "user_data_dir": td}
            calls: list[dict] = []

            def _popen_side_effect(cmd, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    raise OSError("Access denied for CREATE_BREAKAWAY_FROM_JOB")
                return _FakeProc(None)

            cdp_seq = [(False, None), (True, {"Browser": "Chrome"})]
            with (
                mock.patch.object(cdp_driver, "find_chrome_executable", return_value="chrome.exe"),
                mock.patch.object(cdp_driver, "is_cdp_reachable", side_effect=cdp_seq),
                mock.patch.object(cdp_driver.subprocess, "Popen", side_effect=_popen_side_effect),
            ):
                ok, msg = cdp_driver.launch_account_chrome(acc, visible=False)
            self.assertTrue(ok)
            self.assertEqual(len(calls), 2)
            self.assertIn("启动就绪", msg)

    def test_ensure_account_chrome_short_circuits_when_cdp_running(self):
        gw = mock.MagicMock()
        acc = {"id": "acc_1", "cdp_port": 9223}
        with (
            mock.patch.object(cdp_driver, "is_cdp_reachable", return_value=(True, {})),
            mock.patch.object(cdp_driver, "launch_account_chrome") as m_local,
        ):
            ok, msg = delegate_cli._ensure_account_chrome(gw, acc, visible=False)
        self.assertTrue(ok)
        self.assertIn("已运行", msg)
        gw.ensure_chrome.assert_not_called()
        m_local.assert_not_called()

    def test_ensure_account_chrome_prefers_gateway(self):
        gw = mock.MagicMock()
        gw.ensure_chrome.return_value = (True, {"ok": True, "message": "托管 Chrome (CDP:9223) 启动就绪", "via": "gateway"})
        acc = {"id": "acc_67638", "cdp_port": 9223}
        with (
            mock.patch.object(cdp_driver, "is_cdp_reachable", return_value=(False, None)),
            mock.patch.object(cdp_driver, "launch_account_chrome") as m_local,
        ):
            ok, msg = delegate_cli._ensure_account_chrome(gw, acc, visible=False)
        self.assertTrue(ok)
        self.assertIn("[via gateway]", msg)
        gw.ensure_chrome.assert_called_once_with("acc_67638", visible=False)
        m_local.assert_not_called()

    def test_ensure_account_chrome_propagates_authoritative_gateway_failure(self):
        gw = mock.MagicMock()
        gw.ensure_chrome.return_value = (True, {"ok": False, "message": "未找到 Chrome", "via": "gateway"})
        acc = {"id": "acc_67638", "cdp_port": 9223}
        with (
            mock.patch.object(cdp_driver, "is_cdp_reachable", return_value=(False, None)),
            mock.patch.object(cdp_driver, "launch_account_chrome") as m_local,
        ):
            ok, msg = delegate_cli._ensure_account_chrome(gw, acc, visible=False)
        self.assertFalse(ok)
        self.assertIn("[via gateway]", msg)
        m_local.assert_not_called()

    def test_ensure_account_chrome_falls_back_when_gateway_offline(self):
        gw = mock.MagicMock()
        gw.ensure_chrome.return_value = (False, {"error": "Connection refused"})
        acc = {"id": "acc_67638", "cdp_port": 9223}
        with (
            mock.patch.object(cdp_driver, "is_cdp_reachable", return_value=(False, None)),
            mock.patch.object(cdp_driver, "launch_account_chrome", return_value=(True, "local ok")) as m_local,
        ):
            ok, msg = delegate_cli._ensure_account_chrome(gw, acc, visible=False)
        self.assertTrue(ok)
        self.assertEqual(msg, "local ok")
        m_local.assert_called_once()

    def test_server_internal_ensure_chrome_route_is_guarded(self):
        src = "\n".join(
            (ROOT / name).read_text(encoding="utf-8")
            for name in ("server.py", "server_security.py", "server_internal_api.py", "tools_git_fs.py")
        )
        self.assertIn('"/_internal/delegate/ensure_chrome"', src)
        self.assertIn('if path == "/_internal/delegate/ensure_chrome"', src)
        self.assertIn("await _asyncio.to_thread(", src)
        parts = tuple(int(x) for x in delegate_cli.APP_VERSION.split(".")[:2])
        self.assertGreaterEqual(parts, (0, 3))


if __name__ == "__main__":
    unittest.main()
