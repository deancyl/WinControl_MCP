"""Verification test suite for WinControl_MCP v0.5.4 Connection & Tunnel UX redesign.

Covers:
1. Legacy config inference (`cf_token`, `custom_external`, `unconfigured`) + `FORBIDDEN_SCENE_KEYS` + `.runtime` sensitivity guard
2. Smart paste helpers (`extract_cf_token`, `normalize_public_url`)
3. Tailscale JSON parsers (`NeedsLogin`, `Running`, trailing dot, empty `CertDomains`, `AllowFunnel=false/true`, consent URL regex)
4. Quick Tunnel URL & HTTP 429 parser + PID/cmdline isolation (Quick vs Named vs Other)
5. Cloudflare local `config.yml` generation + live `cloudflared.exe tunnel --config <tmp> ingress validate`
6. Watchdog mode gating (`cf_token`/`cf_named_local` enabled; `cf_quick`/`tailscale_funnel`/`custom_external`/`unconfigured` skipped)
7. Headless Qt 6 (`QT_QPA_PLATFORM=offscreen`) UI checks: unconfigured 3-card view, configured view with
   `ent_endpoint.isReadOnly() == True`, Quick Tunnel amber banner, legacy manual config sub-view toggle,
   top bar lamp/button adaptation across modes, and zero WebView2/WebEngine AST check.
"""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import qt_core
import settings_presets
import tunnel_manager


class TestLegacyCompatAndSecurity(unittest.TestCase):
    def test_infer_tunnel_mode_legacy_cf_token(self) -> None:
        cfg = {
            "cloudflare_tunnel_token": "eyJhIjoiYWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXowMTIzNDU2Nzg5In0=",
            "public_url": "https://win.example.com",
        }
        self.assertEqual(tunnel_manager.infer_tunnel_mode(cfg), "cf_token")

    def test_infer_tunnel_mode_legacy_custom_external(self) -> None:
        cfg = {"cloudflare_tunnel_token": "", "public_url": "https://proxy.example.com"}
        self.assertEqual(tunnel_manager.infer_tunnel_mode(cfg), "custom_external")

    def test_infer_tunnel_mode_unconfigured(self) -> None:
        self.assertEqual(tunnel_manager.infer_tunnel_mode({}), "unconfigured")
        self.assertEqual(tunnel_manager.infer_tunnel_mode(None), "unconfigured")

    def test_infer_tunnel_mode_explicit_overrides_legacy(self) -> None:
        for mode in tunnel_manager.VALID_TUNNEL_MODES:
            cfg = {"tunnel_mode": mode, "public_url": "https://x.ts.net", "cloudflare_tunnel_token": "eyJ" + "a" * 50}
            self.assertEqual(tunnel_manager.infer_tunnel_mode(cfg), mode)

    def test_forbidden_scene_keys_protects_tunnel_fields(self) -> None:
        self.assertIn("tunnel_mode", settings_presets.FORBIDDEN_SCENE_KEYS)
        self.assertIn("tunnel_meta", settings_presets.FORBIDDEN_SCENE_KEYS)
        for preset_key, info in settings_presets.SCENE_PRESETS.items():
            overlap = set(info["values"].keys()) & set(settings_presets.FORBIDDEN_SCENE_KEYS)
            self.assertEqual(overlap, set(), f"Scene preset {preset_key} touches forbidden keys: {overlap}")

    def test_server_sensitive_dirs_blocks_runtime(self) -> None:
        src = (BASE_DIR / "server.py").read_text(encoding="utf-8")
        self.assertIn('".runtime"', src)

    def test_no_webview_or_legacy_gui_imports(self) -> None:
        for mod in ("tunnel_manager.py", "qt_tunnel_wizards.py", "tray_app.py", "qt_core.py"):
            src = (BASE_DIR / mod).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=mod)
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module)
            self.assertFalse(
                any("WebEngine" in m or m == "webview" or m.startswith("webview.") for m in imported),
                f"{mod} imports WebEngine/webview: {imported}",
            )


