"""v0.4.6 regression tests: Helium/Carbon model matching, downgrade detection, and zero-side-effect failover."""
from __future__ import annotations

import unittest
from unittest import mock

import cdp_driver
import delegate_cli


class TestV046ModelsAndFailover(unittest.TestCase):
    def test_helium_and_carbon_model_matching_and_thinking_guard(self) -> None:
        self.assertTrue(cdp_driver._match_model_candidate("4 Helium", "Helium"))
        self.assertTrue(cdp_driver._match_model_candidate("Gemini Helium High Reasoning", "Helium"))
        self.assertTrue(cdp_driver._match_model_candidate("4 Carbon", "Carbon"))
        self.assertTrue(cdp_driver._match_model_candidate("Gemini Carbon Low Latency", "Carbon"))
        # Pure Thinking level submenu items must still be rejected
        self.assertFalse(cdp_driver._match_model_candidate("High - Extra thorough", "High"))
        self.assertFalse(cdp_driver._match_model_candidate("Thinking level", "Neon"))

    def test_strong_model_candidates_preserves_order_without_auto(self) -> None:
        self.assertEqual(
            delegate_cli._strong_model_candidates(["Helium", "Neon", "Auto", "Carbon"]),
            ["Helium", "Neon", "Carbon"],
        )
        self.assertEqual(
            delegate_cli._strong_model_candidates(["Auto"]),
            ["Neon", "Helium", "Carbon", "Hydrogen"],
        )

    def test_detect_model_downgrade_to_auto(self) -> None:
        self.assertEqual(
            cdp_driver.detect_model_downgrade_to_auto(["Neon", "Helium", "Auto"], "Auto - Adapts to your needs"),
            "explicit_model_unavailable_or_history_off",
        )
        self.assertEqual(
            cdp_driver.detect_model_downgrade_to_auto(["Helium", "Neon"], "4 Helium"),
            "",
        )
        self.assertEqual(
            cdp_driver.detect_model_downgrade_to_auto(["Auto", "Neon"], "Auto"),
            "",
        )

    def test_can_failover_strict_five_gates(self) -> None:
        rl_turn = {"status": "rate_limited", "exit_code": 15}
        # Happy path: auto account, not resume, not retried yet, zero side effects
        self.assertTrue(
            delegate_cli.can_failover_after_rate_limit(
                requested_account="auto",
                is_resume=False,
                already_failed_over=False,
                turn=rl_turn,
                gateway_tool_calls=0,
            )
        )
        # Blocked when explicit account was requested
        self.assertFalse(
            delegate_cli.can_failover_after_rate_limit(
                requested_account="acc_a",
                is_resume=False,
                already_failed_over=False,
                turn=rl_turn,
                gateway_tool_calls=0,
            )
        )
        # Blocked when gateway tool calls already occurred (side-effect guard)
        self.assertFalse(
            delegate_cli.can_failover_after_rate_limit(
                requested_account="auto",
                is_resume=False,
                already_failed_over=False,
                turn=rl_turn,
                gateway_tool_calls=1,
            )
        )
        # Blocked when images already produced or resume or already failed over
        self.assertFalse(
            delegate_cli.can_failover_after_rate_limit(
                requested_account="auto",
                is_resume=False,
                already_failed_over=False,
                turn={"status": "rate_limited", "images": [{"path": "a.png"}]},
                gateway_tool_calls=0,
            )
        )
        self.assertFalse(
            delegate_cli.can_failover_after_rate_limit(
                requested_account="auto",
                is_resume=True,
                already_failed_over=False,
                turn=rl_turn,
                gateway_tool_calls=0,
            )
        )
        self.assertFalse(
            delegate_cli.can_failover_after_rate_limit(
                requested_account="auto",
                is_resume=False,
                already_failed_over=True,
                turn=rl_turn,
                gateway_tool_calls=0,
            )
        )

    def test_select_failover_account_skips_failed_and_cooled(self) -> None:
        cfg = {
            "public_url": "https://example.trycloudflare.com",
            "delegate": {
                "accounts": [
                    {"id": "acc_a", "label": "A", "devmode_enabled": True},
                    {"id": "acc_b", "label": "B", "devmode_enabled": True},
                    {"id": "acc_c", "label": "C", "devmode_enabled": True},
                ]
            },
        }
        # Image mode: acc_b cooled on image channel, should pick acc_c
        cooldowns_img = {
            "account:acc_a:image": {"remaining_sec": 300},
            "account:acc_b:image": {"remaining_sec": 120},
        }
        picked_img = delegate_cli.select_failover_account(
            cfg,
            failed_account_id="acc_a",
            exec_mode="image_gen",
            cooldowns=cooldowns_img,
            tunnel_online=True,
        )
        self.assertIsNotNone(picked_img)
        self.assertEqual(picked_img["id"], "acc_c")

        # MCP duplex mode: acc_b mcp_ready=False, acc_c mcp_ready=True -> picks acc_c
        def fake_probe(acc: dict, *, tunnel_online: bool, public_url: str) -> dict:
            return {"mcp_ready": acc["id"] == "acc_c"}

        with mock.patch.object(cdp_driver, "probe_account_readiness", side_effect=fake_probe):
            picked_mcp = delegate_cli.select_failover_account(
                cfg,
                failed_account_id="acc_a",
                exec_mode="mcp_duplex",
                cooldowns={"account:acc_a": {"remaining_sec": 300}},
                tunnel_online=True,
            )
        self.assertIsNotNone(picked_mcp)
        self.assertEqual(picked_mcp["id"], "acc_c")

    def test_app_version_bumped_and_skill_version_stable(self) -> None:
        app_tuple = tuple(int(x) for x in delegate_cli.APP_VERSION.split(".")[:3])
        skill_tuple = tuple(int(x) for x in delegate_cli.SKILL_VERSION.split(".")[:3])
        self.assertGreaterEqual(app_tuple, (0, 4, 7))
        self.assertGreaterEqual(skill_tuple, (0, 4, 7))

    def test_render_resume_skill_has_no_uninterpolated_cli_str(self) -> None:
        cli_bat = delegate_cli.BASE_DIR / "wincontrol.bat"
        for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
            rendered = delegate_cli._render_resume_skill(ag, cli_bat)
            self.assertNotIn("{cli_str}", rendered, f"Uninterpolated {{cli_str}} in {ag}")
            self.assertIn(f'& "{cli_bat}" config list --format json', rendered)


if __name__ == "__main__":
    unittest.main()
