"""Regression tests for WinControl_MCP v0.4.3:
Multi-Agent Image & Craft Flow Local-Only Routing + Discovery Metadata + Ping Capabilities.
"""

from __future__ import annotations

import argparse
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import delegate_cli


CLI_BAT = Path(r"d:\Google\Workspace\WinControl_MCP\wincontrol.bat")


class TestV043AgentImageRouting(unittest.TestCase):
    def test_version_bumped_to_043(self) -> None:
        app_tuple = tuple(int(x) for x in delegate_cli.APP_VERSION.split(".")[:3])
        skill_tuple = tuple(int(x) for x in delegate_cli.SKILL_VERSION.split(".")[:3])
        self.assertGreaterEqual(app_tuple, (0, 4, 3))
        self.assertGreaterEqual(skill_tuple, (0, 4, 3))

    def test_non_antigravity_skills_auto_trigger_on_image_and_flow_intents(self) -> None:
        for agent in ("codex", "trae", "claude", "workbuddy"):
            txt = delegate_cli._render_unified_skill(agent, CLI_BAT)
            # Frontmatter discovery keywords (triggers even without explicit slash/dollar prefix)
            header = txt.split("---", 2)[1]
            self.assertIn("画图", header, agent)
            self.assertIn("分镜", header, agent)
            self.assertIn("Craft Flow", header, agent)
            self.assertIn("storyboard_manifest.json", header, agent)
            # Decision matrix: when to call & when NOT to call
            self.assertIn("生图与 Craft Flow 分镜协同决策矩阵", txt, agent)
            self.assertIn("无法生成图片", txt, agent)
            self.assertIn("--no-text", txt, agent)
            self.assertIn("harvest --list-pending", txt, agent)
            self.assertIn("flow-ui.exe", txt, agent)
            self.assertIn("Mermaid", txt, agent)

    def test_antigravity_skill_has_three_way_routing_matrix(self) -> None:
        txt = delegate_cli._render_unified_skill("antigravity", CLI_BAT)
        header = txt.split("---", 2)[1]
        self.assertIn("Craft Flow", header)
        self.assertIn("storyboard_manifest.json", header)
        self.assertIn("生图与 Craft Flow 纯本地协同决策矩阵", txt)
        self.assertIn("image-generator", txt)
        self.assertIn("add_layer(autoCutout=false)", txt)
        self.assertIn("build_scene_timeline", txt)
        self.assertIn("--no-text", txt)
        self.assertIn("flow-ui.exe", txt)

    def test_codex_openai_yaml_and_workbuddy_frontmatter(self) -> None:
        oy = delegate_cli._render_codex_openai_yaml()
        self.assertIn("生图", oy)
        self.assertIn("Craft Flow", oy)
        self.assertIn("allow_implicit_invocation: true", oy)
        wb = delegate_cli._render_unified_skill("workbuddy", CLI_BAT)
        self.assertIn("storyboard_manifest.json", wb)
        self.assertIn("Craft Flow", wb)

    def test_project_rules_include_image_and_craft_flow_guidance(self) -> None:
        for agent in ("antigravity", "cursor", "codex", "claude"):
            rule = delegate_cli._render_rule(agent, CLI_BAT, scope="project")
            self.assertIn(f"wincontrol-version: {delegate_cli.SKILL_VERSION}", rule, agent)
            self.assertIn("image --host-agent", rule, agent)
            self.assertIn("storyboard_manifest.json", rule, agent)
            self.assertIn("Craft Flow", rule, agent)

    def test_ping_exposes_image_and_craft_flow_capabilities(self) -> None:
        fake_cfg = {"delegate": {"enabled": True}, "accounts": []}
        args = argparse.Namespace(host_agent="codex", format="json")
        buf = io.StringIO()
        with mock.patch.object(delegate_cli, "load_config", return_value=fake_cfg), \
             mock.patch.object(delegate_cli.GatewayClient, "health", return_value=(True, {"ok": True})), \
             mock.patch.object(delegate_cli, "record_host_verification", return_value={"last_verified_at": 123.0}), \
             mock.patch("media_store.detect_craft_flow_plugin", return_value={"installed": True, "version": "0.3.6", "path": "x"}):
            with redirect_stdout(buf):
                rc = delegate_cli.cmd_ping(args)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        caps = payload.get("capabilities") or {}
        self.assertTrue(caps.get("image_gen"))
        self.assertEqual(caps.get("image_command"), "wincontrol image")
        self.assertTrue(caps.get("auto_storyboard_manifest"))
        self.assertTrue(caps.get("craft_flow_installed"))
        self.assertEqual(caps.get("craft_flow_mode"), "local_only_zero_cost")
        self.assertIn("add_layer(autoCutout=false)", caps.get("craft_flow_local_tools", []))
        self.assertIn("build_scene_timeline", caps.get("craft_flow_local_tools", []))

    def test_activity_feed_formats_image_success_failure_and_running(self) -> None:
        import ui_state

        feed = ui_state.build_unified_activity_feed(
            cfg={},
            clients_snap={},
            delegate_snap={
                "tasks": [
                    {
                        "task_id": "dl_ok",
                        "status": "completed",
                        "host_agent": "antigravity",
                        "execution_mode": "image_gen",
                        "resolved_model": "Neon",
                        "resolved_ui_mode": "chat",
                        "summary": "Edit",
                        "manifest_path": r"D:\Proj\out\storyboard_manifest.json",
                        "images": [
                            {
                                "path": r"D:\Proj\out\e2e_shot_01.png",
                                "rel_path": "out/e2e_shot_01.png",
                                "width": 2720,
                                "height": 1530,
                                "bytes": 6415882,
                            }
                        ],
                        "updated_at": 300.0,
                    },
                    {
                        "task_id": "dl_fail",
                        "status": "failed",
                        "host_agent": "codex",
                        "execution_mode": "image_gen",
                        "resolved_ui_mode": "chat",
                        "summary": "You can also: Create a reusable style from this image",
                        "error_code": "no_image_generated",
                        "error": "Gemini 未生成有效图片（仅返回文本回复）：You can also: Create a reusable style from this image",
                        "images": [],
                        "updated_at": 200.0,
                    },
                    {
                        "task_id": "dl_run",
                        "status": "running",
                        "host_agent": "codex",
                        "execution_mode": "image_gen",
                        "output_dir": "out/gemini",
                        "filename": "A3_shot",
                        "aspect": "16:9",
                        "images": [],
                        "updated_at": 100.0,
                    },
                ]
            },
        )
        by_id = {it["task_id"]: it for it in feed}
        self.assertIn("e2e_shot_01.png (2720×1530 · 6.1 MB) → out/e2e_shot_01.png", by_id["dl_ok"]["detail"])
        self.assertIn("已写分镜清单", by_id["dl_ok"]["detail"])
        self.assertNotEqual(by_id["dl_ok"]["detail"].strip(), "Edit")
        self.assertIn("no_image_generated", by_id["dl_fail"]["detail"])
        self.assertIn("harvest", by_id["dl_fail"]["detail"])
        self.assertNotIn("reusable style", by_id["dl_fail"]["detail"])
        self.assertIn("正在出图 → out/gemini/A3_shot (16:9)", by_id["dl_run"]["detail"])


if __name__ == "__main__":
    unittest.main()