class TestSmartPasteHelpers(unittest.TestCase):
    def test_extract_cf_token_from_service_install_cmd(self) -> None:
        tok = "eyJhIjoiMTIzNDU2Nzg5MGFiY2RlZmdoaWprbG1ub3BxcnN0dXZ3eHl6In0="
        raw = f"cloudflared.exe service install {tok}"
        self.assertEqual(tunnel_manager.extract_cf_token(raw), tok)

    def test_extract_cf_token_from_run_cmd_and_quotes(self) -> None:
        tok = "eyJhIjoiOTg3NjU0MzIxMGFiY2RlZmdoaWprbG1ub3BxcnN0dXZ3eHl6In0="
        self.assertEqual(tunnel_manager.extract_cf_token(f'  cloudflared tunnel run --token "{tok}"  '), tok)
        self.assertEqual(tunnel_manager.extract_cf_token(f"'{tok}'"), tok)
        self.assertEqual(tunnel_manager.extract_cf_token(""), "")

    def test_normalize_public_url(self) -> None:
        self.assertEqual(tunnel_manager.normalize_public_url("https://win.example.com/s/wk_abc/mcp"), "https://win.example.com")
        self.assertEqual(tunnel_manager.normalize_public_url("win.example.com/"), "https://win.example.com")
        self.assertEqual(tunnel_manager.normalize_public_url("https://demo.tail1234.ts.net./"), "https://demo.tail1234.ts.net")
        self.assertEqual(tunnel_manager.normalize_public_url("127.0.0.1:8767/health"), "http://127.0.0.1:8767")
        self.assertEqual(tunnel_manager.normalize_public_url("  "), "")


class TestTailscaleParsers(unittest.TestCase):
    def test_parse_tailscale_status_needs_login(self) -> None:
        st = tunnel_manager.parse_tailscale_status_json({
            "BackendState": "NeedsLogin",
            "AuthURL": "https://login.tailscale.com/a/123456",
            "Self": {"DNSName": ""},
            "CurrentTailnet": None,
            "CertDomains": None,
        })
        self.assertFalse(st["running"])
        self.assertTrue(st["needs_login"])
        self.assertEqual(st["auth_url"], "https://login.tailscale.com/a/123456")
        self.assertFalse(st["https_enabled"])

    def test_parse_tailscale_status_running_trailing_dot_and_empty_certs(self) -> None:
        st = tunnel_manager.parse_tailscale_status_json({
            "BackendState": "Running",
            "AuthURL": "",
            "Self": {
                "DNSName": "my-pc.tailc7442.ts.net.",
                "Capabilities": ["https", "funnel"],
            },
            "CurrentTailnet": {"MagicDNSEnabled": True},
            "CertDomains": [],
        })
        self.assertTrue(st["running"])
        self.assertEqual(st["dns_name"], "my-pc.tailc7442.ts.net")
        self.assertTrue(st["magic_dns_enabled"])
        self.assertFalse(st["https_enabled"])
        self.assertTrue(st["has_funnel_cap"])

    def test_parse_tailscale_funnel_allow_false_vs_true(self) -> None:
        # Empty {}
        f0 = tunnel_manager.parse_tailscale_funnel_json({}, bind_port=8767)
        self.assertFalse(f0["configured"])
        self.assertFalse(f0["active"])

        # Tailnet-only serve (AllowFunnel = False)
        f_serve = tunnel_manager.parse_tailscale_funnel_json({
            "Web": {"my-pc.tailc7442.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8767"}}}},
            "AllowFunnel": {"my-pc.tailc7442.ts.net:443": False},
        }, bind_port=8767)
        self.assertTrue(f_serve["configured"])
        self.assertFalse(f_serve["active"])
        self.assertFalse(f_serve["allow_funnel"])

        # Public Funnel active (AllowFunnel = True)
        f_pub = tunnel_manager.parse_tailscale_funnel_json({
            "Web": {"my-pc.tailc7442.ts.net.:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8767"}}}},
            "AllowFunnel": {"my-pc.tailc7442.ts.net.:443": True},
        }, bind_port=8767)
        self.assertTrue(f_pub["active"])
        self.assertEqual(f_pub["public_url"], "https://my-pc.tailc7442.ts.net")

    def test_extract_tailscale_consent_url(self) -> None:
        msg = "Funnel is not enabled on your tailnet. To enable, visit:\n  https://login.tailscale.com/f/funnel?node=n1234567890.\n"
        self.assertEqual(
            tunnel_manager.extract_tailscale_consent_url(msg),
            "https://login.tailscale.com/f/funnel?node=n1234567890",
        )
        self.assertEqual(tunnel_manager.extract_tailscale_consent_url("ok"), "")


