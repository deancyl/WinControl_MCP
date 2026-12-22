"""Regression tests for WinControl_MCP v0.4.4:
Cloudflare Tunnel Stale/Fake-IP/530 Watchdog & Exponential-Backoff Self-Heal.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import delegate_cli
import tunnel_watchdog


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class TestV044TunnelWatchdog(unittest.TestCase):
    def test_version_and_config_example_defaults(self) -> None:
        ver_tuple = tuple(int(x) for x in delegate_cli.APP_VERSION.split("."))
        self.assertGreaterEqual(ver_tuple, (0, 4, 4))
        cfg_ex = json.loads((Path(__file__).resolve().parent / "config.example.json").read_text(encoding="utf-8"))
        self.assertTrue(cfg_ex.get("tunnel_watchdog_enabled"))

    def test_log_inspector_detects_stale_fake_ip_loop(self) -> None:
        now = 1_798_000_000.0
        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "cloudflared.log"
            _write_jsonl(
                log_p,
                [
                    {"level": "info", "ip": "198.18.0.8", "time": _iso(now - 3600), "message": "Registered tunnel connection"},
                    {"level": "error", "ip": "198.18.0.7", "error": "TLS handshake with edge error: EOF", "time": _iso(now - 40), "message": "Unable to establish connection with Cloudflare edge"},
                    {"level": "error", "ip": "198.18.0.8", "error": "TLS handshake with edge error: EOF", "time": _iso(now - 38), "message": "Serve tunnel error"},
                    {"level": "error", "error": "there are no free edge addresses left to resolve to", "time": _iso(now - 35), "message": "Connection terminated"},
                    {"level": "error", "ip": "198.18.0.7", "error": "TLS handshake with edge error: EOF", "time": _iso(now - 12), "message": "Unable to establish connection with Cloudflare edge"},
                    {"level": "error", "error": "there are no free edge addresses left to resolve to", "time": _iso(now - 10), "message": "Connection terminated"},
                ],
            )
            rep = tunnel_watchdog.inspect_cloudflared_log(log_p, now_utc=now, window_sec=180.0)
            self.assertTrue(rep.log_suspect)
            self.assertTrue(rep.fake_ip_detected)
            self.assertEqual(rep.reason, "stale_fake_ip_edge_loop")
            self.assertEqual(rep.no_free_edge_count, 2)
            self.assertFalse(rep.recent_registered)

    def test_log_inspector_clears_after_new_registration(self) -> None:
        now = 1_798_000_000.0
        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "cloudflared.log"
            _write_jsonl(
                log_p,
                [
                    {"level": "error", "ip": "198.18.0.7", "error": "TLS handshake with edge error: EOF", "time": _iso(now - 60), "message": "Serve tunnel error"},
                    {"level": "error", "error": "there are no free edge addresses left to resolve to", "time": _iso(now - 55), "message": "Connection terminated"},
                    {"level": "error", "error": "there are no free edge addresses left to resolve to", "time": _iso(now - 50), "message": "Connection terminated"},
                    {"level": "info", "ip": "2606:4700:a8::3", "time": _iso(now - 5), "message": "Registered tunnel connection"},
                ],
            )
            rep = tunnel_watchdog.inspect_cloudflared_log(log_p, now_utc=now, window_sec=180.0)
            self.assertFalse(rep.log_suspect)
            self.assertTrue(rep.recent_registered)
            self.assertEqual(rep.no_free_edge_count, 0)

    def test_dual_signal_fake_ip_plus_530_triggers_immediate_restart(self) -> None:
        now_u = 1_798_000_000.0
        wd = tunnel_watchdog.TunnelWatchdog(probe_interval_sec=90.0, base_cooldown_sec=90.0)
        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "cloudflared.log"
            _write_jsonl(
                log_p,
                [
                    {"level": "error", "ip": "198.18.0.7", "error": "TLS handshake with edge error: EOF", "time": _iso(now_u - 20), "message": "Unable to establish connection with Cloudflare edge"},
                    {"level": "error", "error": "there are no free edge addresses left to resolve to", "time": _iso(now_u - 18), "message": "Connection terminated"},
                    {"level": "error", "error": "there are no free edge addresses left to resolve to", "time": _iso(now_u - 10), "message": "Connection terminated"},
                ],
            )
            dec = wd.evaluate(
                mcp_ok=True,
                cf_ok=True,
                cf_token_configured=True,
                public_url="https://example.test",
                log_path=log_p,
                now_mono=1000.0,
                now_utc=now_u,
                probe_fn=lambda _: tunnel_watchdog.PublicHealthResult(ok=False, status_code=530, is_tunnel_error=True),
            )
            self.assertEqual(dec.action, "restart_tunnel")
            self.assertIn("stale_fake_ip_http_530", dec.reason)
            self.assertTrue(dec.degraded)

    def test_public_530_streak_triggers_without_log_and_respects_backoff(self) -> None:
        now_u = 1_798_000_000.0
        wd = tunnel_watchdog.TunnelWatchdog(
            probe_interval_sec=90.0,
            base_cooldown_sec=90.0,
            max_cooldown_sec=600.0,
            public_fail_threshold=2,
        )
        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "cloudflared.log"
            log_p.write_text("", encoding="utf-8")

            fail_530 = lambda _: tunnel_watchdog.PublicHealthResult(ok=False, status_code=530, is_tunnel_error=True)
            ok_200 = lambda _: tunnel_watchdog.PublicHealthResult(ok=True, status_code=200, is_tunnel_error=False)

            # 1st 530 -> soft degraded only, no restart yet
            d1 = wd.evaluate(
                mcp_ok=True, cf_ok=True, cf_token_configured=True,
                public_url="https://example.test", log_path=log_p,
                now_mono=100.0, now_utc=now_u, probe_fn=fail_530,
            )
            self.assertEqual(d1.action, "none")
            self.assertTrue(d1.degraded)
            self.assertIn("530", d1.degraded_label)

            # 2nd 530 after 90s -> triggers restart_tunnel (#1)
            d2 = wd.evaluate(
                mcp_ok=True, cf_ok=True, cf_token_configured=True,
                public_url="https://example.test", log_path=log_p,
                now_mono=195.0, now_utc=now_u + 95.0, probe_fn=fail_530,
            )
            self.assertEqual(d2.action, "restart_tunnel")
            self.assertEqual(wd.current_restart_cooldown(), 90.0)

            # 2 more 530s inside 90s backoff window should still be rate-limited;
            # after 90s+90s -> restart #2 doubles cooldown to 180s
            wd.evaluate(
                mcp_ok=True, cf_ok=True, cf_token_configured=True,
                public_url="https://example.test", log_path=log_p,
                now_mono=290.0, now_utc=now_u + 190.0, probe_fn=fail_530,
            )
            d4 = wd.evaluate(
                mcp_ok=True, cf_ok=True, cf_token_configured=True,
                public_url="https://example.test", log_path=log_p,
                now_mono=385.0, now_utc=now_u + 285.0, probe_fn=fail_530,
            )
            self.assertEqual(d4.action, "restart_tunnel")
            self.assertEqual(wd.current_restart_cooldown(), 180.0)

            # Next tick 200 OK resets backoff cleanly
            d_ok = wd.evaluate(
                mcp_ok=True, cf_ok=True, cf_token_configured=True,
                public_url="https://example.test", log_path=log_p,
                now_mono=480.0, now_utc=now_u + 380.0, probe_fn=ok_200,
            )
            self.assertEqual(d_ok.action, "none")
            self.assertFalse(d_ok.degraded)
            self.assertEqual(wd.current_restart_cooldown(), 90.0)

    def test_respects_user_stopped_disabled_and_process_exit(self) -> None:
        wd = tunnel_watchdog.TunnelWatchdog(process_heal_cooldown_sec=60.0)
        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "cloudflared.log"
            log_p.write_text("", encoding="utf-8")

            # user_stopped=True -> never heal even when cf_ok=False
            d_stop = wd.evaluate(
                mcp_ok=True, cf_ok=False, cf_token_configured=True,
                public_url="https://example.test", log_path=log_p,
                user_stopped=True, now_mono=100.0,
            )
            self.assertEqual(d_stop.action, "none")

            # cf_ok=False -> start_tunnel
            d_exit = wd.evaluate(
                mcp_ok=True, cf_ok=False, cf_token_configured=True,
                public_url="https://example.test", log_path=log_p,
                user_stopped=False, now_mono=100.0,
            )
            self.assertEqual(d_exit.action, "start_tunnel")
            self.assertEqual(d_exit.reason, "process_exited")

            # enabled=False -> zombie check skipped when cf_ok=True
            d_dis = wd.evaluate(
                mcp_ok=True, cf_ok=True, cf_token_configured=True,
                public_url="https://example.test", log_path=log_p,
                enabled=False, now_mono=200.0,
                probe_fn=lambda _: tunnel_watchdog.PublicHealthResult(ok=False, status_code=530, is_tunnel_error=True),
            )
            self.assertEqual(d_dis.action, "none")
            self.assertFalse(d_dis.degraded)


if __name__ == "__main__":
    unittest.main()
