"""WinControl_MCP v0.4.2 unit tests: Storyboard Manifest, 7-Day Pending Media Receipts,
Craft Flow Read-Only Detection, and Antigravity Local-Only Synergy Guardrails.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import delegate_cli
import media_store
import task_bus


class TestV042CraftFlowBridge(unittest.TestCase):
    def test_01_storyboard_manifest_create_preserve_user_fields_and_corrupt_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cwd = Path(td)
            out_dir = cwd / "outputs" / "storyboard"
            img1 = out_dir / "shot_01.png"
            img2 = out_dir / "shot_02.png"

            m_path, warn = media_store.update_storyboard_manifest(
                out_dir,
                cwd=cwd,
                task_id="dl_1",
                images=[{"path": str(img1), "rel_path": "outputs/storyboard/shot_01.png", "width": 2720, "height": 1530, "bytes": 1000, "mime": "image/png", "source": "canvas_lossless", "aspect_match": True}],
                prompt_summary="赛博朋克雨夜",
                aspect="16:9",
                conversation_url="https://gemini.google.com/u/0/app/11111111",
            )
            self.assertEqual(warn, "")
            self.assertTrue(m_path.is_file())
            data = json.loads(m_path.read_text(encoding="utf-8"))
            self.assertEqual(len(data["shots"]), 1)
            self.assertEqual(data["shots"][0]["shot_index"], 1)
            self.assertEqual(data["shots"][0]["durationSec"], 4.0)

            # User customizes label & durationSec -> subsequent update preserves user edits
            data["shots"][0]["label"] = "开场空镜"
            data["shots"][0]["durationSec"] = 6.5
            data["shots"][0]["motion"] = "pan-left"
            m_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            media_store.update_storyboard_manifest(
                out_dir,
                cwd=cwd,
                task_id="dl_2",
                images=[
                    {"path": str(img1), "width": 2720, "height": 1530, "bytes": 2000, "mime": "image/png"},
                    {"path": str(img2), "width": 2720, "height": 1530, "bytes": 3000, "mime": "image/png"},
                ],
                prompt_summary="第二镜",
                aspect="16:9",
            )
            data2 = json.loads(m_path.read_text(encoding="utf-8"))
            self.assertEqual(len(data2["shots"]), 2)
            self.assertEqual(data2["shots"][0]["label"], "开场空镜")
            self.assertEqual(data2["shots"][0]["durationSec"], 6.5)
            self.assertEqual(data2["shots"][0]["motion"], "pan-left")
            self.assertEqual(data2["shots"][1]["shot_index"], 2)

            # Corrupted JSON backed up safely without crashing
            m_path.write_text("{corrupt json", encoding="utf-8")
            _, warn2 = media_store.update_storyboard_manifest(
                out_dir,
                cwd=cwd,
                task_id="dl_3",
                images=[{"path": str(img2), "width": 1024, "height": 1024, "bytes": 500}],
            )
            self.assertIn("corrupted_json_backed_up", warn2)
            backups = list(out_dir.glob("*.corrupted"))
            self.assertGreaterEqual(len(backups), 1)

    def test_02_media_receipt_store_7day_lifecycle_and_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            store = media_store.MediaReceiptStore(rt, ttl_sec=7 * 86400)
            long_prompt = "超级详细的机密分镜提示词" * 20
            rec = store.record_pending(
                task_id="dl_img_01",
                account_id="acc_67638",
                conversation_url="https://gemini.google.com/u/0/app/abcd1234",
                cwd=r"D:\Proj\A",
                output_dir=r"D:\Proj\A\outputs",
                filename="shot_01",
                aspect="16:9",
                prompt=long_prompt,
            )
            self.assertEqual(rec["status"], "pending")
            self.assertEqual(len(rec["prompt_sha256"]), 12)
            self.assertLessEqual(len(rec["prompt_preview"]), 80)

            # Disk file never stores full long prompt
            disk_txt = store.path.read_text(encoding="utf-8")
            self.assertNotIn(long_prompt, disk_txt)

            pending = store.list_pending()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["task_id"], "dl_img_01")
            self.assertIn("wincontrol harvest dl_img_01", pending[0]["harvest_cmd"])

            # Mark harvested -> removed from pending list
            self.assertTrue(store.mark_harvested("dl_img_01", images=[{"path": "a.png"}]))
            self.assertEqual(len(store.list_pending()), 0)

            # Record another & clear it
            store.record_pending(
                task_id="dl_img_02",
                account_id="acc_67638",
                conversation_url="https://gemini.google.com/u/0/app/efgh5678",
                cwd=r"D:\Proj\B",
                output_dir=r"D:\Proj\B\outputs",
            )
            self.assertEqual(len(store.list_pending()), 1)
            self.assertEqual(store.clear_receipt("dl_img_02"), 1)
            self.assertEqual(len(store.list_pending()), 0)

    def test_03_detect_craft_flow_plugin_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            res0 = media_store.detect_craft_flow_plugin(plugins_root=root)
            self.assertFalse(res0["installed"])

            cf_dir = root / "craft-flow"
            cf_dir.mkdir()
            (cf_dir / "plugin.json").write_text(json.dumps({"name": "craft-flow", "version": "0.3.5"}), encoding="utf-8")
            (cf_dir / "mcp_config.json").write_text("{}", encoding="utf-8")
            res1 = media_store.detect_craft_flow_plugin(plugins_root=root)
            self.assertTrue(res1["installed"])
            self.assertEqual(res1["version"], "0.3.5")
            self.assertTrue(res1["local_tools_ready"])

    def test_04_compact_report_and_cli_harvest_flags_and_antigravity_skill_guardrails(self) -> None:
        rep = task_bus.TaskBus.build_compact_report({
            "task_id": "dl_m1",
            "status": "completed",
            "exit_code": 0,
            "execution_mode": "image_gen",
            "images": [{"path": "D:/Proj/shot_01.png", "width": 2720, "height": 1530}],
            "manifest_path": "D:/Proj/storyboard_manifest.json",
        })
        self.assertEqual(rep.get("manifest_path"), "D:/Proj/storyboard_manifest.json")

        # Parser accepts harvest --list-pending without positional task_id
        parser = delegate_cli.build_parser()
        ns = parser.parse_args(["harvest", "--list-pending", "--format", "json"])
        self.assertTrue(ns.list_pending)
        self.assertEqual(ns.task_id, "")

        ns2 = parser.parse_args(["image", "--task", "test", "--no-manifest"])
        self.assertTrue(ns2.no_manifest)

        # Antigravity Skill v0.4.2 local-only Craft Flow guardrails
        txt = delegate_cli._render_unified_skill("antigravity", Path(r"d:\Google\Workspace\WinControl_MCP\wincontrol.bat"))
        self.assertIn("storyboard_manifest.json", txt)
        self.assertIn("add_layer(autoCutout=false)", txt)
        self.assertIn("build_scene_timeline", txt)
        self.assertIn("harvest --list-pending", txt)
        self.assertIn("严禁静默调用付费 API", txt)


if __name__ == "__main__":
    unittest.main()