class TestQuickTunnelAndProcessIsolation(unittest.TestCase):
    def test_parse_quick_tunnel_log_url_and_reject_api(self) -> None:
        sample = (
            '{"level":"info","message":"Requesting new quick Tunnel on https://api.trycloudflare.com"}\n'
            '{"level":"info","message":"Your quick Tunnel has been created! Visit it at: https://bright-ocean-42.trycloudflare.com"}\n'
        )
        res = tunnel_manager.parse_quick_tunnel_log(sample)
        self.assertFalse(res["rate_limited"])
        self.assertEqual(res["url"], "https://bright-ocean-42.trycloudflare.com")

    def test_parse_quick_tunnel_log_http_429(self) -> None:
        sample = "failed to request quick Tunnel: quick tunnel provisioning failed with status 429"
        res = tunnel_manager.parse_quick_tunnel_log(sample)
        self.assertTrue(res["rate_limited"])
        self.assertEqual(res["url"], "")
        self.assertIn("429", res["error"])

    def test_classify_cloudflared_cmdline_isolation(self) -> None:
        base = Path(r"D:\Google\Workspace\WinControl_MCP")
        cmd_named_tok = r'"D:\Google\Workspace\WinControl_MCP\bin\cloudflared.exe" tunnel --no-autoupdate --logfile "D:\Google\Workspace\WinControl_MCP\.logs\cloudflared.log" run --protocol http2 --token eyJabc'
        cmd_named_cfg = r'"D:\Google\Workspace\WinControl_MCP\bin\cloudflared.exe" tunnel --no-autoupdate --logfile "D:\Google\Workspace\WinControl_MCP\.logs\cloudflared.log" --config "D:\Google\Workspace\WinControl_MCP\.runtime\cf\config.yml" run --protocol http2 11111111-2222-3333-4444-555555555555'
        cmd_quick = r'"D:\Google\Workspace\WinControl_MCP\bin\cloudflared.exe" tunnel --url http://127.0.0.1:8767 --protocol http2 --no-autoupdate --logfile "D:\Google\Workspace\WinControl_MCP\.logs\cloudflared_quick.log" --pidfile "D:\Google\Workspace\WinControl_MCP\.runtime\quick_tunnel.pid" --output json'
        cmd_other = r'"C:\Tools\cloudflared.exe" tunnel run --token eyJotherapp'

        self.assertEqual(tunnel_manager.classify_cloudflared_cmdline(cmd_named_tok, base), "named")
        self.assertEqual(tunnel_manager.classify_cloudflared_cmdline(cmd_named_cfg, base), "named")
        self.assertEqual(tunnel_manager.classify_cloudflared_cmdline(cmd_quick, base), "quick")
        self.assertEqual(tunnel_manager.classify_cloudflared_cmdline(cmd_other, base), "other")


class TestCloudflareLocalConfigValidate(unittest.TestCase):
    def test_write_and_validate_cf_config_live(self) -> None:
        cf_exe = tunnel_manager.find_cloudflared_exe(BASE_DIR)
        if not cf_exe:
            self.skipTest("cloudflared.exe not installed on this host")
        with tempfile.TemporaryDirectory() as td:
            tmp_base = Path(td)
            # Point find_cloudflared_exe to real bundled binary while writing config into tmp_base
            with mock.patch.object(tunnel_manager, "find_cloudflared_exe", return_value=cf_exe):
                res = tunnel_manager.write_and_validate_cf_config(
                    tmp_base,
                    tunnel_id="11111111-2222-3333-4444-555555555555",
                    hostname="https://win.example.com/",
                    bind_host="127.0.0.1",
                    bind_port=8767,
                )
            self.assertTrue(res["ok"], f"ingress validate failed: {res}")
            cfg_file = Path(res["config_path"])
            self.assertTrue(cfg_file.is_file())
            txt = cfg_file.read_text(encoding="utf-8")
            self.assertIn("hostname: win.example.com", txt)
            self.assertIn("service: http://127.0.0.1:8767", txt)
            self.assertIn("service: http_status:404", txt)


class TestWatchdogModeGating(unittest.TestCase):
    def test_probe_tunnel_status_watchdog_gating(self) -> None:
        with mock.patch.object(tunnel_manager, "find_cloudflared_pids_by_kind", return_value=[12345]), \
             mock.patch.object(tunnel_manager, "detect_tailscale_state", return_value={
                 "installed": True,
                 "running": True,
                 "funnel": {"active": True, "public_url": "https://demo.ts.net"},
             }):
            st_tok = tunnel_manager.probe_tunnel_status(
                {"tunnel_mode": "cf_token", "public_url": "https://a.example.com"}, BASE_DIR, 8767
            )
            self.assertTrue(st_tok["watchdog_supported"])
            self.assertTrue(st_tok["online"])
            self.assertTrue(st_tok["cf_ok"])

            st_loc = tunnel_manager.probe_tunnel_status(
                {"tunnel_mode": "cf_named_local", "public_url": "https://b.example.com"}, BASE_DIR, 8767
            )
            self.assertTrue(st_loc["watchdog_supported"])
            self.assertTrue(st_loc["online"])

            st_quick = tunnel_manager.probe_tunnel_status(
                {"tunnel_mode": "cf_quick", "public_url": "https://x.trycloudflare.com"}, BASE_DIR, 8767
            )
            self.assertFalse(st_quick["watchdog_supported"])
            self.assertTrue(st_quick["online"])
            self.assertTrue(st_quick["degraded"])

            st_ts = tunnel_manager.probe_tunnel_status(
                {"tunnel_mode": "tailscale_funnel", "public_url": "https://demo.ts.net"}, BASE_DIR, 8767
            )
            self.assertFalse(st_ts["watchdog_supported"])
            self.assertTrue(st_ts["online"])
            self.assertTrue(st_ts["cf_ok"])

            st_ext = tunnel_manager.probe_tunnel_status(
                {"tunnel_mode": "custom_external", "public_url": "https://ext.example.com"}, BASE_DIR, 8767
            )
            self.assertFalse(st_ext["watchdog_supported"])
            self.assertTrue(st_ext["online"])
            self.assertFalse(st_ext["can_reconnect"])

            st_un = tunnel_manager.probe_tunnel_status({}, BASE_DIR, 8767)
            self.assertFalse(st_un["watchdog_supported"])
            self.assertFalse(st_un["online"])


class TestHeadlessQt6ConnectionUX(unittest.TestCase):
    def test_qt6_conn_views_readonly_manual_toggle_and_topbar(self) -> None:
        from PySide6.QtWidgets import QApplication
        import tray_app

        app_qt = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            tmp_cfg = Path(td) / "config.json"
            # Start in unconfigured state
            init_cfg = {
                "bind_host": "127.0.0.1",
                "bind_port": 8767,
                "public_url": "",
                "bearer_token": "wk_dummy_v054_token",
                "cloudflare_tunnel_token": "",
                "default_root": td,
                "allowed_roots": [td],
                "security_profile": "L1",
                "tunnel_watchdog_enabled": True,
                "delegate": {"enabled": False, "accounts": []},
            }
            tmp_cfg.write_text(json.dumps(init_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            old_cfg = qt_core.set_config_path_for_test(tmp_cfg)
            win = None
            try:
                with mock.patch.object(tray_app.WinControlDesktopApp, "_start_tray"), \
                     mock.patch.object(tray_app.WinControlDesktopApp, "_poll_loop"), \
                     mock.patch.object(tray_app.WinControlDesktopApp, "_init_autostart_async"):
                    win = tray_app.WinControlDesktopApp(start_minimized=True)
                app_qt.processEvents()

                # 1. Unconfigured 3-card view
                self.assertIs(win.conn_stack.currentWidget(), win._conn_page_unconfigured)
                self.assertTrue(win.ent_endpoint.isReadOnly())

                # 2. Switch to legacy/manual config sub-view & back
                win._show_conn_manual_view(True)
                app_qt.processEvents()
                self.assertIs(win.conn_stack.currentWidget(), win._conn_page_manual)
                # Smart paste cleaning on ent_cf
                tok = "eyJhIjoiMTIzNDU2Nzg5MGFiY2RlZmdoaWprbG1ub3BxcnN0dXZ3eHl6In0="
                win._on_cf_token_edited(f"cloudflared service install {tok}")
                self.assertEqual(win.ent_cf.text(), tok)
                win._show_conn_manual_view(False)
                app_qt.processEvents()
                self.assertIs(win.conn_stack.currentWidget(), win._conn_page_unconfigured)

                # 3. Configured view: cf_quick -> read-only endpoint + amber banner + watchdog disabled
                init_cfg["tunnel_mode"] = "cf_quick"
                init_cfg["public_url"] = "https://demo-trial.trycloudflare.com"
                tmp_cfg.write_text(json.dumps(init_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                win._load_cfg_to_ui()
                app_qt.processEvents()
                self.assertIs(win.conn_stack.currentWidget(), win._conn_page_configured)
                self.assertTrue(win.ent_endpoint.isReadOnly())
                self.assertEqual(win.ent_endpoint.text(), "https://demo-trial.trycloudflare.com/s/wk_dummy_v054_token/mcp")
                self.assertFalse(win.conn_quick_warn.isHidden())
                self.assertFalse(win.chk_tunnel_watchdog.isEnabled())

                # 4. Configured view: cf_token -> watchdog enabled, quick banner hidden
                init_cfg["tunnel_mode"] = "cf_token"
                init_cfg["public_url"] = "https://win.example.com"
                init_cfg["cloudflare_tunnel_token"] = tok
                tmp_cfg.write_text(json.dumps(init_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                win._load_cfg_to_ui()
                app_qt.processEvents()
                self.assertIs(win.conn_stack.currentWidget(), win._conn_page_configured)
                self.assertTrue(win.chk_tunnel_watchdog.isEnabled())
                self.assertTrue(win.conn_quick_warn.isHidden())

                # 5. Top bar lamp & button adaptation across modes
                base_st = {
                    "mcp_ok": True,
                    "cf_ok": True,
                    "cf_pids": [101],
                    "autostart": False,
                    "writes_paused": False,
                    "lease_remaining": 0,
                    "ui_lease_remaining": 0,
                    "pending_count": 0,
                    "cfg": init_cfg,
                }
                expected_btn = {
                    "cf_token": "重连隧道",
                    "cf_named_local": "重连隧道",
                    "cf_quick": "重启临时隧道",
                    "tailscale_funnel": "检查 Funnel",
                    "custom_external": "测试连通性",
                    "unconfigured": "立即配置",
                }
                for m, btn_txt in expected_btn.items():
                    st = dict(base_st)
                    st["tunnel"] = {
                        "mode": m,
                        "online": (m != "unconfigured"),
                        "degraded": (m == "cf_quick"),
                        "label": f"mode:{m}",
                        "watchdog_supported": m in ("cf_token", "cf_named_local"),
                    }
                    win._apply_status_to_ui(st)
                    app_qt.processEvents()
                    self.assertEqual(win.btn_reconnect_tunnel.text(), btn_txt, f"mode={m}")
            finally:
                if win is not None:
                    win.close()
                qt_core.set_config_path_for_test(old_cfg)


class TestPublicHealthProxyFallback(unittest.TestCase):
    def _make_resp(self, status: int = 200, body: bytes = b'{"status":"ok"}'):
        class _Resp:
            def __init__(self) -> None:
                self.status = status

            def read(self, _n: int = -1) -> bytes:
                return body

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        return _Resp()

    def test_direct_tls_timeout_falls_back_to_proxy_ok(self) -> None:
        import urllib.error

        class _FailOpener:
            def open(self, _req, timeout: float = 0):
                raise urllib.error.URLError("_ssl.c:989: The handshake operation timed out")

        class _OkOpener:
            def __init__(self, outer) -> None:
                self.outer = outer

            def open(self, _req, timeout: float = 0):
                return self.outer._make_resp(200, b'{"status":"ok"}')

        res = tunnel_manager.check_public_health(
            "https://demo.example.com",
            timeout=5.0,
            _direct_opener=_FailOpener(),
            _proxy_opener=_OkOpener(self),
            _has_proxy_fn=lambda: True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status_code"], 200)
        self.assertTrue(res.get("via_proxy"))

    def test_direct_http_530_does_not_call_proxy(self) -> None:
        import urllib.error

        proxy_called = {"n": 0}

        class _Http530Opener:
            def open(self, _req, timeout: float = 0):
                raise urllib.error.HTTPError("https://demo.example.com/health", 530, "Origin", {}, None)

        class _ProxyOpener:
            def open(self, _req, timeout: float = 0):
                proxy_called["n"] += 1
                raise AssertionError("proxy opener must not be called when direct returns HTTP 530")

        res = tunnel_manager.check_public_health(
            "https://demo.example.com",
            timeout=5.0,
            _direct_opener=_Http530Opener(),
            _proxy_opener=_ProxyOpener(),
            _has_proxy_fn=lambda: True,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status_code"], 530)
        self.assertEqual(proxy_called["n"], 0)

    def test_direct_timeout_without_proxy_does_not_call_proxy(self) -> None:
        import urllib.error

        proxy_called = {"n": 0}

        class _FailOpener:
            def open(self, _req, timeout: float = 0):
                raise urllib.error.URLError("timed out")

        class _ProxyOpener:
            def open(self, _req, timeout: float = 0):
                proxy_called["n"] += 1
                raise AssertionError("proxy opener must not be called when no proxy configured")

        res = tunnel_manager.check_public_health(
            "https://demo.example.com",
            timeout=5.0,
            _direct_opener=_FailOpener(),
            _proxy_opener=_ProxyOpener(),
            _has_proxy_fn=lambda: False,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status_code"], 0)
        self.assertEqual(proxy_called["n"], 0)

    def test_direct_timeout_proxy_http_530_returns_530_via_proxy(self) -> None:
        import urllib.error

        class _FailOpener:
            def open(self, _req, timeout: float = 0):
                raise urllib.error.URLError("timed out")

        class _Proxy530Opener:
            def open(self, _req, timeout: float = 0):
                raise urllib.error.HTTPError("https://demo.example.com/health", 530, "Origin", {}, None)

        res = tunnel_manager.check_public_health(
            "https://demo.example.com",
            timeout=5.0,
            _direct_opener=_FailOpener(),
            _proxy_opener=_Proxy530Opener(),
            _has_proxy_fn=lambda: True,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status_code"], 530)
        self.assertTrue(res.get("via_proxy"))


if __name__ == "__main__":
    unittest.main()
